import os
import uuid
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.database import get_db
from app.core.security import get_current_user
from app.core.permissions import authorize_case_access
from app.models.tenant import User
from app.models.field import VisitLog, BorrowerNote, PromiseToPay
from app.schemas.field import VisitCreate, NoteCreate, PTPCreate, OfflineSyncBatch, OfflineVisitEvent, OfflineNoteEvent
from app.intelligence.stt_service import transcribe_audio_file
from app.intelligence.sentiment import analyze_borrower_statement
from app.services.audit_logger import log_audit_event
from app.services.state_machine import transition_case_state

router = APIRouter(tags=["Field Execution & Sync"])
UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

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

    file_ext = os.path.splitext(audio.filename or "note.webm")[1] or ".webm"
    if file_ext.lower() not in {".webm", ".wav", ".mp3", ".ogg", ".m4a"}:
        raise HTTPException(status_code=400, detail="Unsupported audio format.")

    saved_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4()}{file_ext}")
    with open(saved_path, "wb") as f:
        f.write(await audio.read())

    stt_res = await transcribe_audio_file(saved_path, language)
    sentiment = await analyze_borrower_statement(stt_res.get("transcript") or "")

    note = BorrowerNote(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        author_id=current_user.id,
        client_event_id=str(client_event_id),
        language=language,
        audio_path=saved_path,
        transcript=stt_res.get("transcript"),
        transcript_status=stt_res["status"],
        sentiment_label=sentiment["sentiment_label"],
        reason_category=sentiment["reason_category"],
        sentiment_confidence=sentiment["confidence"]
    )
    db.add(note)
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "VOICE_NOTE_TRANSCRIBED", "RecoveryCase", case.id,
        {"stt_status": stt_res["status"], "sentiment": sentiment["sentiment_label"]}
    )
    await db.commit()
    return {
        "note_id": note.id,
        "transcript_status": note.transcript_status,
        "transcript": note.transcript,
        "intelligence": sentiment
    }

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