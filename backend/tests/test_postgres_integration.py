import asyncio
import hmac
import hashlib
import json
import os
import uuid
from decimal import Decimal
from datetime import date, timedelta
from unittest.mock import patch
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select, text

from app.main import app
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.loan import Borrower, LoanAccount
from app.models.case import RecoveryCase
from app.services.audit_logger import log_audit_event
from app.services.audit_verifier import verify_tenant_audit_chain

PG_TEST_URL = os.getenv(
    "TEST_POSTGRES_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5432/recoveriq_test",
)

def _sign_webhook(payload_dict: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload_dict).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig

@pytest_asyncio.fixture(scope="module")
async def pg_env():
    engine = create_async_engine(PG_TEST_URL, pool_size=10, max_overflow=5, future=True)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
    except Exception as exc:
        if os.getenv("TEST_POSTGRES_URL"):
            pytest.fail(f"Configured PostgreSQL test database is unavailable: {exc}")
        pytest.skip(f"PostgreSQL test database unavailable ({PG_TEST_URL}): {exc}")

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    settings.RAZORPAY_WEBHOOK_SECRET = "pg_test_whsec_123456"

    async with SessionLocal() as db:
        t1 = Tenant(institution_name="PostgreSQL Concurrency Bank")
        db.add(t1)
        await db.flush()

        pw = get_password_hash("Pass@123")
        agent = User(
            tenant_id=t1.id, email="pg_agent@bank.in", full_name="PG Agent",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"]
        )
        db.add(agent)
        await db.flush()

        borrower = Borrower(
            tenant_id=t1.id, external_borrower_ref="BRW-PG-01", full_name="Anand Kulkarni",
            phone="9820999999", pin_code="400050", branch_code="MUM"
        )
        db.add(borrower)
        await db.flush()

        loan = LoanAccount(
            tenant_id=t1.id, borrower_id=borrower.id, lender_loan_ref="LN-PG-001",
            emi_amount=Decimal("5000.00"), overdue_amount=Decimal("10000.00"),
            due_date=date.today() - timedelta(days=30), dpd=30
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
            "loan_id": loan.id,
            "case_id": case.id,
            "SessionLocal": SessionLocal,
        }

    app.dependency_overrides.clear()
    await engine.dispose()

@pytest.mark.asyncio
async def test_pg_concurrent_duplicate_webhooks_settle_only_once(pg_env):
    """Fires two simultaneous identical Razorpay webhooks against PostgreSQL; balance must deduct ONCE."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        login_res = await client.post(
            "/api/v1/auth/login",
            data={"username": "pg_agent@bank.in", "password": "Pass@123"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        token = login_res.json()["access_token"]

        with patch("app.integrations.razorpay.razorpay_gateway.create_order") as mock_order:
            mock_order.return_value = {"id": "order_pg_concurrent_1", "amount": 400000, "currency": "INR"}
            intent = await client.post(
                "/api/v1/payments/intents",
                json={"case_id": pg_env["case_id"], "amount": "4000.00", "mode": "RAZORPAY_LINK"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert intent.status_code == 200

        wh_payload = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_pg_race_1",
                        "order_id": "order_pg_concurrent_1",
                        "amount": 400000,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        raw_bytes, sig = _sign_webhook(wh_payload, settings.RAZORPAY_WEBHOOK_SECRET)
        headers = {
            "Content-Type": "application/json",
            "X-Razorpay-Signature": sig,
            "X-Razorpay-Event-Id": "evt_pg_race_unique_1",
        }

        # Fire 2 concurrent webhook requests simultaneously
        r1, r2 = await asyncio.gather(
            client.post("/api/v1/webhooks/payment", content=raw_bytes, headers=headers),
            client.post("/api/v1/webhooks/payment", content=raw_bytes, headers=headers),
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

        statuses = {r1.json()["status"], r2.json()["status"]}
        assert statuses == {"SETTLED", "idempotent_duplicate_ignored"}

        # Confirm exact NUMERIC(14,2) balance in PostgreSQL is 6000.00 (10000.00 - 4000.00)
        async with pg_env["SessionLocal"]() as db:
            loan = (await db.execute(select(LoanAccount).where(LoanAccount.id == pg_env["loan_id"]))).scalar_one()
            assert Decimal(str(loan.overdue_amount)) == Decimal("6000.00")

@pytest.mark.asyncio
async def test_pg_concurrent_audit_writes_produce_valid_contiguous_chain(pg_env):
    """5 concurrent transactions writing audit events per tenant must serialize cleanly via Tenant row lock."""
    async def write_audit(idx: int):
        async with pg_env["SessionLocal"]() as db:
            await log_audit_event(
                db, pg_env["tenant_id"], "CONCURRENT_ACTOR", f"PG_EVENT_{idx}", "RecoveryCase", pg_env["case_id"],
                {"worker": idx}
            )
            await db.commit()

    await asyncio.gather(*(write_audit(i) for i in range(5)))

    async with pg_env["SessionLocal"]() as db:
        report = await verify_tenant_audit_chain(db, pg_env["tenant_id"])
        assert report["valid"] is True
        assert report["checked_events"] >= 7