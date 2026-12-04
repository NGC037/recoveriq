from decimal import Decimal
from datetime import date, timedelta
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select

from app.main import app
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase
from app.models.audit import AuditEvent

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

@pytest_asyncio.fixture(scope="module")
async def p2_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    async with SessionLocal() as db:
        t1 = Tenant(institution_name="P2 Regulated Bank")
        db.add(t1)
        await db.flush()

        pw = get_password_hash("Pass@123")
        l1_mgr = User(
            tenant_id=t1.id, email="l1@p2.in", full_name="Nodal Manager",
            hashed_password=pw, role="L1_MANAGER", branch_code="MUM"
        )
        agent = User(
            tenant_id=t1.id, email="agent@p2.in", full_name="Field Agent",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"]
        )
        db.add_all([l1_mgr, agent])
        await db.flush()

        borrower = Borrower(
            tenant_id=t1.id, external_borrower_ref="BRW-P2", full_name="Suresh Nair",
            phone="9820333333", pin_code="400050"
        )
        db.add(borrower)
        await db.flush()

        loan = LoanAccount(
            tenant_id=t1.id, borrower_id=borrower.id, lender_loan_ref="LN-P2-001",
            emi_amount=Decimal("8000.00"), overdue_amount=Decimal("24000.00"),
            due_date=date.today() - timedelta(days=50), dpd=50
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
            "agent_id": agent.id,
            "case_id": case.id,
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
    assert r.status_code == 200, f"Login failed for {email}: {r.status_code} {r.text}"
    return r.json()["access_token"]

@pytest.mark.asyncio
async def test_p2_rbi_agency_and_agent_dra_certification(p2_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        l1_tok = await _login(client, "l1@p2.in")
        headers = {"Authorization": f"Bearer {l1_tok}"}

        # Before certification -> ineligible
        elig0 = await client.get(f"/api/v1/governance/agents/{p2_env['agent_id']}/eligibility", headers=headers)
        assert elig0.json()["eligible"] is False

        # Register agency & expired DRA certificate -> ineligible
        ag = await client.post(
            "/api/v1/governance/agencies",
            json={
                "agency_name": "Apex Recovery Services Pvt Ltd",
                "registration_number": "RBI-DRA-9988",
                "institution_category": "BANK",
                "authorized_until": (date.today() + timedelta(days=365)).isoformat(),
            },
            headers=headers,
        )
        assert ag.status_code == 200

        await client.post(
            "/api/v1/governance/certifications",
            json={
                "user_id": p2_env["agent_id"],
                "agency_id": ag.json()["agency_id"],
                "dra_certificate_number": "IIBF-DRA-001",
                "certified_until": (date.today() - timedelta(days=1)).isoformat(),
            },
            headers=headers,
        )
        elig_exp = await client.get(f"/api/v1/governance/agents/{p2_env['agent_id']}/eligibility", headers=headers)
        assert elig_exp.json()["reason"] == "DRA_CERTIFICATION_EXPIRED"

        # Renew DRA certificate -> eligible
        await client.post(
            "/api/v1/governance/certifications",
            json={
                "user_id": p2_env["agent_id"],
                "agency_id": ag.json()["agency_id"],
                "dra_certificate_number": "IIBF-DRA-001",
                "certified_until": (date.today() + timedelta(days=180)).isoformat(),
            },
            headers=headers,
        )
        elig_ok = await client.get(f"/api/v1/governance/agents/{p2_env['agent_id']}/eligibility", headers=headers)
        assert elig_ok.json()["eligible"] is True

@pytest.mark.asyncio
async def test_p2_grievance_redressal_and_audit_chain_tamper_detection(p2_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_tok = await _login(client, "agent@p2.in")
        l1_tok = await _login(client, "l1@p2.in")

        # 1. Logging borrower grievance automatically transitions case into HUMAN_REVIEW hold
        g_res = await client.post(
            "/api/v1/grievances",
            json={
                "case_id": p2_env["case_id"],
                "category": "WRONG_BALANCE",
                "description": "Borrower claims last EMI was already debited via NACH.",
            },
            headers={"Authorization": f"Bearer {agent_tok}"},
        )
        assert g_res.status_code == 200
        assert g_res.json()["case_state"] == "HUMAN_REVIEW"
        tid = g_res.json()["ticket_id"]

        # 2. Nodal officer resolves grievance
        res_ok = await client.post(
            f"/api/v1/grievances/{tid}/resolve",
            json={"action": "RESOLVE", "resolution_notes": "NACH suspense entry reconciled and credited."},
            headers={"Authorization": f"Bearer {l1_tok}"},
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["status"] == "RESOLVED"

        # 3. Verify intact SHA-256 audit hash chain
        v1 = await client.get("/api/v1/audit/verify", headers={"Authorization": f"Bearer {l1_tok}"})
        assert v1.status_code == 200
        assert v1.json()["valid"] is True
        assert v1.json()["checked_events"] >= 4

        # 4. Simulate direct DB tampering on an audit event payload -> verifier MUST detect tamper
        async with p2_env["SessionLocal"]() as db:
            first_ev = (
                await db.execute(select(AuditEvent).where(AuditEvent.tenant_id == p2_env["tenant_id"]).limit(1))
            ).scalar_one()
            first_ev.payload = {"tampered": True}
            await db.commit()

        v2 = await client.get("/api/v1/audit/verify", headers={"Authorization": f"Bearer {l1_tok}"})
        assert v2.status_code == 200
        assert v2.json()["valid"] is False
        assert v2.json()["reason"] == "PAYLOAD_OR_CURR_HASH_TAMPERED"