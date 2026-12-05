import asyncio
import random
from datetime import date, timedelta
from app.core.database import AsyncSessionLocal
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase, RiskAssessment, AgentAssignment
from app.services.risk_engine import calculate_risk_and_channel
from app.services.allocator import recommend_agents_for_case
from app.services.audit_logger import log_audit_event

BRANCHES = [
    {"branch": "MUM-WEST", "city": "Mumbai", "state": "Maharashtra", "pins": ["400050", "400053", "400058"]},
    {"branch": "THN-CENT", "city": "Thane", "state": "Maharashtra", "pins": ["400601", "400602", "400607"]},
    {"branch": "PUN-EAST", "city": "Pune", "state": "Maharashtra", "pins": ["411001", "411014", "411028"]},
]

FIRST_NAMES = ["Aarav", "Priya", "Rohan", "Sneha", "Vikram", "Ananya", "Suresh", "Kavita", "Manish", "Pooja"]
LAST_NAMES = ["Sharma", "Patil", "Kulkarni", "Deshmukh", "Joshi", "Nair", "Gupta", "Verma", "Jadhav", "Mehta"]

async def seed():
    async with AsyncSessionLocal() as db:
        tenant = Tenant(institution_name="Sahyadri FinCorp NBFC")
        db.add(tenant)
        await db.flush()

        pw = get_password_hash("Pass@123")

        # Leadership & Manager accounts
        users = [
            User(tenant_id=tenant.id, email="exec@recoveriq.in", full_name="Rajeshwar Rao (CRO)", hashed_password=pw, role="EXECUTIVE", branch_code="HQ"),
            User(tenant_id=tenant.id, email="l1@recoveriq.in", full_name="Meera Deshpande (Regional Mgr)", hashed_password=pw, role="L1_MANAGER", branch_code="MUM-WEST"),
            User(tenant_id=tenant.id, email="l2@recoveriq.in", full_name="Siddharth Kulkarni (Team Lead)", hashed_password=pw, role="L2_MANAGER", branch_code="MUM-WEST"),
        ]

        # 9 Field Agents across 3 branches
        agents = []
        for i in range(9):
            b = BRANCHES[i % 3]
            perf = 96.0 if i == 0 else round(random.uniform(72.0, 90.0), 1)
            agent = User(
                tenant_id=tenant.id,
                email=f"agent{i+1}@recoveriq.in",
                full_name=f"{FIRST_NAMES[i]} {LAST_NAMES[i]}",
                hashed_password=pw,
                role="AGENT",
                branch_code=b["branch"],
                pin_codes=b["pins"],
                languages=["en", "hi", "mr"] if i % 2 == 0 else ["en", "hi"],
                max_capacity=20,
                performance_score=perf,
                is_on_leave=(i == 8)  # Agent 9 on leave to test exclusion
            )
            agents.append(agent)
            users.append(agent)

        db.add_all(users)
        await db.flush()

        # 90 Overdue Loan Accounts & Shared Cases
        for idx in range(1, 91):
            b = BRANCHES[idx % 3]
            pin = random.choice(b["pins"])
            b_name = f"{random.choice(FIRST_NAMES)} {random.choice(LAST_NAMES)}"
            borrower = Borrower(
                tenant_id=tenant.id,
                external_borrower_ref=f"BRW-{1000+idx}",
                full_name=b_name,
                phone=f"98{random.randint(10000000, 99999999)}",
                email=f"borrower{idx}@example.com",
                pin_code=pin,
                city=b["city"],
                state=b["state"],
                preferred_language=random.choice(["hi", "mr", "en"])
            )
            db.add(borrower)
            await db.flush()

            dpd = random.choice([12, 24, 38, 55, 72, 95, 118])
            emi = random.choice([4500.0, 8200.0, 12500.0, 18000.0])
            missed = max(1, dpd // 30)
            overdue = round(emi * missed + random.uniform(250, 1500), 2)
            # Every 10th account has missing repayment score to test confidence indicator
            repay_score = None if idx % 10 == 0 else round(random.uniform(35.0, 90.0), 1)

            loan = LoanAccount(
                tenant_id=tenant.id,
                borrower_id=borrower.id,
                lender_loan_ref=f"LN-2026-{5000+idx}",
                product_type=random.choice(["Two-Wheeler Loan", "Consumer Durable", "MSME Working Capital", "Personal Loan"]),
                emi_amount=emi,
                overdue_amount=overdue,
                due_date=date.today() - timedelta(days=dpd),
                dpd=dpd,
                missed_emi_count=missed,
                repayment_consistency_score=repay_score,
                is_operational_default=(missed >= 3)
            )
            db.add(loan)
            await db.flush()

            initial_state = "DISPUTED" if idx == 5 else ("HARDSHIP" if idx == 12 else "OPEN")
            case = RecoveryCase(tenant_id=tenant.id, loan_id=loan.id, state=initial_state)
            db.add(case)
            await db.flush()

            eval_res = calculate_risk_and_channel(loan, borrower, case, tenant.policy_config)
            case.priority_score = eval_res["score"]
            case.priority_band = eval_res["band"]
            case.data_confidence = eval_res["confidence"]
            case.recommended_channel = eval_res["recommended_channel"]

            db.add(RiskAssessment(
                tenant_id=tenant.id,
                case_id=case.id,
                score=eval_res["score"],
                band=eval_res["band"],
                confidence=eval_res["confidence"],
                factor_breakdown=eval_res["factor_breakdown"],
                reasons=eval_res["reasons"]
            ))

            if case.recommended_channel == "FIELD_WORK_QUEUE":
                candidates = await recommend_agents_for_case(db, tenant.id, borrower, loan)
                if candidates:
                    top = candidates[0]
                    case.assigned_agent_id = top["agent_id"]
                    case.state = "ASSIGNED"
                    db.add(AgentAssignment(
                        tenant_id=tenant.id,
                        case_id=case.id,
                        agent_id=top["agent_id"],
                        assigned_by=users[2].id,
                        suitability_score=top["suitability_score"]
                    ))

        await log_audit_event(db, tenant.id, users[2].id, "DEMO_SEED_COMPLETED", "Tenant", tenant.id, {"accounts": 90})
        await db.commit()
        print("Seeded Sahyadri FinCorp NBFC with 90 cases! Login with agent1@recoveriq.in or l2@recoveriq.in / Pass@123")

if __name__ == "__main__":
    asyncio.run(seed())