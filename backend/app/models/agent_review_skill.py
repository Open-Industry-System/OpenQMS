"""Review skill model (admin managed, tenant isolated, falls back to the public global default)."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AgentReviewSkill(Base):
    __tablename__ = "agent_review_skill"
    skill_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_schema: Mapped[str | None] = mapped_column(String(63))  # 'public' = global default (seed)
    name: Mapped[str] = mapped_column(String(64), nullable=False)  # fixed "capa_ppt_review"
    content: Mapped[str] = mapped_column(Text, nullable=False)      # review criteria (editable by admins)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.user_id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # uniqueness is guaranteed by the COALESCE expression unique index of the migration (NULL != NULL would slip through a UniqueConstraint)
