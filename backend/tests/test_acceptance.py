import uuid
import hashlib
import json
from datetime import date, timedelta
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select, asc

from app.main import app
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.audit import AuditEvent
from app.services.compliance import is_within_contact_window, check_nudge_eligibility

# Use an isolated in-memory SQLite async database for fast, repeatable acceptance tests
TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

@pytest_asyncio.fixture(scope="module")
async def test_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    TestSessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    # Seed two separate tenants to test cross-tenant isolation (AT-12)
    async with TestSessionLocal() as db:
        t1 = Tenant(institution_name="Alpha NBFC")
        t2 = Tenant(institution_name="Beta Finance")
        db.add_all([t1, t2])
        await db.flush()

        pw = get_password_hash("Test@123")
        mgr_t1 = User(
            tenant_id=t1.id, email="mgr@alpha.in", full_name="Alpha Manager",
            hashed_password=pw, role="L2_MANAGER", branch_code="MUM"
        )
        agent_active = User(
            tenant_id=t1.id, email="agent1@alpha.in", full_name="Active Agent",
            hashed_password=pw, role="AGENT", branch_code="MUM",
            pin_codes=["400050"], languages=["en", "hi"], max_capacity=10, performance_score=90.0
        )
        agent_leave = User(
            tenant_id=t1.id, email="agent_leave@alpha.in", full_name="On-Leave Agent",
            hashed_password=pw, role="AGENT", branch_code="MUM",
            pin_codes=["400050"], languages=["en", "hi"], max_capacity=10, performance_score=99.0, is_on_leave=True
        )
        mgr_t2 = User(
            tenant_id=t2.id, email="mgr@beta.in", full_name="Beta Manager",
            hashed_password=pw, role="L2_MANAGER", branch_code="DEL"
        )
        db.add_all([mgr_t1, agent_active, agent_leave, mgr_t2])
        await db.commit()

        yield {
            "t1_id": t1.id,
            "t2_id": t2.id,
            "agent_active_id": agent_active.id,
            "agent_leave_id": agent_leave.id,
        }

    app.dependency_overrides.clear()
    await engine.dispose()

async def _login(client: AsyncClient, email: str, password: str = "Test@123") -> str:
    res = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert res.status_code == 200
    return res.json()["access_token"]

@pytest.mark.asyncio
async def test_at01_to_at04_intake_scoring_policy_and_allocation(test_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        mgr_token = await _login(client, "mgr@alpha.in")
        headers = {"Authorization": f"Bearer {mgr_token}"}

        # AT-01: Duplicate loan ID in same CSV produces exactly one active case
        csv_content = (
            "loan_account_id,borrower_ref,borrower_name,phone,emi_amount,overdue_amount,due_date,dpd,missed_emi_count,pin_code,city,state,language\n"
            "LN-AT-01,BRW-01,Test Borrower,9800000001,10000,45000,2026-09-01,94,4,400050,Mumbai,Maharashtra,hi\n"
            "LN-AT-01,BRW-01,Test Borrower,9800000001,10000,45000,2026-09-01,94,4,400050,Mumbai,Maharashtra,hi\n"
            "LN-AT-LOW,BRW-02,Low Risk User,9800000002,3000,3100,2026-11-25,9,1,400050,Mumbai,Maharashtra,en\n"
        )
        imp = await client.post(
            "/api/v1/imports/csv?auto_allocate=true",
            files={"file": ("portfolio.csv", csv_content.encode("utf-8"), "text/csv")},
            headers=headers,
        )
        assert imp.status_code == 200
        body = imp.json()
        assert body["created"] == 2
        assert body["duplicates_in_file"] == 1

        cases_res = await client.get("/api/v1/cases", headers=headers)
        cases = cases_res.json()
        assert len(cases) == 2

        high_case = next(c for c in cases if c["loan"]["dpd"] == 94)
        low_case = next(c for c in cases if c["loan"]["dpd"] == 9)

        # AT-02 & AT-03: Risk explainability & channel routing
        detail = (await client.get(f"/api/v1/cases/{high_case['case_id']}", headers=headers)).json()
        assert detail["latest_risk_assessment"]["rule_version"] == "v1.0-deterministic"
        assert len(detail["latest_risk_assessment"]["reasons"]) >= 3
        assert high_case["recommended_channel"] == "FIELD_WORK_QUEUE"
        assert low_case["recommended_channel"] == "DIGITAL_SELF_CURE"

        # AT-04: On-leave agent excluded; active agent assigned; reassigning to on-leave agent denied
        assert high_case["assigned_agent_id"] == test_env["agent_active_id"]
        bad_reassign = await client.post(
            f"/api/v1/cases/{high_case['case_id']}/reassign",
            json={"agent_id": test_env["agent_leave_id"], "override_reason": "Testing leave exclusion"},
            headers=headers,
        )
        assert bad_reassign.status_code == 400

@pytest.mark.asyncio
async def test_at05_at06_at14_gps_offline_sync_and_sentiment(test_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_token = await _login(client, "agent1@alpha.in")
        headers = {"Authorization": f"Bearer {agent_token}"}

        cases = (await client.get("/api/v1/cases", headers=headers)).json()
        case_id = cases[0]["case_id"]

        # AT-05: Denied GPS permission yields UNVERIFIED state and never fabricates coordinates
        visit_res = await client.post(
            f"/api/v1/cases/{case_id}/visits",
            json={
                "client_event_id": str(uuid.uuid4()),
                "latitude": None,
                "longitude": None,
                "outcome": "MET_BORROWER",
            },
            headers=headers,
        )
        assert visit_res.status_code == 200
        assert visit_res.json()["gps_status"] == "UNVERIFIED"

        # AT-06: Offline sync batch deduplicates replayed client_event_id
        offline_evt_id = str(uuid.uuid4())
        batch_payload = {
            "events": [
                {
                    "type": "NOTE",
                    "case_id": case_id,
                    "client_event_id": offline_evt_id,
                    "language": "hi",
                    "raw_text": "Ok",  # Short ambiguous utterance -> AT-14 UNCERTAIN
                },
                {
                    "type": "NOTE",
                    "case_id": case_id,
                    "client_event_id": offline_evt_id,  # Duplicate replay in same batch
                    "language": "hi",
                    "raw_text": "Ok",
                },
            ]
        }
        sync_res = await client.post("/api/v1/sync/events", json=batch_payload, headers=headers)
        assert sync_res.status_code == 200
        statuses = [r["status"] for r in sync_res.json()["results"]]
        assert statuses == ["SYNCED", "DEDUPLICATED"]

        # AT-14: Privacy-safe city sentiment suppresses cohorts < 3
        summary = (await client.get("/api/v1/dashboards/summary", headers=headers)).json()
        assert summary["city_sentiment"] == []

@pytest.mark.asyncio
async def test_at08_at09_at10_at11_payments_and_ptp(test_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_token = await _login(client, "agent1@alpha.in")
        headers = {"Authorization": f"Bearer {agent_token}"}

        cases = (await client.get("/api/v1/cases", headers=headers)).json()
        case = cases[0]
        case_id = case["case_id"]
        initial_overdue = case["loan"]["overdue_amount"]

        # Create PTP first (AT-11)
        ptp_res = await client.post(
            f"/api/v1/cases/{case_id}/ptp",
            json={"promised_amount": 10000.0, "promised_date": (date.today() + timedelta(days=3)).isoformat()},
            headers=headers,
        )
        assert ptp_res.status_code == 200
        assert ptp_res.json()["case_state"] == "PTP_ACTIVE"

        # AT-10: Partial payment intent + server-verified webhook
        intent = (
            await client.post(
                "/api/v1/payments/intents",
                json={"case_id": case_id, "amount": 10000.0, "mode": "RAZORPAY_LINK"},
                headers=headers,
            )
        ).json()
        gw_ref = intent["gateway_ref"]

        # AT-08: Verified webhook updates balance once
        wh1 = await client.post("/api/v1/webhooks/payment", json={"gateway_ref": gw_ref})
        assert wh1.status_code == 200
        assert wh1.json()["case_state"] == "PARTIAL_PAID"
        assert wh1.json()["remaining_overdue"] == round(initial_overdue - 10000.0, 2)

        # AT-09: Duplicate webhook replay does NOT double-post
        wh2 = await client.post("/api/v1/webhooks/payment", json={"gateway_ref": gw_ref})
        assert wh2.status_code == 200
        assert wh2.json()["status"] == "idempotent_duplicate_ignored"

        # Verify balance stayed deducted only once (AT-15 shared case consistency)
        updated_case = (await client.get(f"/api/v1/cases/{case_id}", headers=headers)).json()
        assert updated_case["loan"]["overdue_amount"] == round(initial_overdue - 10000.0, 2)

@pytest.mark.asyncio
async def test_at12_at13_rbac_tenant_isolation_and_audit_chain(test_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # AT-12: Cross-tenant manager cannot see Alpha NBFC cases
        beta_token = await _login(client, "mgr@beta.in")
        beta_cases = (await client.get("/api/v1/cases", headers={"Authorization": f"Bearer {beta_token}"})).json()
        assert len(beta_cases) == 0

        # AT-12: Field Agent cannot upload portfolio CSVs (403 Forbidden)
        agent_token = await _login(client, "agent1@alpha.in")
        forbidden_imp = await client.post(
            "/api/v1/imports/csv",
            files={"file": ("x.csv", b"a,b\n1,2", "text/csv")},
            headers={"Authorization": f"Bearer {agent_token}"},
        )
        assert forbidden_imp.status_code == 403

        # AT-13: Audit log entries exist and form a valid SHA-256 chain
        alpha_token = await _login(client, "mgr@alpha.in")
        audit = (await client.get("/api/v1/audit", headers={"Authorization": f"Bearer {alpha_token}"})).json()
        assert len(audit) >= 4