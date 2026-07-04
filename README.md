# Conduct KYB Agent

Local hackathon prototype for a manifest-validated KYB agent API.

## Scenario

**User:** Barclays Corporate Banking financial institutions KYB
**Client:** Wise Payments Limited, UK company number `07209813`
**Product:** Barclays safeguarding cash deposit account
**Use case:** safeguarding UK customer funds held as cash deposits with Barclays Bank PLC.

## Architecture

The app uses SQLite, not the old JSON store.

```text
Compliance UI / Client Portal
  -> FastAPI backend
  -> SQLite database
  -> Agent task API
  -> External agent worker
```

Main files:

- `data/conduct_kyb.db`: local SQLite database, created on startup.
- `data/state.legacy.json`: archived old prototype JSON store; no longer used by the app.
- `compliance_manifest.yaml`: source of truth for criteria, allowed 1-4 answers and risk points.
- `kyb/store.py`: SQLite schema, duplicate checks, validation and state reconstruction.
- `app.py`: UI routes, portal routes, compliance API and external agent API.
- `agent_worker.py`: external agent worker. Polls the Agent API, gathers evidence and submits validated checklist answers.

## Validation Model

The external agent must not send arbitrary scores. It submits:

```json
{
  "criteria_id": "entity_identity",
  "answer_code": 1,
  "justification": "Companies House evidence verifies the legal entity and active status.",
  "evidence_ids": ["ev_123"],
  "confidence": 94,
  "next_action": "No client action needed."
}
```

The backend validates:

- `criteria_id` exists in `compliance_manifest.yaml`
- `answer_code` is exactly `1`, `2`, `3` or `4`
- `justification` is present
- `evidence_ids` exist and belong to the case
- `answer_code=1` has all required evidence source types
- agent cannot mark human-review-only criteria as satisfied
- agent cannot overwrite human-locked answers

The backend derives:

- `answer_value`
- `risk_points`
- final risk score

## Answer Codes

```text
1 = satisfied
2 = needs_client_info
3 = needs_human_review
4 = failed_or_blocked
```

## Agent API

The worker runs separately and calls these endpoints:

```text
POST /api/agent/tasks/claim
GET  /api/agent/cases/{case_id}/context
POST /api/agent/tasks/{task_id}/evidence
POST /api/agent/tasks/{task_id}/checklist-answers
POST /api/agent/tasks/{task_id}/complete
POST /api/agent/tasks/{task_id}/fail
```

`agent_worker.py` implements this worker. It never writes to the database directly;
every checklist answer it submits is re-validated by `kyb/store.py` against the manifest.

All evidence comes from real sources — nothing is simulated or fabricated:

- **Companies House** (profile, filings, PSC, officers): live public API via
  `COMPANIES_HOUSE_API_KEY` (required).
- **Sanctions screening**: the official FCDO UK Sanctions List CSV (the single UK
  designation source since the OFSI list retired on 28 Jan 2026), downloaded to
  `data/uk_sanctions_list.csv` (24h cache) and name-matched against the entity,
  active officers and PSCs. Exact + token-subset matching; single-token aliases
  are excluded to avoid false positives.
- **FCA register**: live FCA Financial Services Register API via `FCA_API_EMAIL` +
  `FCA_API_KEY` (free signup at register.fca.org.uk/Developer). Omitted when
  unconfigured.
- **Adverse media**: real GDELT global news search (keyless). If the search cannot
  complete, evidence is omitted — never replaced with a fake negative finding.
- **PEP screening**: no free public source exists (paid-vendor category), so evidence
  is always omitted and the criterion routes to human review.

When evidence is omitted, the manifest clamp forces the criterion to
needs_client_info / needs_human_review — the model cannot mark it satisfied.

This is a real LLM agent, not a rules engine with LLM-flavored text: for every
non-human-only criterion, the worker sends the gathered evidence to the OpenAI model and
asks it to decide the `answer_code` (1-4) and write the justification/next_action, grounded
only in the evidence supplied. `OPENAI_API_KEY` is required; there is no template/rules
fallback.

The manifest governance constraints are still enforced outside the model. The worker
clamps invalid model output, and `kyb/store.py` enforces the same constraints again:
the agent can never self-certify a criterion marked `can_agent_mark_satisfied: false`,
and it can never mark a criterion satisfied if required evidence is missing. `human_approval`
is never touched by the agent.

Run the worker with the app already running in another terminal:

```powershell
python agent_worker.py --once
python agent_worker.py
```

Env vars:

- `OPENAI_API_KEY` required, loaded from `.env`
- `COMPANIES_HOUSE_API_KEY` required
- `FCA_API_EMAIL` / `FCA_API_KEY` optional; enables live FCA register evidence
- `OPENAI_MODEL` default `gpt-4.1-mini`
- `CONDUCT_API_BASE` default `http://127.0.0.1:8081`
- `AGENT_WORKER_ID`

## Run

```powershell
python -m pip install -r requirements.txt
python app.py
```

Open:

```text
http://127.0.0.1:8081
```

Client inbox:

```text
http://127.0.0.1:8081/inbox
```

## Demo Path

1. Create the Wise case.
2. Open the client inbox.
3. Open the portal link.
4. Submit the pre-filled safeguarding-account intake.
5. Return to the compliance console.
6. The case will show a queued agent task.
7. Run `python agent_worker.py --once` so the external worker can claim the task and submit validated evidence/answers through the API.
