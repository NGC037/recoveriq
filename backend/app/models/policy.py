import uuid
from decimal import Decimal
from datetime import datetime, timezone
from sqlalchemy import String, Integer, Boolean, Numeric, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class CompliancePolicy(Base):
    __tablename__ = "compliance_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), unique=True, index=True, nullable=False)
    institution_type: Mapped[str] = mapped_column(String(30), default="NBFC", nullable=False)  # BANK, NBFC, ARC
    contact_start_hour: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    contact_end_hour: Mapped[int] = mapped_column(Integer, default=19, nullable=False)
    daily_nudge_cap: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    require_dra_certification: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    l2_max_waiver_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("25.00"), nullable=False)
    l1_max_waiver_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("50.00"), nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))