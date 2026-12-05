import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.intelligence import speech_sentiment
from app.main import app
from app.models.case import RecoveryCase
from app.models.consent import BorrowerConsent
from app.models.field import BorrowerNote, PromiseToPay, VisitLog
from app.models.finance import Payment
from app.models.loan import Borrower, LoanAccount
from app.models.policy import CompliancePolicy
from app.models.settlement import SettlementOffer
from app.models.tenant import Tenant, User
from app.workers.tasks import process_expired_ptps, process_voice_note_transcription

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"


@pytest_asyncio.fixture
async def inc_b_env():
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    SessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    async with SessionLocal() as db:
        tenant = Tenant(institution_name="Increment B Finance")
        db.add(tenant)
        await db.flush()

        password_hash = get_password_hash("Pass@123")
        l1_manager = User(
            tenant_id=tenant.id,
            email="l1@incb.in",
            full_name="Increment B L1",
            hashed_password=password_hash,
            role="L1_MANAGER",
            branch_code="MUM",
        )
        l2_manager = User(
            tenant_id=tenant.id,
            email="l2@incb.in",
            full_name="Increment B L2",
            hashed_password=password_hash,
            role="L2_MANAGER",
            branch_code="MUM",
        )
        agent = User(
            tenant_id=tenant.id,
            email="agent@incb.in",
            full_name="Increment B Agent",
            hashed_password=password_hash,
            role="AGENT",
            branch_code="MUM",
            pin_codes=["400050"],
        )
        db.add_all([l1_manager, l2_manager, agent])
        await db.flush()

        borrower = Borrower(
            tenant_id=tenant.id,
            external_borrower_ref="BRW-INCB-01",
            full_name="Increment B Borrower",
            phone="9820111111",
            pin_code="400050",
            branch_code="MUM",
            city="Mumbai",
            state="Maharashtra",
        )
        db.add(borrower)
        await db.flush()

        loan = LoanAccount(
            tenant_id=tenant.id,
            borrower_id=borrower.id,
            lender_loan_ref="LN-INCB-01",
            emi_amount=Decimal("1000.00"),
            overdue_amount=Decimal("1000.00"),
            due_date=date.today() - timedelta(days=30),
            dpd=30,
            missed_emi_count=1,
        )
        db.add(loan)
        await db.flush()
        case = RecoveryCase(
            tenant_id=tenant.id,
            loan_id=loan.id,
            state="IN_PROGRESS",
            assigned_agent_id=agent.id,
            priority_band="HIGH",
        )
        db.add(case)
        await db.flush()

        db.add_all([
            BorrowerConsent(
                tenant_id=tenant.id,
                borrower_id=borrower.id,
                channel="SMS",
                status="GRANTED",
                source="LOAN_ONBOARDING",
                recorded_by=l1_manager.id,
            ),
            CompliancePolicy(
                tenant_id=tenant.id,
                contact_start_hour=8,
                contact_end_hour=19,
                daily_nudge_cap=2,
                l2_max_waiver_pct=Decimal("25.00"),
                l1_max_waiver_pct=Decimal("50.00"),
            ),
        ])
        await db.commit()

        yield {
            "tenant_id": tenant.id,
            "l1_id": l1_manager.id,
            "l2_id": l2_manager.id,
            "agent_id": agent.id,
            "borrower_id": borrower.id,
            "loan_id": loan.id,
            "case_id": case.id,
            "SessionLocal": SessionLocal,
        }

    app.dependency_overrides.clear()
    await engine.dispose()


async def _token(client: AsyncClient, email: str) -> str:
    response = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "Pass@123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


def _policy_payload(*, start: int, end: int, cap: int, l2_limit: str) -> dict:
    return {
        "institution_type": "NBFC",
        "contact_start_hour": start,
        "contact_end_hour": end,
        "daily_nudge_cap": cap,
        "require_dra_certification": True,
        "l2_max_waiver_pct": l2_limit,
        "l1_max_waiver_pct": "50.00",
    }


@pytest.mark.asyncio
async def test_live_policy_updates_control_nudge_and_waiver_limits(inc_b_env):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        l1_headers = {"Authorization": f"Bearer {await _token(client, 'l1@incb.in')}"}
        l2_headers = {"Authorization": f"Bearer {await _token(client, 'l2@incb.in')}"}

        updated = await client.put(
            "/api/v1/governance/policy",
            json=_policy_payload(start=11, end=19, cap=1, l2_limit="10.00"),
            headers=l1_headers,
        )
        assert updated.status_code == 200

        nudge_payload = {
            "case_id": inc_b_env["case_id"],
            "channel": "SMS",
            "override_local_hour": 10,
        }
        quiet_block = await client.post(
            "/api/v1/communications/nudge", json=nudge_payload, headers=l1_headers
        )
        assert quiet_block.status_code == 403
        assert "QUIET_HOURS_VIOLATION" in quiet_block.json()["detail"]

        with (
            patch(
                "app.routers.consent.dispatch_channel_message",
                new=AsyncMock(return_value={"status": "SENT", "provider_message_id": "msg-incb-1"}),
            ),
            patch(
                "app.routers.consent.enqueue_background_task",
                new=AsyncMock(return_value="job-incb-1"),
            ),
        ):
            nudge_payload["override_local_hour"] = 12
            first_nudge = await client.post(
                "/api/v1/communications/nudge", json=nudge_payload, headers=l1_headers
            )
            second_nudge = await client.post(
                "/api/v1/communications/nudge", json=nudge_payload, headers=l1_headers
            )
        assert first_nudge.status_code == 200
        assert second_nudge.status_code == 403
        assert "FREQUENCY_CAP_EXCEEDED" in second_nudge.json()["detail"]

        async with inc_b_env["SessionLocal"]() as db:
            offer = SettlementOffer(
                tenant_id=inc_b_env["tenant_id"],
                case_id=inc_b_env["case_id"],
                original_overdue_amount=Decimal("1000.00"),
                proposed_settlement_amount=Decimal("700.00"),
                waiver_amount=Decimal("300.00"),
                waiver_percentage=Decimal("30.00"),
                valid_until=date.today() + timedelta(days=10),
                requested_by=inc_b_env["l1_id"],
                request_reason="Test live L2 authority",
            )
            db.add(offer)
            await db.commit()
            offer_id = offer.id

        decision_url = f"/api/v1/settlements/{offer_id}/decide"
        denied = await client.post(
            decision_url,
            json={"decision": "APPROVED"},
            headers=l2_headers,
        )
        assert denied.status_code == 403

        updated = await client.put(
            "/api/v1/governance/policy",
            json=_policy_payload(start=11, end=19, cap=1, l2_limit="35.00"),
            headers=l1_headers,
        )
        assert updated.status_code == 200
        approved = await client.post(
            decision_url,
            json={"decision": "APPROVED"},
            headers=l2_headers,
        )
        assert approved.status_code == 200


@pytest.mark.asyncio
async def test_async_voice_note_transcription_and_agent_approval(inc_b_env, tmp_path):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_headers = {"Authorization": f"Bearer {await _token(client, 'agent@incb.in')}"}
        with (
            patch("app.routers.field.UPLOAD_DIR", str(tmp_path)),
            patch(
                "app.routers.field.enqueue_background_task",
                new=AsyncMock(return_value="queued-job"),
            ),
        ):
            response = await client.post(
                f"/api/v1/cases/{inc_b_env['case_id']}/voice-notes",
                data={"client_event_id": str(uuid.uuid4()), "language": "hi"},
                files={"audio": ("borrower.wav", b"sample audio bytes", "audio/wav")},
                headers=agent_headers,
            )

        assert response.status_code == 200
        assert response.json()["transcript_status"] == "PENDING"
        note_id = response.json()["note_id"]

        with patch.object(
            speech_sentiment,
            "transcribe_and_analyze_note",
            new=AsyncMock(return_value={
                "transcript": "I can pay on Friday.",
                "sentiment": "COOPERATIVE",
                "reason_category": "WILLING_TO_PAY",
                "confidence": 0.9,
            }),
        ):
            async with inc_b_env["SessionLocal"]() as db:
                worker_result = await process_voice_note_transcription(
                    db, {"note_id": note_id, "tenant_id": inc_b_env["tenant_id"]}
                )
        assert worker_result["status"] == "TRANSCRIBED_PENDING_REVIEW"

        approval = await client.patch(
            f"/api/v1/notes/{note_id}/approve",
            json={"transcript": "Confirmed: I can pay on Friday."},
            headers=agent_headers,
        )
        assert approval.status_code == 200
        assert approval.json()["status"] == "APPROVED"
        async with inc_b_env["SessionLocal"]() as db:
            note = (
                await db.execute(select(BorrowerNote).where(BorrowerNote.id == note_id))
            ).scalar_one()
            assert note.transcript_status == "APPROVED"
            assert note.sentiment_label == "COOPERATIVE"
            assert note.transcript == "Confirmed: I can pay on Friday."


@pytest.mark.asyncio
async def test_expired_ptp_reconciliation_and_parent_preserving_reschedule(inc_b_env):
    async with inc_b_env["SessionLocal"]() as db:
        loan = (
            await db.execute(select(LoanAccount).where(LoanAccount.id == inc_b_env["loan_id"]))
        ).scalar_one()
        loan.overdue_amount = Decimal("0.00")
        expired_ptp = PromiseToPay(
            tenant_id=inc_b_env["tenant_id"],
            case_id=inc_b_env["case_id"],
            created_by=inc_b_env["agent_id"],
            promised_amount=Decimal("1000.00"),
            promised_date=date.today() - timedelta(days=1),
            state="ACTIVE",
        )
        db.add(expired_ptp)
        await db.commit()
        expired_ptp_id = expired_ptp.id

        escalated = await process_expired_ptps(db, inc_b_env["tenant_id"])
        assert escalated == 0
        expired_ptp = (
            await db.execute(select(PromiseToPay).where(PromiseToPay.id == expired_ptp_id))
        ).scalar_one()
        assert expired_ptp.state == "FULFILLED"

        loan.overdue_amount = Decimal("1000.00")
        pending_ptp = PromiseToPay(
            tenant_id=inc_b_env["tenant_id"],
            case_id=inc_b_env["case_id"],
            created_by=inc_b_env["agent_id"],
            promised_amount=Decimal("500.00"),
            promised_date=date.today() - timedelta(days=1),
            state="ACTIVE",
        )
        db.add(pending_ptp)
        db.add(Payment(
            tenant_id=inc_b_env["tenant_id"],
            case_id=inc_b_env["case_id"],
            amount=Decimal("500.00"),
            mode="RAZORPAY_LINK",
            status="INTENT_CREATED",
            gateway_ref="incb-pending-intent",
        ))
        await db.commit()
        pending_ptp_id = pending_ptp.id

        escalated = await process_expired_ptps(db, inc_b_env["tenant_id"])
        assert escalated == 0
        pending_ptp = (
            await db.execute(select(PromiseToPay).where(PromiseToPay.id == pending_ptp_id))
        ).scalar_one()
        assert pending_ptp.state == "ACTIVE"

        parent_ptp = PromiseToPay(
            tenant_id=inc_b_env["tenant_id"],
            case_id=inc_b_env["case_id"],
            created_by=inc_b_env["agent_id"],
            promised_amount=Decimal("500.00"),
            promised_date=date.today() + timedelta(days=2),
            state="ACTIVE",
        )
        db.add(parent_ptp)
        await db.commit()
        parent_ptp_id = parent_ptp.id

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        agent_headers = {"Authorization": f"Bearer {await _token(client, 'agent@incb.in')}"}
        response = await client.post(
            f"/api/v1/ptp/{parent_ptp_id}/reschedule",
            json={"promised_date": (date.today() + timedelta(days=7)).isoformat()},
            headers=agent_headers,
        )
        assert response.status_code == 200
        child_id = response.json()["ptp_id"]

    async with inc_b_env["SessionLocal"]() as db:
        parent = (
            await db.execute(select(PromiseToPay).where(PromiseToPay.id == parent_ptp_id))
        ).scalar_one()
        child = (
            await db.execute(select(PromiseToPay).where(PromiseToPay.id == child_id))
        ).scalar_one()
        assert parent.state == "RESCHEDULED"
        assert child.parent_ptp_id == parent.id
        assert child.state == "ACTIVE"
        assert child.promised_amount == parent.promised_amount


@pytest.mark.asyncio
async def test_manager_can_acknowledge_sos_alert(inc_b_env):
    async with inc_b_env["SessionLocal"]() as db:
        visit = VisitLog(
            tenant_id=inc_b_env["tenant_id"],
            case_id=inc_b_env["case_id"],
            agent_id=inc_b_env["agent_id"],
            client_event_id=str(uuid.uuid4()),
            gps_status="UNVERIFIED",
            outcome="SAFETY_SOS_EMERGENCY",
            is_sos_triggered=True,
        )
        db.add(visit)
        await db.commit()
        visit_id = visit.id

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        manager_headers = {"Authorization": f"Bearer {await _token(client, 'l2@incb.in')}"}
        response = await client.post(
            f"/api/v1/sos/{visit_id}/acknowledge", headers=manager_headers
        )
        assert response.status_code == 200
        assert response.json()["status"] == "ACKNOWLEDGED"

    async with inc_b_env["SessionLocal"]() as db:
        visit = (
            await db.execute(select(VisitLog).where(VisitLog.id == visit_id))
        ).scalar_one()
        assert visit.sos_acknowledged_by == inc_b_env["l2_id"]
        assert visit.sos_acknowledged_at is not None


@pytest.mark.asyncio
async def test_sentiment_cohorts_suppress_small_distinct_borrower_groups(inc_b_env):
    async with inc_b_env["SessionLocal"]() as db:
        for index in range(3):
            borrower = Borrower(
                tenant_id=inc_b_env["tenant_id"],
                external_borrower_ref=f"BRW-SMALL-{index}",
                full_name=f"Small Cohort Borrower {index}",
                phone=f"98201112{index:02d}",
                pin_code="400050",
                branch_code="MUM",
                city="Smallville",
                state="Maharashtra",
            )
            db.add(borrower)
            await db.flush()
            loan = LoanAccount(
                tenant_id=inc_b_env["tenant_id"],
                borrower_id=borrower.id,
                lender_loan_ref=f"LN-SMALL-{index}",
                emi_amount=Decimal("1000.00"),
                overdue_amount=Decimal("1000.00"),
                due_date=date.today() - timedelta(days=10),
                dpd=10,
                missed_emi_count=1,
            )
            db.add(loan)
            await db.flush()
            case = RecoveryCase(
                tenant_id=inc_b_env["tenant_id"],
                loan_id=loan.id,
                state="IN_PROGRESS",
            )
            db.add(case)
            await db.flush()
            for note_index in range(2):
                db.add(BorrowerNote(
                    tenant_id=inc_b_env["tenant_id"],
                    case_id=case.id,
                    author_id=inc_b_env["agent_id"],
                    client_event_id=str(uuid.uuid4()),
                    language="en",
                    raw_text="Borrower note for the cohort.",
                    transcript="Borrower note for the cohort.",
                    transcript_status="APPROVED",
                    sentiment_label="COOPERATIVE",
                    reason_category="WILLING_TO_PAY",
                    sentiment_confidence=0.9,
                ))
        await db.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Authorization": f"Bearer {await _token(client, 'l1@incb.in')}"}
        response = await client.get("/api/v1/dashboards/sentiment-cohorts", headers=headers)
        assert response.status_code == 200
        suppressed = [
            cohort for cohort in response.json()["cohorts"]
            if cohort["city"] == "Smallville"
        ]
        assert suppressed == [{
            "state": "Maharashtra",
            "city": "Smallville",
            "status": "SUPPRESSED_SMALL_COHORT",
            "min_k_threshold": 5,
        }]

        learning = await client.get("/api/v1/dashboards/learning-loop", headers=headers)
        assert learning.status_code == 200
        assert {band["risk_band"] for band in learning.json()["bands"]} == {
            "HIGH", "MEDIUM", "LOW"
        }
