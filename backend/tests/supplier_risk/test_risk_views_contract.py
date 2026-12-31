"""SR-14 to SR-16 through the public risk-map APIs."""

from calendar import monthrange
from datetime import date
from io import BytesIO
from uuid import UUID

import pytest
from openpyxl import load_workbook

from app.models.supplier import Supplier
from app.models.supplier_risk import SupplierRiskAlert
from app.models.supply_chain_risk_map import SupplyChainRiskSnapshot
from tests.supplier_risk.risk_workbook_gate import check_workbook

RISK_MAP = "/api/supply-chain-risk-map"
RISK = "/api/supplier-risk"
OCTOBER = "2026-10"
NOVEMBER = "2026-11"


def dimension(value, source, **evidence):
    return {"raw_value": value, "risk_index": value, "source": source} | evidence


async def snapshot(risk_case, *, line, period, ppm, delivery, score, version, supplier_id=None):
    first_day = date.fromisoformat(f"{period}-01")
    last_day = first_day.replace(day=monthrange(first_day.year, first_day.month)[1])
    definite_ppm = ppm in {0, 3333.33}
    ppm_evidence = ({"defect_qty": 5 if ppm else 0, "receipt_qty": 1500,
                     "status": "available", "threshold": 1000} if definite_ppm else {"status": "unavailable"})
    delivery_basis = {"due_lines": 4, "on_time_lines": delivery * 4 / 100, "status": "available"} if delivery is not None else {
        "status": "unavailable",
    }
    risk_case.db.add(SupplyChainRiskSnapshot(
        supplier_id=supplier_id or UUID(risk_case.supplier_id), product_line_code=line, snapshot_period=period,
        risk_score=score, risk_level="high" if score > 60 else "medium", quality_score=100,
        delivery_score=100 if delivery is not None else 0, compliance_score=0,
        ppm_value=ppm, erp_on_time_rate=delivery,
        dimensions={
            "risk_score": dimension(score, "risk_evaluation", rule_version=version),
            "ppm_value": dimension(ppm, "iqc_inspection", source_record_numbers=["IQC-OR-01"], evidence=ppm_evidence),
            "erp_on_time_rate": dimension(delivery, "erp_po" if delivery is not None else "missing",
                                         source_record_numbers=["DL-01", "DL-02", "DL-03", "DL-04"] if delivery else [],
                                         evidence=delivery_basis),
            "_assessment": {
                "rule_version": version, "start_date": first_day.isoformat(), "end_date": last_day.isoformat(),
                "supply_scope": {"manufacturing_site": "苏州制造点", "part_no": "OR-PV42", "part_revision": "B"},
                "rule_results": [
                    {"rule_id": "R01", "triggered": ppm > 1000, "evidence": {"threshold": 1000}, "detail": "PV-42 PPM 规则结果"},
                    {"rule_id": "R06", "triggered": delivery is not None and delivery < 90, "evidence": {"threshold": .9},
                     "detail": "PV-42 交付准时率规则结果"},
                ],
            },
        },
    ))
    await risk_case.db.flush()


@pytest.fixture
async def historical_map(risk_case):
    await snapshot(risk_case, line=risk_case.product_line_code, period=OCTOBER,
                   ppm=3333.33, delivery=50, score=80, version="SR-PV42-V1")
    await snapshot(risk_case, line=risk_case.product_line_code, period=NOVEMBER,
                   ppm=3333.33, delivery=None, score=50, version="SR-PV42-V2")
    return risk_case


@pytest.mark.parametrize(("period", "score", "delivery"), [
    (OCTOBER, 80, 50), (NOVEMBER, 50, None),
])
async def test_sr14_historical_map_and_drilldown_match_source_dimensions(historical_map, period, score, delivery):
    case = historical_map
    params = {"product_line_code": case.product_line_code, "period": period}
    heat = await case.api.get(f"{RISK_MAP}/heatmap", headers=case.viewer, params=params)
    detail = await case.api.get(f"{RISK_MAP}/suppliers/{case.supplier_id}", headers=case.viewer, params=params)
    assert heat.status_code == detail.status_code == 200, (heat.text, detail.text)
    assert heat.json()["period"] == detail.json()["period"] == period
    row, = [row for row in heat.json()["rows"] if row["supplier_id"] == case.supplier_id]
    cells = {cell["key"]: (cell["value"], cell["source"]) for cell in row["cells"]}
    dims = {key: (dim["raw_value"], dim["source"]) for key, dim in detail.json()["dimensions"].items()}
    assert {key: cells[key] for key in dims} == dims
    assert dims["risk_score"] == (score, "risk_evaluation")
    assert dims["ppm_value"] == (3333.33, "iqc_inspection")
    assert dims["erp_on_time_rate"] == (delivery, "erp_po" if delivery is not None else "missing")
    assert [entry["period"] for entry in detail.json()["trend"]] == (
        [OCTOBER] if period == OCTOBER else [OCTOBER, NOVEMBER]
    )


@pytest.mark.parametrize("period", [OCTOBER, NOVEMBER])
async def test_sr14_drilldown_exposes_historical_rule_and_evidence(historical_map, period):
    case = historical_map
    reply = await case.api.get(f"{RISK_MAP}/suppliers/{case.supplier_id}", headers=case.viewer,
                               params={"product_line_code": case.product_line_code, "period": period})
    assert reply.status_code == 200, reply.text
    detail = reply.json()
    expected = "SR-PV42-V1" if period == OCTOBER else "SR-PV42-V2"
    assert detail.get("rule_version", detail["dimensions"]["risk_score"].get("rule_version")) == expected, detail
    assert detail["dimensions"]["ppm_value"].get("source_record_numbers") == ["IQC-OR-01"]


async def test_sr14_comparison_uses_same_period_and_reports_missing_delivery(historical_map):
    case = historical_map
    another = Supplier(
        supplier_no=f"{case.supplier_no}-B", name="PV-42 密封圈供应商 B", short_name="PV-42 B",
        factory_id=UUID(case.factory_id), status="approved", created_by=case.manager_id,
    )
    case.db.add(another)
    await case.db.flush()
    await snapshot(case, line=case.product_line_code, period=NOVEMBER, ppm=0, delivery=100, score=10,
                   version="SR-PV42B-V1", supplier_id=another.supplier_id)
    reply = await case.api.post(f"{RISK_MAP}/suppliers/compare", headers=case.viewer,
                                params={"product_line_code": case.product_line_code, "period": NOVEMBER},
                                json={"supplier_ids": [case.supplier_id, str(another.supplier_id)]})
    assert reply.status_code == 200, reply.text
    assert reply.json()["period"] == NOVEMBER
    rows = {row["supplier_id"]: row for row in reply.json()["suppliers"]}
    assert set(rows) == {case.supplier_id, str(another.supplier_id)}
    observed = {row["dimensions"]["erp_on_time_rate"]["source"] for row in rows.values()}
    assert observed == {"missing", "erp_po"}
    versions = {row.get("rule_version", row["dimensions"]["risk_score"].get("rule_version")) for row in rows.values()}
    assert versions == {"SR-PV42-V2", "SR-PV42B-V1"}


async def test_sr14_alert_dashboard_and_map_agree_on_the_same_scope(risk_case):
    case = risk_case
    today = date.today()
    period = today.strftime("%Y-%m")
    await snapshot(case, line=case.product_line_code, period=period, ppm=3333.33, delivery=50,
                   score=80, version="SR-PV42-V1")
    alert = SupplierRiskAlert(
        supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        snapshot_date=today, risk_level="high", risk_score=80, quality_score=100, delivery_score=100,
        compliance_score=0, rule_results=[], status="open",
    )
    case.db.add(alert)
    await case.db.flush()
    params = {"product_line_code": case.product_line_code}
    heat = await case.api.get(f"{RISK_MAP}/heatmap", headers=case.viewer, params=params | {"period": period})
    listed = await case.api.get(f"{RISK}/alerts", headers=case.viewer, params=params)
    dashboard = await case.api.get(f"{RISK}/dashboard", headers=case.viewer, params=params)
    assert heat.status_code == listed.status_code == dashboard.status_code == 200
    row, = heat.json()["rows"]
    record, = listed.json()["items"]
    cell, = [cell for cell in row["cells"] if cell["key"] == "risk_score"]
    assert row["supplier_id"] == record["supplier_id"] == case.supplier_id
    assert cell["value"] == record["risk_score"] == dashboard.json()["avg_risk_score"] == 80
    assert cell["level"] == record["risk_level"] == "high"
    assert dashboard.json()["open_alert_count"] == 1


async def test_sr14_late_evidence_preserves_original_monthly_snapshot(risk_case):
    case = risk_case
    period = date.today().strftime("%Y-%m")
    await snapshot(case, line=case.product_line_code, period=period, ppm=3333.33, delivery=50,
                   score=80, version="SR-PV42-V1")
    await case.add_rule("R01", {"ppm_limit": 1000, "window_days": 90})
    # A late confirmed lot changes the latest PPM. The original reported period remains independently readable.
    await case.add_inspection(lot_qty=1500, sample_qty=1500, defect_qty=5)
    await case.add_inspection(lot_qty=1500, sample_qty=1500, defect_qty=0, inspection_result="accepted")
    params = {"product_line_code": case.product_line_code}
    detail_url = f"{RISK_MAP}/suppliers/{case.supplier_id}"
    original = await case.api.get(detail_url, headers=case.viewer, params=params | {"period": period})
    assert original.status_code == 200
    assert original.json()["dimensions"]["ppm_value"]["raw_value"] == 3333.33
    recomputed = await case.api.post(f"{RISK_MAP}/snapshots/generate", headers=case.engineer, params=params)
    assert recomputed.status_code == 200, recomputed.text
    after = await case.api.get(detail_url, headers=case.viewer, params=params | {"period": period})
    assert after.status_code == 200
    revisions = after.json().get("snapshot_revisions", [])
    assert sorted(round(row["dimensions"]["ppm_value"]["raw_value"], 2) for row in revisions) == [1666.67, 3333.33], (
        "后补来料后应分别保留原始快照和重算 PPM"
    )

async def test_sr15_public_export_contains_structured_evidence(historical_map, tmp_path):
    case = historical_map
    reply = await case.api.get(f"{RISK_MAP}/export", headers=case.viewer,
                               params={"product_line_code": case.product_line_code, "period": OCTOBER, "format": "excel"})
    assert reply.status_code == 200, reply.text
    assert reply.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    workbook = tmp_path / "risk-report.xlsx"
    workbook.write_bytes(reply.content)
    check_workbook(workbook, supplier=case.supplier_no)


@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
@pytest.mark.parametrize("view", ["heatmap", "detail", "timeline", "compare", "export"])
async def test_sr16_explicit_scope_cannot_reveal_another_lines_map(historical_map, actor, view):
    case = historical_map
    month = date.today().strftime("%Y-%m")
    if month not in {OCTOBER, NOVEMBER}:
        await snapshot(case, line=case.product_line_code, period=month, ppm=3333.33, delivery=50,
                       score=80, version="SR-PV42-V2")
    params = {"product_line_code": case.product_line_code, "period": month}
    headers = getattr(case, actor)
    if view == "compare":
        response = await case.api.post(f"{RISK_MAP}/suppliers/compare", params=params, headers=headers,
                                       json={"supplier_ids": [case.supplier_id]})
    else:
        destination = f"suppliers/{case.supplier_id}" if view == "detail" else view
        if view == "export":
            params["format"] = "excel"
        response = await case.api.get(f"{RISK_MAP}/{destination}", params=params, headers=headers)
    if response.status_code in {403, 404}:
        return
    assert response.status_code == 200, (view, response.status_code)
    if view == "export":
        book = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
        try:
            cells = {str(cell) for sheet in book.worksheets for row in sheet.values for cell in row}
            assert not {case.supplier_no, case.supplier_id, "PV-42 密封圈供应商 A"} & cells
        finally:
            book.close()
    elif view == "timeline":
        assert response.json()["supplier_count"] == 0
        assert response.json()["periods"] == []
    else:
        assert case.supplier_id not in response.text


async def test_sr16_read_only_user_cannot_generate_snapshot(historical_map):
    case = historical_map
    response = await case.api.post(f"{RISK_MAP}/snapshots/generate", headers=case.viewer,
                                   params={"product_line_code": case.product_line_code})
    assert response.status_code in {403, 404}, response.text


@pytest.mark.parametrize("format", ["csv", "excel"])
@pytest.mark.parametrize("kind", ["rows", "bytes", "output", "concurrency"])
async def test_sr15_rejects_excess_before_sending_partial_report(historical_map, monkeypatch, format, kind):
    from app.services import excel_jobs
    from app.services.report_budget import ReportBudget
    from app.services.supply_chain_risk_map import report, service

    case = historical_map
    params = {"product_line_code": case.product_line_code, "period": OCTOBER, "format": format}

    async def unexpected(*args, **kwargs):
        pytest.fail("must not start Excel worker when report was rejected")

    monkeypatch.setattr(excel_jobs, "_run", unexpected)
    if kind == "concurrency":
        with excel_jobs.excel_slot(case.manager_id):
            denied = await case.api.get(f"{RISK_MAP}/export", headers=case.manager, params=params)
        assert denied.status_code == 429 and denied.headers["retry-after"] == "5"
    else:
        if kind == "rows":
            monkeypatch.setattr(service, "ReportBudget", lambda: ReportBudget(rows=0))
        elif kind == "bytes":
            monkeypatch.setattr(service, "ReportBudget", lambda: ReportBudget(size=32))
        elif format == "excel":
            monkeypatch.setattr(report, "MAX_EXPORT_ROWS", 5)
        else:
            monkeypatch.setattr(service, "MAX_SOURCE_BYTES", 100)
        denied = await case.api.get(f"{RISK_MAP}/export", headers=case.manager, params=params)
        assert denied.status_code == 422 and denied.json()["detail"] == "REPORT_LIMIT"
    assert "content-disposition" not in denied.headers
