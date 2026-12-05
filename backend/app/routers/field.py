import os
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.permissions import authorize_case_access
from app.models.tenant import User
from app.models.field import VisitLog, BorrowerNote, PromiseToPay
from app.models.case import RecoveryCase
from app.schemas.field import VisitCreate, NoteCreate, PTPCreate, OfflineSyncBatch, OfflineVisitEvent, OfflineNoteEvent
from app.intelligence.sentiment import analyze_borrower_statement
from app.services.audit_logger import log_audit_event
from app.services.state_machine import transition_case_state
from app.workers.queue import enqueue_background_task
from app.workers.tasks import process_voice_note_transcription

router = APIRouter(tags=["Field Execution & Sync"])
UPLOAD_DIR = "uploads"
MAX_VOICE_NOTE_BYTES = 15 * 1024 * 1024
ALLOWED_VOICE_NOTE_EXTENSIONS = {".wav", ".mp3", ".webm", ".ogg", ".m4a"}
os.makedirs(UPLOAD_DIR, exist_ok=True)


class TranscriptApprovalRequest(BaseModel):
    transcript: str = Field(min_length=1, max_length=10000)


class PTPRescheduleRequest(BaseModel):
    promised_date: date
    promised_amount: Decimal | None = Field(
        default=None, gt=Decimal("0.00"), max_digits=14, decimal_places=2
    )


@router.post("/cases/{case_id}/visits")
async def record_visit(
    case_id: str,
    body: VisitCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, _, _ = await authorize_case_access(db, case_id, current_user, require_write=True, lock_row=True)

    event_id_str = str(body.client_event_id)
    existing = (await db.execute(
        select(VisitLog).where(VisitLog.client_event_id == event_id_str)
    )).scalar_one_or_none()
    if existing:
        return {"status": "already_synced", "visit_id": existing.id}

    if body.is_mock_location:
        gps_status = "MOCK_FLAGGED"
    elif body.latitude is None or body.longitude is None:
        gps_status = "UNVERIFIED"
    elif (body.accuracy_meters or 999) <= 50:
        gps_status = "VERIFIED"
    else:
        gps_status = "APPROXIMATE"

    visit = VisitLog(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        agent_id=current_user.id,
        client_event_id=event_id_str,
        latitude=body.latitude,
        longitude=body.longitude,
        accuracy_meters=body.accuracy_meters,
        gps_status=gps_status,
        outcome=body.outcome,
        is_sos_triggered=body.is_sos_triggered
    )
    db.add(visit)

    version_before = case.version
    if body.outcome == "DISPUTE_RAISED":
        await transition_case_state(
            db, case, "DISPUTED", actor_id=current_user.id,
            reason="DISPUTE_RAISED", source="FIELD"
        )
        case.recommended_channel = "HUMAN_REVIEW_HOLD"
    elif body.outcome == "HARDSHIP_REPORTED":
        await transition_case_state(
            db, case, "HARDSHIP", actor_id=current_user.id,
            reason="HARDSHIP_REPORTED", source="FIELD"
        )
        case.recommended_channel = "HUMAN_REVIEW_HOLD"
    elif case.state in {"NEW", "SCORED", "ALLOCATED", "ASSIGNED", "FIELD_ASSIGNED"}:
        await transition_case_state(
            db, case, "IN_PROGRESS", actor_id=current_user.id,
            reason="FIELD_VISIT_RECORDED", source="FIELD"
        )

    if case.version == version_before:
        case.version += 1
    action_name = "AGENT_SAFETY_SOS_ALERT" if body.is_sos_triggered else "FIELD_VISIT_LOGGED"
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, action_name, "RecoveryCase", case.id,
        {"gps_status": gps_status, "outcome": body.outcome, "sos": body.is_sos_triggered}
    )
    await db.commit()
    return {"status": "recorded", "visit_id": visit.id, "gps_status": gps_status, "case_state": case.state}

@router.post("/cases/{case_id}/notes")
async def add_text_note(
    case_id: str,
    body: NoteCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, _, _ = await authorize_case_access(db, case_id, current_user, require_write=True)

    event_id_str = str(body.client_event_id)
    existing = (await db.execute(
        select(BorrowerNote).where(BorrowerNote.client_event_id == event_id_str)
    )).scalar_one_or_none()
    if existing:
        return {"status": "already_synced", "note_id": existing.id}

    sentiment = await analyze_borrower_statement(body.raw_text)
    note = BorrowerNote(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        author_id=current_user.id,
        client_event_id=event_id_str,
        language=body.language,
        raw_text=body.raw_text,
        transcript=body.raw_text,
        transcript_status="APPROVED",
        sentiment_label=sentiment["sentiment_label"],
        reason_category=sentiment["reason_category"],
        sentiment_confidence=sentiment["confidence"]
    )
    db.add(note)
    await db.flush()
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "BORROWER_NOTE_CAPTURED", "RecoveryCase", case.id,
        {"sentiment": sentiment["sentiment_label"], "reason": sentiment["reason_category"], "coercion_flag": sentiment["has_coercion_or_abuse"]}
    )
    await db.commit()
    return {"status": "saved", "note_id": note.id, "intelligence": sentiment}

@router.post("/cases/{case_id}/voice-notes")
async def upload_voice_note(
    case_id: str,
    client_event_id: uuid.UUID = Form(...),
    language: str = Form("hi-IN"),
    audio: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, _, _ = await authorize_case_access(db, case_id, current_user, require_write=True)

    event_id_str = str(client_event_id)
    existing = (
        await db.execute(select(BorrowerNote).where(BorrowerNote.client_event_id == event_id_str))
    ).scalar_one_or_none()
    if existing:
        return {
            "note_id": existing.id,
            "transcript_status": existing.transcript_status,
            "transcript": existing.transcript,
        }

    file_ext = os.path.splitext(audio.filename or "note.webm")[1] or ".webm"
    file_ext = file_ext.lower()
    if file_ext not in ALLOWED_VOICE_NOTE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Unsupported audio format.")

    audio_bytes = await audio.read(MAX_VOICE_NOTE_BYTES + 1)
    if len(audio_bytes) > MAX_VOICE_NOTE_BYTES:
        raise HTTPException(status_code=413, detail="Voice note exceeds the 15 MB size limit.")

    saved_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4()}{file_ext}")
    with open(saved_path, "wb") as f:
        f.write(audio_bytes)

    note = BorrowerNote(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        author_id=current_user.id,
        client_event_id=event_id_str,
        language=language,
        audio_path=saved_path,
        transcript_status="PENDING",
        sentiment_label="UNCERTAIN",
    )
    db.add(note)
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "VOICE_NOTE_UPLOADED", "RecoveryCase", case.id,
        {"note_id": note.id, "transcript_status": note.transcript_status}
    )
    await db.commit()
    payload = {"note_id": note.id, "tenant_id": current_user.tenant_id}
    job_id = await enqueue_background_task("TRANSCRIBE_VOICE_NOTE", payload)
    if job_id.startswith("dev_unqueued_"):
        await process_voice_note_transcription(db, payload)

    return {
        "note_id": note.id,
        "transcript_status": "PENDING",
        "job_id": job_id,
    }


@router.patch("/notes/{note_id}/approve")
async def approve_voice_note_transcript(
    note_id: str,
    body: TranscriptApprovalRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role not in {"AGENT", "L2_MANAGER", "L1_MANAGER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Role is not authorized to approve transcripts.")

    note = (
        await db.execute(
            select(BorrowerNote)
            .where(BorrowerNote.id == note_id, BorrowerNote.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not note:
        raise HTTPException(status_code=404, detail="Voice note not found.")

    await authorize_case_access(db, note.case_id, current_user, require_write=True)
    if note.transcript_status == "APPROVED":
        return {"status": "ALREADY_APPROVED", "note_id": note.id}

    transcript = body.transcript.strip()
    if not transcript:
        raise HTTPException(status_code=400, detail="Transcript cannot be blank.")

    note.transcript = transcript
    note.transcript_status = "APPROVED"
    await log_audit_event(
        db,
        current_user.tenant_id,
        current_user.id,
        "VOICE_NOTE_TRANSCRIPT_APPROVED",
        "BorrowerNote",
        note.id,
        {"case_id": note.case_id},
    )
    await db.commit()
    return {"status": "APPROVED", "note_id": note.id, "transcript": note.transcript}

@router.post("/cases/{case_id}/ptp")
async def create_ptp(
    case_id: str,
    body: PTPCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, _, _ = await authorize_case_access(db, case_id, current_user, require_write=True, lock_row=True)

    ptp = PromiseToPay(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        created_by=current_user.id,
        promised_amount=body.promised_amount,
        promised_date=body.promised_date,
        state="ACTIVE"
    )
    db.add(ptp)
    await transition_case_state(
        db, case, "PTP_ACTIVE", actor_id=current_user.id,
        reason="PTP_CREATED", source="FIELD"
    )

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "PTP_CREATED", "RecoveryCase", case.id,
        {"amount": str(body.promised_amount), "promised_date": body.promised_date.isoformat()}
    )
    await db.commit()
    return {"status": "created", "ptp_id": ptp.id, "case_state": case.state}


@router.post("/ptp/{ptp_id}/reschedule")
async def reschedule_ptp(
    ptp_id: str,
    body: PTPRescheduleRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    original = (
        await db.execute(
            select(PromiseToPay)
            .where(
                PromiseToPay.id == ptp_id,
                PromiseToPay.tenant_id == current_user.tenant_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not original:
        raise HTTPException(status_code=404, detail="Promise to pay not found.")
    if original.state != "ACTIVE":
        raise HTTPException(status_code=409, detail="Only an active promise can be rescheduled.")
    if body.promised_date <= date.today():
        raise HTTPException(status_code=400, detail="Rescheduled promise date must be in the future.")

    case, _, _ = await authorize_case_access(
        db, original.case_id, current_user, require_write=True, lock_row=True
    )
    original.state = "RESCHEDULED"
    child = PromiseToPay(
        tenant_id=original.tenant_id,
        case_id=original.case_id,
        created_by=current_user.id,
        promised_amount=body.promised_amount or original.promised_amount,
        promised_date=body.promised_date,
        state="ACTIVE",
        parent_ptp_id=original.id,
    )
    db.add(child)
    await db.flush()
    await log_audit_event(
        db,
        current_user.tenant_id,
        current_user.id,
        "PTP_RESCHEDULED",
        "PromiseToPay",
        original.id,
        {
            "case_id": case.id,
            "child_ptp_id": child.id,
            "promised_amount": str(child.promised_amount),
            "promised_date": child.promised_date.isoformat(),
        },
    )
    await db.commit()
    return {
        "status": "RESCHEDULED",
        "parent_ptp_id": original.id,
        "ptp_id": child.id,
        "promised_date": child.promised_date.isoformat(),
    }


@router.post("/sos/{visit_id}/acknowledge")
async def acknowledge_sos_alert(
    visit_id: str,
    current_user: User = Depends(
        require_roles(["L2_MANAGER", "L1_MANAGER", "ADMIN"])
    ),
    db: AsyncSession = Depends(get_db),
):
    visit = (
        await db.execute(
            select(VisitLog)
            .where(
                VisitLog.id == visit_id,
                VisitLog.tenant_id == current_user.tenant_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not visit:
        raise HTTPException(status_code=404, detail="Visit not found.")
    if not visit.is_sos_triggered:
        raise HTTPException(status_code=400, detail="Visit has no SOS alert to acknowledge.")

    await authorize_case_access(db, visit.case_id, current_user, require_write=False)
    if visit.sos_acknowledged_at:
        return {
            "status": "ALREADY_ACKNOWLEDGED",
            "visit_id": visit.id,
            "acknowledged_at": visit.sos_acknowledged_at.isoformat(),
        }

    visit.sos_acknowledged_by = current_user.id
    visit.sos_acknowledged_at = datetime.now(timezone.utc)
    await log_audit_event(
        db,
        current_user.tenant_id,
        current_user.id,
        "AGENT_SAFETY_SOS_ACKNOWLEDGED",
        "VisitLog",
        visit.id,
        {"case_id": visit.case_id, "agent_id": visit.agent_id},
    )
    await db.commit()
    return {
        "status": "ACKNOWLEDGED",
        "visit_id": visit.id,
        "acknowledged_at": visit.sos_acknowledged_at.isoformat(),
    }

@router.post("/sync/events")
async def sync_offline_events(
    batch: OfflineSyncBatch,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Typed, assignment-authorized, idempotent offline event synchronization."""
    results = []
    for ev in batch.events:
        event_id_str = str(ev.client_event_id)
        try:
            case, _, _ = await authorize_case_access(db, ev.case_id, current_user, require_write=True, lock_row=True)
        except HTTPException as exc:
            results.append({"client_event_id": event_id_str, "status": f"DENIED_{exc.status_code}"})
            continue

        if ev.expected_version and case.version > ev.expected_version:
            results.append({
                "client_event_id": event_id_str,
                "status": "CONFLICT_VERSION_MISMATCH",
                "server_version": case.version,
                "server_state": case.state
            })
            continue

        if isinstance(ev, OfflineVisitEvent):
            exists = (await db.execute(select(VisitLog).where(VisitLog.client_event_id == event_id_str))).scalar_one_or_none()
            if exists:
                results.append({"client_event_id": event_id_str, "status": "DEDUPLICATED"})
                continue

            if ev.is_mock_location:
                gps_status = "MOCK_FLAGGED"
            elif ev.latitude is None or ev.longitude is None:
                gps_status = "UNVERIFIED"
            elif (ev.accuracy_meters or 999) <= 50:
                gps_status = "VERIFIED"
            else:
                gps_status = "APPROXIMATE"

            db.add(VisitLog(
                tenant_id=current_user.tenant_id,
                case_id=case.id,
                agent_id=current_user.id,
                client_event_id=event_id_str,
                latitude=ev.latitude,
                longitude=ev.longitude,
                accuracy_meters=ev.accuracy_meters,
                gps_status=gps_status,
                outcome=ev.outcome
            ))
            case.version += 1
            await log_audit_event(
                db, current_user.tenant_id, current_user.id, "OFFLINE_VISIT_SYNCED", "RecoveryCase", case.id,
                {"client_event_id": event_id_str, "gps_status": gps_status}
            )
            results.append({"client_event_id": event_id_str, "status": "SYNCED"})

        elif isinstance(ev, OfflineNoteEvent):
            exists = (await db.execute(select(BorrowerNote).where(BorrowerNote.client_event_id == event_id_str))).scalar_one_or_none()
            if exists:
                results.append({"client_event_id": event_id_str, "status": "DEDUPLICATED"})
                continue

            sentiment = await analyze_borrower_statement(ev.raw_text)
            db.add(BorrowerNote(
                tenant_id=current_user.tenant_id,
                case_id=case.id,
                author_id=current_user.id,
                client_event_id=event_id_str,
                language=ev.language,
                raw_text=ev.raw_text,
                transcript=ev.raw_text,
                transcript_status="APPROVED",
                sentiment_label=sentiment["sentiment_label"],
                reason_category=sentiment["reason_category"],
                sentiment_confidence=sentiment["confidence"]
            ))
            await log_audit_event(
                db, current_user.tenant_id, current_user.id, "OFFLINE_NOTE_SYNCED", "RecoveryCase", case.id,
                {"client_event_id": event_id_str, "sentiment": sentiment["sentiment_label"]}
            )
            results.append({"client_event_id": event_id_str, "status": "SYNCED"})

    await db.commit()
    return {"synced_count": len(results), "results": results}