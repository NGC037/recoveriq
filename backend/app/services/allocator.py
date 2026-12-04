from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from app.models.tenant import User
from app.models.case import RecoveryCase
from app.models.loan import Borrower, LoanAccount

async def recommend_and_rank_agents(
    db: AsyncSession,
    tenant_id: str,
    borrower: Borrower,
    loan: LoanAccount
) -> list[dict]:
    # Fetch active, non-leave field agents in the tenant
    stmt = select(User).where(
        User.tenant_id == tenant_id,
        User.role == "AGENT",
        User.is_active == True,
        User.is_on_leave == False
    )
    agents = (await db.execute(stmt)).scalars().all()
    if not agents:
        return []

    # Active caseload counts per agent
    workload_stmt = (
        select(RecoveryCase.assigned_agent_id, func.count(RecoveryCase.id))
        .where(
            RecoveryCase.tenant_id == tenant_id,
            RecoveryCase.assigned_agent_id.isnot(None),
            RecoveryCase.state.notin_(["RESOLVED", "CLOSED_EXTERNAL_LMS"])
        )
        .group_by(RecoveryCase.assigned_agent_id)
    )
    workload_map = dict((await db.execute(workload_stmt)).all())

    ranked = []
    for agent in agents:
        current_load = workload_map.get(agent.id, 0)
        if current_load >= agent.max_capacity:
            continue

        # 1. Proximity suitability (P): exact PIN match = 100, same first-3-digit prefix = 65, else ineligible
        agent_pins = agent.pin_codes or []
        if borrower.pin_code in agent_pins:
            p_score = 100.0
        elif any(p[:3] == borrower.pin_code[:3] for p in agent_pins if len(p) >= 3):
            p_score = 65.0
        else:
            continue

        # 2. Workload suitability (W)
        w_score = max(0.0, ((agent.max_capacity - current_load) / agent.max_capacity) * 100.0)

        # 3. DPD bucket fit (D): senior agents (perf >= 80) handle 90+ DPD better
        d_score = 100.0 if (loan.dpd < 90 or agent.performance_score >= 80.0) else 60.0

        # 4. Performance suitability (S)
        s_score = min(100.0, agent.performance_score)

        # 5. Language suitability (L)
        l_score = 100.0 if borrower.preferred_language in (agent.languages or []) else 40.0

        suitability = round(
            0.30 * p_score + 0.25 * w_score + 0.20 * d_score + 0.15 * s_score + 0.10 * l_score, 2
        )

        ranked.append({
            "agent_id": agent.id,
            "agent_name": agent.full_name,
            "branch_code": agent.branch_code,
            "current_load": current_load,
            "max_capacity": agent.max_capacity,
            "suitability_score": suitability,
            "breakdown": {"P": p_score, "W": round(w_score, 1), "D": d_score, "S": s_score, "L": l_score}
        })

    ranked.sort(key=lambda x: x["suitability_score"], reverse=True)
    return ranked