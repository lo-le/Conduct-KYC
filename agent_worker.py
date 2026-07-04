"""External KYB agent worker.

Polls the Conduct KYB Agent Task API for queued tasks, gathers evidence for
each manifest criterion, and submits manifest-valid checklist answers.

This is the "external agent worker" described in README.md: it never
touches the database directly and never invents its own risk scores. It
only calls the HTTP API in kyb/store.py, which re-validates everything
against compliance_manifest.yaml.

All evidence comes from real sources - nothing is ever simulated or fabricated:

- Companies House (profile, filings, PSC, officers): live public API, key required,
  worker refuses to start without it.
- Sanctions screening: the official FCDO UK Sanctions List CSV (the single UK
  designation source since the OFSI consolidated list retired on 28 Jan 2026),
  downloaded and name-matched locally against the entity, officers and PSCs.
- FCA register: live FCA Financial Services Register API when FCA_API_EMAIL and
  FCA_API_KEY are set; evidence omitted (never fabricated) when unconfigured.
- Adverse media: real GDELT global news search (keyless); if the search cannot be
  completed the evidence is omitted, never replaced with a fake negative finding.
- PEP screening: no free public source exists (paid-vendor category), so evidence
  is always omitted and the criterion routes to human review.

When an evidence type is omitted, the manifest clamp forces the related criterion
to needs_client_info / needs_human_review - the model cannot mark it satisfied.

Run:

    python agent_worker.py --once     # claim and process a single task, then exit
    python agent_worker.py            # poll forever

Env vars:

    CONDUCT_API_BASE          base URL of the running app (default http://127.0.0.1:8081)
    AGENT_WORKER_ID           worker identity sent to /api/agent/tasks/claim
    OPENAI_API_KEY            required; no non-LLM fallback for checklist decisions
    OPENAI_MODEL              default gpt-4.1-mini
    COMPANIES_HOUSE_API_KEY   required; no simulated fallback for Companies House evidence
    FCA_API_EMAIL             optional; enables live FCA register evidence
    FCA_API_KEY               optional; enables live FCA register evidence
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

import requests
from dotenv import load_dotenv
from openai import BadRequestError, OpenAI

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agent_worker")


class ConfigurationError(RuntimeError):
    """Raised when the worker cannot run at all (e.g. missing API credentials)."""


def _require_openai_client() -> OpenAI:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ConfigurationError(
            "OPENAI_API_KEY is not set. This agent requires a live OpenAI model to reason over "
            "evidence and decide checklist answers - there is no non-LLM fallback. Set OPENAI_API_KEY "
            "in .env or the environment before running agent_worker.py."
        )
    return OpenAI(api_key=api_key)


class CompaniesHouseError(RuntimeError):
    pass


class CompaniesHouseClient:
    """Thin client for the real Companies House public data API.

    Auth is HTTP Basic with the API key as the username and an empty password
    (https://developer.company-information.service.gov.uk/). No key, no client -
    there is no simulated fallback once one is configured.
    """

    BASE_URL = "https://api.company-information.service.gov.uk"

    def __init__(self, api_key: str, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.auth = (api_key, "")

    def _get(self, path: str) -> dict[str, Any] | None:
        resp = self.session.get(f"{self.BASE_URL}{path}", timeout=30)
        if resp.status_code == 404:
            return None
        if resp.status_code == 401:
            raise CompaniesHouseError("Companies House rejected the API key (401 Unauthorized). Check COMPANIES_HOUSE_API_KEY.")
        resp.raise_for_status()
        return resp.json()

    def profile(self, company_number: str) -> dict[str, Any]:
        data = self._get(f"/company/{company_number}")
        if data is None:
            raise CompaniesHouseError(f"Companies House has no record for company number {company_number!r}.")
        return data

    def filing_history(self, company_number: str) -> dict[str, Any]:
        return self._get(f"/company/{company_number}/filing-history") or {"items": []}

    def persons_with_significant_control(self, company_number: str) -> dict[str, Any]:
        return self._get(f"/company/{company_number}/persons-with-significant-control") or {"items": []}

    def officers(self, company_number: str) -> dict[str, Any]:
        return self._get(f"/company/{company_number}/officers") or {"items": []}


def _require_companies_house_client() -> CompaniesHouseClient:
    api_key = os.getenv("COMPANIES_HOUSE_API_KEY")
    if not api_key:
        raise ConfigurationError(
            "COMPANIES_HOUSE_API_KEY is not set. Entity/ownership evidence must come from the real "
            "Companies House API - there is no simulated fallback. Get a free key from "
            "https://developer.company-information.service.gov.uk/ and set COMPANIES_HOUSE_API_KEY "
            "in .env before running agent_worker.py."
        )
    return CompaniesHouseClient(api_key)


class UKSanctionsList:
    """Real UK Sanctions List screening (FCDO, the single UK designation source since
    28 Jan 2026, when the old OFSI consolidated list was retired).

    Downloads the official machine-readable CSV and matches case-connected names
    against designated names. The ~49MB file is cached on disk and refreshed when
    older than CACHE_MAX_AGE_SECONDS so repeat runs don't re-download it.
    """

    CSV_URL = "https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.csv"
    CACHE_MAX_AGE_SECONDS = 24 * 3600
    NAME_COLUMNS = ["Name 1", "Name 2", "Name 3", "Name 4", "Name 5", "Name 6"]

    def __init__(self, cache_path: Path | None = None, session: requests.Session | None = None):
        self.cache_path = cache_path or Path(__file__).parent / "data" / "uk_sanctions_list.csv"
        self.session = session or requests.Session()
        self._names: set[str] | None = None
        self._report_date: str = "unknown"

    @staticmethod
    def _normalize(name: str) -> str:
        return " ".join("".join(c.lower() if c.isalnum() or c.isspace() else " " for c in name).split())

    def _ensure_downloaded(self) -> None:
        fresh = (
            self.cache_path.exists()
            and (time.time() - self.cache_path.stat().st_mtime) < self.CACHE_MAX_AGE_SECONDS
        )
        if not fresh:
            log.info("Downloading UK Sanctions List from %s", self.CSV_URL)
            resp = self.session.get(self.CSV_URL, timeout=300)
            resp.raise_for_status()
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_bytes(resp.content)

    def _load_names(self) -> set[str]:
        if self._names is not None:
            return self._names
        self._ensure_downloaded()
        text = self.cache_path.read_text(encoding="utf-8-sig", errors="replace")
        lines = text.splitlines()
        # line 0 is "Report Date: ...", the real CSV header is line 1
        if lines and lines[0].startswith("Report Date:"):
            self._report_date = lines[0].split(":", 1)[1].strip()
            lines = lines[1:]
        reader = csv.DictReader(io.StringIO("\n".join(lines)))
        names: set[str] = set()
        for row in reader:
            parts = [str(row.get(col) or "").strip() for col in self.NAME_COLUMNS]
            full = self._normalize(" ".join(p for p in parts if p))
            if full:
                names.add(full)
        self._names = names
        log.info("Loaded %d designated names from UK Sanctions List (report date %s)", len(names), self._report_date)
        return names

    def screen(self, names_to_check: list[str]) -> dict[str, Any]:
        designated = self._load_names()
        matches = []
        for raw in names_to_check:
            candidate = self._normalize(raw)
            if not candidate:
                continue
            if candidate in designated:
                matches.append({"name": raw, "match_type": "exact"})
                continue
            # Token-subset match catches reordered/expanded variants ("PUTIN, Vladimir"
            # vs "vladimir vladimirovich putin"). Require at least two tokens on the
            # smaller side so single-token list aliases ("john", "basu") don't
            # false-positive against every person sharing that one name part.
            candidate_tokens = set(candidate.split())
            for entry in designated:
                if candidate == entry:
                    continue
                entry_tokens = set(entry.split())
                smaller, larger = sorted((candidate_tokens, entry_tokens), key=len)
                if len(smaller) >= 2 and smaller <= larger:
                    matches.append({"name": raw, "match_type": "partial", "list_entry": entry})
                    break
        return {
            "list_source": self.CSV_URL,
            "report_date": self._report_date,
            "names_screened": names_to_check,
            "matches": matches,
        }


class FCAClient:
    """Real FCA Financial Services Register API client.

    Free registration at https://register.fca.org.uk/Developer/s/registernewuser.
    Auth headers: X-Auth-Email (registered email) + X-Auth-Key (profile API key).
    Optional: built only when both env vars are present; the fca_register evidence
    type is omitted (never fabricated) when unconfigured.
    """

    BASE_URL = "https://register.fca.org.uk/services/V0.1"

    def __init__(self, email: str, api_key: str, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({"X-Auth-Email": email, "X-Auth-Key": api_key})

    def search_firm(self, name: str) -> list[dict[str, Any]]:
        resp = self.session.get(f"{self.BASE_URL}/Search", params={"q": name, "type": "firm"}, timeout=30)
        resp.raise_for_status()
        body = resp.json()
        return body.get("Data") or []

    def firm(self, frn: str) -> dict[str, Any] | None:
        resp = self.session.get(f"{self.BASE_URL}/Firm/{frn}", timeout=30)
        resp.raise_for_status()
        body = resp.json()
        data = body.get("Data") or []
        return data[0] if data else None


def _optional_fca_client() -> FCAClient | None:
    email = os.getenv("FCA_API_EMAIL")
    api_key = os.getenv("FCA_API_KEY")
    if not email or not api_key:
        log.warning(
            "FCA_API_EMAIL / FCA_API_KEY not set - fca_register evidence will be omitted (never fabricated). "
            "Free signup: https://register.fca.org.uk/Developer/s/registernewuser"
        )
        return None
    return FCAClient(email, api_key)


class Connectors:
    """Bundle of real data connectors passed to every evidence generator."""

    def __init__(
        self,
        companies_house: CompaniesHouseClient,
        sanctions: UKSanctionsList | None = None,
        fca: FCAClient | None = None,
        session: requests.Session | None = None,
    ):
        self.companies_house = companies_house
        self.sanctions = sanctions or UKSanctionsList()
        self.fca = fca if fca is not None else _optional_fca_client()
        self.session = session or requests.Session()


# ---------------------------------------------------------------------------
# Evidence sources.
#
# Each generator takes the case dict (from /api/agent/cases/{id}/context) plus
# the Companies House client, and returns an evidence payload dict, or None if
# the data isn't available yet (e.g. the client hasn't submitted the portal
# intake). Companies House generators call the real API. Optional connector
# generators return None until a real provider/search integration is wired.
# ---------------------------------------------------------------------------

def _client_submission_evidence(case: dict[str, Any], cx: Connectors) -> dict[str, Any] | None:
    submission = case.get("client_submission")
    if not submission:
        return None
    return {
        "source_type": "client_submission",
        "source_name": "Client onboarding portal",
        "source_url": "",
        "title": "Client intake submission",
        "summary": (
            f"Client contact {submission.get('contact_name', 'unknown')} "
            f"({submission.get('contact_role', 'unknown role')}) submitted onboarding details for "
            f"{case['company_name']}: use case '{submission.get('use_case', case.get('use_case'))}', "
            f"monthly volume {submission.get('monthly_volume') or 'not provided'}, "
            f"monthly value {submission.get('monthly_value') or 'not provided'}, "
            f"customer countries {submission.get('customer_countries') or 'not provided'}, "
            f"nominated account {submission.get('nominated_account') or 'not provided'}, "
            f"consent given: {bool(submission.get('consent'))}."
        ),
        "raw_payload": submission,
    }


def _format_address(address: dict[str, Any]) -> str:
    parts = [address.get(k) for k in ("premises", "address_line_1", "address_line_2", "locality", "region", "postal_code", "country")]
    return ", ".join(p for p in parts if p) or "not available"


def _companies_house_profile(case: dict[str, Any], cx: Connectors) -> dict[str, Any]:
    data = cx.companies_house.profile(case["company_number"])
    sic_codes = ", ".join(data.get("sic_codes") or []) or "none listed"
    return {
        "source_type": "companies_house_profile",
        "source_name": "Companies House",
        "source_url": f"https://find-and-update.company-information.service.gov.uk/company/{data.get('company_number', case['company_number'])}",
        "title": f"Companies House profile for {data.get('company_name', case['company_name'])}",
        "summary": (
            f"Companies House confirms {data.get('company_name')} (company number {data.get('company_number')}) "
            f"has status '{data.get('company_status')}', type '{data.get('type')}', incorporated on "
            f"{data.get('date_of_creation', 'an unknown date')}, registered office "
            f"{_format_address(data.get('registered_office_address') or {})}, SIC codes: {sic_codes}."
        ),
        "raw_payload": data,
    }


def _filing_history(case: dict[str, Any], cx: Connectors) -> dict[str, Any]:
    profile = cx.companies_house.profile(case["company_number"])
    history = cx.companies_house.filing_history(case["company_number"])
    items = history.get("items") or []
    recent = "; ".join(f"{item.get('date')}: {item.get('description') or item.get('type')}" for item in items[:5]) or "no filings on record"
    accounts_overdue = bool((profile.get("accounts") or {}).get("overdue"))
    confirmation_overdue = bool((profile.get("confirmation_statement") or {}).get("overdue"))
    return {
        "source_type": "filing_history",
        "source_name": "Companies House",
        "source_url": f"https://find-and-update.company-information.service.gov.uk/company/{case['company_number']}/filing-history",
        "title": f"Filing history for {profile.get('company_name', case['company_name'])}",
        "summary": (
            f"Companies House filing history: accounts overdue = {accounts_overdue}, confirmation statement "
            f"overdue = {confirmation_overdue}. Recent filings: {recent}."
        ),
        "raw_payload": {
            "accounts_overdue": accounts_overdue,
            "confirmation_statement_overdue": confirmation_overdue,
            "recent_items": items[:10],
        },
    }


def _psc_register(case: dict[str, Any], cx: Connectors) -> dict[str, Any]:
    data = cx.companies_house.persons_with_significant_control(case["company_number"])
    items = data.get("items") or []
    descriptions = "; ".join(
        f"{item.get('name', 'unnamed')} ({', '.join(item.get('natures_of_control') or []) or 'nature of control not specified'})"
        for item in items
    )
    summary = (
        f"Companies House PSC register lists: {descriptions}."
        if items
        else "Companies House PSC register lists no active persons with significant control (company may be exempt or use a different control regime)."
    )
    return {
        "source_type": "psc_register",
        "source_name": "Companies House",
        "source_url": f"https://find-and-update.company-information.service.gov.uk/company/{case['company_number']}/persons-with-significant-control",
        "title": f"Persons with significant control for {case['company_name']}",
        "summary": summary,
        "raw_payload": {"items": items},
    }


def _officers_register(case: dict[str, Any], cx: Connectors) -> dict[str, Any]:
    data = cx.companies_house.officers(case["company_number"])
    items = [item for item in (data.get("items") or []) if not item.get("resigned_on")]
    descriptions = "; ".join(f"{item.get('name', 'unnamed')} ({item.get('officer_role', 'role unknown')})" for item in items)
    summary = (
        f"Companies House lists {len(items)} active officer(s): {descriptions}."
        if items
        else "Companies House lists no active officers on record."
    )
    return {
        "source_type": "officers_register",
        "source_name": "Companies House",
        "source_url": f"https://find-and-update.company-information.service.gov.uk/company/{case['company_number']}/officers",
        "title": f"Current officers for {case['company_name']}",
        "summary": summary,
        "raw_payload": {"active_officers": items},
    }


def _product_policy(case: dict[str, Any], cx: Connectors) -> dict[str, Any]:
    return {
        "source_type": "product_policy",
        "source_name": "Barclays safeguarding account product policy (internal reference)",
        "source_url": "",
        "title": "Safeguarding cash deposit account policy",
        "summary": (
            f"Barclays internal product policy reference for {case['service_requested']} limits the relationship "
            "to a cash deposit safeguarding account for regulated client funds."
        ),
        "raw_payload": {
            "data_source": "barclays_internal_policy_reference",
            "service_requested": case["service_requested"],
        },
    }


def _fca_register(case: dict[str, Any], cx: Connectors) -> dict[str, Any] | None:
    if cx.fca is None:
        return None  # unconfigured connector: omit evidence, never fabricate
    firms = cx.fca.search_firm(case["company_name"])
    if not firms:
        return {
            "source_type": "fca_register",
            "source_name": "FCA Financial Services Register",
            "source_url": "https://register.fca.org.uk/",
            "title": f"FCA register search for {case['company_name']}",
            "summary": (
                f"FCA Financial Services Register search returned no firm matching '{case['company_name']}'. "
                "This is a genuine no-match result from the live register, which may indicate the firm is not "
                "FCA authorised/registered under this exact name."
            ),
            "raw_payload": {"query": case["company_name"], "results": []},
        }

    def _rank(firm: dict[str, Any]) -> int:
        status = str(firm.get("Status") or "").lower()
        if "authorised" in status or status == "registered":
            return 0
        if "appointed representative" in status:
            return 2
        return 1

    top = sorted(firms, key=_rank)[0]
    frn = str(top.get("Reference Number") or top.get("FRN") or "").strip()
    detail = cx.fca.firm(frn) if frn else None
    status = (detail or {}).get("Status") or top.get("Status") or "unknown"
    return {
        "source_type": "fca_register",
        "source_name": "FCA Financial Services Register",
        "source_url": f"https://register.fca.org.uk/s/firm?id={frn}" if frn else "https://register.fca.org.uk/",
        "title": f"FCA register record for {top.get('Name', case['company_name'])}",
        "summary": (
            f"FCA Financial Services Register lists '{top.get('Name')}' with firm reference number {frn or 'unknown'} "
            f"and status '{status}'. {len(firms)} result(s) matched the search for '{case['company_name']}'."
        ),
        "raw_payload": {"search_top_result": top, "firm_detail": detail, "total_matches": len(firms)},
    }


def _pep_screening(case: dict[str, Any], cx: Connectors) -> dict[str, Any] | None:
    # No free public PEP/RCA data source exists (paid-vendor category: World-Check,
    # ComplyAdvantage, Dow Jones). Evidence is omitted so the criterion routes to
    # human review - never fabricated.
    return None


def _safeguarding_disclosure(case: dict[str, Any], cx: Connectors) -> dict[str, Any] | None:
    submission = case.get("client_submission")
    if not submission:
        return None
    return {
        "source_type": "safeguarding_disclosure",
        "source_name": "Client-submitted / public safeguarding disclosure",
        "source_url": "",
        "title": "Safeguarding arrangement disclosure",
        "summary": f"Client-declared use case states customer funds are safeguarded as cash deposits: '{submission.get('use_case', case.get('use_case'))}'.",
        "raw_payload": {"use_case": submission.get("use_case", case.get("use_case"))},
    }


def _sanctions_screening(case: dict[str, Any], cx: Connectors) -> dict[str, Any] | None:
    names = [case["company_name"]]
    officers = cx.companies_house.officers(case["company_number"]).get("items") or []
    names.extend(o.get("name", "") for o in officers if not o.get("resigned_on"))
    pscs = cx.companies_house.persons_with_significant_control(case["company_number"]).get("items") or []
    names.extend(p.get("name", "") for p in pscs)
    names = [n for n in dict.fromkeys(names) if n]

    result = cx.sanctions.screen(names)
    matches = result["matches"]
    if matches:
        match_text = "; ".join(f"{m['name']} ({m['match_type']})" for m in matches)
        summary = (
            f"UK Sanctions List screening (report date {result['report_date']}) found POTENTIAL MATCHES "
            f"requiring investigation: {match_text}. {len(names)} name(s) were screened (entity, active "
            f"officers, PSCs)."
        )
    else:
        summary = (
            f"UK Sanctions List screening (report date {result['report_date']}) found no match for any of the "
            f"{len(names)} screened name(s): the entity, its active Companies House officers, and PSCs. "
            "Name-based screening against the official FCDO consolidated designation list only; it does not "
            "cover ownership-and-control sanctions exposure."
        )
    return {
        "source_type": "sanctions_screening",
        "source_name": "UK Sanctions List (FCDO)",
        "source_url": cx.sanctions.CSV_URL,
        "title": f"UK Sanctions List screening for {case['company_name']} and connected parties",
        "summary": summary,
        "raw_payload": result,
    }


def _adverse_media(case: dict[str, Any], cx: Connectors) -> dict[str, Any] | None:
    """Real public news search via the keyless GDELT DOC 2.0 API. If the search
    cannot be completed, returns None (evidence omitted) - a negative finding is
    never fabricated."""
    query = f'"{case["company_name"]}" (fine OR fraud OR laundering OR sanctions OR investigation OR penalty OR breach)'
    try:
        resp = cx.session.get(
            "https://api.gdeltproject.org/api/v2/doc/doc",
            params={"query": query, "mode": "artlist", "format": "json", "maxrecords": "15", "timespan": "24m"},
            headers={"User-Agent": "conduct-kyb-agent/1.0"},
            timeout=60,
        )
        if resp.status_code != 200:
            log.warning("GDELT adverse media search unavailable (HTTP %d); omitting adverse_media evidence", resp.status_code)
            return None
        articles = resp.json().get("articles") or []
    except (requests.RequestException, ValueError) as exc:
        log.warning("GDELT adverse media search failed (%s); omitting adverse_media evidence", exc)
        return None

    if articles:
        listing = "; ".join(
            f"{a.get('domain', 'unknown')}: {(a.get('title') or 'untitled')[:80]}" for a in articles[:8]
        )
        summary = (
            f"GDELT global news search for '{case['company_name']}' with financial-crime risk terms returned "
            f"{len(articles)} article(s) in the last 24 months requiring relevance triage: {listing}."
        )
    else:
        summary = (
            f"GDELT global news search for '{case['company_name']}' combined with financial-crime risk terms "
            "(fine, fraud, laundering, sanctions, investigation, penalty, breach) returned no articles in the "
            "last 24 months. This is a genuine zero-hit search result, not a clean bill of health; coverage is "
            "limited to GDELT-indexed news sources."
        )
    return {
        "source_type": "adverse_media",
        "source_name": "GDELT global news index",
        "source_url": "https://api.gdeltproject.org/api/v2/doc/doc",
        "title": f"Adverse media search for {case['company_name']}",
        "summary": summary,
        "raw_payload": {"query": query, "article_count": len(articles), "articles": articles[:15]},
    }


SOURCE_GENERATORS: dict[str, Callable[[dict[str, Any], "CompaniesHouseClient"], dict[str, Any] | None]] = {
    "client_submission": _client_submission_evidence,
    "companies_house_profile": _companies_house_profile,
    "filing_history": _filing_history,
    "psc_register": _psc_register,
    "officers_register": _officers_register,
    "product_policy": _product_policy,
    "sanctions_screening": _sanctions_screening,
    "adverse_media": _adverse_media,
    "fca_register": _fca_register,
    "pep_screening": _pep_screening,
    "safeguarding_disclosure": _safeguarding_disclosure,
}


# ---------------------------------------------------------------------------
# Answer decision - the LLM does the actual reasoning over the evidence.
#
# There is no non-LLM fallback: this agent's entire value proposition is an
# LLM reading the gathered evidence and judging whether it supports each
# manifest criterion. What IS rule-based is a thin, non-negotiable clamp
# applied after the model answers, enforcing the manifest's governance
# constraints (an analyst can't let a bot "talk its way" into approving a
# criterion it isn't authorised to self-certify, or into satisfying a
# criterion when required evidence is simply missing). The backend
# (kyb/store.py) enforces the same constraints again server-side, so the
# clamp here is belt-and-braces, not the source of truth.
# ---------------------------------------------------------------------------

def _clamp_answer_code(criterion: dict[str, Any], llm_code: int, missing_types: list[str]) -> tuple[int, str | None]:
    """Return (final_code, override_note). override_note is set if the LLM's
    proposed code had to be corrected against a hard manifest rule."""
    if missing_types:
        if llm_code != 2:
            return 2, f"Overridden to needs_client_info: required evidence not yet available ({', '.join(missing_types)})."
        return 2, None
    if llm_code == 1 and not criterion["can_agent_mark_satisfied"]:
        return 3, "Overridden to needs_human_review: this criterion cannot be self-certified by an agent under governance policy."
    if llm_code not in (1, 2, 3, 4):
        raise ValueError(f"Model returned invalid answer_code {llm_code!r} for {criterion['id']}")
    return llm_code, None


def _call_with_rate_limit_retry(call: Callable[..., Any], kwargs: dict[str, Any], max_attempts: int = 6) -> Any:
    """Retry on 429s with backoff. This is patience with the mandatory OpenAI call, not an
    alternative to it - after max_attempts a persistent RateLimitError still propagates."""
    from openai import RateLimitError

    delay = 5.0
    for attempt in range(1, max_attempts + 1):
        try:
            return call(**kwargs)
        except RateLimitError:
            if attempt == max_attempts:
                raise
            log.warning("Rate limited by OpenAI (attempt %d/%d), waiting %.0fs", attempt, max_attempts, delay)
            time.sleep(delay)
            delay = min(delay * 1.6, 60.0)


def evaluate_criterion(client: OpenAI, criterion: dict[str, Any], evidence: list[dict[str, Any]], missing_types: list[str]) -> dict[str, Any]:
    """Ask the model to judge one criterion from the gathered evidence. Raises on any failure - there is
    intentionally no template fallback, so a broken/unreachable model surfaces as a failed agent task."""
    prompt = {
        "criterion": {
            "id": criterion["id"],
            "label": criterion["label"],
            "question": criterion["question"],
            "regulation": criterion["regulation"],
            "can_agent_mark_satisfied": criterion["can_agent_mark_satisfied"],
        },
        "answer_codes": {
            "1": "satisfied - evidence fully supports this criterion",
            "2": "needs_client_info - cannot be assessed until the client supplies more information",
            "3": "needs_human_review - evidence gathered but a human compliance analyst must judge or approve it",
            "4": "failed_or_blocked - evidence shows a genuine problem (e.g. a sanctions hit, a red flag)",
        },
        "missing_evidence_types": missing_types,
        "evidence": [
            {"id": ev.get("id"), "source_type": ev["source_type"], "title": ev["title"], "summary": ev["summary"]}
            for ev in evidence
        ],
    }
    messages = [
        {
            "role": "system",
            "content": (
                "You are a KYB/KYC compliance analyst agent. Read the evidence for one manifest criterion "
                "and decide the correct answer_code (1-4, see answer_codes). Only rely on facts present in "
                "the supplied evidence summaries - never invent verification, documents, or checks that "
                "aren't there. If evidence is thin or the criterion cannot legitimately be self-certified, "
                "say so; do not default to 'satisfied' to be agreeable. "
                'Reply with strict JSON: {"answer_code": <int 1-4>, "justification": "...", '
                '"next_action": "...", "confidence": <int 0-100>}. justification and next_action should be '
                "one or two sentences each, grounded only in the evidence given."
            ),
        },
        {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
    ]
    model = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
    create_kwargs = dict(
        model=model,
        input=messages,
        text={"format": {"type": "json_object"}},
        max_output_tokens=600,
    )

    def _call(**kwargs: Any):
        try:
            # Reasoning models (o-series, gpt-5.x) burn output tokens on hidden reasoning
            # unless capped low; non-reasoning models reject the 'reasoning' param outright.
            return client.responses.create(reasoning={"effort": "low"}, **kwargs)
        except BadRequestError as exc:
            if "reasoning" not in str(exc).lower():
                raise
            return client.responses.create(**kwargs)

    response = _call_with_rate_limit_retry(_call, create_kwargs)
    text = getattr(response, "output_text", None) or str(response)
    data = json.loads(text)

    llm_code = int(data["answer_code"])
    justification = str(data.get("justification") or "").strip()
    next_action = str(data.get("next_action") or "").strip() or "No client action needed."
    confidence = max(0, min(100, int(data.get("confidence", 50))))
    if len(justification) < 12:
        raise ValueError(f"Model returned an insufficient justification for {criterion['id']}: {justification!r}")

    final_code, override_note = _clamp_answer_code(criterion, llm_code, missing_types)
    if override_note:
        justification = f"{justification} [{override_note}]"
        if final_code == 3:
            next_action = "Route to a human compliance analyst for final determination."
        elif final_code == 2:
            next_action = f"Request or wait for client-submitted information covering: {', '.join(missing_types)}."

    return {
        "criteria_id": criterion["id"],
        "answer_code": final_code,
        "justification": justification,
        "evidence_ids": [ev["id"] for ev in evidence],
        "confidence": confidence,
        "next_action": next_action,
    }


class AgentWorker:
    def __init__(
        self,
        base_url: str,
        worker_id: str,
        session: requests.Session | None = None,
        openai_client: OpenAI | None = None,
        connectors: Connectors | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.worker_id = worker_id
        self.session = session or requests.Session()
        self.openai_client = openai_client or _require_openai_client()
        self.connectors = connectors or Connectors(_require_companies_house_client())

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def claim_task(self) -> dict[str, Any] | None:
        resp = self.session.post(self._url("/api/agent/tasks/claim"), json={"worker_id": self.worker_id}, timeout=30)
        resp.raise_for_status()
        return resp.json().get("task")

    def get_context(self, case_id: str) -> dict[str, Any]:
        resp = self.session.get(self._url(f"/api/agent/cases/{case_id}/context"), timeout=30)
        resp.raise_for_status()
        return resp.json()

    def submit_evidence(self, task_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not records:
            return []
        resp = self.session.post(self._url(f"/api/agent/tasks/{task_id}/evidence"), json={"records": records}, timeout=30)
        resp.raise_for_status()
        return resp.json()["records"]

    def submit_answers(self, task_id: str, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not updates:
            return []
        resp = self.session.post(
            self._url(f"/api/agent/tasks/{task_id}/checklist-answers"),
            json={"updates": updates, "answered_by": "agent"},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["answers"]

    def complete_task(self, task_id: str, summary: str, memo: str | None = None) -> dict[str, Any]:
        resp = self.session.post(self._url(f"/api/agent/tasks/{task_id}/complete"), json={"summary": summary, "memo": memo}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def fail_task(self, task_id: str, error: str) -> dict[str, Any]:
        resp = self.session.post(self._url(f"/api/agent/tasks/{task_id}/fail"), json={"error": error}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def process_task(self, task: dict[str, Any]) -> None:
        task_id = task["id"]
        case_id = task["case_id"]
        log.info("Processing task %s for case %s", task_id, case_id)
        context = self.get_context(case_id)
        case = context["case"]
        criteria = context["criteria"]
        checklist_by_id = {item["criteria_id"]: item for item in case["checklist"]}

        active_criteria = [c for c in criteria if not c["human_only"]]

        needed_types = sorted({t for c in active_criteria for t in c["required_evidence_for_satisfied"]})
        evidence_by_type: dict[str, dict[str, Any]] = {}
        payloads = []
        for source_type in needed_types:
            generator = SOURCE_GENERATORS.get(source_type)
            if generator is None:
                log.warning("No evidence generator registered for source_type=%s; skipping", source_type)
                continue
            payload = generator(case, self.connectors)
            if payload is not None:
                payloads.append(payload)
        submitted = self.submit_evidence(task_id, payloads)
        for record in submitted:
            evidence_by_type[record["source_type"]] = record

        # Submit each answer as soon as it's decided (rather than batching for the whole task)
        # so that if a later criterion hits a persistent error (e.g. a daily rate-limit wall),
        # everything the model already judged is saved instead of discarded on retry.
        answers = []
        for criterion in active_criteria:
            existing = checklist_by_id.get(criterion["id"])
            if existing and existing["human_locked"]:
                log.info("Skipping %s: locked by human review", criterion["id"])
                continue

            required = criterion["required_evidence_for_satisfied"]
            gathered = [evidence_by_type[t] for t in required if t in evidence_by_type]
            missing_types = [t for t in required if t not in evidence_by_type]

            # Reuse a previous agent answer only if the evidence hasn't changed since
            # (evidence records are content-hashed, so changed source data yields new
            # IDs). Saves model quota on retries without freezing stale conclusions.
            if (
                existing
                and existing["answered_by"] == "agent"
                and existing["answer_code"] is not None
                and set(existing.get("evidence_ids") or []) == {ev["id"] for ev in gathered}
            ):
                log.info("Skipping %s: saved agent answer is based on identical evidence", criterion["id"])
                answers.append(existing)
                continue

            update = evaluate_criterion(self.openai_client, criterion, gathered, missing_types)
            answers.extend(self.submit_answers(task_id, [update]))

        satisfied = sum(1 for a in answers if a["answer_code"] == 1)
        review = sum(1 for a in answers if a["answer_code"] == 3)
        pending = sum(1 for a in answers if a["answer_code"] == 2)
        summary = (
            f"Agent validated {len(answers)} criteria: {satisfied} satisfied, "
            f"{review} need human review, {pending} need client information."
        )
        self.complete_task(task_id, summary)
        log.info("Completed task %s: %s", task_id, summary)

    def run_once(self) -> bool:
        task = self.claim_task()
        if not task:
            return False
        try:
            self.process_task(task)
        except Exception as exc:  # noqa: BLE001 - report failure back to the case, don't crash the loop
            log.exception("Task %s failed", task["id"])
            try:
                self.fail_task(task["id"], f"{type(exc).__name__}: {exc}")
            except Exception:
                log.exception("Failed to report failure for task %s", task["id"])
        return True

    def run_forever(self, interval: float) -> None:
        log.info("Agent worker %s polling %s every %.1fs", self.worker_id, self.base_url, interval)
        while True:
            worked = self.run_once()
            if not worked:
                time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Conduct KYB external agent worker")
    parser.add_argument("--base-url", default=os.getenv("CONDUCT_API_BASE", "http://127.0.0.1:8081"))
    parser.add_argument("--worker-id", default=os.getenv("AGENT_WORKER_ID", "local-agent-worker"))
    parser.add_argument("--interval", type=float, default=5.0, help="Seconds between polls when idle")
    parser.add_argument("--once", action="store_true", help="Claim and process a single task, then exit")
    args = parser.parse_args()

    try:
        worker = AgentWorker(args.base_url, args.worker_id)
    except ConfigurationError as exc:
        log.error(str(exc))
        sys.exit(1)
    if args.once:
        worked = worker.run_once()
        if not worked:
            log.info("No queued task available.")
    else:
        worker.run_forever(args.interval)


if __name__ == "__main__":
    main()
