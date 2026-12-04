import hmac
import hashlib
import json
import uuid
from decimal import Decimal
from datetime import date, timedelta
from unittest.mock import patch
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.main import app
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.services.compliance import check_nudge_eligibility

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

def _sign_webhook(payload_dict: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload_dict).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig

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
    settings.RAZORPAY_WEBHOOK_SECRET = "test_whsec_acceptance"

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

        cases = (await client.get("/api/v1/cases", headers=headers)).json()
        assert len(cases) == 2

        high_case = next(c for c in cases if c["loan"]["dpd"] == 94)
        low_case = next(c for c in cases if c["loan"]["dpd"] == 9)

        detail = (await client.get(f"/api/v1/cases/{high_case['case_id']}", headers=headers)).json()
        assert detail["latest_risk_assessment"]["rule_version"] == "v1.0-deterministic"
        assert len(detail["latest_risk_assessment"]["reasons"]) >= 3
        assert high_case["recommended_channel"] == "FIELD_WORK_QUEUE"
        assert low_case["recommended_channel"] == "DIGITAL_SELF_CURE"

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

        visit_res = await client.post(
            f"/api/v1/cases/{case_id}/visits",
            json={"client_event_id": str(uuid.uuid4()), "latitude": None, "longitude": None, "outcome": "MET_BORROWER"},
            headers=headers,
        )
        assert visit_res.status_code == 200
        assert visit_res.json()["gps_status"] == "UNVERIFIED"

        offline_evt_id = str(uuid.uuid4())
        batch_payload = {
            "events": [
                {"type": "NOTE", "case_id": case_id, "client_event_id": offline_evt_id, "language": "hi", "raw_text": "Ok"},
                {"type": "NOTE", "case_id": case_id, "client_event_id": offline_evt_id, "language": "hi", "raw_text": "Ok"},
            ]
        }
        sync_res = await client.post("/api/v1/sync/events", json=batch_payload, headers=headers)
        assert sync_res.status_code == 200
        statuses = [r["status"] for r in sync_res.json()["results"]]
        assert statuses == ["SYNCED", "DEDUPLICATED"]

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
        initial_overdue = Decimal(str(case["loan"]["overdue_amount"]))

        ptp_res = await client.post(
            f"/api/v1/cases/{case_id}/ptp",
            json={"promised_amount": "10000.00", "promised_date": (date.today() + timedelta(days=3)).isoformat()},
            headers=headers,
        )
        assert ptp_res.status_code == 200
        assert ptp_res.json()["case_state"] == "PTP_ACTIVE"

        with patch("app.integrations.razorpay.razorpay_gateway.create_order") as mock_order:
            mock_order.return_value = {"id": "order_at_001", "amount": 1000000, "currency": "INR"}
            intent = (
                await client.post(
                    "/api/v1/payments/intents",
                    json={"case_id": case_id, "amount": "10000.00", "mode": "RAZORPAY_LINK"},
                    headers=headers,
                )
            ).json()

        wh_payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_at_001",
                        "order_id": intent["gateway_ref"],
                        "amount": 1000000,
                        "status": "captured",
                    }
                }
            },
        }
        raw_bytes, sig = _sign_webhook(wh_payload, settings.RAZORPAY_WEBHOOK_SECRET)

        wh1 = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_bytes,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_at_001"},
        )
        assert wh1.status_code == 200
        assert wh1.json()["case_state"] == "PARTIAL_PAID"
        assert Decimal(wh1.json()["remaining_overdue"]) == (initial_overdue - Decimal("10000.00")).quantize(Decimal("0.01"))

        wh2 = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_bytes,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_at_001"},
        )
        assert wh2.status_code == 200
        assert wh2.json()["status"] == "idempotent_duplicate_ignored"

@pytest.mark.asyncio
async def test_at12_at13_rbac_tenant_isolation_and_audit_chain(test_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        beta_token = await _login(client, "mgr@beta.in")
        beta_cases = (await client.get("/api/v1/cases", headers={"Authorization": f"Bearer {beta_token}"})).json()
        assert len(beta_cases) == 0

        agent_token = await _login(client, "agent1@alpha.in")
        forbidden_imp = await client.post(
            "/api/v1/imports/csv",
            files={"file": ("x.csv", b"a,b\n1,2", "text/csv")},
            headers={"Authorization": f"Bearer {agent_token}"},
        )
        assert forbidden_imp.status_code == 403

        alpha_token = await _login(client, "mgr@alpha.in")
        audit = (await client.get("/api/v1/audit", headers={"Authorization": f"Bearer {alpha_token}"})).json()
        assert len(audit) >= 4

def test_at07_quiet_hours_frequency_cap_and_consent_opt_out():
    ok, reason = check_nudge_eligibility({"whatsapp": True}, "whatsapp", hour_24=14, sent_today_count=0)
    assert ok is True and reason == "PERMITTED"

    ok, reason = check_nudge_eligibility({"whatsapp": True}, "whatsapp", hour_24=21, sent_today_count=0)
    assert ok is False and reason == "BLOCKED_QUIET_HOURS"

    ok, reason = check_nudge_eligibility({"whatsapp": True}, "whatsapp", hour_24=11, sent_today_count=2, daily_cap=2)
    assert ok is False and reason == "BLOCKED_FREQUENCY_CAP"

    ok, reason = check_nudge_eligibility({"whatsapp": False}, "whatsapp", hour_24=11, sent_today_count=0)
    assert ok is False and reason == "BLOCKED_OPT_OUT:whatsapp"