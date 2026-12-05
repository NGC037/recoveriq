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

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

def _sign_webhook(payload_dict: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload_dict).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig

@pytest_asyncio.fixture(scope="module")
async def e2e_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    settings.RAZORPAY_WEBHOOK_SECRET = "e2e_whsec_987654"

    async with SessionLocal() as db:
        t1 = Tenant(institution_name="RecoverIQ E2E Bank")
        db.add(t1)
        await db.flush()

        pw = get_password_hash("Pass@123")
        l1_mgr = User(
            tenant_id=t1.id, email="l1@e2e.in", full_name="L1 Nodal Manager",
            hashed_password=pw, role="L1_MANAGER", branch_code="MUM"
        )
        agent = User(
            tenant_id=t1.id, email="agent@e2e.in", full_name="DRA Certified Agent",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"], languages=["hi", "en"]
        )
        db.add_all([l1_mgr, agent])
        await db.commit()

        yield {"agent_id": agent.id}

    app.dependency_overrides.clear()
    await engine.dispose()

async def _login(client: AsyncClient, email: str) -> str:
    r = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "Pass@123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 200
    return r.json()["access_token"]

@pytest.mark.asyncio
async def test_full_15_step_recovery_journey(e2e_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        mgr_tok = await _login(client, "l1@e2e.in")
        agent_tok = await _login(client, "agent@e2e.in")
        mgr_h = {"Authorization": f"Bearer {mgr_tok}"}
        agent_h = {"Authorization": f"Bearer {agent_tok}"}

        # 1. Register DRA certification for agent
        cert = await client.post(
            "/api/v1/governance/certifications",
            json={
                "user_id": e2e_env["agent_id"],
                "dra_certificate_number": "IIBF-E2E-101",
                "certified_until": (date.today() + timedelta(days=365)).isoformat(),
            },
            headers=mgr_h,
        )
        assert cert.status_code == 200

        # 2 & 3. CSV Import + Risk Scoring + Auto-Allocation
        csv_data = (
            "loan_account_id,borrower_ref,borrower_name,phone,emi_amount,overdue_amount,due_date,dpd,missed_emi_count,pin_code,city,state,language\n"
            f"LN-E2E-01,BRW-E2E-01,Ramesh Sharma,9820123456,12000,36000,{(date.today() - timedelta(days=90)).isoformat()},90,3,400050,Mumbai,Maharashtra,hi\n"
        )
        imp = await client.post(
            "/api/v1/imports/csv?auto_allocate=true",
            files={"file": ("e2e.csv", csv_data.encode("utf-8"), "text/csv")},
            headers=mgr_h,
        )
        assert imp.status_code == 200
        assert imp.json()["created"] == 1
        assert imp.json()["rejected"] == []

        manager_cases = (await client.get("/api/v1/cases", headers=mgr_h)).json()
        assert manager_cases[0]["assigned_agent_id"] == e2e_env["agent_id"], manager_cases
        cases = (await client.get("/api/v1/cases", headers=agent_h)).json()
        assert len(cases) == 1
        case_id = cases[0]["case_id"]
        borrower_id = cases[0]["borrower"]["id"]

        # 4. Field Visit + GPS Check-in
        visit = await client.post(
            f"/api/v1/cases/{case_id}/visits",
            json={
                "client_event_id": str(uuid.uuid4()),
                "latitude": 19.0596,
                "longitude": 72.8295,
                "accuracy_meters": 15.0,
                "outcome": "MET_BORROWER",
            },
            headers=agent_h,
        )
        assert visit.status_code == 200
        assert visit.json()["gps_status"] == "VERIFIED"

        # 5. Borrower Note & Sentiment
        note = await client.post(
            f"/api/v1/cases/{case_id}/notes",
            json={
                "client_event_id": str(uuid.uuid4()),
                "language": "hi",
                "raw_text": "Agle hafte 16000 rupaye jama kar dunga.",
            },
            headers=agent_h,
        )
        assert note.status_code == 200

        # 6. Promise-to-Pay
        ptp = await client.post(
            f"/api/v1/cases/{case_id}/ptp",
            json={"promised_amount": "16000.00", "promised_date": (date.today() + timedelta(days=5)).isoformat()},
            headers=agent_h,
        )
        assert ptp.status_code == 200

        # 7. Consent Grant + Compliant Nudge + Delivery Receipt
        c_grant = await client.post(
            "/api/v1/consent",
            json={"borrower_id": borrower_id, "channel": "WHATSAPP", "status": "GRANTED"},
            headers=agent_h,
        )
        assert c_grant.status_code == 200

        nudge = await client.post(
            "/api/v1/communications/nudge",
            json={"case_id": case_id, "channel": "WHATSAPP", "override_local_hour": 14},
            headers=agent_h,
        )
        assert nudge.status_code == 200
        msg_id = nudge.json()["provider_message_id"]

        dlr = await client.post(
            "/api/v1/webhooks/messaging/status",
            json={"provider_message_id": msg_id, "status": "DELIVERED"},
        )
        assert dlr.status_code == 200
        assert dlr.json()["status"] == "DELIVERED"

        # 8. Partial Payment via Signed Razorpay Webhook (36000 - 16000 = 20000)
        with patch("app.integrations.razorpay.razorpay_gateway.create_order") as mock_order:
            mock_order.return_value = {"id": "order_e2e_01", "amount": 1600000, "currency": "INR"}
            intent = (
                await client.post(
                    "/api/v1/payments/intents",
                    json={"case_id": case_id, "amount": "16000.00", "mode": "RAZORPAY_LINK"},
                    headers=agent_h,
                )
            ).json()

        wh_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_e2e_01",
                        "order_id": intent["gateway_ref"],
                        "amount": 1600000,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        raw_wh, sig_wh = _sign_webhook(wh_body, settings.RAZORPAY_WEBHOOK_SECRET)
        wh_res = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_wh,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig_wh, "X-Razorpay-Event-Id": "evt_e2e_01"},
        )
        assert wh_res.status_code == 200
        assert wh_res.json()["remaining_overdue"] == "20000.00"

        # 9. Settlement Offer + L1 Manager Approval (15000 on 20000 = 25% waiver)
        settle = await client.post(
            "/api/v1/settlements",
            json={
                "case_id": case_id,
                "proposed_settlement_amount": "15000.00",
                "valid_until": (date.today() + timedelta(days=7)).isoformat(),
                "request_reason": "One-time closure negotiated during field visit",
            },
            headers=agent_h,
        )
        assert settle.status_code == 200
        sid = settle.json()["settlement_id"]

        decide = await client.post(
            f"/api/v1/settlements/{sid}/decide",
            json={"decision": "APPROVED"},
            headers=mgr_h,
        )
        assert decide.status_code == 200

        # 10. Grievance Open -> Resolve -> Explicit Human Hold Release
        grv = await client.post(
            "/api/v1/grievances",
            json={
                "case_id": case_id,
                "category": "WRONG_BALANCE",
                "description": "Borrower requested written confirmation of updated balance.",
            },
            headers=agent_h,
        )
        assert grv.status_code == 200
        assert grv.json()["case_state"] == "HUMAN_REVIEW"
        tid = grv.json()["ticket_id"]

        await client.post(
            f"/api/v1/grievances/{tid}/resolve",
            json={"action": "RESOLVE", "resolution_notes": "Updated ledger statement issued to borrower."},
            headers=mgr_h,
        )
        rel = await client.post(
            f"/api/v1/grievances/{tid}/release",
            json={"resume_state": "IN_PROGRESS", "release_notes": "Borrower confirmed satisfaction."},
            headers=mgr_h,
        )
        assert rel.status_code == 200
        assert rel.json()["case_state"] == "IN_PROGRESS"

        # 11. Verify Entire SHA-256 Audit Chain
        audit_check = await client.get("/api/v1/audit/verify", headers=mgr_h)
        assert audit_check.status_code == 200
        assert audit_check.json()["valid"] is True
        assert audit_check.json()["checked_events"] >= 10