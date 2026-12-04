import uuid
from decimal import Decimal
from datetime import datetime, timezone
from sqlalchemy import String, Numeric, Integer, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    case_id: Mapped[str] = mapped_column(String(36), ForeignKey("recovery_cases.id"), index=True, nullable=False)
    gateway_ref: Mapped[str] = mapped_column(String(120), unique=True, index=True, nullable=False)
    gateway_event_id: Mapped[str | None] = mapped_column(String(120), unique=True, index=True, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True, index=True, nullable=False)
    payment_mode: Mapped[str] = mapped_column(String(30), default="RAZORPAY_LINK")  # RAZORPAY_LINK, SPOT_CASH_OTP
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="PENDING")  # PENDING, VERIFIED, CASH_PENDING_DEPOSIT, FAILED, REVERSED
    spot_otp_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    spot_otp_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    spot_otp_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    receipt_qr_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))