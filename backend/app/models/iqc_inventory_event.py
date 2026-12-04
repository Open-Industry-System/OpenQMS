import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class IqcInventoryEvent(Base):
    __tablename__ = "iqc_inventory_events"
    __table_args__ = (
        UniqueConstraint("inspection_id", "sequence", name="uq_iqc_inventory_sequence"),
        UniqueConstraint("inspection_id", "event_key", name="uq_iqc_inventory_event_key"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inspection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("iqc_inspections.inspection_id", ondelete="RESTRICT"), nullable=False,
    )
    related_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("iqc_inventory_events.event_id", ondelete="RESTRICT"), nullable=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    event_key: Mapped[str] = mapped_column(String(350), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    operated_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
