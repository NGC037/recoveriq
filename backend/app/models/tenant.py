import uuid
from datetime import datetime, timezone
from sqlalchemy import String, Boolean, Integer, ForeignKey, JSON, DateTime
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    institution_name: Mapped[str] = mapped_column(String(150), nullable=False)
    policy_config: Mapped[dict] = mapped_column(JSON, default=lambda: {
        "weights": {"dpd": 0.25, "overdue_amount": 0.20, "missed_emi": 0.20, "repayment": 0.15, "ptp": 0.10, "contact": 0.10},
        "quiet_hours_start": 19,
        "quiet_hours_end": 8,
        "daily_nudge_cap": 2,
        "operational_default_emi_threshold": 3,
        "agent_max_waiver_pct": 10.0
    })
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), index=True, nullable=False)
    email: Mapped[str] = mapped_column(String(150), unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(30), nullable=False)  # AGENT, L2_MANAGER, L1_MANAGER, EXECUTIVE, ADMIN
    branch_code: Mapped[str] = mapped_column(String(50), default="MUM-HQ")
    pin_codes: Mapped[list] = mapped_column(JSON, default=list)
    languages: Mapped[list] = mapped_column(JSON, default=lambda: ["en", "hi"])
    max_capacity: Mapped[int] = mapped_column(Integer, default=25)
    experience_years: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    performance_score: Mapped[float] = mapped_column(default=75.0)
    is_on_leave: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)