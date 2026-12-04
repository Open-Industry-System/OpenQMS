"""Standalone bias study report assembled from saved readings, results, and review evidence."""

from decimal import Decimal
from html import escape

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.bias import BiasStudy
from app.models.factory import Factory
from app.models.gauge import Gauge
from app.models.user import User
from app.services import bias_service


def _text(value: str | None) -> str:
    return escape(" ".join(value.splitlines()), quote=False) if value else "未注明"


def _reading(value: float) -> str:
    return format(Decimal(str(value)), "f")


def _metric(value: float) -> str:
    decimal = Decimal(format(value, ".10g"))
    return format(decimal, f".{max(4, -decimal.as_tuple().exponent)}f")


async def render_bias_report(db: AsyncSession, study: BiasStudy) -> str:
    result = await bias_service.get_result(db, study.study_id)
    if result is None:
        raise ValueError("请先完成计算，再下载偏倚研究报告。")
    readings = await bias_service.get_measurements(db, study.study_id)
    if not readings:
        raise ValueError("偏倚研究缺少原始读数。")
    factory_name = await db.scalar(select(Factory.name).where(Factory.id == study.factory_id))
    gauge = await db.get(Gauge, study.gauge_id) if study.gauge_id else None
    if gauge and gauge.factory_id != study.factory_id:
        gauge = None
    review = await db.scalar(select(AuditLog).where(
        AuditLog.table_name == "bias_studies", AuditLog.record_id == study.study_id,
        AuditLog.factory_id == study.factory_id, AuditLog.action == "REVIEW_BIAS",
        AuditLog.changed_fields["result_id"].astext == str(result.result_id),
    ).order_by(AuditLog.operated_at.desc()).limit(1))
    computation = await db.scalar(select(AuditLog).where(
        AuditLog.table_name == "bias_results", AuditLog.record_id == result.result_id,
        AuditLog.factory_id == study.factory_id, AuditLog.action == "COMPUTE",
    ).limit(1))
    evidence = review.changed_fields if review else {}
    reviewer = await db.get(User, review.operated_by) if review and review.operated_by else None
    state = {
        "draft": "草稿", "ongoing": "进行中", "review": "待复核",
        "completed": "已确认" if study.accepted_by else "复核未通过",
    }.get(study.status, "状态未注明")
    unit = _text(study.unit)
    context = _text(study.title)
    lines = [
        f"# {context}", "",
        f"研究编号　{_text(study.study_no)}  ", "版本　V1  ", f"状态　{state}  ",
        f"工厂　{_text(factory_name)}  ", f"工序／研究范围　{context}  ",
        f"特性　{_text(study.characteristic_name)}  ",
        f"量具　{_text(evidence.get('gauge_no') or (gauge.gauge_no if gauge else None))}  ",
        f"单位　{unit}  ", f"校准依据　{_text(evidence.get('certificate_no') or '正式复核记录待补')}  ",
        "", "## 研究方案", "",
        f"偏倚研究，参考值 {_metric(study.reference_value)} {unit}。",
        f"适用范围　{context}。计划读数 {study.sample_size} 次。",
        f"参考值溯源记录　{_text(evidence.get('reference_record') or '待补')}。",
        "", "## 原始读数", "", f"| 序号 | 读数（{unit}） |", "|---|---|",
        *(f"| {reading.sequence_no} | {_reading(reading.value)} |" for reading in readings),
        "", "## 计算结果", "",
        f"样本均值 {_metric(result.mean)} {unit}，偏倚 {'+' if result.bias > 0 else ''}{_metric(result.bias)} {unit}。",
    ]
    if result.lower_ci is not None and result.upper_ci is not None:
        lines.append(f"95% 的偏倚置信区间为 [{result.lower_ci:.8f}, {result.upper_ci:.8f}] {unit}。")
    lines.extend([
        f"标准差 {_reading(result.std_dev)}，t={result.t_statistic:.6g}，p={result.p_value:.6g}。",
        "测量分布图的数据按本文件原始读数表及读数顺序引用。",
        "", "## 判定和复核", "",
        f"计算结论　{_text(result.conclusion)}。",
    ])
    if computation:
        lines.append(f"判定依据　{_text(computation.changed_fields.get('rule'))}，双侧 t 检验与相对偏倚。")
    else:
        lines.append("判定依据　原计算规则版本未记录。")
    if review:
        lines.append(f"复核结论　{state}。确认人 {_text((reviewer.display_name or reviewer.username) if reviewer else None)}，日期 {_text(evidence.get('reviewed_at'))}。")
    elif study.status != "completed":
        lines.append("待复核。校准和参考值溯源证据须由有权限的复核人确认。")
    else:
        lines.append("原复核凭据未记录。")
    return "\n".join(lines) + "\n"
