import uuid
from decimal import Decimal
from datetime import datetime, date, timezone
from sqlalchemy import String, Float, Numeric, Integer, Boolean, Date, DateTime, ForeignKey, UniqueConstraint, JSON
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class Borrower(Base):
    __tablename__ = "borrowers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    external_borrower_ref: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    email: Mapped[str | None] = mapped_column(String(150), nullable=True)
    pin_code: Mapped[str] = mapped_column(String(10), index=True, nullable=False)
    branch_code: Mapped[str] = mapped_column(String(50), default="MUM-HQ", nullable=False)
    city: Mapped[str] = mapped_column(String(80), default="Mumbai")
    state: Mapped[str] = mapped_column(String(80), default="Maharashtra")
    preferred_language: Mapped[str] = mapped_column(String(10), default="hi")
    # Granular DPDP Consent Plane (Gap 1 Resolution)
    consent_state: Mapped[dict] = mapped_column(JSON, default=lambda: {
        "sms": True, "whatsapp": True, "email": True, "voice_recording": True
    })

class LoanAccount(Base):
    __tablename__ = "loan_accounts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "lender_loan_ref", name="uq_tenant_loan_ref"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    borrower_id: Mapped[str] = mapped_column(String(36), ForeignKey("borrowers.id"), index=True, nullable=False)
    lender_loan_ref: Mapped[str] = mapped_column(String(100), nullable=False)
    product_type: Mapped[str] = mapped_column(String(50), default="Personal Loan")
    emi_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    overdue_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    dpd: Mapped[int] = mapped_column(Integer, nullable=False)
    missed_emi_count: Mapped[int] = mapped_column(Integer, default=1)
    repayment_consistency_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_operational_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))