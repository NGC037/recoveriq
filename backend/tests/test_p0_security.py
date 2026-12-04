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
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase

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
        db.add_all([agent_a, agent_b])
        await db.flush()

        borrower = Borrower(
            tenant_id=t1.id, external_borrower_ref="BRW-P0", full_name="Vikram Rao",
            phone="9820000001", pin_code="400050"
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

        yield {"case_id": case.id}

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
async def test_p0_webhook_signature_mandatory_and_decimal_settlement(p0_env):
    """Missing/invalid webhook signatures must fail closed (401); valid signed webhook settles Decimal exact."""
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

        webhook_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_rzp_999",
                        "order_id": "order_rzp_live_001",
                        "amount": 500025,
                        "status": "captured",
                    }
                }
            },
        }

        # 1. Missing signature header -> 401
        r_missing = await client.post("/api/v1/webhooks/payment", json=webhook_body)
        assert r_missing.status_code == 401

        # 2. Tampered signature -> 401
        raw_bytes, valid_sig = _sign_webhook(webhook_body, settings.RAZORPAY_WEBHOOK_SECRET)
        r_bad = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_bytes,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": "deadbeef"},
        )
        assert r_bad.status_code == 401

        # 3. Valid signature -> settles once with exact Decimal balance (10000.50 - 5000.25 = 5000.25)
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
async def test_p0_spot_cash_otp_brute_force_lockout(p0_env):
    """Spot-cash OTP must enforce max attempts lockout and cryptographic 6-digit verification."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token_a = await _token(client, "agenta@p0.in")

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