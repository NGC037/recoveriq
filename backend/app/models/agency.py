import uuid
from datetime import date, datetime, timezone
from sqlalchemy import String, Boolean, Date, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class RecoveryAgency(Base):
    __tablename__ = "recovery_agencies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    agency_name: Mapped[str] = mapped_column(String(160), nullable=False)
    registration_number: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    institution_category: Mapped[str] = mapped_column(String(30), default="NBFC", nullable=False)  # BANK, NBFC, ARC
    authorization_status: Mapped[str] = mapped_column(String(30), default="ACTIVE", nullable=False)  # ACTIVE, SUSPENDED, REVOKED
    authorized_until: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class AgentCertification(Base):
    __tablename__ = "agent_certifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), unique=True, index=True, nullable=False)
    agency_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("recovery_agencies.id"), nullable=True)
    dra_certificate_number: Mapped[str] = mapped_column(String(80), nullable=False)
    certified_until: Mapped[date] = mapped_column(Date, nullable=False)
    police_verification_cleared: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    code_of_conduct_accepted: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))