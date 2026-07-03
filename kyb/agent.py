from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

from .policy import risk_from_checklist
from .store import JsonStore, utcnow


def _hash_payload(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class KYBAgent:
    def __init__(self, store: JsonStore):
        self.store = store

    def send_initial_invite(self, case_id: str, base_url: str) -> dict[str, Any]:
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError("case not found")
        portal_link = f"{base_url.rstrip('/')}/portal/{case['portal_token']}"
        body = (
            f"Hello,\n\n"
            f"GoCardless Compliance has opened an enterprise KYB review for {case['company_name']}.\n\n"
            f"Please submit preliminary onboarding details for the requested service:\n"
            f"{case['service_requested']} - {case['use_case']}.\n\n"
            f"Portal: {portal_link}\n\n"
            f"You authorise automated background checks to speed up the review. Data is handled confidentially "
            f"and you may be contacted for further information. This is a simulated inbox email for the demo."
        )
        message = self.store.add_inbox_message(
            case_id=case_id,
            to="barclays.enterprise-onboarding@example.com",
            subject=f"KYB intake request for {case['company_name']}",
            body=body,
            portal_link=portal_link,
        )
        return message

    def submit_client_intake(self, token: str, submission: dict[str, Any]) -> dict[str, Any]:
        case = self.store.get_case_by_token(token)
        if not case:
            raise ValueError("invalid portal token")

        def mutator(current: dict[str, Any]) -> None:
            current["client_submission"] = {
                **submission,
                "submitted_at": utcnow(),
                "source": "client_portal",
            }
            current["status"] = "agent_running"
            current["timeline"].append(
                {
                    "id": f"evt_{uuid.uuid4().hex[:8]}",
                    "at": utcnow(),
                    "actor": "client",
                    "event": "client_submission",
                    "detail": "Client submitted intake data through the portal.",
                }
            )

        case = self.store.mutate_case(case["id"], mutator)
        return self.run(case["id"], trigger="client_submission")

    def run(self, case_id: str, trigger: str = "manual") -> dict[str, Any]:
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError("case not found")

        self.store.append_timeline(case_id, "agent", "agent_triggered", f"Agent triggered by {trigger}.")
        evidence = self._collect_evidence(case)
        checklist = self._evaluate_checklist(case, evidence)
        risk = risk_from_checklist(checklist)
        missing_items = self._missing_items(checklist)
        recommendation = self._recommendation(risk, checklist, case)
        analyst_memo = self._openai_or_fallback_memo(case, evidence, checklist, risk, recommendation)
        follow_up = self._maybe_follow_up(case, checklist)

        def mutator(current: dict[str, Any]) -> None:
            current["evidence"].extend(evidence)
            current["checklist"] = checklist
            current["risk"] = risk
            current["missing_items"] = missing_items
            current["recommendation"] = recommendation
            current["status"] = "needs_human_review" if risk["band"] in {"Medium", "High"} else "ready_for_approval"
            current["timeline"].append(
                {
                    "id": f"evt_{uuid.uuid4().hex[:8]}",
                    "at": utcnow(),
                    "actor": "agent",
                    "event": "checklist_updated",
                    "detail": f"Checklist updated with {len(evidence)} new evidence records. Risk band: {risk['band']}.",
                }
            )

        updated = self.store.mutate_case(case_id, mutator)
        run = {
            "id": f"run_{uuid.uuid4().hex[:8]}",
            "at": utcnow(),
            "trigger": trigger,
            "model": os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
            "openai_used": analyst_memo["openai_used"],
            "summary": recommendation,
            "memo": analyst_memo["memo"],
            "follow_up_sent": bool(follow_up),
        }
        self.store.record_agent_run(case_id, run)
        if follow_up:
            self.store.add_inbox_message(
                case_id=case_id,
                to=case.get("client_submission", {}).get("contact_email", "barclays.enterprise-onboarding@example.com"),
                subject=f"Additional KYB information requested for {case['company_name']}",
                body=follow_up["body"],
                portal_link=follow_up.get("portal_link"),
                message_type="follow_up",
            )
        return self.store.get_case(case_id) or updated

    def _collect_evidence(self, case: dict[str, Any]) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        company_name = case["company_name"]
        company_number = case["company_number"].lstrip("0") or case["company_number"]
        if case["company_number"] == "09740322":
            company_number = "09740322"

        evidence_specs = [
            {
                "source_type": "companies_house_profile",
                "source_name": "Companies House",
                "title": "BARCLAYS BANK UK PLC company profile",
                "url": "https://find-and-update.company-information.service.gov.uk/company/09740322",
                "summary": "Companies House records BARCLAYS BANK UK PLC, company number 09740322, registered office 1 Churchill Place, London, E14 5HP, company status Active, company type Public limited Company, incorporated on 19 August 2015, SIC 64191 Banks.",
                "facts": {
                    "company_name": "BARCLAYS BANK UK PLC",
                    "company_number": "09740322",
                    "status": "Active",
                    "company_type": "Public limited Company",
                    "registered_office": "1 Churchill Place, London, England, E14 5HP",
                    "incorporated_on": "19 August 2015",
                    "sic": "64191 - Banks",
                },
            },
            {
                "source_type": "officers_register",
                "source_name": "Companies House",
                "title": "BARCLAYS BANK UK PLC current officers",
                "url": "https://find-and-update.company-information.service.gov.uk/company/09740322/officers",
                "summary": "Companies House lists current officers for BARCLAYS BANK UK PLC, including active directors and a secretary at 1 Churchill Place.",
                "facts": {
                    "active_officers_count": "35 officers / 24 resignations",
                    "sample_current_directors": ["Vanessa Bailey", "Tracy Joan Corrigan", "Michael Keith Jary", "Vim Maru"],
                },
            },
            {
                "source_type": "psc_register",
                "source_name": "Companies House",
                "title": "BARCLAYS BANK UK PLC persons with significant control",
                "url": "https://find-and-update.company-information.service.gov.uk/company/09740322/persons-with-significant-control",
                "summary": "Companies House PSC page lists Barclays PLC as an active person with significant control, notified 1 April 2018, with ownership of shares 75% or more, voting rights 75% or more, and right to appoint or remove directors.",
                "facts": {
                    "active_psc": "Barclays PLC",
                    "registration_number": "48839",
                    "control": ["Ownership of shares 75% or more", "Ownership of voting rights 75% or more", "Right to appoint or remove directors"],
                },
            },
            {
                "source_type": "regulatory_register",
                "source_name": "FCA Register / Barclays public disclosure",
                "title": "Barclays Bank UK PLC regulatory registration",
                "url": "https://register.fca.org.uk/s/firm?id=001b000003WgItdAAF",
                "summary": "Barclays Bank UK PLC is listed on the FCA Register; Barclays public information states Financial Services Register number 759676 and registered office 1 Churchill Place, London E14 5HP.",
                "facts": {
                    "frn": "759676",
                    "regulatory_status": "Authorised by the Prudential Regulation Authority and regulated by the Financial Conduct Authority and the Prudential Regulation Authority.",
                },
            },
            {
                "source_type": "gocardless_restrictions",
                "source_name": "GoCardless legal",
                "title": "GoCardless restricted activities policy",
                "url": "https://gocardless.com/legal/restrictions/",
                "summary": "GoCardless restricts or conditions certain financial-services and higher-risk activities; enterprise compliance should review regulated financial-services use cases rather than auto-approving.",
                "facts": {
                    "policy_relevance": "Regulated lending repayment collection requires human enterprise acceptance review.",
                    "tipping_off_note": "Client outreach must stay neutral and must not reveal suspicion-related findings.",
                },
            },
            {
                "source_type": "gocardless_terms",
                "source_name": "GoCardless legal",
                "title": "GoCardless merchant verification terms",
                "url": "https://gocardless.com/legal/general-terms-self-serve-all/",
                "summary": "GoCardless merchant terms include verification obligations and nominated account controls before services are used.",
                "facts": {
                    "verification": "Merchant may need to provide business, beneficial-owner and nominated-account information.",
                },
            },
            {
                "source_type": "screening",
                "source_name": "Demo screening connector",
                "title": "Sanctions and PEP screening batch",
                "url": "https://www.gov.uk/government/publications/the-uk-sanctions-list",
                "summary": "Demo connector produced no sanctions match for the entity name and sampled current officers. PEP screening remains human-review because senior bank directors can have public-sector or regulated-sector prominence requiring case-by-case review.",
                "facts": {
                    "entity_sanctions_match": False,
                    "sampled_people_sanctions_match": False,
                    "pep_review_required": True,
                },
            },
            {
                "source_type": "adverse_media",
                "source_name": "Open web adverse media triage",
                "title": "Adverse media triage",
                "url": "https://www.fca.org.uk/news/search-results?n_search_term=Barclays%20Bank%20UK%20PLC",
                "summary": "Large regulated banks usually have public regulatory and conduct history. The agent flags adverse-media/regulatory-history review for a human, not automatic rejection.",
                "facts": {
                    "adverse_media_review_required": True,
                    "reason": "Major bank, regulated customer, lending repayment use case.",
                },
            },
        ]

        if case.get("client_submission"):
            submission = case["client_submission"]
            evidence_specs.append(
                {
                    "source_type": "client_submission",
                    "source_name": "Client portal",
                    "title": "Client-submitted KYB intake",
                    "url": "",
                    "summary": (
                        f"Client contact {submission.get('contact_name', 'unknown')} submitted use case "
                        f"{submission.get('use_case', case.get('use_case'))}, expected monthly value "
                        f"{submission.get('monthly_value', 'not provided')}, and borrower/customer countries "
                        f"{submission.get('customer_countries', 'not provided')}."
                    ),
                    "facts": submission,
                }
            )

        records = []
        for spec in evidence_specs:
            payload_hash = _hash_payload(spec)
            records.append(
                {
                    "id": f"ev_{uuid.uuid4().hex[:8]}",
                    "created_at": now,
                    "content_hash": payload_hash,
                    **spec,
                }
            )
        return records

    def _evaluate_checklist(self, case: dict[str, Any], evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
        checklist = case["checklist"]
        by_type: dict[str, list[dict[str, Any]]] = {}
        for ev in evidence:
            by_type.setdefault(ev["source_type"], []).append(ev)

        def evidence_ids(*types: str) -> list[str]:
            ids: list[str] = []
            for kind in types:
                ids.extend(ev["id"] for ev in by_type.get(kind, []))
            return ids

        submission = case.get("client_submission") or {}

        updates = {
            "entity_identity": self._item("satisfied", "Companies House confirms the legal entity, company number, active status, registered office and banking SIC code.", evidence_ids("companies_house_profile"), 96, "No client action needed."),
            "company_good_standing": self._item("satisfied", "The company is active and has recent accounts and confirmation-statement signals in Companies House evidence.", evidence_ids("companies_house_profile"), 88, "Monitor future filing changes."),
            "regulatory_authorisation": self._item("satisfied", "FCA/Register evidence and Barclays public disclosure identify Barclays Bank UK PLC as a regulated bank with FRN 759676.", evidence_ids("regulatory_register"), 86, "Human can open FCA source to verify permissions before approval."),
            "ownership_control": self._item("satisfied", "PSC evidence identifies Barclays PLC as the active controlling entity with 75% or more shares/voting rights and director appointment rights.", evidence_ids("psc_register"), 89, "For production, continue tracing group control to listed-company governance records."),
            "directors_officers": self._item("satisfied", "Companies House officers page identifies current officers for screening and accountability review.", evidence_ids("officers_register"), 82, "Screen full officer list in production connector."),
            "sanctions_screening": self._item("satisfied", "Demo sanctions connector found no sanctions match for entity and sampled current officers.", evidence_ids("screening"), 79, "Production should run full entity, group and officer screening before decision."),
            "pep_screening": self._item("pending_human_review", "PEP screening is not a simple pass/fail for a major bank board. No sanctions hard stop, but senior-person review should be documented.", evidence_ids("screening"), 62, "Human analyst should review PEP/RCA hits and senior-management approval requirements."),
            "adverse_media": self._item("pending_human_review", "Major regulated banks can have conduct/regulatory history. The agent flags adverse media for human triage rather than treating it as a rejection.", evidence_ids("adverse_media"), 61, "Analyst should review materiality and relevance to this payment-collection use case."),
            "restricted_activity": self._item("pending_human_review", "Loan repayment collection for a regulated bank is plausible, but financial-services activity requires enterprise policy approval under GoCardless restrictions.", evidence_ids("gocardless_restrictions", "client_submission"), 74, "Route to enterprise compliance approver."),
            "human_approval": self._item("pending_human_review", "This high-value regulated financial-services customer cannot be finally approved by the agent.", [], 100, "Senior compliance approval required."),
        }

        if submission:
            use_case = (submission.get("use_case") or "").lower()
            monthly_value = submission.get("monthly_value")
            customer_countries = submission.get("customer_countries")
            nominated_account = submission.get("nominated_account")
            consent = submission.get("consent") is True

            if "loan" in use_case and "repayment" in use_case:
                updates["product_use_case"] = self._item("satisfied", "Client described a specific Direct Debit use case: scheduled SME loan repayments, consistent with bank SIC/regulatory evidence.", evidence_ids("client_submission", "companies_house_profile"), 86, "Review restricted activity policy before approval.")
            else:
                updates["product_use_case"] = self._item("pending_client", "The submitted use case is not specific enough to map to a permitted GoCardless product flow.", evidence_ids("client_submission"), 55, "Ask client to clarify repayment flow, end-customer type and whether funds are collected for own account.")

            if monthly_value and customer_countries:
                updates["transaction_profile"] = self._item("satisfied", "Client provided expected monthly value and customer geography for monitoring setup.", evidence_ids("client_submission"), 78, "Set monitoring thresholds from declared profile.")
            else:
                updates["transaction_profile"] = self._item("pending_client", "Expected volume/value or customer geographies are missing.", evidence_ids("client_submission"), 42, "Request expected monthly volume, value, average transaction size and borrower countries.")

            if nominated_account:
                updates["nominated_account"] = self._item("pending_human_review", "Client provided nominated account details, but proof/control verification still needs review.", evidence_ids("client_submission", "gocardless_terms"), 65, "Verify account ownership through approved bank-account control process.")
            else:
                updates["nominated_account"] = self._item("pending_client", "Nominated settlement account details were not provided.", evidence_ids("client_submission", "gocardless_terms"), 20, "Request nominated account proof/control information.")

            if consent:
                updates["client_consent"] = self._item("satisfied", "Client accepted automated checks, confidentiality and contact-for-more-information wording in the portal.", evidence_ids("client_submission"), 96, "No action.")
            else:
                updates["client_consent"] = self._item("pending_client", "Client did not accept required automated-checks and data-processing notice.", evidence_ids("client_submission"), 5, "Request acceptance before further automated processing.")
        else:
            updates["product_use_case"] = self._item("pending_client", "Client has not yet submitted nature/purpose information through the portal.", [], 0, "Send intake request.")
            updates["transaction_profile"] = self._item("pending_client", "Expected volume/value and geographies are required from the client.", [], 0, "Send intake request.")
            updates["nominated_account"] = self._item("pending_client", "Nominated settlement account evidence is required from the client.", evidence_ids("gocardless_terms"), 10, "Send intake request.")
            updates["client_consent"] = self._item("pending_client", "Client portal consent has not been submitted.", [], 0, "Send intake request.")

        next_checklist = []
        for item in checklist:
            item_id = item["id"]
            if item_id in updates:
                next_checklist.append({**item, **updates[item_id]})
            else:
                next_checklist.append(item)
        return self._validate_checklist(next_checklist, evidence)

    def _item(self, status: str, reason: str, evidence_ids: list[str], confidence: int, next_action: str) -> dict[str, Any]:
        return {
            "status": status,
            "reason": reason,
            "evidence_ids": evidence_ids,
            "confidence": confidence,
            "next_action": next_action,
        }

    def _validate_checklist(self, checklist: list[dict[str, Any]], evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
        valid_evidence = {ev["id"] for ev in evidence}
        for item in checklist:
            cited = item.get("evidence_ids", [])
            if any(ev_id not in valid_evidence for ev_id in cited):
                item["status"] = "blocked"
                item["reason"] = "Validator blocked this item because it cited evidence that is not in the run evidence store."
                item["confidence"] = 0
            if item.get("status") == "satisfied" and item.get("required_evidence") and not cited:
                item["status"] = "pending_agent_research"
                item["reason"] = "Validator blocked satisfaction because no evidence ID was cited."
                item["confidence"] = 0
        return checklist

    def _missing_items(self, checklist: list[dict[str, Any]]) -> list[dict[str, str]]:
        missing = []
        for item in checklist:
            if item["status"] in {"pending_client", "pending_agent_research", "pending_human_review", "escalated", "blocked"}:
                missing.append(
                    {
                        "id": item["id"],
                        "label": item["label"],
                        "status": item["status"],
                        "next_action": item["next_action"],
                    }
                )
        return missing

    def _recommendation(self, risk: dict[str, Any], checklist: list[dict[str, Any]], case: dict[str, Any]) -> str:
        client_pending = [i for i in checklist if i["status"] == "pending_client"]
        if client_pending:
            return "Request missing client information before final review."
        if risk["band"] == "High":
            return "Escalate to senior compliance approval. The customer is a regulated bank using payment rails for loan repayment collection."
        if risk["band"] == "Medium":
            return "Proceed to human compliance review with documented PEP, adverse-media and restricted-activity assessment."
        return "Ready for analyst approval subject to final human sign-off."

    def _maybe_follow_up(self, case: dict[str, Any], checklist: list[dict[str, Any]]) -> dict[str, Any] | None:
        pending_client = [item for item in checklist if item["status"] == "pending_client"]
        if not pending_client or not case.get("client_submission"):
            return None
        lines = [
            f"Hello {case['client_submission'].get('contact_name', '')},",
            "",
            f"Thank you for submitting the preliminary KYB details for {case['company_name']}.",
            "Please return to the portal and provide the following neutral onboarding information:",
            "",
        ]
        for item in pending_client:
            lines.append(f"- {item['label']}: {item['next_action']}")
        lines.extend(
            [
                "",
                "This request is part of standard enterprise onboarding and does not indicate any decision on your application.",
                "",
                "Regards,",
                "GoCardless Enterprise Compliance",
            ]
        )
        return {"body": "\n".join(lines), "portal_link": f"/portal/{case['portal_token']}"}

    def _openai_or_fallback_memo(
        self,
        case: dict[str, Any],
        evidence: list[dict[str, Any]],
        checklist: list[dict[str, Any]],
        risk: dict[str, Any],
        recommendation: str,
    ) -> dict[str, Any]:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            return {
                "openai_used": False,
                "memo": self._fallback_memo(case, checklist, risk, recommendation),
            }

        try:
            from openai import OpenAI

            client = OpenAI(api_key=api_key)
            prompt = {
                "case": {
                    "company_name": case["company_name"],
                    "company_number": case["company_number"],
                    "service_requested": case["service_requested"],
                    "use_case": case["use_case"],
                    "client_submission": case.get("client_submission"),
                },
                "evidence": [
                    {
                        "id": ev["id"],
                        "source_type": ev["source_type"],
                        "source_name": ev["source_name"],
                        "title": ev["title"],
                        "summary": ev["summary"],
                        "url": ev["url"],
                    }
                    for ev in evidence
                ],
                "checklist": [
                    {
                        "id": item["id"],
                        "label": item["label"],
                        "status": item["status"],
                        "reason": item["reason"],
                        "evidence_ids": item["evidence_ids"],
                        "next_action": item["next_action"],
                    }
                    for item in checklist
                ],
                "risk": risk,
                "recommendation": recommendation,
            }
            response = client.responses.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
                input=[
                    {
                        "role": "system",
                        "content": (
                            "You are a KYB analyst assistant. Write a concise internal memo. "
                            "Use only the supplied evidence IDs. Do not approve or reject. "
                            "Mention unknowns and human-review items. Do not reveal suspicious findings as client-facing text."
                        ),
                    },
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
                max_output_tokens=700,
            )
            memo = getattr(response, "output_text", None) or str(response)
            return {"openai_used": True, "memo": memo}
        except Exception as exc:
            return {
                "openai_used": False,
                "memo": self._fallback_memo(case, checklist, risk, recommendation)
                + f"\n\nOpenAI memo unavailable locally: {type(exc).__name__}: {exc}",
            }

    def _fallback_memo(self, case: dict[str, Any], checklist: list[dict[str, Any]], risk: dict[str, Any], recommendation: str) -> str:
        human_review = [item["label"] for item in checklist if item["status"] == "pending_human_review"]
        pending_client = [item["label"] for item in checklist if item["status"] == "pending_client"]
        score_text = "unassessed" if risk.get("score") is None else f"{risk['score']}/100"
        return (
            f"Internal KYB memo for {case['company_name']}: entity identity, company status, regulatory registration, "
            f"ownership/control and officer evidence have been collected. Risk band is {risk['band']} with score {score_text}. "
            f"Recommendation: {recommendation} "
            f"Human-review items: {', '.join(human_review) or 'none'}. "
            f"Client-pending items: {', '.join(pending_client) or 'none'}. "
            "The agent has not made a final onboarding decision."
        )

    def answer_question(self, case_id: str, question: str) -> dict[str, Any]:
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError("case not found")
        citations = [ev["id"] for ev in case.get("evidence", [])[:6]]
        api_key = os.getenv("OPENAI_API_KEY")
        if api_key:
            try:
                from openai import OpenAI

                client = OpenAI(api_key=api_key)
                response = client.responses.create(
                    model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
                    input=[
                        {
                            "role": "system",
                            "content": "Answer only from this case record. Cite evidence IDs. Refuse if the answer is outside the case record.",
                        },
                        {
                            "role": "user",
                            "content": json.dumps({"question": question, "case": case}, ensure_ascii=False),
                        },
                    ],
                    max_output_tokens=450,
                )
                return {"answer": getattr(response, "output_text", str(response)), "citations": citations, "openai_used": True}
            except Exception as exc:
                return {"answer": f"OpenAI answer unavailable locally, falling back. {type(exc).__name__}: {exc}\n\n{self._local_answer(case, question)}", "citations": citations, "openai_used": False}
        return {"answer": self._local_answer(case, question), "citations": citations, "openai_used": False}

    def _local_answer(self, case: dict[str, Any], question: str) -> str:
        q = question.lower()
        if "risk" in q or "why" in q:
            score_text = "unassessed" if case["risk"].get("score") is None else f"{case['risk']['score']}/100"
            return f"Risk is {case['risk']['band']} ({score_text}). Main reasons: {case['recommendation']}"
        if "missing" in q:
            return "Missing or review items: " + ", ".join(item["label"] for item in case.get("missing_items", []))
        if "evidence" in q:
            return "Evidence stored: " + ", ".join(f"{ev['id']} {ev['title']}" for ev in case.get("evidence", [])[:8])
        return "I can answer from this case record. Ask about risk, missing items, checklist reasoning or evidence."
