from datetime import date, datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from app.core.database import get_db
from app.core.security import get_current_user, require_roles
from app.core.permissions import authorize_case_access
from app.models.tenant import User
from app.models.agency import RecoveryAgency, AgentCertification
from app.models.grievance import GrievanceTicket
from app.services.state_machine import transition_case_state
from app.services.audit_logger import log_audit_event
from app.services.audit_verifier import verify_tenant_audit_chain

router = APIRouter(tags=["Governance, Compliance & Audit"])

class AgencyCreateRequest(BaseModel):
    agency_name: str = Field(min_length=2, max_length=160)
    registration_number: str = Field(min_length=3, max_length=80)
    institution_category: Literal["BANK", "NBFC", "ARC"] = "NBFC"
    authorized_until: date

class AgentCertUpsertRequest(BaseModel):
    user_id: str
    agency_id: str | None = None
    dra_certificate_number: str = Field(min_length=3, max_length=80)
    certified_until: date
    police_verification_cleared: bool = True
    code_of_conduct_accepted: bool = True

class GrievanceCreateRequest(BaseModel):
    case_id: str
    category: Literal[
        "HARASSMENT_OR_COERCION",
        "QUIET_HOUR_VIOLATION",
        "WRONG_BALANCE",
        "UNAUTHORIZED_CONTACT",
    ]
    description: str = Field(min_length=5, max_length=2000)

class GrievanceResolveRequest(BaseModel):
    action: Literal["ESCALATE", "RESOLVE"]
    resolution_notes: str = Field(min_length=5, max_length=2000)

class GrievanceReleaseRequest(BaseModel):
    resume_state: Literal["IN_PROGRESS", "FIELD_ASSIGNED"] = "IN_PROGRESS"
    release_notes: str = Field(min_length=5, max_length=2000)

@router.post("/governance/agencies")
async def register_recovery_agency(
    body: AgencyCreateRequest,
    current_user: User = Depends(require_roles(["L1_MANAGER", "ADMIN"])),
    db: AsyncSession = Depends(get_db)
):
    agency = RecoveryAgency(
        tenant_id=current_user.tenant_id,
        agency_name=body.agency_name,
        registration_number=body.registration_number,
        institution_category=body.institution_category,
        authorized_until=body.authorized_until,
    )
    db.add(agency)
    await db.flush()
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "RECOVERY_AGENCY_REGISTERED", "RecoveryAgency", agency.id,
        {"agency_name": body.agency_name, "category": body.institution_category}
    )
    await db.commit()
    return {"agency_id": agency.id, "status": agency.authorization_status}

@router.post("/governance/certifications")
async def upsert_agent_certification(
    body: AgentCertUpsertRequest,
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "ADMIN"])), 
    db: AsyncSession = Depends(get_db)
):
    agent = (
        await db.execute(select(User).where(User.id == body.user_id, User.tenant_id == current_user.tenant_id))
    ).scalar_one_or_none()
    if not agent or agent.role != "AGENT":
        raise HTTPException(status_code=404, detail="Target field agent not found in tenant.")

    existing = (
        await db.execute(select(AgentCertification).where(AgentCertification.user_id == agent.id))
    ).scalar_one_or_none()

    if existing:
        existing.agency_id = body.agency_id
        existing.dra_certificate_number = body.dra_certificate_number
        existing.certified_until = body.certified_until
        existing.police_verification_cleared = body.police_verification_cleared
        existing.code_of_conduct_accepted = body.code_of_conduct_accepted
        existing.updated_at = datetime.now(timezone.utc)
        cert = existing
    else:
        cert = AgentCertification(
            tenant_id=current_user.tenant_id,
            user_id=agent.id,
            agency_id=body.agency_id,
            dra_certificate_number=body.dra_certificate_number,
            certified_until=body.certified_until,
            police_verification_cleared=body.police_verification_cleared,
            code_of_conduct_accepted=body.code_of_conduct_accepted,
        )
        db.add(cert)

    await db.flush()
    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "AGENT_CERTIFICATION_UPDATED", "AgentCertification", cert.id,
        {"agent_id": agent.id, "dra_cert": body.dra_certificate_number, "valid_until": body.certified_until.isoformat()}
    )
    await db.commit()
    return {"certification_id": cert.id, "user_id": agent.id, "certified_until": cert.certified_until.isoformat()}

@router.get("/governance/agents/{user_id}/eligibility")
async def check_agent_regulatory_eligibility(
    user_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    cert = (
        await db.execute(
            select(AgentCertification).where(
                AgentCertification.tenant_id == current_user.tenant_id,
                AgentCertification.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if not cert:
        return {"eligible": False, "reason": "MISSING_DRA_CERTIFICATION"}
    if cert.certified_until < date.today():
        return {"eligible": False, "reason": "DRA_CERTIFICATION_EXPIRED"}
    if not cert.police_verification_cleared:
        return {"eligible": False, "reason": "POLICE_VERIFICATION_PENDING"}
    if not cert.code_of_conduct_accepted:
        return {"eligible": False, "reason": "CODE_OF_CONDUCT_UNACCEPTED"}
    return {"eligible": True, "dra_certificate_number": cert.dra_certificate_number}

@router.post("/grievances")
async def log_borrower_grievance(
    body: GrievanceCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    case, _, borrower = await authorize_case_access(db, body.case_id, current_user, require_write=True, lock_row=True)

    ticket = GrievanceTicket(
        tenant_id=current_user.tenant_id,
        case_id=case.id,
        borrower_id=borrower.id,
        category=body.category,
        description=body.description,
        status="OPEN",
        escalation_level=1,
        sla_due_date=date.today() + timedelta(days=7),
    )
    db.add(ticket)
    await db.flush()

    # Immediately place case on HUMAN_REVIEW hold so automated outreach pauses
    if case.state not in {"RESOLVED", "CLOSED_EXTERNAL_LMS", "HUMAN_REVIEW"}:
        await transition_case_state(
            db, case, "HUMAN_REVIEW", actor_id=current_user.id, reason=f"GRIEVANCE_OPENED:{body.category}", source="GOVERNANCE"
        )
        case.recommended_channel = "HUMAN_REVIEW_HOLD"

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "GRIEVANCE_TICKET_OPENED", "GrievanceTicket", ticket.id,
        {"case_id": case.id, "category": body.category}
    )
    await db.commit()
    return {
        "ticket_id": ticket.id,
        "status": ticket.status,
        "case_state": case.state,
        "sla_due_date": ticket.sla_due_date.isoformat(),
    }

@router.get("/grievances")
async def list_grievances(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    rows = (
        await db.execute(
            select(GrievanceTicket)
            .where(GrievanceTicket.tenant_id == current_user.tenant_id)
            .order_by(desc(GrievanceTicket.created_at))
        )
    ).scalars().all()
    return [
        {
            "id": g.id,
            "case_id": g.case_id,
            "category": g.category,
            "status": g.status,
            "escalation_level": g.escalation_level,
            "sla_due_date": g.sla_due_date.isoformat(),
            "created_at": g.created_at.isoformat(),
        }
        for g in rows
    ]

@router.post("/grievances/{ticket_id}/resolve")
async def resolve_or_escalate_grievance(
    ticket_id: str,
    body: GrievanceResolveRequest,
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "ADMIN"])),
    db: AsyncSession = Depends(get_db)
):
    ticket = (
        await db.execute(
            select(GrievanceTicket)
            .where(GrievanceTicket.id == ticket_id, GrievanceTicket.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Grievance ticket not found.")

    if body.action == "ESCALATE":
        ticket.status = "ESCALATED_NODAL"
        ticket.escalation_level += 1
        ticket.resolution_notes = body.resolution_notes
    else:
        ticket.status = "RESOLVED"
        ticket.resolution_notes = body.resolution_notes
        ticket.resolved_by = current_user.id
        ticket.resolved_at = datetime.now(timezone.utc)

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, f"GRIEVANCE_{body.action}D", "GrievanceTicket", ticket.id,
        {"status": ticket.status, "escalation_level": ticket.escalation_level}
    )
    await db.commit()
    return {"ticket_id": ticket.id, "status": ticket.status, "escalation_level": ticket.escalation_level}

@router.get("/audit/verify")
async def verify_audit_ledger_integrity(
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "EXECUTIVE", "ADMIN"])),
    db: AsyncSession = Depends(get_db)
):
    return await verify_tenant_audit_chain(db, current_user.tenant_id)

@router.post("/grievances/{ticket_id}/release")
async def release_grievance_human_hold(
    ticket_id: str,
    body: GrievanceReleaseRequest,
    current_user: User = Depends(require_roles(["L2_MANAGER", "L1_MANAGER", "ADMIN"])),
    db: AsyncSession = Depends(get_db)
):
    ticket = (
        await db.execute(
            select(GrievanceTicket)
            .where(GrievanceTicket.id == ticket_id, GrievanceTicket.tenant_id == current_user.tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if not ticket:
        raise HTTPException(status_code=404, detail="Grievance ticket not found.")

    if ticket.status != "RESOLVED":
        raise HTTPException(
            status_code=400,
            detail="Grievance ticket must be RESOLVED before releasing the HUMAN_REVIEW hold."
        )

    case, _, _ = await authorize_case_access(db, ticket.case_id, current_user, require_write=True, lock_row=True)

    # Ensure no other unresolved grievances remain open on this case
    unresolved_count = (
        await db.execute(
            select(GrievanceTicket.id).where(
                GrievanceTicket.tenant_id == current_user.tenant_id,
                GrievanceTicket.case_id == case.id,
                GrievanceTicket.status != "RESOLVED",
            )
        )
    ).scalars().all()
    if unresolved_count:
        raise HTTPException(
            status_code=400,
            detail="Cannot release hold while other open grievances remain on this case."
        )

    if case.state == "HUMAN_REVIEW":
        await transition_case_state(
            db, case, body.resume_state, actor_id=current_user.id,
            reason=f"GRIEVANCE_HOLD_RELEASED:{ticket.id}", source="GOVERNANCE"
        )
        case.recommended_channel = "FIELD_WORK_QUEUE" if body.resume_state == "FIELD_ASSIGNED" else "HYBRID_NUDGE_AND_CALL"

    ticket.hold_released_by = current_user.id
    ticket.hold_released_at = datetime.now(timezone.utc)
    ticket.release_notes = body.release_notes

    await log_audit_event(
        db, current_user.tenant_id, current_user.id, "GRIEVANCE_HOLD_RELEASED", "GrievanceTicket", ticket.id,
        {"case_id": case.id, "resumed_state": case.state, "release_notes": body.release_notes}
    )
    await db.commit()
    return {
        "ticket_id": ticket.id,
        "case_id": case.id,
        "case_state": case.state,
        "hold_released_by": current_user.id,
    }
