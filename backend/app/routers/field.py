import os
import uuid
from datetime import date, datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.tenant import User
from app.models.case import RecoveryCase
from app.models.field import VisitLog, BorrowerNote, PromiseToPay
from app.intelligence.stt_service import transcribe_audio_file
from app.intelligence.sentiment import analyze_borrower_statement
from app.services.audit_logger import log_audit_event

router = APIRouter(tags=["Field Execution & Sync"])
UPLOAD_DIR = "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

class VisitCreate(BaseModel):
    client_event_id: str
    latitude: float | None = None
    longitude: float | None = None
    accuracy_meters: float | None = None
    is_mock_location: bool = False
    outcome: str  # MET_BORROWER, DOOR_LOCKED, REFUSED_TO_PAY, DISPUTE_RAISED, HARDSHIP_REPORTED
    is_sos_triggered: bool = False

class NoteCreate(BaseModel):
    client_event_id: str
    language: str = "hi"
    raw_text: str

class PTPCreate(BaseModel):
    promised_amount: float
    promised_date: date

class OfflineSyncBatch(BaseModel):
    events: list[dict]

@router.post("/cases/{case_id}/visits")
async def record_visit(
    case_id: str,
    body: VisitCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    # Idempotency check
    existing = (await db.execute(
        select(VisitLog).where(VisitLog.client_event_id == body.client_event_id)
    )).scalar_one_or_none()
    if existing:
        return {"status": "already_synced", "visit_id": existing.id}

    case = (await db.execute(
        select(RecoveryCase).where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )).scalar_one_or_none()
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")

    # Determine GPS verification state without fabricating coordinates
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
        client_event_id=body.client_event_id,
        latitude=body.latitude,
        longitude=body.longitude,
        accuracy_meters=body.accuracy_meters,
        gps_status=gps_status,
        outcome=body.outcome,
        is_sos_triggered=body.is_sos_triggered
    )
    db.add(visit)

    # Route disputes or hardships to human review immediately
    if body.outcome == "DISPUTE_RAISED":
        case.state = "DISPUTED"
        case.recommended_channel = "HUMAN_REVIEW_HOLD"
    elif body.outcome == "HARDSHIP_REPORTED":
        case.state = "HARDSHIP"
        case.recommended_channel = "HUMAN_REVIEW_HOLD"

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
    existing = (await db.execute(
        select(BorrowerNote).where(BorrowerNote.client_event_id == body.client_event_id)
    )).scalar_one_or_none()
    if existing:
        return {"status": "already_synced", "note_id": existing.id}

    sentiment = await analyze_borrower_statement(body.raw_text)
    note = BorrowerNote(
        tenant_id=current_user.tenant_id,
        case_id=case_id,
        author_id=current_user.id,
        client_event_id=body.client_event_id,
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
        db, current_user.tenant_id, current_user.id, "BORROWER_NOTE_CAPTURED", "RecoveryCase", case_id,
        {"sentiment": sentiment["sentiment_label"], "reason": sentiment["reason_category"], "coercion_flag": sentiment["has_coercion_or_abuse"]}
    )
    await db.commit()
    return {"status": "saved", "note_id": note.id, "intelligence": sentiment}

@router.post("/cases/{case_id}/voice-notes")
async def upload_voice_note(
    case_id: str,
    client_event_id: str = Form(...),
    language: str = Form("hi-IN"),
    audio: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    file_ext = os.path.splitext(audio.filename or "note.webm")[1] or ".webm"
    saved_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4()}{file_ext}")
    with open(saved_path, "wb") as f:
        f.write(await audio.read())

    stt_res = await transcribe_audio_file(saved_path, language)
    sentiment = await analyze_borrower_statement(stt_res.get("transcript") or "")

    note = BorrowerNote(
        tenant_id=current_user.tenant_id,
        case_id=case_id,
        author_id=current_user.id,
        client_event_id=client_event_id,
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
        db, current_user.tenant_id, current_user.id, "VOICE_NOTE_TRANSCRIBED", "RecoveryCase", case_id,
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
    case = (await db.execute(
        select(RecoveryCase).where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )).scalar_one_or_none()
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")

    ptp = PromiseToPay(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        created_by=current_user.id,
        promised_amount=body.promised_amount,
        promised_date=body.promised_date,
        state="ACTIVE"
    )
    db.add(ptp)
    case.state = "PTP_ACTIVE"
    case.version += 1

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "PTP_CREATED", "RecoveryCase", case.id,
        {"amount": body.promised_amount, "promised_date": body.promised_date.isoformat()}
    )
    await db.commit()
    return {"status": "created", "ptp_id": ptp.id, "case_state": case.state}

@router.post("/sync/events")
async def sync_offline_events(
    batch: OfflineSyncBatch,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Idempotent batch synchronization for offline PWA actions."""
    results = []
    for ev in batch.events:
        ev_type = ev.get("type")
        case_id = ev.get("case_id")
        client_event_id = ev.get("client_event_id")
        expected_version = ev.get("expected_version")

        case = (await db.execute(
            select(RecoveryCase).where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
        )).scalar_one_or_none()
        if not case:
            results.append({"client_event_id": client_event_id, "status": "ERROR_CASE_NOT_FOUND"})
            continue

        # Detect concurrent manager modification conflict
        if expected_version and case.version > expected_version:
            results.append({
                "client_event_id": client_event_id,
                "status": "CONFLICT_VERSION_MISMATCH",
                "server_version": case.version,
                "server_state": case.state
            })
            continue

        if ev_type == "VISIT":
            exists = (await db.execute(select(VisitLog).where(VisitLog.client_event_id == client_event_id))).scalar_one_or_none()
            if exists:
                results.append({"client_event_id": client_event_id, "status": "DEDUPLICATED"})
                continue
            db.add(VisitLog(
                tenant_id=current_user.tenant_id,
                case_id=case.id,
                agent_id=current_user.id,
                client_event_id=client_event_id,
                latitude=ev.get("latitude"),
                longitude=ev.get("longitude"),
                accuracy_meters=ev.get("accuracy_meters"),
                gps_status=ev.get("gps_status", "UNVERIFIED"),
                outcome=ev.get("outcome", "MET_BORROWER")
            ))
            case.version += 1
            results.append({"client_event_id": client_event_id, "status": "SYNCED"})

        elif ev_type == "NOTE":
            exists = (await db.execute(select(BorrowerNote).where(BorrowerNote.client_event_id == client_event_id))).scalar_one_or_none()
            if exists:
                results.append({"client_event_id": client_event_id, "status": "DEDUPLICATED"})
                continue
            sentiment = await analyze_borrower_statement(ev.get("raw_text", ""))
            db.add(BorrowerNote(
                tenant_id=current_user.tenant_id,
                case_id=case.id,
                author_id=current_user.id,
                client_event_id=client_event_id,
                language=ev.get("language", "hi"),
                raw_text=ev.get("raw_text"),
                transcript=ev.get("raw_text"),
                transcript_status="APPROVED",
                sentiment_label=sentiment["sentiment_label"],
                reason_category=sentiment["reason_category"],
                sentiment_confidence=sentiment["confidence"]
            ))
            results.append({"client_event_id": client_event_id, "status": "SYNCED"})

    await db.commit()
    return {"synced_count": len(results), "results": results}