from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from .policy import fresh_checklist, risk_from_checklist, unassessed_risk


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write({"cases": {}, "inbox": [], "audit": []})

    def _read(self) -> dict[str, Any]:
        state = json.loads(self.path.read_text(encoding="utf-8"))
        for case in state.get("cases", {}).values():
            if case.get("checklist"):
                case["risk"] = risk_from_checklist(case["checklist"])
        return state

    def _write(self, state: dict[str, Any]) -> None:
        self.path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    def state(self) -> dict[str, Any]:
        with self.lock:
            return deepcopy(self._read())

    def replace_state(self, state: dict[str, Any]) -> None:
        with self.lock:
            self._write(state)

    def create_case(
        self,
        company_name: str,
        company_number: str,
        service_requested: str,
        use_case: str,
        analyst_email: str = "enterprise-kyb@gocardless.example",
    ) -> dict[str, Any]:
        with self.lock:
            state = self._read()
            case_id = f"case_{uuid.uuid4().hex[:8]}"
            token = secrets.token_urlsafe(18)
            now = utcnow()
            case = {
                "id": case_id,
                "company_name": company_name.strip(),
                "company_number": company_number.strip(),
                "service_requested": service_requested.strip(),
                "use_case": use_case.strip(),
                "analyst_email": analyst_email,
                "status": "draft",
                "portal_token": token,
                "created_at": now,
                "updated_at": now,
                "client_submission": None,
                "checklist": fresh_checklist(),
                "evidence": [],
                "timeline": [],
                "agent_runs": [],
                "risk": unassessed_risk(),
                "recommendation": "Send the client intake invitation to begin KYB.",
                "missing_items": [],
                "human_decision": None,
            }
            state["cases"][case_id] = case
            self._append_audit_locked(state, case_id, "case_created", "Compliance case opened.")
            self._write(state)
            return deepcopy(case)

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        with self.lock:
            return deepcopy(self._read()["cases"].get(case_id))

    def get_case_by_token(self, token: str) -> dict[str, Any] | None:
        with self.lock:
            for case in self._read()["cases"].values():
                if case.get("portal_token") == token:
                    return deepcopy(case)
        return None

    def update_case(self, case_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            state = self._read()
            case = state["cases"][case_id]
            case.update(patch)
            case["updated_at"] = utcnow()
            self._write(state)
            return deepcopy(case)

    def mutate_case(self, case_id: str, mutator) -> dict[str, Any]:
        with self.lock:
            state = self._read()
            case = state["cases"][case_id]
            mutator(case)
            case["updated_at"] = utcnow()
            self._write(state)
            return deepcopy(case)

    def append_timeline(self, case_id: str, actor: str, event: str, detail: str) -> dict[str, Any]:
        with self.lock:
            state = self._read()
            entry = {
                "id": f"evt_{uuid.uuid4().hex[:8]}",
                "at": utcnow(),
                "actor": actor,
                "event": event,
                "detail": detail,
            }
            state["cases"][case_id]["timeline"].append(entry)
            self._append_audit_locked(state, case_id, event, detail)
            self._write(state)
            return deepcopy(entry)

    def add_inbox_message(
        self,
        case_id: str,
        to: str,
        subject: str,
        body: str,
        portal_link: str | None = None,
        message_type: str = "client_request",
    ) -> dict[str, Any]:
        with self.lock:
            state = self._read()
            message = {
                "id": f"msg_{uuid.uuid4().hex[:8]}",
                "case_id": case_id,
                "to": to,
                "subject": subject,
                "body": body,
                "portal_link": portal_link,
                "type": message_type,
                "status": "sent_simulated",
                "created_at": utcnow(),
            }
            state["inbox"].insert(0, message)
            state["cases"][case_id]["timeline"].append(
                {
                    "id": f"evt_{uuid.uuid4().hex[:8]}",
                    "at": message["created_at"],
                    "actor": "agent",
                    "event": "email_sent",
                    "detail": f"Simulated email sent to {to}: {subject}",
                }
            )
            state["cases"][case_id]["status"] = "awaiting_client"
            self._append_audit_locked(state, case_id, "email_sent", subject)
            self._write(state)
            return deepcopy(message)

    def record_agent_run(self, case_id: str, run: dict[str, Any]) -> None:
        with self.lock:
            state = self._read()
            state["cases"][case_id]["agent_runs"].insert(0, run)
            self._append_audit_locked(state, case_id, "agent_run_completed", run.get("summary", "Agent run completed."))
            self._write(state)

    def _append_audit_locked(self, state: dict[str, Any], case_id: str | None, event: str, detail: str) -> None:
        previous_hash = state["audit"][-1]["entry_hash"] if state["audit"] else "GENESIS"
        raw = {
            "id": f"audit_{uuid.uuid4().hex[:10]}",
            "at": utcnow(),
            "case_id": case_id,
            "event": event,
            "detail": detail,
            "previous_hash": previous_hash,
        }
        raw["entry_hash"] = hashlib.sha256(json.dumps(raw, sort_keys=True).encode("utf-8")).hexdigest()
        state["audit"].append(raw)

    def verify_audit_chain(self) -> dict[str, Any]:
        with self.lock:
            state = self._read()
            previous = "GENESIS"
            for index, entry in enumerate(state["audit"]):
                if entry.get("previous_hash") != previous:
                    return {"ok": False, "index": index, "reason": "previous_hash mismatch"}
                clone = {k: v for k, v in entry.items() if k != "entry_hash"}
                expected = hashlib.sha256(json.dumps(clone, sort_keys=True).encode("utf-8")).hexdigest()
                if entry.get("entry_hash") != expected:
                    return {"ok": False, "index": index, "reason": "entry_hash mismatch"}
                previous = entry["entry_hash"]
            return {"ok": True, "entries": len(state["audit"])}
