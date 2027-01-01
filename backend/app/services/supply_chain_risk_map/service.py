"""Supply chain risk map service: snapshot generation, heatmap queries, export."""
import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import date
from io import BytesIO
from typing import Optional
from uuid import UUID

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.deps import RequestScope
from app.core.factory_scope import check_product_line_access
from app.models.capa import CAPAEightD
from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.supply_chain_risk_map import SupplyChainRiskSnapshot
from app.schemas.supply_chain_risk_map import (
    ComparisonResponse,
    ComparisonSupplier,
    DimensionDetail,
    HeatmapCell,
    HeatmapColumn,
    HeatmapResponse,
    HeatmapRow,
    SupplierDetailResponse,
    SupplierDimensionTrend,
    TimelineResponse,
)
from app.services.report_budget import MAX_SOURCE_BYTES, ReportBudget, too_large
from app.services.supplier_risk.service import calculate_all_supplier_scores, evaluate_supplier_risk_in_tx
from app.services.supplier_service import supplier_scope_filters
from app.services.supply_chain_risk_map.aggregator import (
    aggregate_supply_chain_metrics,
    normalize_to_risk_index,
    ppm_to_risk_index,
    validate_period,
)
from app.utils.excel import csv_safe_value


def current_period() -> str:
    """Return current month as YYYY-MM string."""
    today = date.today()
    return f"{today.year}-{today.month:02d}"


def _prev_period(period: str) -> str:
    """Return previous month as YYYY-MM."""
    validate_period(period)
    year, month = period.split("-")
    y, m = int(year), int(month)
    if m == 1:
        return f"{y - 1}-12"
    return f"{y}-{m - 1:02d}"


# Column definitions for the heatmap
HEATMAP_COLUMNS = [
    HeatmapColumn(key="risk_score", label="风险分", type="risk", polarity="higher_is_risk"),
    HeatmapColumn(key="quality_score", label="质量分", type="score", polarity="higher_is_risk"),
    HeatmapColumn(key="delivery_score", label="交付分", type="score", polarity="higher_is_risk"),
    HeatmapColumn(key="compliance_score", label="合规分", type="score", polarity="higher_is_risk"),
    HeatmapColumn(key="erp_on_time_rate", label="ERP准时率", type="percent", polarity="lower_is_risk"),
    HeatmapColumn(key="purchase_amount_pct", label="采购占比", type="percent", polarity="neutral_exposure"),
    HeatmapColumn(key="open_scar_count", label="开放SCAR", type="count", polarity="higher_is_risk"),
    HeatmapColumn(key="ppm_value", label="PPM", type="number", polarity="higher_is_risk"),
]


@dataclass(frozen=True)
class RiskMapScope:
    factory_ids: list[UUID] | None = None
    lines: list[str] | None = None

    @classmethod
    def from_request(cls, scope: RequestScope) -> "RiskMapScope":
        factory_ids = (
            [scope.effective_factory_id] if scope.effective_factory_id is not None
            else scope.factory_scope.accessible_factory_ids
        )
        lines = None if scope.pl_scope.mode == "ALL" else scope.pl_scope.codes or []
        return cls(factory_ids, lines)

    def snapshot_filters(self, product_line_code: str | None) -> list:
        line = SupplyChainRiskSnapshot.product_line_code
        suppliers = select(Supplier.supplier_id).where(
            *supplier_scope_filters(allowed_factory_ids=self.factory_ids),
        )
        if product_line_code is not None or self.lines is not None:
            suppliers = suppliers.join(ProductLine, ProductLine.factory_id == Supplier.factory_id).where(
                ProductLine.code == line,
                or_(Supplier.product_scope == line, Supplier.product_scope.is_(None)),
            ).correlate(SupplyChainRiskSnapshot)
        if product_line_code is not None:
            selected_line = line == product_line_code
            if self.lines is not None:
                selected_line = selected_line & line.in_(self.lines)
        elif self.lines is not None:
            selected_line = line.in_(self.lines)
        else:
            selected_line = line.is_(None)
        return [selected_line, SupplyChainRiskSnapshot.supplier_id.in_(suppliers)]


def _snapshot_query(
    query, scope: RiskMapScope | RequestScope | None, product_line_code: str | None = None,
):
    if scope is None:
        scope = RiskMapScope()
    elif not isinstance(scope, RiskMapScope):
        if product_line_code is not None:
            check_product_line_access(product_line_code, scope)
        scope = RiskMapScope.from_request(scope)
    return query.where(*scope.snapshot_filters(product_line_code))


async def generate_snapshot(
    db: AsyncSession,
    product_line_code: Optional[str],
    period: str,
    *,
    scope: RiskMapScope | RequestScope | None = None,
    commit: bool = True,
) -> int:
    """Calculate scores, aggregate metrics, normalize, and UPSERT snapshots.

    Returns number of snapshots created/updated.
    Only allowed for the current period. Use commit=False inside a seed transaction.
    """
    if period != current_period():
        raise ValueError(f"Cannot generate snapshot for {period}: only current period {current_period()} is allowed")

    # 1. Calculate risk scores for suppliers in the selected factory and line.
    if scope is not None and not isinstance(scope, RiskMapScope):
        check_product_line_access(product_line_code, scope)
        scope = RiskMapScope.from_request(scope)
    if scope is not None and scope.lines is not None and product_line_code not in scope.lines:
        raise HTTPException(403, "目标对象不在可访问产品线内")

    if scope is None:
        scores = await calculate_all_supplier_scores(db, product_line_code)
    else:
        scores = await calculate_all_supplier_scores(db, product_line_code, allowed_factory_ids=scope.factory_ids)
        if product_line_code is not None and scores:
            supplier_ids_in_line = set(await db.scalars(
                select(Supplier.supplier_id)
                .join(ProductLine, ProductLine.factory_id == Supplier.factory_id)
                .where(
                    ProductLine.code == product_line_code,
                    or_(Supplier.product_scope == product_line_code, Supplier.product_scope.is_(None)),
                    Supplier.supplier_id.in_([score["supplier_id"] for score in scores]),
                )
            ))
            scores = [score for score in scores if score["supplier_id"] in supplier_ids_in_line]

    # 2. Aggregate ERP/IQC/SCAR metrics
    supplier_ids = [s["supplier_id"] for s in scores]
    metrics = {}
    if supplier_ids:
        metrics = await aggregate_supply_chain_metrics(db, supplier_ids, product_line_code, period)

    # 3. Build normalized dimensions and UPSERT
    count = 0
    for score_result in scores:
        sid = score_result["supplier_id"]
        supplier_metrics = metrics.get(sid, {})
        assessment = None
        assessed_rules = {}
        if scope:
            try:
                _, assessed_score, results, _ = await evaluate_supplier_risk_in_tx(
                    db, sid, product_line_code, as_of=date.today(), start_date=date.fromisoformat(f"{period}-01"),
                    save_alerts=False,
                )
            except ValueError:
                continue
            assessed_rules = {rule.rule_id: rule for rule in results}
            assessment = assessed_score.context | {"rule_results": [asdict(rule) for rule in results]}
            score_result.update({key: getattr(assessed_score, key) for key in (
                "risk_score", "risk_level", "quality_score", "delivery_score", "compliance_score",
            )})

        # Merge score + metrics into dimensions dict
        dimensions = {
            "risk_score": {"raw_value": score_result["risk_score"], "polarity": "higher_is_risk", "source": "risk_evaluation"},
            "quality_score": {"raw_value": score_result["quality_score"], "polarity": "higher_is_risk", "source": "risk_evaluation"},
            "delivery_score": {"raw_value": score_result["delivery_score"], "polarity": "higher_is_risk", "source": "risk_evaluation"},
            "compliance_score": {"raw_value": score_result["compliance_score"], "polarity": "higher_is_risk", "source": "risk_evaluation"},
            "erp_on_time_rate": {"raw_value": supplier_metrics.get("erp_on_time_rate"), "polarity": "lower_is_risk", "source": supplier_metrics.get("erp_on_time_rate_source", "missing")},
            "purchase_amount_pct": {"raw_value": supplier_metrics.get("purchase_amount_pct"), "polarity": "neutral_exposure", "source": supplier_metrics.get("purchase_amount_pct_source", "missing")},
            "open_scar_count": {"raw_value": supplier_metrics.get("open_scar_count", 0), "polarity": "higher_is_risk", "source": supplier_metrics.get("open_scar_count_source", "missing")},
            "ppm_value": {"raw_value": supplier_metrics.get("ppm_value"), "polarity": "higher_is_risk", "source": supplier_metrics.get("ppm_source", "missing")},
        }
        if assessment:
            ppm = assessed_rules.get("R01")
            if ppm:
                supplier_metrics["ppm_value"] = ppm.evidence.get("ppm")
                dimensions["ppm_value"] = {
                    "raw_value": supplier_metrics["ppm_value"], "polarity": "higher_is_risk", "source": "iqc_inspection",
                    "source_record_numbers": ppm.evidence.get("inspection_numbers", []), "evidence": ppm.evidence,
                }
            delivery = assessment["delivery"]
            rate = delivery["on_time_rate"]
            supplier_metrics["erp_on_time_rate"] = rate * 100 if rate is not None else None
            dimensions["erp_on_time_rate"] = {
                "raw_value": supplier_metrics["erp_on_time_rate"], "polarity": "lower_is_risk",
                "source": "erp_po" if rate is not None else "missing",
                "source_record_numbers": delivery.get("source_numbers", []), "evidence": delivery,
            }
            dimensions["risk_score"]["rule_version"] = assessment["rule_version"]

        # Normalize all dimensions to risk_index
        dimensions = normalize_to_risk_index(dimensions)
        if product_line_code:
            dimensions["_scar_line"] = product_line_code

        # PPM uses a dedicated normalization (min(ppm/50, 100)) instead of raw value
        if dimensions.get("ppm_value", {}).get("raw_value") is not None:
            dimensions["ppm_value"]["risk_index"] = ppm_to_risk_index(dimensions["ppm_value"]["raw_value"])
        if assessment:
            dimensions["_assessment"] = assessment

        # UPSERT using the named constraint (covers both NULL and non-NULL product_line_code)
        await db.execute(
            text("""
                INSERT INTO supply_chain_risk_snapshots
                    (snapshot_id, supplier_id, product_line_code, snapshot_period,
                     risk_score, risk_level, quality_score, delivery_score, compliance_score,
                     erp_on_time_rate, purchase_amount_pct, open_scar_count, ppm_value, dimensions)
                VALUES (gen_random_uuid(), :sid, :plc, :period,
                        :rs, :rl, :qs, :ds, :cs,
                        :ot, :pap, :osc, :ppm, CAST(:dims AS jsonb))
                ON CONFLICT ON CONSTRAINT uq_supplier_pl_period
                DO UPDATE SET
                    dimensions = CASE
                        WHEN (supply_chain_risk_snapshots.dimensions -> '_recalculations') @> jsonb_build_array(EXCLUDED.dimensions)
                        THEN supply_chain_risk_snapshots.dimensions
                        ELSE supply_chain_risk_snapshots.dimensions || jsonb_build_object(
                            '_recalculations', coalesce(supply_chain_risk_snapshots.dimensions -> '_recalculations', '[]'::jsonb)
                            || jsonb_build_array(EXCLUDED.dimensions)
                        )
                    END
            """),
            {
                "sid": sid, "plc": product_line_code, "period": period,
                "rs": score_result["risk_score"], "rl": score_result["risk_level"],
                "qs": score_result["quality_score"], "ds": score_result["delivery_score"],
                "cs": score_result["compliance_score"],
                "ot": supplier_metrics.get("erp_on_time_rate"),
                "pap": supplier_metrics.get("purchase_amount_pct"),
                "osc": supplier_metrics.get("open_scar_count", 0),
                "ppm": supplier_metrics.get("ppm_value"),
                "dims": json.dumps(dimensions),
            },
        )
        count += 1

    if commit:
        await db.commit()
    return count


def _visible_dimensions(stored: dict | None, line: str | None) -> dict:
    """Original snapshots stay immutable. A recalculation proves only its own scope."""
    stored = stored or {}
    values = {key: val for key, val in stored.items() if not key.startswith("_")}
    if line is not None and (not line or stored.get("_scar_line") != line) and "open_scar_count" in values:
        values["open_scar_count"] = {
            "raw_value": None, "risk_index": None, "polarity": "higher_is_risk", "source": "missing",
        }
    return values


async def get_heatmap_data(
    db: AsyncSession,
    product_line_code: Optional[str],
    period: Optional[str],
    *,
    scope: RiskMapScope | RequestScope | None = None,
) -> HeatmapResponse:
    """Build heatmap from snapshot + previous month for diff calculation."""
    period = period or current_period()
    prev = _prev_period(period)

    # Current period snapshots
    current_rows = (await db.execute(
        _snapshot_query(select(SupplyChainRiskSnapshot), scope, product_line_code)
        .where(SupplyChainRiskSnapshot.snapshot_period == period)
    )).scalars().all()

    # Fetch supplier names for all snapshot supplier_ids
    supplier_ids = list({snap.supplier_id for snap in current_rows})
    supplier_name_map = {}
    if supplier_ids:
        sup_result = await db.execute(
            select(Supplier.supplier_id, Supplier.name)
            .where(Supplier.supplier_id.in_(supplier_ids))
        )
        supplier_name_map = {sid: name for sid, name in sup_result.all()}

    # Previous period snapshots for diff
    prev_map = {}
    prev_rows = (await db.execute(
        _snapshot_query(select(SupplyChainRiskSnapshot), scope, product_line_code)
        .where(SupplyChainRiskSnapshot.snapshot_period == prev)
    )).scalars().all()
    for row in prev_rows:
        prev_map[row.supplier_id, row.product_line_code] = row

    return _assemble_heatmap(period, product_line_code, current_rows, supplier_name_map, prev_map)


def _assemble_heatmap(period, product_line_code, current_rows, supplier_name_map, prev_map):
    rows = []
    for snap in current_rows:
        prev_snap = prev_map.get((snap.supplier_id, snap.product_line_code))
        cells = []
        dims = _visible_dimensions(snap.dimensions, snap.product_line_code)
        previous = _visible_dimensions(prev_snap.dimensions, prev_snap.product_line_code) if prev_snap else {}
        for col in HEATMAP_COLUMNS:
            dim = dims.get(col.key, {})
            raw = dim.get("raw_value")
            ri = dim.get("risk_index")
            prev_raw = previous.get(col.key, {}).get("raw_value")
            diff_val = None
            if raw is not None and prev_raw is not None:
                diff_val = raw - prev_raw
            cells.append(HeatmapCell(
                key=col.key,
                value=raw,
                risk_index=ri,
                level=_risk_level(raw) if col.key == "risk_score" else None,
                diff=diff_val,
                source=dim.get("source") or "missing",
            ))
        rows.append(HeatmapRow(
            supplier_id=snap.supplier_id,
            supplier_name=supplier_name_map.get(snap.supplier_id, str(snap.supplier_id)),
            cells=cells,
        ))

    return HeatmapResponse(
        period=period,
        prev_period=_prev_period(period),
        product_line_code=product_line_code,
        columns=HEATMAP_COLUMNS,
        rows=rows,
    )


async def get_timeline(
    db: AsyncSession,
    product_line_code: Optional[str],
    *,
    scope: RiskMapScope | RequestScope | None = None,
) -> TimelineResponse:
    """Return list of periods that have snapshots, filtered by product line."""
    query = _snapshot_query(select(SupplyChainRiskSnapshot.snapshot_period).distinct(), scope, product_line_code)
    result = await db.execute(query.order_by(SupplyChainRiskSnapshot.snapshot_period))
    periods = [r for (r,) in result.all()]

    # Count distinct suppliers in current period
    count_query = _snapshot_query(
        select(func.count(SupplyChainRiskSnapshot.supplier_id.distinct())), scope, product_line_code,
    )
    supplier_count = (await db.execute(
        count_query.where(SupplyChainRiskSnapshot.snapshot_period == current_period())
    )).scalar() or 0

    return TimelineResponse(
        periods=periods,
        current_period=current_period(),
        supplier_count=supplier_count,
    )


async def _snapshot_alert(db: AsyncSession, snapshot: SupplyChainRiskSnapshot, supplier: Supplier | None):
    if supplier is None:
        return None
    start = date.fromisoformat(f"{snapshot.snapshot_period}-01")
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return await db.scalar(select(SupplierRiskAlert).where(
        SupplierRiskAlert.supplier_id == supplier.supplier_id, SupplierRiskAlert.factory_id == supplier.factory_id,
        SupplierRiskAlert.product_line_code == (snapshot.product_line_code or supplier.product_scope),
        SupplierRiskAlert.snapshot_date >= start, SupplierRiskAlert.snapshot_date < end,
    ).order_by(SupplierRiskAlert.snapshot_date.desc(), SupplierRiskAlert.created_at.desc()).limit(1))


async def get_supplier_detail(
    db: AsyncSession,
    supplier_id: UUID,
    product_line_code: Optional[str],
    period: Optional[str],
    *,
    scope: RiskMapScope | RequestScope | None = None,
) -> SupplierDetailResponse:
    """Return single supplier detail with dimensions + 6-month trend."""
    period = period or current_period()

    snap = (await db.execute(
        _snapshot_query(select(SupplyChainRiskSnapshot), scope, product_line_code)
        .where(SupplyChainRiskSnapshot.supplier_id == supplier_id)
        .where(SupplyChainRiskSnapshot.snapshot_period == period)
    )).scalar_one_or_none()

    if not snap:
        raise HTTPException(status_code=404, detail="Snapshot not found")

    # Fetch supplier name
    sup = await db.get(Supplier, snap.supplier_id)
    supplier_name = sup.name if sup else str(snap.supplier_id)

    dimensions = {
        key: DimensionDetail(
            raw_value=val.get("raw_value"),
            risk_index=val.get("risk_index"),
            polarity=val.get("polarity", "higher_is_risk"),
            source=val.get("source") or "missing",
            rule_version=val.get("rule_version"),
            source_record_numbers=val.get("source_record_numbers", []),
            evidence=val.get("evidence"),
        )
        for key, val in _visible_dimensions(snap.dimensions, snap.product_line_code).items()
    }

    # 6-month trend (filtered by product_line_code and up to the selected period)
    trend_query = (
        _snapshot_query(select(SupplyChainRiskSnapshot), scope, product_line_code)
        .where(SupplyChainRiskSnapshot.supplier_id == supplier_id)
        .where(SupplyChainRiskSnapshot.snapshot_period <= period)
        .order_by(SupplyChainRiskSnapshot.snapshot_period.desc())
        .limit(6)
    )
    trend_rows = (await db.execute(trend_query)).scalars().all()
    trend = [
        SupplierDimensionTrend(
            period=t.snapshot_period,
            risk_score=t.risk_score,
            quality_score=t.quality_score,
            delivery_score=t.delivery_score,
            compliance_score=t.compliance_score,
        )
        for t in reversed(trend_rows)
    ]

    stored = snap.dimensions or {}
    assessment = stored.get("_assessment", {})
    revisions = []
    for raw in (stored, *stored.get("_recalculations", [])):
        detail = _visible_dimensions(raw, snap.product_line_code)
        revision = {"dimensions": detail, "rule_version": raw.get("risk_score", {}).get("rule_version")}
        if revision not in revisions:
            revisions.append(revision)
    alert = await _snapshot_alert(db, snap, sup)
    return SupplierDetailResponse(
        supplier_id=snap.supplier_id,
        supplier_name=supplier_name,
        product_line_code=product_line_code,
        period=period,
        dimensions=dimensions,
        trend=trend,
        rule_version=assessment.get("rule_version") or (snap.dimensions or {}).get("risk_score", {}).get("rule_version"),
        rule_results=assessment.get("rule_results", []),
        task_url=f"/supplier-risk?alert_id={alert.alert_id}" if alert and alert.status not in {"closed", "ignored"} else None,
        snapshot_revisions=revisions,
    )


async def get_comparison(
    db: AsyncSession,
    supplier_ids: list[UUID],
    product_line_code: Optional[str],
    period: Optional[str],
    *,
    scope: RiskMapScope | RequestScope | None = None,
) -> ComparisonResponse:
    """Return side-by-side comparison of multiple suppliers."""
    period = period or current_period()

    snaps = (await db.execute(
        _snapshot_query(select(SupplyChainRiskSnapshot), scope, product_line_code)
        .where(SupplyChainRiskSnapshot.supplier_id.in_(supplier_ids))
        .where(SupplyChainRiskSnapshot.snapshot_period == period)
    )).scalars().all()

    # Fetch supplier names
    sup_result = await db.execute(
        select(Supplier.supplier_id, Supplier.name)
        .where(Supplier.supplier_id.in_(supplier_ids))
    )
    sup_name_map = {sid: name for sid, name in sup_result.all()}

    suppliers = []
    for snap in snaps:
        dimensions = {
            key: DimensionDetail(
                raw_value=val.get("raw_value"),
                risk_index=val.get("risk_index"),
                polarity=val.get("polarity", "higher_is_risk"),
                source=val.get("source") or "missing",
                rule_version=val.get("rule_version"),
                source_record_numbers=val.get("source_record_numbers", []),
                evidence=val.get("evidence"),
            )
            for key, val in _visible_dimensions(snap.dimensions, snap.product_line_code).items()
        }
        suppliers.append(ComparisonSupplier(
            supplier_id=snap.supplier_id,
            supplier_name=sup_name_map.get(snap.supplier_id, str(snap.supplier_id)),
            dimensions=dimensions,
        ))

    return ComparisonResponse(period=period, suppliers=suppliers)


async def _export_data(db, product_line_code, period, scope, *, details):
    # Neither format displays previous-period differences. Read current snapshots
    # and names exactly once, with the same access filters as the interactive map.
    snapshot = SupplyChainRiskSnapshot
    vendor = aliased(Supplier)
    query = _snapshot_query(select(snapshot, vendor.name.label("supplier_name"))
                            .join(vendor, vendor.supplier_id == snapshot.supplier_id), scope, product_line_code)
    query = query.where(snapshot.snapshot_period == period).order_by(snapshot.supplier_id, snapshot.snapshot_id)
    if details:
        start = date.fromisoformat(f"{period}-01")
        end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
        alert = SupplierRiskAlert
        latest = aliased(SupplierRiskAlert)
        line = aliased(ProductLine)
        key = func.coalesce(snapshot.product_line_code, vendor.product_scope)
        alert_id = select(latest.alert_id).where(
            latest.supplier_id == vendor.supplier_id, latest.factory_id == vendor.factory_id,
            latest.product_line_code.is_not_distinct_from(key),
            latest.snapshot_date >= start, latest.snapshot_date < end,
        ).order_by(latest.snapshot_date.desc(), latest.created_at.desc(), latest.alert_id).limit(1).correlate(
            snapshot, vendor,
        ).scalar_subquery()
        query = (query.add_columns(
            vendor.supplier_no, Factory.name.label("factory_name"), line.name.label("line_name"),
            alert.alert_id, alert.status, alert.workflow_data, alert.handled_by,
            SupplierSCAR.scar_no, CAPAEightD.document_no.label("capa_no"),
        ).outerjoin(Factory, Factory.id == vendor.factory_id)
            .outerjoin(line, (line.code == snapshot.product_line_code) & (line.factory_id == vendor.factory_id))
            .outerjoin(alert, alert.alert_id == alert_id)
            .outerjoin(SupplierSCAR, (SupplierSCAR.scar_id == alert.linked_scar_id)
                       & (SupplierSCAR.factory_id == vendor.factory_id) & (SupplierSCAR.supplier_id == vendor.supplier_id))
            .outerjoin(CAPAEightD, (CAPAEightD.report_id == alert.linked_capa_id)
                       & (CAPAEightD.factory_id == vendor.factory_id)))
    records = await ReportBudget().fetch(db, query)
    names = {record[0].supplier_id: record.supplier_name for record in records}
    heatmap = _assemble_heatmap(period, product_line_code, [record[0] for record in records], names, {})
    return heatmap, records


def _csv(heatmap):
    import csv
    from io import StringIO

    output = StringIO()
    writer = csv.writer(output)
    remaining = MAX_SOURCE_BYTES
    def write(values):
        nonlocal remaining
        start = output.tell()
        writer.writerow([csv_safe_value(value) for value in values])
        output.seek(start)
        remaining -= len(output.read().encode("utf-8"))
        if remaining < 0:
            raise too_large()

    write(["供应商"] + [c.label for c in heatmap.columns] + [c.label + "(来源)" for c in heatmap.columns])
    for row in heatmap.rows:
        write([row.supplier_name, *[cell.value if cell.value is not None else "" for cell in row.cells],
               "", *[cell.source for cell in row.cells]])
    output.seek(0)
    return output


async def export_heatmap(
    db: AsyncSession,
    product_line_code: Optional[str],
    period: Optional[str],
    format: str,
    *,
    scope: RiskMapScope | RequestScope | None = None,
) -> StreamingResponse:
    """Stream only after the entire authorized export fits the budget."""
    heatmap, records = await _export_data(db, product_line_code, period or current_period(), scope, details=format == "excel")
    if format == "excel":
        from app.services.supply_chain_risk_map.report import build_workbook

        return StreamingResponse(
            BytesIO(await build_workbook(heatmap, records)),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=risk_map_{heatmap.period}.xlsx"},
        )
    return StreamingResponse(
        await asyncio.to_thread(_csv, heatmap),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=risk_map_{heatmap.period}.csv"},
    )


def _risk_level(score: float | None) -> str | None:
    if score is None:
        return None
    if score <= 30:
        return "low"
    if score <= 60:
        return "medium"
    if score <= 80:
        return "high"
    return "critical"
