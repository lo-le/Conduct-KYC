from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


ANSWER_CODES = {1, 2, 3, 4}


@dataclass(frozen=True)
class ManifestAnswer:
    code: int
    value: str
    label: str
    default_risk_points: int


@dataclass(frozen=True)
class ManifestCriterion:
    id: str
    label: str
    question: str
    regulation: str
    required_evidence_for_satisfied: tuple[str, ...]
    can_agent_mark_satisfied: bool
    scoring: dict[int, int]
    hard_stop_on_answer: int | None = None
    human_only: bool = False


class ComplianceManifest:
    def __init__(self, path: Path):
        self.path = path
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.raw = raw
        self.version = raw["version"]
        self.name = raw["name"]
        self.scenario = raw.get("scenario", {})
        self.risk_model = raw.get("risk_model", {})
        self.answers = self._load_answers(raw["answers"])
        self.criteria = self._load_criteria(raw["criteria"])

    def _load_answers(self, raw_answers: dict[Any, dict[str, Any]]) -> dict[int, ManifestAnswer]:
        answers: dict[int, ManifestAnswer] = {}
        for raw_code, spec in raw_answers.items():
            code = int(raw_code)
            if code not in ANSWER_CODES:
                raise ValueError(f"Invalid answer code in manifest: {code}")
            answers[code] = ManifestAnswer(
                code=code,
                value=spec["value"],
                label=spec["label"],
                default_risk_points=int(spec["default_risk_points"]),
            )
        missing = ANSWER_CODES - set(answers)
        if missing:
            raise ValueError(f"Manifest missing answer codes: {sorted(missing)}")
        return answers

    def _load_criteria(self, raw_criteria: list[dict[str, Any]]) -> dict[str, ManifestCriterion]:
        criteria: dict[str, ManifestCriterion] = {}
        for spec in raw_criteria:
            scoring = {int(code): int(points) for code, points in spec["scoring"].items()}
            missing = ANSWER_CODES - set(scoring)
            if missing:
                raise ValueError(f"Criterion {spec['id']} missing scoring for answer codes: {sorted(missing)}")
            criterion = ManifestCriterion(
                id=spec["id"],
                label=spec["label"],
                question=spec["question"],
                regulation=spec["regulation"],
                required_evidence_for_satisfied=tuple(spec.get("required_evidence_for_satisfied", [])),
                can_agent_mark_satisfied=bool(spec.get("can_agent_mark_satisfied", False)),
                scoring=scoring,
                hard_stop_on_answer=spec.get("hard_stop_on_answer"),
                human_only=bool(spec.get("human_only", False)),
            )
            if criterion.id in criteria:
                raise ValueError(f"Duplicate criterion id in manifest: {criterion.id}")
            criteria[criterion.id] = criterion
        return criteria

    def answer_value(self, code: int) -> str:
        return self.answers[int(code)].value

    def answer_label(self, code: int) -> str:
        return self.answers[int(code)].label

    def risk_points(self, criterion_id: str, code: int) -> int:
        return self.criteria[criterion_id].scoring[int(code)]

    def criterion_list(self) -> list[dict[str, Any]]:
        return [
            {
                "id": criterion.id,
                "label": criterion.label,
                "question": criterion.question,
                "regulation": criterion.regulation,
                "required_evidence_for_satisfied": list(criterion.required_evidence_for_satisfied),
                "can_agent_mark_satisfied": criterion.can_agent_mark_satisfied,
                "human_only": criterion.human_only,
                "scoring": criterion.scoring,
            }
            for criterion in self.criteria.values()
        ]
