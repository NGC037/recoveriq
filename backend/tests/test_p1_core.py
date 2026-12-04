from decimal import Decimal
from datetime import date, timedelta
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.main import app
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase
from app.models.field import PromiseToPay
from app.services.state_machine import transition_case_state
from app.workers.tasks import process_expired_ptps

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

@pytest_asyncio.fixture(scope="module")
async def p1_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    async with SessionLocal() as db:
        t1 = Tenant(institution_name="P1 Core NBFC")
        db.add(t1)
        await db.flush()

        pw = get_password_hash("Pass@123")
        l2_mgr = User(
            tenant_id=t1.id, email="l2@p1.in", full_name="L2 Manager",
            hashed_password=pw, role="L2_MANAGER", branch_code="MUM"
        )
        l1_mgr = User(
            tenant_id=t1.id, email="l1@p1.in", full_name="L1 Manager",
            hashed_password=pw, role="L1_MANAGER", branch_code="MUM"
        )
        agent = User(
            tenant_id=t1.id, email="agent@p1.in", full_name="Field Agent",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"]
        )
        db.add_all([l2_mgr, l1_mgr, agent])
        await db.flush()

        borrower = Borrower(
            tenant_id=t1.id, external_borrower_ref="BRW-P1", full_name="Meera Joshi",
            phone="9820111111", pin_code="400050", preferred_language="mr"
        )
        db.add(borrower)
        await db.flush()

        loan = LoanAccount(
            tenant_id=t1.id, borrower_id=borrower.id, lender_loan_ref="LN-P1-001",
            emi_amount=Decimal("5000.00"), overdue_amount=Decimal("20000.00"),
            due_date=date.today() - timedelta(days=60), dpd=60
        )
        db.add(loan)
        await db.flush()

        case = RecoveryCase(
            tenant_id=t1.id, loan_id=loan.id, state="ASSIGNED", assigned_agent_id=agent.id
        )
        db.add(case)
        await db.commit()

        yield {
            "tenant_id": t1.id,
            "borrower_id": borrower.id,
            "case_id": case.id,
            "agent_id": agent.id,
            "SessionLocal": SessionLocal,
        }

    app.dependency_overrides.clear()
    await engine.dispose()

async def _login(client: AsyncClient, email: str) -> str:
    r = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "Pass@123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return r.json()["access_token"]

@pytest.mark.asyncio
async def test_p1_consent_lifecycle_and_dispatch_enforcement(p1_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_tok = await _login(client, "agent@p1.in")
        headers = {"Authorization": f"Bearer {agent_tok}"}

        # 1. Without consent granted, nudge must be blocked (403)
        blocked1 = await client.post(
            "/api/v1/communications/nudge",
            json={"case_id": p1_env["case_id"], "channel": "WHATSAPP", "override_local_hour": 14},
            headers=headers,
        )
        assert blocked1.status_code == 403
        assert "BLOCKED_NO_ACTIVE_CONSENT" in blocked1.json()["detail"]

        # 2. Grant WhatsApp consent -> daytime nudge succeeds
        grant = await client.post(
            "/api/v1/consent",
            json={"borrower_id": p1_env["borrower_id"], "channel": "WHATSAPP", "status": "GRANTED"},
            headers=headers,
        )
        assert grant.status_code == 200

        sent = await client.post(
            "/api/v1/communications/nudge",
            json={"case_id": p1_env["case_id"], "channel": "WHATSAPP", "override_local_hour": 14},
            headers=headers,
        )
        assert sent.status_code == 200
        assert sent.json()["status"] == "SENT"

        # 3. Withdraw consent -> subsequent nudge immediately blocked
        await client.post(
            "/api/v1/consent",
            json={"borrower_id": p1_env["borrower_id"], "channel": "WHATSAPP", "status": "WITHDRAWN"},
            headers=headers,
        )
        blocked2 = await client.post(
            "/api/v1/communications/nudge",
            json={"case_id": p1_env["case_id"], "channel": "WHATSAPP", "override_local_hour": 14},
            headers=headers,
        )
        assert blocked2.status_code == 403

@pytest.mark.asyncio
async def test_p1_settlement_waiver_authority_matrix(p1_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_tok = await _login(client, "agent@p1.in")
        l2_tok = await _login(client, "l2@p1.in")
        l1_tok = await _login(client, "l1@p1.in")

        # Propose 40% waiver (12000 on 20000 overdue -> 8000 waiver = 40.00%)
        offer = await client.post(
            "/api/v1/settlements",
            json={
                "case_id": p1_env["case_id"],
                "proposed_settlement_amount": "12000.00",
                "valid_until": (date.today() + timedelta(days=7)).isoformat(),
                "request_reason": "Verified medical hospitalization hardship",
            },
            headers={"Authorization": f"Bearer {agent_tok}"},
        )
        assert offer.status_code == 200
        sid = offer.json()["settlement_id"]
        assert offer.json()["waiver_percentage"] == "40.00"

        # L2_MANAGER cannot approve > 25% waiver -> 403
        l2_try = await client.post(
            f"/api/v1/settlements/{sid}/decide",
            json={"decision": "APPROVED"},
            headers={"Authorization": f"Bearer {l2_tok}"},
        )
        assert l2_try.status_code == 403

        # L1_MANAGER can approve up to 50% waiver -> 200
        l1_ok = await client.post(
            f"/api/v1/settlements/{sid}/decide",
            json={"decision": "APPROVED"},
            headers={"Authorization": f"Bearer {l1_tok}"},
        )
        assert l1_ok.status_code == 200
        assert l1_ok.json()["status"] == "APPROVED"

@pytest.mark.asyncio
async def test_p1_state_machine_and_ptp_expiry_worker(p1_env):
    async with p1_env["SessionLocal"]() as db:
        from sqlalchemy import select
        case = (await db.execute(select(RecoveryCase).where(RecoveryCase.id == p1_env["case_id"]))).scalar_one()

        # Invalid jump from ASSIGNED directly to RESOLVED must raise 409
        with pytest.raises(Exception) as exc_info:
            await transition_case_state(db, case, "RESOLVED", actor_id="TEST", reason="Invalid jump")
        assert "Invalid case state transition" in str(exc_info.value)

        # Valid transition to PTP_ACTIVE + expired PTP worker check
        await transition_case_state(db, case, "PTP_ACTIVE", actor_id="TEST", reason="PTP logged")
        expired_ptp = PromiseToPay(
            tenant_id=p1_env["tenant_id"],
            case_id=case.id,
            created_by=p1_env["agent_id"],
            promised_amount=Decimal("5000.00"),
            promised_date=date.today() - timedelta(days=1),
            state="ACTIVE",
        )
        db.add(expired_ptp)
        await db.commit()

        broken_count = await process_expired_ptps(db, p1_env["tenant_id"])
        assert broken_count == 1