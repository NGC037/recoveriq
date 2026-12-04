import uuid
from datetime import datetime, timezone
from sqlalchemy import String, Text, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class BorrowerConsent(Base):
    __tablename__ = "borrower_consents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    borrower_id: Mapped[str] = mapped_column(String(36), ForeignKey("borrowers.id"), index=True, nullable=False)
    purpose: Mapped[str] = mapped_column(String(60), default="COLLECTIONS_OUTREACH", nullable=False)
    channel: Mapped[str] = mapped_column(String(30), nullable=False)  # WHATSAPP, SMS, EMAIL, VOICE
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # GRANTED, WITHDRAWN
    source: Mapped[str] = mapped_column(String(60), nullable=False)  # LOAN_ONBOARDING, BORROWER_PORTAL, FIELD_AGENT_CAPTURE
    policy_version: Mapped[str] = mapped_column(String(30), default="DPDP-v1.0", nullable=False)
    evidence_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(36), nullable=False)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class CommunicationLog(Base):
    __tablename__ = "communication_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    case_id: Mapped[str] = mapped_column(String(36), ForeignKey("recovery_cases.id"), index=True, nullable=False)
    borrower_id: Mapped[str] = mapped_column(String(36), ForeignKey("borrowers.id"), index=True, nullable=False)
    channel: Mapped[str] = mapped_column(String(30), nullable=False)
    template_code: Mapped[str] = mapped_column(String(60), nullable=False)
    language: Mapped[str] = mapped_column(String(10), default="en", nullable=False)
    content_preview: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)  # SENT, BLOCKED_POLICY, FAILED
    block_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    sent_by: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))