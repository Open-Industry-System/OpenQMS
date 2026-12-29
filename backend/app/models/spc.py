import uuid
from datetime import datetime
from typing import List, Optional

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, func, select
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from app.database import Base

DEFAULT_RULES_CONFIG = {
    "rule_1": True, "rule_2": True, "rule_3": True, "rule_4": True,
    "rule_5": True, "rule_6": True, "rule_7": True, "rule_8": True,
}


class InspectionCharacteristic(Base):
    __tablename__ = "inspection_characteristics"

    ic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ic_code: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    product_line: Mapped[str] = mapped_column(String(50), nullable=False, default="DC-DC-100")
    factory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("factories.id", ondelete="RESTRICT"), nullable=False
    )
    process_name: Mapped[str] = mapped_column(String(100), nullable=False)
    characteristic_name: Mapped[str] = mapped_column(String(100), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    spec_upper: Mapped[float | None] = mapped_column(Numeric(12, 4))
    spec_lower: Mapped[float | None] = mapped_column(Numeric(12, 4))
    spec_version: Mapped[str | None] = mapped_column(String(100))
    rules_version: Mapped[str | None] = mapped_column(String(100))
    product_no: Mapped[str | None] = mapped_column(String(100))
    capability_criterion: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    plan_binding: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    target_value: Mapped[Optional[float]] = mapped_column(Numeric(12, 4), nullable=True)
    chart_type: Mapped[str] = mapped_column(String(20), nullable=False)
    subgroup_size: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    control_limits_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rules_config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=lambda: dict(DEFAULT_RULES_CONFIG))
    created_by_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    batches: Mapped[List["SampleBatch"]] = relationship("SampleBatch", back_populates="characteristic", cascade="all, delete-orphan")
    alarms: Mapped[List["SPCAlarm"]] = relationship("SPCAlarm", back_populates="characteristic", cascade="all, delete-orphan")
    snapshots: Mapped[List["ControlLimitSnapshot"]] = relationship("ControlLimitSnapshot", back_populates="characteristic", cascade="all, delete-orphan")


class SampleBatch(Base):
    __tablename__ = "sample_batches"
    __table_args__ = (
        sa.Index("ix_spc_open_window", "ic_id", "sampled_at", "batch_id",
                 postgresql_where=sa.text("is_locked IS FALSE")),
        sa.Index("ix_spc_inspected_batches", "ic_id", "created_at", "batch_id",
                 postgresql_where=sa.text("inspected_count > 0")),
        sa.UniqueConstraint("ic_id", "sample_record_id", name="uq_spc_sample_record"),
        sa.UniqueConstraint("replaces_batch_id", name="uq_spc_sample_replacement"),
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("inspection_characteristics.ic_id", ondelete="CASCADE"), nullable=False)
    batch_no: Mapped[str] = mapped_column(String(50), nullable=False)
    sample_record_id: Mapped[str | None] = mapped_column(String(100))
    submission_hash: Mapped[str | None] = mapped_column(String(64))
    replaces_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sample_batches.batch_id", name="fk_spc_sample_replacement"),
    )
    factory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("factories.id", ondelete="RESTRICT"), nullable=False
    )
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    subgroup_size: Mapped[int] = mapped_column(Integer, nullable=False)
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    inspected_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    defect_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    characteristic: Mapped["InspectionCharacteristic"] = relationship("InspectionCharacteristic", back_populates="batches")
    values: Mapped[List["SampleValue"]] = relationship("SampleValue", back_populates="batch", cascade="all, delete-orphan")


class SampleValue(Base):
    __tablename__ = "sample_values"
    __table_args__ = (sa.Index("ix_spc_values_sequence", "batch_id", "sequence_no"),)

    value_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("sample_batches.batch_id", ondelete="CASCADE"), nullable=False)
    factory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("factories.id", ondelete="RESTRICT"), nullable=False
    )
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[float] = mapped_column(Numeric(12, 4), nullable=False)
    alarm_flags: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    batch: Mapped["SampleBatch"] = relationship("SampleBatch", back_populates="values")


class SPCAlarm(Base):
    __tablename__ = "spc_alarms"
    __table_args__ = (
        sa.CheckConstraint("series IN ('main', 'range')", name="ck_spc_alarm_series"),
        sa.Index("ix_spc_closed_alarms", "ic_id", "rule_no", "series", "batch_id",
                 postgresql_where=sa.text("status = 'closed'")),
        sa.Index("uq_spc_alarm_batch_rule_series", "ic_id", "batch_id", "rule_no",
                 sa.text("coalesce(series, 'main')"), unique=True,
                 postgresql_where=sa.text("batch_id IS NOT NULL")),
    )

    alarm_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("inspection_characteristics.ic_id", ondelete="CASCADE"), nullable=False)
    factory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("factories.id", ondelete="RESTRICT"), nullable=False
    )
    batch_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("sample_batches.batch_id", ondelete="SET NULL"), nullable=True)
    sampled_at: Mapped[datetime | None] = column_property(select(SampleBatch.sampled_at)
        .where(SampleBatch.batch_id == batch_id).correlate_except(SampleBatch).scalar_subquery())
    control_limit_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("control_limit_snapshots.snapshot_id", name="fk_spc_alarms_control_limit_snapshot", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    rule_no: Mapped[int] = mapped_column(Integer, nullable=False)
    series: Mapped[str | None] = mapped_column(String(12))
    rules_version: Mapped[str | None] = mapped_column(String(100))
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    severity: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    previous_alarm_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("spc_alarms.alarm_id", name="fk_spc_alarm_previous", ondelete="SET NULL"),
    )
    reaction: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.user_id", name="fk_spc_alarm_closer"),
    )
    linked_capa_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("capa_eightd.report_id"), nullable=True)
    linked_fmea_node_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)

    # 新增：推荐的 FMEA 失效模式缓存（异步预匹配结果）
    # 默认 NULL 表示"未计算"，空列表 [] 表示"已计算但无匹配"
    fmea_recommendations: Mapped[list | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="缓存的FMEA推荐列表"
    )

    # 新增：用户最终确认的关联 FMEA 信息
    confirmed_fmea_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("fmea_documents.fmea_id"),
        nullable=True,
        comment="用户确认的FMEA文档ID"
    )
    confirmed_fmea_node_id: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        comment="用户确认的FMEA节点ID（如 fm_1），与 confirmed_fmea_id 成对使用"
    )

    acknowledged_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("users.user_id"), nullable=True)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    characteristic: Mapped["InspectionCharacteristic"] = relationship("InspectionCharacteristic", back_populates="alarms")


class ControlLimitSnapshot(Base):
    __tablename__ = "control_limit_snapshots"

    snapshot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ic_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("inspection_characteristics.ic_id", ondelete="CASCADE"), nullable=False)
    factory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("factories.id", ondelete="RESTRICT"), nullable=False
    )
    ucl: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    lcl: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    cl: Mapped[float] = mapped_column(Numeric(20, 8), nullable=False)
    r_ucl: Mapped[Optional[float]] = mapped_column(Numeric(20, 8), nullable=True)
    r_lcl: Mapped[Optional[float]] = mapped_column(Numeric(20, 8), nullable=True)
    r_cl: Mapped[Optional[float]] = mapped_column(Numeric(20, 8), nullable=True)
    baseline_evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    calculated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    characteristic: Mapped["InspectionCharacteristic"] = relationship("InspectionCharacteristic", back_populates="snapshots")

    @property
    def control_plan_version_id(self) -> str | None:
        versions = (self.baseline_evidence or {}).get("control_plan_version_ids", [])
        return versions[0] if len(versions) == 1 else None
