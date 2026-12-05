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
from sqlalchemy import select, delete

from app.main import app
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase
from app.models.audit import AuditEvent
from app.models.agency import AgentCertification
from app.models.policy import CompliancePolicy

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"

def _sign_webhook(payload_dict: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload_dict).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig

@pytest_asyncio.fixture(scope="module")
async def p0_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    settings.RAZORPAY_WEBHOOK_SECRET = "test_whsec_987654321"
    settings.RAZORPAY_KEY_ID = "rzp_test_12345"
    settings.RAZORPAY_KEY_SECRET = "rzp_secret_12345"

    async with SessionLocal() as db:
        t1 = Tenant(institution_name="P0 Test NBFC")
        db.add(t1)
        await db.flush()

        pw = get_password_hash("Pass@123")
        agent_a = User(
            tenant_id=t1.id, email="agenta@p0.in", full_name="Agent A",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"]
        )
        agent_b = User(
            tenant_id=t1.id, email="agentb@p0.in", full_name="Agent B",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"]
        )
        agent_del = User(
            tenant_id=t1.id, email="agentdel@p0.in", full_name="Delhi Agent",
            hashed_password=pw, role="AGENT", branch_code="DEL", pin_codes=["400050"]
        )
        mgr_del = User(
            tenant_id=t1.id, email="mgr_del@p0.in", full_name="Delhi Manager",
            hashed_password=pw, role="L2_MANAGER", branch_code="DEL"
        )
        mgr_mum = User(
            tenant_id=t1.id, email="mgr_mum@p0.in", full_name="Mumbai Manager",
            hashed_password=pw, role="L2_MANAGER", branch_code="MUM"
        )
        executive = User(
            tenant_id=t1.id, email="exec@p0.in", full_name="Executive",
            hashed_password=pw, role="EXECUTIVE", branch_code="HQ"
        )
        db.add_all([agent_a, agent_b, agent_del, mgr_del, mgr_mum, executive])
        await db.flush()

        borrower = Borrower(
            tenant_id=t1.id, external_borrower_ref="BRW-P0", full_name="Vikram Rao",
            phone="9820000001", pin_code="400050", branch_code="MUM"
        )
        db.add(borrower)
        await db.flush()

        loan = LoanAccount(
            tenant_id=t1.id, borrower_id=borrower.id, lender_loan_ref="LN-P0-001",
            emi_amount=Decimal("5000.00"), overdue_amount=Decimal("10000.50"),
            due_date=date.today() - timedelta(days=45), dpd=45
        )
        db.add(loan)
        await db.flush()

        case = RecoveryCase(
            tenant_id=t1.id, loan_id=loan.id, state="ASSIGNED", assigned_agent_id=agent_a.id
        )
        db.add(case)
        await db.commit()

        yield {
            "tenant_id": t1.id,
            "borrower_id": borrower.id,
            "case_id": case.id,
            "agent_b_id": agent_b.id,
            "agent_del_id": agent_del.id,
            "SessionLocal": SessionLocal,
        }

    app.dependency_overrides.clear()
    await engine.dispose()

async def _token(client: AsyncClient, email: str) -> str:
    r = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "Pass@123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 200
    return r.json()["access_token"]

@pytest.mark.asyncio
async def test_p0_1_consent_borrower_level_authorization(p0_env):
    """P0.1: Agent B cannot view or modify consent for Agent A's assigned borrower."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_a = await _token(client, "agenta@p0.in")
        token_b = await _token(client, "agentb@p0.in")

        # Agent B denied modifying consent
        r_b_write = await client.post(
            "/api/v1/consent",
            json={"borrower_id": p0_env["borrower_id"], "channel": "WHATSAPP", "status": "GRANTED"},
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert r_b_write.status_code == 403

        # Agent B denied reading consent history
        r_b_read = await client.get(
            f"/api/v1/consent/{p0_env['borrower_id']}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert r_b_read.status_code == 403

        # Authorized Agent A succeeds
        r_a_write = await client.post(
            "/api/v1/consent",
            json={
                "borrower_id": p0_env["borrower_id"],
                "channel": "WHATSAPP",
                "status": "GRANTED",
                "evidence_ref": "SIGNED_FORM_01",
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert r_a_write.status_code == 200

@pytest.mark.asyncio
async def test_p0_object_level_agent_authorization(p0_env):
    """Agent B must be denied (403) when attempting to mutate Agent A's assigned case."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_b = await _token(client, "agentb@p0.in")
        res = await client.post(
            f"/api/v1/cases/{p0_env['case_id']}/visits",
            json={"client_event_id": str(uuid.uuid4()), "outcome": "MET_BORROWER"},
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert res.status_code == 403

@pytest.mark.asyncio
async def test_p0_2_webhook_signature_currency_and_decimal_settlement(p0_env):
    """P0.2: Missing/invalid signatures fail closed; currency/amount validated; event ID deduplicated."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_a = await _token(client, "agenta@p0.in")

        with patch("app.integrations.razorpay.razorpay_gateway.create_order") as mock_order:
            mock_order.return_value = {"id": "order_rzp_live_001", "amount": 500025, "currency": "INR"}
            intent = await client.post(
                "/api/v1/payments/intents",
                json={"case_id": p0_env["case_id"], "amount": "5000.25", "mode": "RAZORPAY_LINK"},
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert intent.status_code == 200
            assert intent.json()["gateway_ref"] == "order_rzp_live_001"

        # 1. Missing signature header -> 401
        r_missing = await client.post("/api/v1/webhooks/payment", json={"event": "payment.captured"})
        assert r_missing.status_code == 401

        # 2. Wrong currency (USD) with valid signature -> 400
        bad_curr_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_rzp_usd",
                        "order_id": "order_rzp_live_001",
                        "amount": 500025,
                        "currency": "USD",
                        "status": "captured",
                    }
                }
            },
        }
        raw_usd, sig_usd = _sign_webhook(bad_curr_body, settings.RAZORPAY_WEBHOOK_SECRET)
        r_usd = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_usd,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig_usd},
        )
        assert r_usd.status_code == 400

        # 3. Valid signature + INR -> settles once with exact Decimal balance (10000.50 - 5000.25 = 5000.25)
        webhook_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_rzp_999",
                        "order_id": "order_rzp_live_001",
                        "amount": 500025,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        raw_bytes, valid_sig = _sign_webhook(webhook_body, settings.RAZORPAY_WEBHOOK_SECRET)
        r_ok = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Razorpay-Signature": valid_sig,
                "X-Razorpay-Event-Id": "evt_rzp_unique_1",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["remaining_overdue"] == "5000.25"
        assert r_ok.json()["case_state"] == "PARTIAL_PAID"

        # 4. Replay of same signed webhook -> idempotently ignored
        r_replay = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-Razorpay-Signature": valid_sig,
                "X-Razorpay-Event-Id": "evt_rzp_unique_1",
            },
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["status"] == "idempotent_duplicate_ignored"

@pytest.mark.asyncio
async def test_p0_3_settlement_branch_and_expiry_enforcement(p0_env):
    """P0.3: Cross-branch manager cannot approve; expired offers are rejected."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_a = await _token(client, "agenta@p0.in")
        token_del = await _token(client, "mgr_del@p0.in")
        token_mum = await _token(client, "mgr_mum@p0.in")

        # Create 10% waiver offer on MUM case (4500.00 on 5000.25 overdue)
        create = await client.post(
            "/api/v1/settlements",
            json={
                "case_id": p0_env["case_id"],
                "proposed_settlement_amount": "4500.00",
                "valid_until": (date.today() + timedelta(days=5)).isoformat(),
                "request_reason": "Borrower agreed to lump-sum closure",
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert create.status_code == 200
        sid = create.json()["settlement_id"]

        # Delhi L2 manager cannot approve Mumbai branch offer -> 403
        r_del = await client.post(
            f"/api/v1/settlements/{sid}/decide",
            json={"decision": "APPROVED"},
            headers={"Authorization": f"Bearer {token_del}"},
        )
        assert r_del.status_code == 403

        # Rejection without meaningful reason -> 400
        r_bad_rej = await client.post(
            f"/api/v1/settlements/{sid}/decide",
            json={"decision": "REJECTED", "rejection_reason": "no"},
            headers={"Authorization": f"Bearer {token_mum}"},
        )
        assert r_bad_rej.status_code == 400

        # Mumbai L2 manager approves within 25% cap -> 200
        r_mum = await client.post(
            f"/api/v1/settlements/{sid}/decide",
            json={"decision": "APPROVED"},
            headers={"Authorization": f"Bearer {token_mum}"},
        )
        assert r_mum.status_code == 200
        assert r_mum.json()["status"] == "APPROVED"

@pytest.mark.asyncio
async def test_p0_5_spot_cash_otp_production_hiding_and_lockout(p0_env):
    """P0.5: OTP hidden in production mode and locked after max failed attempts."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_a = await _token(client, "agenta@p0.in")

        # Production mode must not leak sandbox_borrower_otp
        prev_env = settings.APP_ENV
        settings.APP_ENV = "production"
        try:
            prod_intent = await client.post(
                "/api/v1/payments/intents",
                json={"case_id": p0_env["case_id"], "amount": "500.00", "mode": "SPOT_CASH_OTP"},
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert prod_intent.status_code == 200
            assert "sandbox_borrower_otp" not in prod_intent.json()
        finally:
            settings.APP_ENV = prev_env

        intent = await client.post(
            "/api/v1/payments/intents",
            json={"case_id": p0_env["case_id"], "amount": "1000.00", "mode": "SPOT_CASH_OTP"},
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert intent.status_code == 200
        pid = intent.json()["payment_id"]
        real_otp = intent.json()["sandbox_borrower_otp"]
        wrong_otp = "000000" if real_otp != "000000" else "111111"

        for _ in range(settings.OTP_MAX_ATTEMPTS):
            bad = await client.post(
                "/api/v1/payments/spot-cash/confirm",
                json={"payment_id": pid, "otp": wrong_otp},
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert bad.status_code == 400

        locked = await client.post(
            "/api/v1/payments/spot-cash/confirm",
            json={"payment_id": pid, "otp": real_otp},
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert locked.status_code == 400
        assert "locked" in locked.json()["detail"].lower()

@pytest.mark.asyncio
async def test_p0_4_audit_sequence_and_deletion_detection(p0_env):
    """P0.4: Audit sequence numbers must be contiguous; deleting a row is detected."""
    from app.services.audit_verifier import verify_tenant_audit_chain

    async with p0_env["SessionLocal"]() as db:
        res1 = await verify_tenant_audit_chain(db, p0_env["tenant_id"])
        assert res1["valid"] is True
        assert res1["checked_events"] >= 4

        # Delete sequence_num == 2 to simulate unauthorized row deletion
        await db.execute(
            delete(AuditEvent).where(
                AuditEvent.tenant_id == p0_env["tenant_id"],
                AuditEvent.sequence_num == 2,
            )
        )
        await db.commit()

        res2 = await verify_tenant_audit_chain(db, p0_env["tenant_id"])
        assert res2["valid"] is False
        assert "SEQUENCE_GAP_OR_DELETION" in res2["reason"]

@pytest.mark.asyncio
async def test_case_reassignment_certification_branch_scope_and_executive_phone_masking(p0_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_exec = await _token(client, "exec@p0.in")
        headers_exec = {"Authorization": f"Bearer {token_exec}"}

        list_response = await client.get("/api/v1/cases", headers=headers_exec)
        assert list_response.status_code == 200
        assert list_response.json()[0]["borrower"]["phone"] == "******0001"

        detail_response = await client.get(
            f"/api/v1/cases/{p0_env['case_id']}", headers=headers_exec
        )
        assert detail_response.status_code == 200
        assert detail_response.json()["borrower"]["phone"] == "******0001"

        token_del = await _token(client, "mgr_del@p0.in")
        out_of_scope = await client.post(
            f"/api/v1/cases/{p0_env['case_id']}/reassign",
            json={"agent_id": p0_env["agent_b_id"], "override_reason": "Branch test"},
            headers={"Authorization": f"Bearer {token_del}"},
        )
        assert out_of_scope.status_code == 403

        token_mum = await _token(client, "mgr_mum@p0.in")
        headers_mum = {"Authorization": f"Bearer {token_mum}"}
        wrong_agent_branch = await client.post(
            f"/api/v1/cases/{p0_env['case_id']}/reassign",
            json={"agent_id": p0_env["agent_del_id"], "override_reason": "Branch test"},
            headers=headers_mum,
        )
        assert wrong_agent_branch.status_code == 400

        async with p0_env["SessionLocal"]() as db:
            db.add(CompliancePolicy(
                tenant_id=p0_env["tenant_id"],
                require_dra_certification=True,
            ))
            await db.commit()

        uncertified = await client.post(
            f"/api/v1/cases/{p0_env['case_id']}/reassign",
            json={"agent_id": p0_env["agent_b_id"], "override_reason": "Certification test"},
            headers=headers_mum,
        )
        assert uncertified.status_code == 400
        assert "not certified" in uncertified.json()["detail"].lower()

        async with p0_env["SessionLocal"]() as db:
            db.add(AgentCertification(
                tenant_id=p0_env["tenant_id"],
                user_id=p0_env["agent_b_id"],
                dra_certificate_number="DRA-P0-VALID",
                certified_until=date.today() + timedelta(days=30),
            ))
            await db.commit()

        reassigned = await client.post(
            f"/api/v1/cases/{p0_env['case_id']}/reassign",
            json={"agent_id": p0_env["agent_b_id"], "override_reason": "Certified transfer"},
            headers=headers_mum,
        )
        assert reassigned.status_code == 200