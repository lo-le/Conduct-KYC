from __future__ import annotations

from pathlib import Path
from typing import Any
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from kyb.manifest import ComplianceManifest
from kyb.store import SQLiteStore, ValidationError


ROOT = Path(__file__).parent
DB_PATH = Path("/tmp/conduct_kyb.db") if os.getenv("VERCEL") else ROOT / "data" / "conduct_kyb.db"
MANIFEST_PATH = ROOT / "compliance_manifest.yaml"

api = FastAPI(title="Conduct KYB Agent", version="3.0")
app = api
api.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

manifest = ComplianceManifest(MANIFEST_PATH)
store = SQLiteStore(DB_PATH, manifest)

WISE_CASE = {
    "company_name": "Wise Payments Limited",
    "company_number": "07209813",
    "service_requested": "Barclays safeguarding cash deposit account",
    "use_case": "Safeguarding UK customer funds held as cash deposits with Barclays Bank PLC",
}


class CaseCreate(BaseModel):
    company_name: str = WISE_CASE["company_name"]
    company_number: str = WISE_CASE["company_number"]
    service_requested: str = WISE_CASE["service_requested"]
    use_case: str = WISE_CASE["use_case"]
    analyst_email: str = "financial-institutions-kyb@barclays.example"
    send_invite: bool = True


class ClientSubmission(BaseModel):
    contact_name: str
    contact_email: str
    contact_role: str
    company_name: str
    company_number: str
    use_case: str
    monthly_volume: str = ""
    monthly_value: str = ""
    average_transaction: str = ""
    customer_countries: str = ""
    nominated_account: str = ""
    regulatory_confirmation: str = ""
    supporting_notes: str = ""
    consent: bool


class ClaimTaskRequest(BaseModel):
    worker_id: str = "local-agent-worker"


class EvidencePayload(BaseModel):
    id: str | None = None
    source_type: str
    source_name: str
    source_url: str = ""
    title: str
    summary: str
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    content_hash: str | None = None


class EvidenceBatch(BaseModel):
    records: list[EvidencePayload]


class ChecklistAnswerPayload(BaseModel):
    criteria_id: str
    answer_code: int
    justification: str
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: int = Field(ge=0, le=100)
    next_action: str = ""


class ChecklistAnswerBatch(BaseModel):
    updates: list[ChecklistAnswerPayload]
    answered_by: str = "agent"


class CompleteTaskPayload(BaseModel):
    summary: str = ""
    memo: str | None = None


class FailTaskPayload(BaseModel):
    error: str


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _client_email(case: dict[str, Any]) -> str:
    submission = case.get("client_submission") or {}
    return submission.get("contact_email") or "safeguarding@wise.example"


def _invite_body(case: dict[str, Any], portal_link: str) -> str:
    return (
        f"Hello,\n\n"
        f"Barclays Corporate Banking has opened a financial institutions KYB review for {case['company_name']}.\n\n"
        f"Requested product: {case['service_requested']}.\n"
        f"Use case: {case['use_case']}.\n\n"
        f"Please submit preliminary onboarding details here:\n{portal_link}\n\n"
        f"You authorise automated background checks to speed up the review. Data is handled confidentially "
        f"and Barclays may contact you for more information. This is a simulated client inbox email for the demo."
    )


@api.get("/", response_class=HTMLResponse)
def home() -> str:
    return (ROOT / "templates" / "index.html").read_text(encoding="utf-8")


@api.get("/portal/{token}", response_class=HTMLResponse)
def portal(token: str) -> str:
    html = (ROOT / "templates" / "portal.html").read_text(encoding="utf-8")
    return html.replace("__TOKEN__", token)


@api.get("/inbox", response_class=HTMLResponse)
def inbox() -> str:
    return (ROOT / "templates" / "inbox.html").read_text(encoding="utf-8")


@api.get("/api/state")
def state() -> dict[str, Any]:
    return store.state()


@api.get("/api/manifest")
def compliance_manifest() -> dict[str, Any]:
    return manifest.raw


@api.get("/api/audit/verify")
def verify_audit() -> dict[str, Any]:
    return store.verify_audit_chain()


@api.post("/api/cases")
def create_case(payload: CaseCreate, request: Request) -> dict[str, Any]:
    case = store.create_case(
        company_name=WISE_CASE["company_name"],
        company_number=WISE_CASE["company_number"],
        service_requested=WISE_CASE["service_requested"],
        use_case=WISE_CASE["use_case"],
        analyst_email=payload.analyst_email,
    )
    if payload.send_invite and not case.get("duplicate"):
        _send_invite_for_case(case, request)
        case = store.get_case(case["id"]) or case
    return case


@api.get("/api/cases/{case_id}")
def get_case(case_id: str) -> dict[str, Any]:
    case = store.get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="case not found")
    return case


@api.post("/api/cases/{case_id}/invite")
def send_invite(case_id: str, request: Request) -> dict[str, Any]:
    case = store.get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="case not found")
    return _send_invite_for_case(case, request)


@api.post("/api/cases/{case_id}/run")
def request_agent_run(case_id: str) -> dict[str, Any]:
    case = store.get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="case not found")
    if not case.get("client_submission"):
        raise HTTPException(status_code=409, detail="client portal submission is required before queuing the agent")
    return store.create_agent_task(case_id, "kyb_review", "manual_compliance_ui", {"case_updated_at": case["updated_at"]})


@api.get("/api/portal/{token}")
def portal_case(token: str) -> dict[str, Any]:
    case = store.get_case_by_token(token)
    if not case:
        raise HTTPException(status_code=404, detail="portal token not found")
    return {
        "case_id": case["id"],
        "company_name": case["company_name"],
        "company_number": case["company_number"],
        "service_requested": case["service_requested"],
        "use_case": case["use_case"],
        "status": case["status"],
        "already_submitted": bool(case.get("client_submission")),
    }


@api.post("/api/portal/{token}/submit")
def submit_portal(token: str, payload: ClientSubmission) -> dict[str, Any]:
    try:
        return store.record_client_submission(token, payload.model_dump())
    except KeyError:
        raise HTTPException(status_code=404, detail="portal token not found") from None


@api.post("/api/agent/tasks/claim")
def claim_agent_task(payload: ClaimTaskRequest) -> dict[str, Any]:
    task = store.claim_agent_task(payload.worker_id)
    return {"task": task}


@api.get("/api/agent/cases/{case_id}/context")
def agent_case_context(case_id: str) -> dict[str, Any]:
    try:
        return store.agent_context(case_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="case not found") from None


@api.post("/api/agent/tasks/{task_id}/evidence")
def submit_agent_evidence(task_id: str, payload: EvidenceBatch) -> dict[str, Any]:
    try:
        records = store.add_evidence(task_id, [item.model_dump() for item in payload.records])
        return {"records": records}
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found") from None
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors) from None


@api.post("/api/agent/tasks/{task_id}/checklist-answers")
def submit_agent_checklist_answers(task_id: str, payload: ChecklistAnswerBatch) -> dict[str, Any]:
    try:
        answers = store.submit_checklist_answers(
            task_id,
            [item.model_dump() for item in payload.updates],
            answered_by=payload.answered_by,
        )
        return {"answers": answers}
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found") from None
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors) from None


@api.post("/api/agent/tasks/{task_id}/complete")
def complete_agent_task(task_id: str, payload: CompleteTaskPayload) -> dict[str, Any]:
    try:
        return store.complete_agent_task(task_id, payload.summary, payload.memo)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found") from None


@api.post("/api/agent/tasks/{task_id}/fail")
def fail_agent_task(task_id: str, payload: FailTaskPayload) -> dict[str, Any]:
    try:
        return store.fail_agent_task(task_id, payload.error)
    except KeyError:
        raise HTTPException(status_code=404, detail="task not found") from None


def _send_invite_for_case(case: dict[str, Any], request: Request) -> dict[str, Any]:
    portal_link = f"{_base_url(request)}/portal/{case['portal_token']}"
    return store.add_inbox_message(
        case_id=case["id"],
        to=_client_email(case),
        subject=f"KYB intake request for {case['company_name']}",
        body=_invite_body(case, portal_link),
        portal_link=portal_link,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(api, host="127.0.0.1", port=8081)
