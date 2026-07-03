from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from kyb.agent import KYBAgent
from kyb.store import JsonStore


ROOT = Path(__file__).parent
DATA_PATH = ROOT / "data" / "state.json"

api = FastAPI(title="Conduct KYB Agent", version="2.0")
api.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

store = JsonStore(DATA_PATH)
agent = KYBAgent(store)


class CaseCreate(BaseModel):
    company_name: str = "Barclays Bank UK PLC"
    company_number: str = "09740322"
    service_requested: str = "GoCardless Direct Debit collection"
    use_case: str = "Scheduled SME loan repayment collection"
    analyst_email: str = "enterprise-kyb@gocardless.example"
    send_invite: bool = True


class ClientSubmission(BaseModel):
    contact_name: str
    contact_email: str
    contact_role: str
    company_name: str
    company_number: str
    use_case: str
    monthly_volume: str
    monthly_value: str
    average_transaction: str
    customer_countries: str
    nominated_account: str = ""
    regulatory_confirmation: str
    supporting_notes: str = ""
    consent: bool


class ChatRequest(BaseModel):
    question: str


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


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


@api.get("/api/audit/verify")
def verify_audit() -> dict[str, Any]:
    return store.verify_audit_chain()


@api.post("/api/cases")
def create_case(payload: CaseCreate, request: Request) -> dict[str, Any]:
    case = store.create_case(
        company_name=payload.company_name,
        company_number=payload.company_number,
        service_requested=payload.service_requested,
        use_case=payload.use_case,
        analyst_email=payload.analyst_email,
    )
    if payload.send_invite:
        agent.send_initial_invite(case["id"], _base_url(request))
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
    if not store.get_case(case_id):
        raise HTTPException(status_code=404, detail="case not found")
    return agent.send_initial_invite(case_id, _base_url(request))


@api.post("/api/cases/{case_id}/run")
def run_agent(case_id: str) -> dict[str, Any]:
    if not store.get_case(case_id):
        raise HTTPException(status_code=404, detail="case not found")
    return agent.run(case_id, trigger="manual_compliance_ui")


@api.post("/api/cases/{case_id}/chat")
def chat(case_id: str, payload: ChatRequest) -> dict[str, Any]:
    if not payload.question.strip():
        raise HTTPException(status_code=400, detail="question is required")
    try:
        return agent.answer_question(case_id, payload.question)
    except ValueError:
        raise HTTPException(status_code=404, detail="case not found") from None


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
        return agent.submit_client_intake(token, payload.model_dump())
    except ValueError:
        raise HTTPException(status_code=404, detail="portal token not found") from None


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(api, host="127.0.0.1", port=8081)
