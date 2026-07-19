from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Iterable

from .manifest import ComplianceManifest


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def stable_hash(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class ValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


class SQLiteStore:
    def __init__(self, db_path: Path, manifest: ComplianceManifest):
        self.path = db_path
        self.manifest = manifest
        self.lock = RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cases (
                    id TEXT PRIMARY KEY,
                    company_name TEXT NOT NULL,
                    company_number TEXT NOT NULL,
                    service_requested TEXT NOT NULL,
                    use_case TEXT NOT NULL,
                    analyst_email TEXT NOT NULL,
                    status TEXT NOT NULL,
                    portal_token TEXT NOT NULL UNIQUE,
                    recommendation TEXT NOT NULL,
                    human_decision TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cases_company_product
                    ON cases(company_number, service_requested, status);

                CREATE TABLE IF NOT EXISTS client_submissions (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    contact_name TEXT,
                    contact_email TEXT,
                    contact_role TEXT,
                    payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    UNIQUE(case_id, content_hash)
                );

                CREATE TABLE IF NOT EXISTS inbox_messages (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    recipient_email TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    portal_link TEXT,
                    message_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(case_id, message_type, content_hash)
                );

                CREATE TABLE IF NOT EXISTS evidence_records (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    source_type TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    source_url TEXT,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    raw_payload_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(case_id, source_type, source_url, content_hash)
                );

                CREATE TABLE IF NOT EXISTS checklist_answers (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    criteria_id TEXT NOT NULL,
                    answer_code INTEGER NOT NULL CHECK(answer_code IN (1, 2, 3, 4)),
                    answer_value TEXT NOT NULL,
                    risk_points INTEGER NOT NULL,
                    confidence INTEGER NOT NULL CHECK(confidence >= 0 AND confidence <= 100),
                    justification TEXT NOT NULL,
                    next_action TEXT NOT NULL,
                    answered_by TEXT NOT NULL,
                    human_locked INTEGER NOT NULL DEFAULT 0,
                    validated_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(case_id, criteria_id)
                );

                CREATE TABLE IF NOT EXISTS checklist_evidence_links (
                    checklist_answer_id TEXT NOT NULL REFERENCES checklist_answers(id) ON DELETE CASCADE,
                    evidence_id TEXT NOT NULL REFERENCES evidence_records(id) ON DELETE CASCADE,
                    PRIMARY KEY(checklist_answer_id, evidence_id)
                );

                CREATE TABLE IF NOT EXISTS agent_tasks (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    task_type TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    claimed_by TEXT,
                    claimed_at TEXT,
                    heartbeat_at TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(case_id, task_type, trigger, input_hash)
                );

                CREATE TABLE IF NOT EXISTS agent_runs (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    task_id TEXT REFERENCES agent_tasks(id) ON DELETE SET NULL,
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    memo TEXT,
                    model TEXT,
                    openai_used INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS timeline_events (
                    id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
                    actor TEXT NOT NULL,
                    event TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    id TEXT PRIMARY KEY,
                    case_id TEXT REFERENCES cases(id) ON DELETE SET NULL,
                    event TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    at TEXT NOT NULL
                );
                """
            )

    def create_case(
        self,
        company_name: str,
        company_number: str,
        service_requested: str,
        use_case: str,
        analyst_email: str = "financial-institutions-kyb@barclays.example",
    ) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            existing = conn.execute(
                """
                SELECT id FROM cases
                WHERE company_number = ? AND service_requested = ?
                  AND status NOT IN ('closed', 'declined')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (company_number.strip(), service_requested.strip()),
            ).fetchone()
            if existing:
                case = self._case_state(conn, existing["id"])
                case["duplicate"] = True
                return case

            case_id = f"case_{uuid.uuid4().hex[:8]}"
            token = secrets.token_urlsafe(18)
            now = utcnow()
            conn.execute(
                """
                INSERT INTO cases (
                    id, company_name, company_number, service_requested, use_case, analyst_email,
                    status, portal_token, recommendation, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?)
                """,
                (
                    case_id,
                    company_name.strip(),
                    company_number.strip(),
                    service_requested.strip(),
                    use_case.strip(),
                    analyst_email,
                    token,
                    "",
                    now,
                    now,
                ),
            )
            self._append_timeline_locked(conn, case_id, "analyst", "case_created", "Compliance case opened.")
            self._append_audit_locked(conn, case_id, "case_created", "Compliance case opened.")
            return self._case_state(conn, case_id)

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        with self.lock, self._connect() as conn:
            if not conn.execute("SELECT 1 FROM cases WHERE id = ?", (case_id,)).fetchone():
                return None
            return self._case_state(conn, case_id)

    def get_case_by_token(self, token: str) -> dict[str, Any] | None:
        with self.lock, self._connect() as conn:
            row = conn.execute("SELECT id FROM cases WHERE portal_token = ?", (token,)).fetchone()
            if not row:
                return None
            return self._case_state(conn, row["id"])

    def delete_case(self, case_id: str) -> bool:
        with self.lock, self._connect() as conn:
            row = conn.execute("SELECT company_name FROM cases WHERE id = ?", (case_id,)).fetchone()
            if not row:
                return False
            self._append_audit_locked(conn, case_id, "case_deleted", f"Deleted case for {row['company_name']}.")
            conn.execute("DELETE FROM cases WHERE id = ?", (case_id,))
            return True

    def state(self) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            case_rows = conn.execute("SELECT id FROM cases ORDER BY updated_at DESC").fetchall()
            cases = {row["id"]: self._case_state(conn, row["id"]) for row in case_rows}
            inbox = [dict(row) for row in conn.execute("SELECT * FROM inbox_messages ORDER BY created_at DESC").fetchall()]
            audit = [dict(row) for row in conn.execute("SELECT * FROM audit_events ORDER BY at ASC").fetchall()]
            return {"cases": cases, "inbox": inbox, "audit": audit, "manifest": self.manifest.raw}

    def add_inbox_message(
        self,
        case_id: str,
        to: str,
        subject: str,
        body: str,
        portal_link: str | None = None,
        message_type: str = "client_request",
    ) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            self._require_case(conn, case_id)
            content_hash = stable_hash({"to": to, "subject": subject, "body": body, "portal_link": portal_link})
            existing = conn.execute(
                "SELECT * FROM inbox_messages WHERE case_id = ? AND message_type = ? AND content_hash = ?",
                (case_id, message_type, content_hash),
            ).fetchone()
            if existing:
                return dict(existing)

            message_id = f"msg_{uuid.uuid4().hex[:8]}"
            now = utcnow()
            conn.execute(
                """
                INSERT INTO inbox_messages (
                    id, case_id, recipient_email, subject, body, portal_link, message_type,
                    status, content_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'sent_simulated', ?, ?)
                """,
                (message_id, case_id, to, subject, body, portal_link, message_type, content_hash, now),
            )
            conn.execute("UPDATE cases SET status = 'awaiting_client', updated_at = ? WHERE id = ?", (now, case_id))
            self._append_timeline_locked(conn, case_id, "system", "email_sent", f"Simulated client email sent to {to}: {subject}")
            self._append_audit_locked(conn, case_id, "email_sent", subject)
            return dict(conn.execute("SELECT * FROM inbox_messages WHERE id = ?", (message_id,)).fetchone())

    def record_client_submission(self, token: str, submission: dict[str, Any]) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            case_row = conn.execute("SELECT * FROM cases WHERE portal_token = ?", (token,)).fetchone()
            if not case_row:
                raise KeyError("portal token not found")
            case_id = case_row["id"]
            now = utcnow()
            payload = {**submission, "submitted_at": now, "source": "client_portal"}
            content_hash = stable_hash(payload)
            submission_id = f"sub_{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT OR IGNORE INTO client_submissions (
                    id, case_id, contact_name, contact_email, contact_role,
                    payload_json, content_hash, submitted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    submission_id,
                    case_id,
                    submission.get("contact_name"),
                    submission.get("contact_email"),
                    submission.get("contact_role"),
                    json.dumps(payload, ensure_ascii=False),
                    content_hash,
                    now,
                ),
            )
            conn.execute("UPDATE cases SET status = 'agent_task_queued', updated_at = ? WHERE id = ?", (now, case_id))
            self._append_timeline_locked(conn, case_id, "client", "client_submission", "Client submitted intake data through the portal.")
            self._append_audit_locked(conn, case_id, "client_submission", "Client submitted intake data.")
            self.create_agent_task_locked(conn, case_id, "kyb_review", "client_submission", {"submission_hash": content_hash})
            return self._case_state(conn, case_id)

    def create_agent_task(self, case_id: str, task_type: str, trigger: str, input_payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            self._require_case(conn, case_id)
            return self.create_agent_task_locked(conn, case_id, task_type, trigger, input_payload)

    def create_agent_task_locked(
        self, conn: sqlite3.Connection, case_id: str, task_type: str, trigger: str, input_payload: dict[str, Any]
    ) -> dict[str, Any]:
        input_hash = stable_hash(input_payload)
        existing = conn.execute(
            "SELECT * FROM agent_tasks WHERE case_id = ? AND task_type = ? AND trigger = ? AND input_hash = ?",
            (case_id, task_type, trigger, input_hash),
        ).fetchone()
        if existing:
            return dict(existing)

        task_id = f"task_{uuid.uuid4().hex[:8]}"
        now = utcnow()
        conn.execute(
            """
            INSERT INTO agent_tasks (
                id, case_id, task_type, trigger, input_hash, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)
            """,
            (task_id, case_id, task_type, trigger, input_hash, now, now),
        )
        conn.execute("UPDATE cases SET status = 'agent_task_queued', updated_at = ? WHERE id = ?", (now, case_id))
        self._append_timeline_locked(conn, case_id, "system", "agent_task_queued", f"Queued agent task {task_type} from {trigger}.")
        self._append_audit_locked(conn, case_id, "agent_task_queued", f"{task_type}:{trigger}")
        return dict(conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone())

    def claim_agent_task(self, worker_id: str) -> dict[str, Any] | None:
        with self.lock, self._connect() as conn:
            task = conn.execute(
                "SELECT * FROM agent_tasks WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if not task:
                return None
            now = utcnow()
            conn.execute(
                """
                UPDATE agent_tasks
                SET status = 'claimed', claimed_by = ?, claimed_at = ?, heartbeat_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (worker_id, now, now, now, task["id"]),
            )
            conn.execute("UPDATE cases SET status = 'agent_running', updated_at = ? WHERE id = ?", (now, task["case_id"]))
            self._append_timeline_locked(conn, task["case_id"], "agent", "agent_task_claimed", f"Task {task['id']} claimed by {worker_id}.")
            self._append_audit_locked(conn, task["case_id"], "agent_task_claimed", task["id"])
            return dict(conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task["id"],)).fetchone())

    def agent_context(self, case_id: str) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            self._require_case(conn, case_id)
            case = self._case_state(conn, case_id)
            return {
                "case": case,
                "manifest": self.manifest.raw,
                "criteria": self.manifest.criterion_list(),
                "allowed_answers": {code: answer.__dict__ for code, answer in self.manifest.answers.items()},
            }

    def add_evidence(self, task_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self.lock, self._connect() as conn:
            task = self._require_task(conn, task_id)
            created: list[dict[str, Any]] = []
            for record in records:
                errors = self._validate_evidence_payload(record)
                if errors:
                    raise ValidationError(errors)
                raw_payload = record.get("raw_payload", {})
                content_hash = record.get("content_hash") or stable_hash(
                    {
                        "source_type": record["source_type"],
                        "source_url": record.get("source_url", ""),
                        "summary": record["summary"],
                        "raw_payload": raw_payload,
                    }
                )
                existing = conn.execute(
                    """
                    SELECT * FROM evidence_records
                    WHERE case_id = ? AND source_type = ? AND COALESCE(source_url, '') = COALESCE(?, '') AND content_hash = ?
                    """,
                    (task["case_id"], record["source_type"], record.get("source_url"), content_hash),
                ).fetchone()
                if existing:
                    created.append(dict(existing))
                    continue
                evidence_id = record.get("id") or f"ev_{uuid.uuid4().hex[:8]}"
                now = utcnow()
                conn.execute(
                    """
                    INSERT INTO evidence_records (
                        id, case_id, source_type, source_name, source_url, title, summary,
                        raw_payload_json, content_hash, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        evidence_id,
                        task["case_id"],
                        record["source_type"],
                        record["source_name"],
                        record.get("source_url") or "",
                        record["title"],
                        record["summary"],
                        json.dumps(raw_payload, ensure_ascii=False),
                        content_hash,
                        now,
                    ),
                )
                created.append(dict(conn.execute("SELECT * FROM evidence_records WHERE id = ?", (evidence_id,)).fetchone()))
            self._append_timeline_locked(conn, task["case_id"], "agent", "evidence_submitted", f"Agent submitted {len(records)} evidence record(s).")
            self._append_audit_locked(conn, task["case_id"], "evidence_submitted", f"task={task_id};count={len(records)}")
            return created

    def submit_checklist_answers(self, task_id: str, updates: list[dict[str, Any]], answered_by: str = "agent") -> list[dict[str, Any]]:
        with self.lock, self._connect() as conn:
            task = self._require_task(conn, task_id)
            stored: list[dict[str, Any]] = []
            for update in updates:
                normalized = self._validate_answer_payload(conn, task["case_id"], update, answered_by)
                existing = conn.execute(
                    "SELECT * FROM checklist_answers WHERE case_id = ? AND criteria_id = ?",
                    (task["case_id"], normalized["criteria_id"]),
                ).fetchone()
                if existing and existing["human_locked"] and answered_by == "agent":
                    raise ValidationError([f"{normalized['criteria_id']} is locked by human review and cannot be overwritten by agent"])
                answer_id = existing["id"] if existing else f"ans_{uuid.uuid4().hex[:8]}"
                now = utcnow()
                conn.execute(
                    """
                    INSERT INTO checklist_answers (
                        id, case_id, criteria_id, answer_code, answer_value, risk_points,
                        confidence, justification, next_action, answered_by, human_locked,
                        validated_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(case_id, criteria_id) DO UPDATE SET
                        answer_code = excluded.answer_code,
                        answer_value = excluded.answer_value,
                        risk_points = excluded.risk_points,
                        confidence = excluded.confidence,
                        justification = excluded.justification,
                        next_action = excluded.next_action,
                        answered_by = excluded.answered_by,
                        human_locked = excluded.human_locked,
                        validated_at = excluded.validated_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        answer_id,
                        task["case_id"],
                        normalized["criteria_id"],
                        normalized["answer_code"],
                        normalized["answer_value"],
                        normalized["risk_points"],
                        normalized["confidence"],
                        normalized["justification"],
                        normalized["next_action"],
                        answered_by,
                        1 if answered_by == "human" else 0,
                        now,
                        now,
                    ),
                )
                conn.execute("DELETE FROM checklist_evidence_links WHERE checklist_answer_id = ?", (answer_id,))
                for evidence_id in normalized["evidence_ids"]:
                    conn.execute(
                        "INSERT OR IGNORE INTO checklist_evidence_links (checklist_answer_id, evidence_id) VALUES (?, ?)",
                        (answer_id, evidence_id),
                    )
                stored.append(self._answer_row(conn, answer_id))
            self._refresh_case_after_answers(conn, task["case_id"])
            self._append_timeline_locked(conn, task["case_id"], "agent", "checklist_answers_validated", f"Validated {len(stored)} checklist answer(s).")
            self._append_audit_locked(conn, task["case_id"], "checklist_answers_validated", f"task={task_id};count={len(stored)}")
            return stored

    def complete_agent_task(self, task_id: str, summary: str = "", memo: str | None = None) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            task = self._require_task(conn, task_id)
            now = utcnow()
            conn.execute(
                "UPDATE agent_tasks SET status = 'completed', updated_at = ? WHERE id = ?",
                (now, task_id),
            )
            conn.execute(
                """
                INSERT INTO agent_runs (
                    id, case_id, task_id, status, summary, memo, started_at, completed_at
                )
                VALUES (?, ?, ?, 'completed', ?, ?, ?, ?)
                """,
                (f"run_{uuid.uuid4().hex[:8]}", task["case_id"], task_id, summary, memo, task["claimed_at"] or task["created_at"], now),
            )
            self._refresh_case_after_answers(conn, task["case_id"])
            if summary.strip():
                conn.execute(
                    "UPDATE cases SET recommendation = ?, updated_at = ? WHERE id = ?",
                    (summary.strip(), now, task["case_id"]),
                )
            self._append_timeline_locked(conn, task["case_id"], "agent", "agent_task_completed", summary)
            self._append_audit_locked(conn, task["case_id"], "agent_task_completed", task_id)
            return self._case_state(conn, task["case_id"])

    def fail_agent_task(self, task_id: str, error: str) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            task = self._require_task(conn, task_id)
            now = utcnow()
            conn.execute(
                "UPDATE agent_tasks SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (error, now, task_id),
            )
            conn.execute("UPDATE cases SET status = 'agent_failed', updated_at = ? WHERE id = ?", (now, task["case_id"]))
            self._append_timeline_locked(conn, task["case_id"], "agent", "agent_task_failed", error)
            self._append_audit_locked(conn, task["case_id"], "agent_task_failed", error)
            return dict(conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone())

    def verify_audit_chain(self) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            previous = "GENESIS"
            rows = conn.execute("SELECT * FROM audit_events ORDER BY rowid ASC").fetchall()
            for index, row in enumerate(rows):
                entry = dict(row)
                if entry["previous_hash"] != previous:
                    return {"ok": False, "index": index, "reason": "previous_hash mismatch"}
                clone = {k: v for k, v in entry.items() if k != "entry_hash"}
                expected = hashlib.sha256(json.dumps(clone, sort_keys=True).encode("utf-8")).hexdigest()
                if entry["entry_hash"] != expected:
                    return {"ok": False, "index": index, "reason": "entry_hash mismatch"}
                previous = entry["entry_hash"]
            return {"ok": True, "entries": len(rows)}

    def _case_state(self, conn: sqlite3.Connection, case_id: str) -> dict[str, Any]:
        case_row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if not case_row:
            raise KeyError("case not found")
        case = dict(case_row)
        submission_row = conn.execute(
            "SELECT * FROM client_submissions WHERE case_id = ? ORDER BY submitted_at DESC LIMIT 1", (case_id,)
        ).fetchone()
        case["client_submission"] = json.loads(submission_row["payload_json"]) if submission_row else None
        case["checklist"] = self._checklist_state(conn, case_id)
        case["evidence"] = self._evidence_state(conn, case_id)
        case["timeline"] = [dict(row) for row in conn.execute("SELECT * FROM timeline_events WHERE case_id = ? ORDER BY at ASC", (case_id,)).fetchall()]
        case["agent_runs"] = [dict(row) for row in conn.execute("SELECT * FROM agent_runs WHERE case_id = ? ORDER BY started_at DESC", (case_id,)).fetchall()]
        case["agent_tasks"] = [dict(row) for row in conn.execute("SELECT * FROM agent_tasks WHERE case_id = ? ORDER BY created_at DESC", (case_id,)).fetchall()]
        case["risk"] = self._risk_state(case["checklist"])
        case["missing_items"] = [
            {
                "id": item["id"],
                "label": item["label"],
                "status": item["status"],
                "next_action": item["next_action"],
            }
            for item in case["checklist"]
            if item["answer_code"] != 1
        ]
        return case

    def _checklist_state(self, conn: sqlite3.Connection, case_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT * FROM checklist_answers
            WHERE case_id = ?
            """,
            (case_id,),
        ).fetchall()
        by_criteria = {row["criteria_id"]: row for row in rows}
        checklist = []
        for criterion in self.manifest.criteria.values():
            row = by_criteria.get(criterion.id)
            evidence_ids: list[str] = []
            if row:
                evidence_ids = [
                    ev["evidence_id"]
                    for ev in conn.execute(
                        "SELECT evidence_id FROM checklist_evidence_links WHERE checklist_answer_id = ?",
                        (row["id"],),
                    ).fetchall()
                ]
            answer_code = row["answer_code"] if row else None
            answer_value = row["answer_value"] if row else "not_started"
            checklist.append(
                {
                    "id": criterion.id,
                    "criteria_id": criterion.id,
                    "label": criterion.label,
                    "question": criterion.question,
                    "regulation": criterion.regulation,
                    "required_evidence": list(criterion.required_evidence_for_satisfied),
                    "required_evidence_for_satisfied": list(criterion.required_evidence_for_satisfied),
                    "can_agent_mark_satisfied": criterion.can_agent_mark_satisfied,
                    "answer_code": answer_code,
                    "answer_value": answer_value,
                    "status": answer_value,
                    "risk_points": row["risk_points"] if row else None,
                    "reason": row["justification"] if row else "",
                    "justification": row["justification"] if row else "",
                    "evidence_ids": evidence_ids,
                    "confidence": row["confidence"] if row else 0,
                    "next_action": row["next_action"] if row else "",
                    "answered_by": row["answered_by"] if row else None,
                    "human_locked": bool(row["human_locked"]) if row else False,
                    "human_only": criterion.human_only,
                    "scoring": criterion.scoring,
                }
            )
        return checklist

    def _evidence_state(self, conn: sqlite3.Connection, case_id: str) -> list[dict[str, Any]]:
        return [
            {
                **dict(row),
                "url": row["source_url"],
                "created_at": row["created_at"],
                "facts": json.loads(row["raw_payload_json"]),
            }
            for row in conn.execute("SELECT * FROM evidence_records WHERE case_id = ? ORDER BY created_at ASC", (case_id,)).fetchall()
        ]

    def _risk_state(self, checklist: list[dict[str, Any]]) -> dict[str, Any]:
        answered = [item for item in checklist if item["answer_code"] is not None]
        if not answered:
            return {
                "score": None,
                "band": "Unassessed",
                "completion_score": 0,
                "base_product_risk": self.manifest.risk_model.get("base_product_risk", 0),
                "base_customer_risk": self.manifest.risk_model.get("base_customer_risk", 0),
                "base_jurisdiction_risk": self.manifest.risk_model.get("base_jurisdiction_risk", 0),
                "checklist_points": 0,
                "blockers": [],
                "review_items": 0,
                "pending_items": 0,
                "unknown_items": len(checklist),
            }
        base_product = int(self.manifest.risk_model.get("base_product_risk", 0))
        base_customer = int(self.manifest.risk_model.get("base_customer_risk", 0))
        base_jurisdiction = int(self.manifest.risk_model.get("base_jurisdiction_risk", 0))
        checklist_points = sum(int(item["risk_points"] or 0) for item in answered if item["answer_code"] == 4)
        score = min(100, base_product + base_customer + base_jurisdiction + checklist_points)
        blockers = [item["label"] for item in answered if item["answer_code"] == 4]
        if blockers or score > int(self.manifest.risk_model.get("medium_max", 64)):
            band = "High"
        elif score > int(self.manifest.risk_model.get("low_max", 30)):
            band = "Medium"
        else:
            band = "Low"
        return {
            "score": score,
            "band": band,
            "completion_score": round((len(answered) / len(checklist)) * 100),
            "base_product_risk": base_product,
            "base_customer_risk": base_customer,
            "base_jurisdiction_risk": base_jurisdiction,
            "checklist_points": checklist_points,
            "blockers": blockers,
            "review_items": len([item for item in answered if item["answer_code"] == 3]),
            "pending_items": len([item for item in answered if item["answer_code"] == 2]),
            "unknown_items": len([item for item in checklist if item["answer_code"] is None]),
        }

    def _validate_evidence_payload(self, record: dict[str, Any]) -> list[str]:
        errors = []
        for field in ["source_type", "source_name", "title", "summary"]:
            if not str(record.get(field, "")).strip():
                errors.append(f"evidence.{field} is required")
        return errors

    def _validate_answer_payload(
        self, conn: sqlite3.Connection, case_id: str, update: dict[str, Any], answered_by: str
    ) -> dict[str, Any]:
        errors: list[str] = []
        criteria_id = update.get("criteria_id") or update.get("checkbox_id")
        if criteria_id not in self.manifest.criteria:
            errors.append(f"Unknown criteria_id: {criteria_id}")
            raise ValidationError(errors)
        criterion = self.manifest.criteria[criteria_id]

        try:
            answer_code = int(update.get("answer_code"))
        except (TypeError, ValueError):
            answer_code = -1
        if answer_code not in self.manifest.answers:
            errors.append("answer_code must be one of 1, 2, 3, 4")
        if answer_code == 1 and answered_by == "agent" and not criterion.can_agent_mark_satisfied:
            errors.append(f"Agent cannot mark {criteria_id} as satisfied; submit answer_code 3 for human review")

        justification = str(update.get("justification") or update.get("reason") or "").strip()
        if len(justification) < 12:
            errors.append("justification must be present and specific")
        next_action = str(update.get("next_action") or "").strip() or "No next action supplied."

        try:
            confidence = int(update.get("confidence", 0))
        except (TypeError, ValueError):
            confidence = -1
        if confidence < 0 or confidence > 100:
            errors.append("confidence must be an integer from 0 to 100")

        evidence_ids = list(dict.fromkeys(update.get("evidence_ids") or []))
        evidence_rows = []
        for evidence_id in evidence_ids:
            row = conn.execute(
                "SELECT * FROM evidence_records WHERE id = ? AND case_id = ?", (evidence_id, case_id)
            ).fetchone()
            if not row:
                errors.append(f"evidence_id does not exist for this case: {evidence_id}")
            else:
                evidence_rows.append(row)

        if answer_code == 1:
            source_types = {row["source_type"] for row in evidence_rows}
            missing_types = set(criterion.required_evidence_for_satisfied) - source_types
            if missing_types:
                errors.append(
                    f"answer_code 1 requires evidence source types: {', '.join(sorted(missing_types))}"
                )

        if errors:
            raise ValidationError(errors)

        return {
            "criteria_id": criteria_id,
            "answer_code": answer_code,
            "answer_value": self.manifest.answer_value(answer_code),
            "risk_points": self._risk_points_for_answer(criteria_id, answer_code),
            "confidence": confidence,
            "justification": justification,
            "next_action": next_action,
            "evidence_ids": evidence_ids,
        }

    def _risk_points_for_answer(self, criteria_id: str, answer_code: int) -> int:
        if answer_code in (2, 3):
            return 0
        return self.manifest.risk_points(criteria_id, answer_code)

    def _answer_row(self, conn: sqlite3.Connection, answer_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM checklist_answers WHERE id = ?", (answer_id,)).fetchone()
        result = dict(row)
        result["evidence_ids"] = [
            ev["evidence_id"]
            for ev in conn.execute(
                "SELECT evidence_id FROM checklist_evidence_links WHERE checklist_answer_id = ?",
                (answer_id,),
            ).fetchall()
        ]
        return result

    def _refresh_case_after_answers(self, conn: sqlite3.Connection, case_id: str) -> None:
        checklist = self._checklist_state(conn, case_id)
        risk = self._risk_state(checklist)
        if any(item["answer_code"] == 4 for item in checklist):
            status = "blocked"
        elif any(item["answer_code"] == 2 for item in checklist):
            status = "awaiting_client"
        elif any(item["answer_code"] == 3 for item in checklist):
            status = "needs_human_review"
        elif risk["completion_score"] == 100:
            status = "ready_for_approval"
        else:
            status = "agent_task_queued"
        now = utcnow()
        conn.execute(
            "UPDATE cases SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, case_id),
        )

    def _require_case(self, conn: sqlite3.Connection, case_id: str) -> None:
        if not conn.execute("SELECT 1 FROM cases WHERE id = ?", (case_id,)).fetchone():
            raise KeyError("case not found")

    def _require_task(self, conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        task = conn.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            raise KeyError("task not found")
        return task

    def _append_timeline_locked(self, conn: sqlite3.Connection, case_id: str, actor: str, event: str, detail: str) -> None:
        conn.execute(
            "INSERT INTO timeline_events (id, case_id, actor, event, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
            (f"evt_{uuid.uuid4().hex[:8]}", case_id, actor, event, detail, utcnow()),
        )

    def _append_audit_locked(self, conn: sqlite3.Connection, case_id: str | None, event: str, detail: str) -> None:
        previous_row = conn.execute("SELECT entry_hash FROM audit_events ORDER BY rowid DESC LIMIT 1").fetchone()
        previous_hash = previous_row["entry_hash"] if previous_row else "GENESIS"
        raw = {
            "id": f"audit_{uuid.uuid4().hex[:10]}",
            "case_id": case_id,
            "event": event,
            "detail": detail,
            "previous_hash": previous_hash,
            "at": utcnow(),
        }
        raw["entry_hash"] = hashlib.sha256(json.dumps(raw, sort_keys=True).encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO audit_events (id, case_id, event, detail, previous_hash, entry_hash, at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (raw["id"], case_id, event, detail, previous_hash, raw["entry_hash"], raw["at"]),
        )


JsonStore = SQLiteStore
