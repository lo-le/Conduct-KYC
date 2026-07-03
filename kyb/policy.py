from __future__ import annotations

from copy import deepcopy


CHECKLIST_TEMPLATE = [
    {
        "id": "entity_identity",
        "label": "Legal entity identity",
        "question": "Can the applicant's legal name, company number, address, type and status be verified?",
        "regulation": "MLR 2017 Reg. 28 customer due diligence; JMLSG corporate customer identification",
        "weight": 12,
        "required_evidence": ["companies_house_profile"],
    },
    {
        "id": "company_good_standing",
        "label": "Company status and filings",
        "question": "Is the company active and are filing/confirmation signals acceptable?",
        "regulation": "Risk-based CDD record under MLR 2017 Reg. 28",
        "weight": 8,
        "required_evidence": ["companies_house_profile"],
    },
    {
        "id": "regulatory_authorisation",
        "label": "Regulatory authorisation",
        "question": "Is the financial-services customer authorised or registered for the stated activity?",
        "regulation": "MLR 2017 Reg. 28 and enhanced checks for regulated financial-services customers",
        "weight": 14,
        "required_evidence": ["regulatory_register"],
    },
    {
        "id": "ownership_control",
        "label": "Ownership and control",
        "question": "Can ownership/control be traced and explained, including PSC or parent-company control?",
        "regulation": "MLR 2017 Reg. 28 beneficial owner identification; PSC regime",
        "weight": 14,
        "required_evidence": ["psc_register"],
    },
    {
        "id": "directors_officers",
        "label": "Directors and senior officers",
        "question": "Are current directors/officers identified for screening and accountability review?",
        "regulation": "JMLSG corporate customer guidance; risk-based CDD",
        "weight": 8,
        "required_evidence": ["officers_register"],
    },
    {
        "id": "product_use_case",
        "label": "Product use case",
        "question": "Is the requested GoCardless use specific, plausible and consistent with the business?",
        "regulation": "MLR 2017 Reg. 28 nature and purpose of relationship",
        "weight": 12,
        "required_evidence": ["client_submission"],
    },
    {
        "id": "restricted_activity",
        "label": "Restricted activity review",
        "question": "Does the requested service fall inside GoCardless policy or require enterprise approval?",
        "regulation": "GoCardless restricted activities policy; internal acceptance policy",
        "weight": 14,
        "required_evidence": ["gocardless_restrictions", "client_submission"],
    },
    {
        "id": "transaction_profile",
        "label": "Expected transaction profile",
        "question": "Are volumes, values, geographies and customer types understood enough to monitor activity?",
        "regulation": "MLR 2017 Reg. 28 ongoing monitoring and purpose of relationship",
        "weight": 10,
        "required_evidence": ["client_submission"],
    },
    {
        "id": "nominated_account",
        "label": "Nominated settlement account",
        "question": "Has the customer provided proof/control details for the payout account?",
        "regulation": "GoCardless merchant verification and settlement controls",
        "weight": 10,
        "required_evidence": ["client_submission"],
    },
    {
        "id": "sanctions_screening",
        "label": "Sanctions screening",
        "question": "Have the entity and key connected parties been screened for sanctions exposure?",
        "regulation": "UK financial sanctions obligations; MLR 2017 screening controls",
        "weight": 18,
        "required_evidence": ["screening"],
        "hard_stop": True,
    },
    {
        "id": "pep_screening",
        "label": "PEP screening",
        "question": "Have relevant individuals been screened for PEP/RCA exposure?",
        "regulation": "MLR 2017 Reg. 35 politically exposed persons",
        "weight": 12,
        "required_evidence": ["screening"],
    },
    {
        "id": "adverse_media",
        "label": "Adverse media",
        "question": "Has credible adverse media been checked and triaged?",
        "regulation": "Risk-based AML CDD and EDD assessment",
        "weight": 12,
        "required_evidence": ["adverse_media"],
    },
    {
        "id": "client_consent",
        "label": "Client notice and consent",
        "question": "Has the applicant accepted automated checks and confidentiality/data-use wording?",
        "regulation": "UK GDPR transparency and lawful processing notice",
        "weight": 6,
        "required_evidence": ["client_submission"],
    },
    {
        "id": "human_approval",
        "label": "Human compliance approval",
        "question": "Has an analyst or senior approver made the final decision?",
        "regulation": "Risk-based governance; no autonomous rejection or final approval for high-risk cases",
        "weight": 20,
        "required_evidence": [],
        "human_only": True,
    },
]


STATUSES = {
    "not_started": "Not started",
    "satisfied": "Satisfied",
    "pending_client": "Pending client",
    "pending_agent_research": "Pending agent research",
    "pending_human_review": "Pending human review",
    "escalated": "Escalated",
    "blocked": "Blocked",
}


def fresh_checklist() -> list[dict]:
    items = deepcopy(CHECKLIST_TEMPLATE)
    for item in items:
        item.update(
            {
                "status": "not_started",
                "reason": "Waiting for client intake or agent scan.",
                "evidence_ids": [],
                "confidence": 0,
                "next_action": "Trigger the KYB agent when intake data is available.",
            }
        )
    return items


def unassessed_risk() -> dict:
    return {
        "score": None,
        "band": "Unassessed",
        "pending_items": 0,
        "review_items": 0,
        "blockers": [],
    }


def risk_from_checklist(checklist: list[dict]) -> dict:
    if all(item.get("status") == "not_started" for item in checklist):
        return unassessed_risk()

    score = 12
    blockers = []
    pending = 0
    review = 0

    for item in checklist:
        status = item.get("status")
        weight = int(item.get("weight", 0))
        if status in {"satisfied", "not_started"}:
            continue
        if status == "pending_client":
            score += max(4, weight // 2)
            pending += 1
        elif status == "pending_agent_research":
            score += max(3, weight // 3)
            pending += 1
        elif status == "pending_human_review":
            score += 2 if item.get("human_only") else max(3, weight // 3)
            review += 1
        elif status == "escalated":
            score += weight + 10
            review += 1
            blockers.append(item["label"])
        elif status == "blocked":
            score += weight + 16
            blockers.append(item["label"])

    score = min(score, 100)
    if blockers or score >= 70:
        band = "High"
    elif review or score >= 38:
        band = "Medium"
    else:
        band = "Low"

    return {
        "score": score,
        "band": band,
        "pending_items": pending,
        "review_items": review,
        "blockers": blockers,
    }


REGULATION_LIBRARY = [
    {
        "id": "mlr_2017_reg_28",
        "label": "MLR 2017 Reg. 28",
        "summary": "Customer due diligence must identify and verify the customer and beneficial owner, and understand the nature and purpose of the relationship.",
        "url": "https://www.legislation.gov.uk/uksi/2017/692/regulation/28",
    },
    {
        "id": "mlr_2017_reg_33",
        "label": "MLR 2017 Reg. 33",
        "summary": "Enhanced due diligence applies in higher-risk situations.",
        "url": "https://www.legislation.gov.uk/uksi/2017/692/regulation/33",
    },
    {
        "id": "mlr_2017_reg_35",
        "label": "MLR 2017 Reg. 35",
        "summary": "Politically exposed persons require risk-sensitive enhanced controls and senior management approval where relevant.",
        "url": "https://www.legislation.gov.uk/uksi/2017/692/regulation/35",
    },
    {
        "id": "gocardless_restrictions",
        "label": "GoCardless restricted activities",
        "summary": "GoCardless policy restricts or conditions certain financial-services and high-risk activities.",
        "url": "https://gocardless.com/legal/restrictions/",
    },
    {
        "id": "gocardless_terms",
        "label": "GoCardless merchant terms",
        "summary": "Merchants may be required to complete verification and provide business, beneficial-owner and nominated-account information.",
        "url": "https://gocardless.com/legal/general-terms-self-serve-all/",
    },
]
