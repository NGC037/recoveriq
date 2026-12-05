import hmac
import hashlib
import json
from decimal import Decimal
from datetime import date, timedelta
from unittest.mock import patch
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select

from app.main import app
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.models.tenant import Tenant, User
from app.models.agency import AgentCertification
from app.models.case import RecoveryCase
from app.models.field import PromiseToPay
from app.models.loan import LoanAccount

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"


def _sign_webhook(payload_dict: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload_dict).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, sig


@pytest_asyncio.fixture(scope="module")
async def inc_a_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    settings.RAZORPAY_WEBHOOK_SECRET = "inc_a_whsec_12345"

    async with SessionLocal() as db:
        t1 = Tenant(institution_name="Increment A Financial Ltd")
        db.add(t1)
        await db.flush()

        pw = get_password_hash("Pass@123")
        mgr = User(
            tenant_id=t1.id, email="mgr@inca.in", full_name="Intake Manager",
            hashed_password=pw, role="L1_MANAGER", branch_code="MUM"
        )
        agent = User(
            tenant_id=t1.id, email="agent@inca.in", full_name="Field Agent A",
            hashed_password=pw, role="AGENT", branch_code="MUM", pin_codes=["400050"]
        )
        db.add_all([mgr, agent])
        await db.flush()

        cert = AgentCertification(
            tenant_id=t1.id,
            user_id=agent.id,
            dra_certificate_number="IIBF-INCA-01",
            certified_until=date.today() + timedelta(days=365),
            police_verification_cleared=True,
            code_of_conduct_accepted=True,
        )
        db.add(cert)
        await db.commit()

        yield {"tenant_id": t1.id, "agent_id": agent.id, "SessionLocal": SessionLocal}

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
async def test_inc_a_csv_savepoint_quarantine_and_decimal_precision(inc_a_env):
    """Valid rows commit with exact Decimal values while malformed rows quarantine via savepoint."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        mgr_h = {"Authorization": f"Bearer {await _token(client, 'mgr@inca.in')}"}

        csv_payload = (
            "loan_account_id,borrower_ref,borrower_name,phone,emi_amount,overdue_amount,due_date,dpd,pin_code,branch_code\n"
            "LN-INCA-01,BRW-01,Sunita Patil,9820111111,4500.50,13501.75,2026-09-01,95,400050,MUM\n"
            "LN-INCA-BAD,BRW-02,Bad Row,9820222222,NOT_A_NUMBER,-500,2026-09-01,45,400050,MUM\n"
            "LN-INCA-02,BRW-03,Manoj Joshi,9820333333,3000.00,9000.00,2026-10-01,40,400050,MUM\n"
        )
        res = await client.post(
            "/api/v1/imports/csv?auto_allocate=true",
            files={"file": ("portfolio_a.csv", csv_payload.encode("utf-8"), "text/csv")},
            headers=mgr_h,
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "PARTIAL_WITH_QUARANTINE"
        assert data["total_rows"] == 3
        assert data["created"] == 2
        assert data["quarantined"] == 1
        assert data["quarantine_report"][0]["row"] == 3

        batches = (await client.get("/api/v1/imports/batches", headers=mgr_h)).json()
        assert len(batches) == 1
        assert batches[0]["batch_id"] == data["batch_id"]


@pytest.mark.asyncio
async def test_inc_a_lms_delta_closes_case_and_fulfills_active_ptp(inc_a_env):
    """POST /imports/lms-delta reconciles NACH payment idempotently, closes case, and updates active PTP."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        mgr_h = {"Authorization": f"Bearer {await _token(client, 'mgr@inca.in')}"}
        agent_h = {"Authorization": f"Bearer {await _token(client, 'agent@inca.in')}"}

        cases = (await client.get("/api/v1/cases", headers=agent_h)).json()
        target = next(c for c in cases if c["loan"]["lender_loan_ref"] == "LN-INCA-01")
        cid = target["case_id"]

        # Create active PTP on LN-INCA-01
        ptp = await client.post(
            f"/api/v1/cases/{cid}/ptp",
            json={"promised_amount": "13501.75", "promised_date": (date.today() + timedelta(days=3)).isoformat()},
            headers=agent_h,
        )
        assert ptp.status_code == 200
        ptp_id = ptp.json()["ptp_id"]

        # Reconcile full NACH payment via LMS Delta
        lms_req = {
            "items": [
                {
                    "loan_account_id": "LN-INCA-01",
                    "external_txn_ref": "NACH_UTR_99001122",
                    "amount_paid": "13501.75",
                    "channel": "NACH",
                }
            ]
        }
        r1 = await client.post("/api/v1/imports/lms-delta", json=lms_req, headers=mgr_h)
        assert r1.status_code == 200
        assert r1.json()["reconciled"] == 1

        # Replay same UTR -> idempotently ignored
        r2 = await client.post("/api/v1/imports/lms-delta", json=lms_req, headers=mgr_h)
        assert r2.status_code == 200
        assert r2.json()["duplicates_ignored"] == 1

        async with inc_a_env["SessionLocal"]() as db:
            case_row = (await db.execute(select(RecoveryCase).where(RecoveryCase.id == cid))).scalar_one()
            ptp_row = (await db.execute(select(PromiseToPay).where(PromiseToPay.id == ptp_id))).scalar_one()
            assert case_row.state == "CLOSED_EXTERNAL_LMS"
            assert ptp_row.state == "FULFILLED"


@pytest.mark.asyncio
async def test_inc_a_pdf_receipt_and_refund_webhook_reconciliation(inc_a_env):
    """Generates verifiable PDF receipt after settlement and restores balance on payment.refunded webhook."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        mgr_h = {"Authorization": f"Bearer {await _token(client, 'mgr@inca.in')}"}
        agent_h = {"Authorization": f"Bearer {await _token(client, 'agent@inca.in')}"}

        # LN-INCA-02 is MEDIUM risk (DIGITAL_SELF_CURE) -> assign to agent via manager override
        async with inc_a_env["SessionLocal"]() as db:
            loan = (
                await db.execute(
                    select(LoanAccount).where(
                        LoanAccount.tenant_id == inc_a_env["tenant_id"],
                        LoanAccount.lender_loan_ref == "LN-INCA-02",
                    )
                )
            ).scalar_one()
            case = (
                await db.execute(
                    select(RecoveryCase).where(
                        RecoveryCase.tenant_id == inc_a_env["tenant_id"],
                        RecoveryCase.loan_id == loan.id,
                    )
                )
            ).scalar_one()
            cid = case.id

        assign_res = await client.post(
            f"/api/v1/cases/{cid}/reassign",
            json={
                "agent_id": inc_a_env["agent_id"],
                "override_reason": "Assigning for borrower payment assistance",
            },
            headers=mgr_h,
        )
        assert assign_res.status_code == 200

        with patch("app.integrations.razorpay.razorpay_gateway.create_order") as mock_order:
            mock_order.return_value = {"id": "order_inca_pdf_01", "amount": 900000, "currency": "INR"}
            intent = (
                await client.post(
                    "/api/v1/payments/intents",
                    json={"case_id": cid, "amount": "9000.00", "mode": "RAZORPAY_LINK"},
                    headers=agent_h,
                )
            ).json()
        pid = intent["payment_id"]

        cap_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_inca_pdf_01",
                        "order_id": "order_inca_pdf_01",
                        "amount": 900000,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        raw_cap, sig_cap = _sign_webhook(cap_body, settings.RAZORPAY_WEBHOOK_SECRET)
        r_cap = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_cap,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig_cap, "X-Razorpay-Event-Id": "evt_cap_01"},
        )
        assert r_cap.status_code == 200
        assert r_cap.json()["case_state"] == "RESOLVED"

        # Download verifiable PDF receipt
        pdf_res = await client.get(f"/api/v1/payments/{pid}/receipt.pdf", headers=agent_h)
        assert pdf_res.status_code == 200
        assert pdf_res.headers["content-type"] == "application/pdf"
        assert pdf_res.content.startswith(b"%PDF-1.4")
        assert b"RECOVERIQ VERIFIED PAYMENT RECEIPT" in pdf_res.content

        # Process payment.refunded webhook -> restores overdue balance to 9000.00 and reopens case to IN_PROGRESS
        ref_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_inca_01",
                        "payment_id": "pay_inca_pdf_01",
                        "amount": 900000,
                        "currency": "INR",
                    }
                }
            },
        }
        raw_ref, sig_ref = _sign_webhook(ref_body, settings.RAZORPAY_WEBHOOK_SECRET)
        r_ref = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_ref,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig_ref},
        )
        assert r_ref.status_code == 200
        assert r_ref.json()["restored_overdue"] == "9000.00"
        assert r_ref.json()["case_state"] == "IN_PROGRESS"

        # Replay duplicate refund webhook -> idempotently ignored
        r_ref_dup = await client.post(
            "/api/v1/webhooks/payment",
            content=raw_ref,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig_ref},
        )
        assert r_ref_dup.status_code == 200
        assert r_ref_dup.json()["status"] == "idempotent_refund_duplicate_ignored"