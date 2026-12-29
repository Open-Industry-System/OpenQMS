"""Build an independently readable SPC report from frozen limits and production data."""

import uuid
from datetime import UTC, datetime
from html import escape
from itertools import chain

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.spc import ControlLimitSnapshot, InspectionCharacteristic, SampleBatch, SampleValue, SPCAlarm
from app.services import spc_service
from app.services.report_budget import ReportBudget, too_large

MAX_BATCHES = 5000
MAX_READINGS = 50000
MAX_SNAPSHOTS = 128
MAX_ALARMS = 5000
MAX_MARKDOWN = 8 * 1024**2


def _cell(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    return escape(" ".join(str(value).splitlines()).replace("|", "｜").replace("　", " "), quote=False)


def _fields(values: dict) -> list[str]:
    return [f"- {label}　{_cell(value)}" for label, value in values.items()]


def _table(headers: list, rows: list[list]):
    for row in chain((headers, ["---"] * len(headers)), rows):
        yield "| " + " | ".join(map(_cell, row)) + " |"


def _markdown(lines):
    output = []
    remaining = MAX_MARKDOWN
    for line in lines:
        remaining -= len(line.encode()) + 1
        if remaining < 0:
            raise too_large()
        output.append(line)
    return "\n".join(output)


def _alarm_category(chart_type: str, alarm: SPCAlarm) -> tuple[str, str]:
    if alarm.series == "range":
        label = "移动极差图判异" if chart_type == "imr" else "极差图判异"
        return label, "建议排查组内波动并复测"
    if alarm.series == "main":
        label = {"xbar_r": "均值图判异", "imr": "单值图判异"}.get(chart_type, "计数图判异")
        return label, "建议检查工装或过程变化，核对证据后恢复"
    return "历史判异（分图未记录）", "建议核对原告警及现场处置"


async def render_monitoring_report(db: AsyncSession, chart_id: uuid.UUID) -> str:
    chart = await db.get(InspectionCharacteristic, chart_id, with_for_update={"read": True}, populate_existing=True)
    if not chart or not chart.control_limits_locked:
        raise ValueError("下载正式监控结果须先启用经批准的控制限")
    # Keep the frozen baseline and all its corrections together. An incomplete
    # chart must never be presented as a complete capability report.
    budget = ReportBudget(rows=MAX_BATCHES + MAX_READINGS + MAX_SNAPSHOTS + MAX_ALARMS)
    snapshot_query = select(ControlLimitSnapshot).where(
        ControlLimitSnapshot.ic_id == chart_id, ControlLimitSnapshot.factory_id == chart.factory_id,
    ).order_by(ControlLimitSnapshot.version_no.desc())
    batch_query = select(SampleBatch).where(
        SampleBatch.ic_id == chart_id, SampleBatch.factory_id == chart.factory_id,
    ).order_by(SampleBatch.sampled_at, SampleBatch.created_at, SampleBatch.batch_id)
    value_query = select(SampleValue.batch_id, SampleValue.value).join(SampleBatch).where(
        SampleBatch.ic_id == chart_id, SampleBatch.factory_id == chart.factory_id,
        SampleValue.factory_id == chart.factory_id,
    ).order_by(SampleValue.batch_id, SampleValue.sequence_no)
    alarm_query = select(SPCAlarm).where(
        SPCAlarm.ic_id == chart_id, SPCAlarm.factory_id == chart.factory_id, SPCAlarm.control_limit_snapshot_id.is_not(None),
    ).order_by(SPCAlarm.triggered_at, SPCAlarm.alarm_id)
    for query, cap in ((snapshot_query, MAX_SNAPSHOTS), (batch_query, MAX_BATCHES),
                       (value_query, MAX_READINGS), (alarm_query, MAX_ALARMS)):
        await budget.reserve(db, query, cap=cap)
    snapshots = list(await db.scalars(snapshot_query.limit(MAX_SNAPSHOTS)))
    current = next((snapshot for snapshot in snapshots if snapshot.is_active and snapshot.is_locked), None)
    baseline_ids = set((current.baseline_evidence or {}).get("sample_ids", [])) if current else set()
    if current is None or not baseline_ids:
        raise ValueError("当前控制限缺少冻结的原始基线明细，请使用有基线证据的正式版本")
    factory = await db.get(Factory, chart.factory_id)
    line = await db.scalar(select(ProductLine).where(ProductLine.factory_id == chart.factory_id, ProductLine.code == chart.product_line))
    batches = list(await db.scalars(batch_query.limit(MAX_BATCHES)))
    batch_ids = {str(batch.batch_id) for batch in batches}
    if not baseline_ids <= batch_ids:
        raise ValueError("无法读取冻结基线的全部原始批次")
    variable = chart.chart_type in {"xbar_r", "imr", "histogram"}
    groups = {}
    if variable:
        for batch_id, value in await db.execute(value_query.limit(MAX_READINGS)):
            groups.setdefault(batch_id, []).append(float(value))
        if max(map(len, groups.values()), default=0) * len(batches) > MAX_READINGS:
            raise too_large()
    if variable and not baseline_ids <= {str(batch_id) for batch_id in groups}:
        raise ValueError("无法读取冻结基线的全部原始读数")
    relevant = [batch for batch in batches if not batch.is_locked or str(batch.batch_id) in baseline_ids]
    history = {batch.batch_id: batch for batch in batches}
    sample_headers = ["批次", "采样时间（UTC）", "用途"] + (
        [f"读数 {n + 1}" for n in range(max(len(groups.get(batch.batch_id, ())) for batch in relevant))]
        if variable else ["检验数", "不合格品数" if chart.chart_type in {"p", "np"} else "缺陷数"]
    )
    sample_rows = []
    for batch in relevant:
        purpose = "基线" if str(batch.batch_id) in baseline_ids else "监控"
        if batch.is_locked:
            purpose += "（原始版本已更正）"
        elif batch.replaces_batch_id is not None:
            purpose += "（更正版本）"
        readings = groups.get(batch.batch_id, []) if variable else [batch.inspected_count, batch.defect_count]
        sample_rows.append([batch.batch_no, batch.sampled_at, purpose, *readings, *([None] * (len(sample_headers) - 3 - len(readings)))])

    versions = {snapshot.snapshot_id: snapshot.version_no for snapshot in snapshots}
    events = []
    alarms = await db.scalars(alarm_query.limit(MAX_ALARMS))
    for alarm in alarms:
        batch = history.get(alarm.batch_id)
        category, recommendation = _alarm_category(chart.chart_type, alarm)
        version = versions.get(alarm.control_limit_snapshot_id)
        basis = f"V{version or '待核对'} / {alarm.rules_version or '规则版本未记录'}"
        action = f"已登记：{alarm.reaction['containment']} · {alarm.reaction['recheck_reference']}" if alarm.reaction else recommendation
        events.append([batch.batch_no if batch else None, category, f"规则 {alarm.rule_no}", basis, action])
    for batch in relevant:
        if batch.is_locked:
            continue
        readings = groups.get(batch.batch_id, [])
        for bound, limit, comparison in (("LSL", chart.spec_lower, min), ("USL", chart.spec_upper, max)):
            if limit is None or not readings:
                continue
            observed = comparison(readings)
            if (bound == "LSL" and observed < float(limit)) or (bound == "USL" and observed > float(limit)):
                events.append([batch.batch_no, "单件超规格", bound, chart.spec_version, "建议隔离超规格批次并复测"])

    active = sorted((b for b in batches if not b.is_locked), key=lambda b: (b.sampled_at, b.batch_id))
    readings = {b.batch_id: groups[b.batch_id] for b in active if b.batch_id in groups}
    if variable and len(readings) != len(active):
        raise ValueError("无法读取全部有效批次的读数")
    capability = await spc_service.calculate_capability(db, chart_id, batches=active, readings=readings)
    total = capability.get("observed_sample_count")
    nonconforming = capability.get("observed_nonconforming_count")
    rate = round(100 * nonconforming / total, 6) if total and nonconforming is not None else None
    labels = {"xbar_r": "X̄-R", "imr": "I-MR"}
    head = {
        "图编号": chart.ic_code, "工厂": factory.name if factory else None, "产品线": line.name if line else chart.product_line,
        "工序": chart.process_name, "特性": chart.characteristic_name, "单位": chart.unit,
        "图型": labels.get(chart.chart_type, chart.chart_type.upper()), "采样窗口": f"{_cell(relevant[0].sampled_at)} / {_cell(relevant[-1].sampled_at)}",
        "规格版本": chart.spec_version, "产品规格下限 LSL": chart.spec_lower, "产品规格上限 USL": chart.spec_upper,
        "控制限版本": f"V{current.version_no}", "判异规则版本": chart.rules_version,
        "均值下控制限 LCL": current.lcl, "均值中心线 CL": current.cl, "均值上控制限 UCL": current.ucl,
        "极差下控制限 LCL": current.r_lcl, "极差中心线 CL": current.r_cl, "极差上控制限 UCL": current.r_ucl,
    }
    scope = "报告窗口内全部读数" if all(not batch.is_locked for batch in relevant) else "报告窗口内有效读数，不重复计入已替换的原读数"
    evidence = {
        "统计范围": scope, "实测超规格数": nonconforming, "实测样本数": total, "实测超规格率（%）": rate,
        **{name: capability.get(name.lower()) for name in ("Cp", "Cpk", "Pp", "Ppk", "CPU", "CPL", "PPU", "PPL")},
        "正式结论": capability["grade"], "判定原因": capability["reason"],
    }
    alternative = capability.get("alternative_evidence")
    if alternative:
        evidence.update({"计数项目准则": alternative["criterion_version"], "检验数": alternative["inspected_count"],
                         "不合格品数": alternative["nonconforming_count"]})
    return _markdown(chain(
        [f"# SPC 监控结果 {_cell(chart.ic_code)}", "", *_fields(head), "", "## 原始样本", ""],
        _table(sample_headers, sample_rows),
        ["", "## 异常与反应计划", "", "未登记处置的告警显示处置建议。", ""],
        _table(["批次", "类别", "规则或规格", "依据版本", "处置"], events),
        ["", "## 过程能力", "", *_fields(evidence), ""],
    ))
