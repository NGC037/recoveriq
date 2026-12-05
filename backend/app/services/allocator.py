from datetime import date
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from app.models.tenant import User
from app.models.case import RecoveryCase
from app.models.loan import Borrower, LoanAccount
from app.models.agency import AgentCertification
from app.models.policy import CompliancePolicy

async def get_agent_active_load(db: AsyncSession, tenant_id: str, agent_id: str) -> int:
    stmt = select(func.count(RecoveryCase.id)).where(
        RecoveryCase.tenant_id == tenant_id,
        RecoveryCase.assigned_agent_id == agent_id,
        RecoveryCase.state.notin_(["RESOLVED", "CLOSED_EXTERNAL_LMS"]),
    )
    res = await db.execute(stmt)
    return res.scalar() or 0

async def is_agent_certified(db: AsyncSession, tenant_id: str, agent_id: str) -> tuple[bool, str]:
    policy = (
        await db.execute(select(CompliancePolicy).where(CompliancePolicy.tenant_id == tenant_id))
    ).scalar_one_or_none()
    if policy and not policy.require_dra_certification:
        return True, "POLICY_EXEMPT"

    cert = (
        await db.execute(
            select(AgentCertification).where(
                AgentCertification.tenant_id == tenant_id,
                AgentCertification.user_id == agent_id,
            )
        )
    ).scalar_one_or_none()

    # If tenant has no certification records configured yet, allow institutional pilot agents unless policy explicitly mandates DRA
    if not cert:
        if policy and policy.require_dra_certification:
            return False, "MISSING_DRA_CERTIFICATION"
        any_certs = (
            await db.execute(
                select(func.count(AgentCertification.id)).where(AgentCertification.tenant_id == tenant_id)
            )
        ).scalar() or 0
        if any_certs > 0:
            return False, "MISSING_DRA_CERTIFICATION"
        return True, "PILOT_DEFAULT"

    if cert.certified_until < date.today():
        return False, "DRA_CERTIFICATION_EXPIRED"
    if not cert.police_verification_cleared:
        return False, "POLICE_VERIFICATION_PENDING"
    if not cert.code_of_conduct_accepted:
        return False, "CODE_OF_CONDUCT_UNACCEPTED"
    return True, "VERIFIED_DRA"

async def recommend_agents_for_case(
    db: AsyncSession,
    tenant_id: str,
    borrower: Borrower,
    loan: LoanAccount,
    top_k: int = 3
) -> list[dict]:
    stmt = select(User).where(
        User.tenant_id == tenant_id,
        User.role == "AGENT",
        User.is_active == True,
        User.is_on_leave == False,
    )
    if borrower.branch_code:
        stmt = stmt.where((User.branch_code == borrower.branch_code) | (User.branch_code == None))

    agents = (await db.execute(stmt)).scalars().all()
    candidates = []

    for agent in agents:
        pin_list = agent.pin_codes or []
        if borrower.pin_code not in pin_list:
            continue

        certified, _ = await is_agent_certified(db, tenant_id, agent.id)
        if not certified:
            continue

        current_load = await get_agent_active_load(db, tenant_id, agent.id)
        if current_load >= agent.max_capacity:
            continue

        capacity_ratio = 1.0 - (current_load / max(agent.max_capacity, 1))
        capacity_score = round(capacity_ratio * 35.0, 2)
        dpd_seniority_score = 20.0 if (loan.dpd >= 60 and agent.experience_years >= 2) else 12.0
        perf_score = round((min(max(agent.performance_score, 0.0), 100.0) / 100.0) * 20.0, 2)
        lang_list = agent.languages or []
        lang_score = 15.0 if borrower.preferred_language in lang_list else 5.0
        pin_score = 10.0

        total_fit = round(pin_score + capacity_score + dpd_seniority_score + perf_score + lang_score, 2)

        reasons = [
            f"PIN {borrower.pin_code} territory match (+10)",
            f"Available capacity: {current_load}/{agent.max_capacity} active cases (+{capacity_score})",
            f"Performance index {agent.performance_score}/100 (+{perf_score})",
            f"Language alignment ({borrower.preferred_language}) (+{lang_score})",
        ]

        candidates.append({
            "agent_id": agent.id,
            "agent_name": agent.full_name,
            "suitability_score": total_fit,
            "current_load": current_load,
            "max_capacity": agent.max_capacity,
            "reasons": reasons,
        })

    candidates.sort(key=lambda x: x["suitability_score"], reverse=True)
    return candidates[:top_k]