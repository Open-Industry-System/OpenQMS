"""WB-02–06 scope, source provenance, drilldown and cutoff gates.

The quality_data and scoped source metadata extend the existing dashboard summary
contract. The module requests also exercise the current independent read paths.
"""

from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, event

from app.core.permissions import Module
from app.models.audit import AuditLog
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.role import RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.user import User

pytestmark = pytest.mark.requires_db

SUMMARY = "/api/dashboard/summary"
IQC = "/api/iqc/inspections"
SCAR = "/api/scars"
CAPA = "/api/capa"
TZ = ZoneInfo("Asia/Shanghai")
JUDGMENT = datetime(2026, 11, 20, 14, tzinfo=TZ)
START = date(2026, 11, 1)
END = date(2026, 11, 30)
CUTOFF = datetime(2026, 12, 1, 0, tzinfo=TZ)


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def source_scope(case, line, factory_id):
    line = line or case.line
    if factory_id is None:
        factory_id = case.other_factory_id if line == case.other_factory_line else case.factory_id
    return line, factory_id


async def add_supplier(case, *, line=None, factory_id=None, **overrides):
    line, factory_id = source_scope(case, line, factory_id)
    tag = uuid4().hex[:10]
    values = {
        "factory_id": factory_id, "supplier_no": f"WB-{tag}", "name": "PV-42 密封圈供应商",
        "short_name": f"WB-{tag}", "status": "approved", "product_scope": line, "created_by": case.engineer_id,
    }
    supplier = Supplier(**(values | overrides))
    case.db.add(supplier)
    await case.db.flush()
    return supplier


async def add_inspection(case, supplier=None, *, line=None, factory_id=None, **overrides):
    if supplier is None:
        supplier = await add_supplier(case, line=line, factory_id=factory_id)
    result = overrides.get("inspection_result", "rejected")
    state = overrides.get("status", "judged")
    at = overrides.get("judged_at", JUDGMENT)
    values = {
        "inspection_no": f"IQC-WB-{uuid4().hex[:10]}", "supplier_id": supplier.supplier_id,
        "factory_id": supplier.factory_id, "product_line_code": supplier.product_scope,
        "part_no": "OR-PV42", "lot_no": "L1120", "lot_qty": 500, "sample_qty": 32,
        "status": state, "inspection_result": result, "defect_qty": 3 if result in {"rejected", "concession"} else 0,
        "inspection_date": (at or JUDGMENT).date(), "judged_at": at if state == "judged" else None,
        "judged_by": case.engineer_id if state == "judged" else None, "created_at": at or JUDGMENT,
    }
    inspection = IqcInspection(**(values | overrides))
    case.db.add(inspection)
    await case.db.flush()
    return inspection


async def add_scar(case, supplier=None, *, line=None, factory_id=None, **overrides):
    if supplier is None:
        supplier = await add_supplier(case, line=line, factory_id=factory_id)
    status = overrides.get("status", "in_progress")
    values = {
        "scar_no": f"SCAR-WB-{uuid4().hex[:10]}", "supplier_id": supplier.supplier_id,
        "factory_id": supplier.factory_id, "product_line_code": supplier.product_scope,
        "source_type": "iqc" if overrides.get("source_id") else "manual", "description": "L1120 密封圈来料尺寸异常",
        "status": status, "created_at": JUDGMENT,
        "issued_date": None if status in {"draft", "pending_approval"} else JUDGMENT.date(),
        "issued_by": None if status in {"draft", "pending_approval"} else case.engineer_id,
        "due_date": date(2026, 12, 15),
    }
    scar = SupplierSCAR(**(values | overrides))
    case.db.add(scar)
    await case.db.flush()
    return scar


def window(**overrides):
    return {"period_start": START.isoformat(), "period_end": END.isoformat(), "as_of": CUTOFF.isoformat()} | overrides


async def read_summary(case, headers=None, **params):
    return checked(await case.api.get(SUMMARY, headers=headers or case.manager, params=params))


def metrics(summary):
    assert "quality_data" in summary, f"工作台缺少质量数据字段，已返回 {sorted(summary)}"
    return summary["quality_data"]


async def seed_scoped_metrics(case):
    for factory, line, scar_status in (
        (case.factory_id, case.line, "pending_approval"),
        (case.factory_id, case.other_line_code, None),
        (case.other_factory_id, case.other_factory_line, "in_progress"),
    ):
        await case.add_capa(factory_id=factory, product_line_code=line, created_at=JUDGMENT)
        supplier = await add_supplier(case, line=line, factory_id=factory)
        inspection = await add_inspection(case, supplier)
        if scar_status:
            await add_scar(case, supplier, status=scar_status, source_id=inspection.inspection_id)


@pytest.mark.parametrize("region", ["all", "suzhou", "ningbo"])
async def test_wb02_scoped_summary_returns_expected_business_counts(wb, region):
    await seed_scoped_metrics(wb)
    filters, expected = {
        "all": ({}, (2, 2, 2)),
        "suzhou": ({"factory_id": str(wb.factory_id), "product_line": wb.line}, (1, 1, 1)),
        "ningbo": ({"factory_id": str(wb.other_factory_id), "product_line": wb.other_factory_line}, (1, 1, 1)),
    }[region]
    summary = await read_summary(wb, **window(**filters))
    actual = metrics(summary)
    assert tuple(actual[key]["count"] for key in ("open_capa", "abnormal_iqc", "active_scar")) == expected
    for item in actual.values():
        assert item["status"] == "known"


@pytest.mark.parametrize("region", ["suzhou", "ningbo", "all"])
async def test_wb02_native_pending_capa_counts_apply_two_scope_dimensions(wb, region):
    await wb.add_capa(created_at=JUDGMENT)
    await wb.add_capa(factory_id=wb.factory_id, product_line_code=wb.other_line_code)
    await wb.add_capa(factory_id=wb.other_factory_id, product_line_code=wb.other_factory_line)
    filters, expected = {
        "suzhou": ({"factory_id": str(wb.factory_id)}, 1),
        "ningbo": ({"factory_id": str(wb.other_factory_id)}, 1),
        "all": ({}, 2),
    }[region]
    actual = await read_summary(wb, **filters)
    assert actual["pending_breakdown"]["capa"] == expected


@pytest.mark.parametrize("case", ["different_factory", "ungranted_line", "ungranted_factory", "inactive_line"])
async def test_wb02_invalid_factory_or_line_is_refused_explicitly(wb, case):
    if case == "inactive_line":
        line = await wb.db.get(ProductLine, wb.line)
        line.is_active = False
        await wb.db.flush()
    headers, factory, line = {
        "different_factory": (wb.manager, wb.factory_id, wb.other_factory_line),
        "ungranted_line": (wb.manager, wb.factory_id, wb.other_line_code),
        "ungranted_factory": (wb.engineer, wb.other_factory_id, wb.other_factory_line),
        "inactive_line": (wb.engineer, wb.factory_id, wb.line),
    }[case]
    response = await wb.api.get(SUMMARY, headers=headers, params={"factory_id": str(factory), "product_line": line})
    if response.is_success:
        data = response.json()
        assert data.get("scope_status") in {"invalid_scope", "no_access", "inactive_line"}, data
        assert not data.get("my_tasks") and not data.get("quality_data")
    else:
        assert response.status_code in {400, 403, 404, 422}, response.text


async def test_wb02_no_granted_line_is_distinct_from_an_authorized_empty_line(wb):
    await wb.db.execute(delete(UserProductLine).where(UserProductLine.user_id == wb.engineer_id))
    await wb.db.flush()
    available = await read_summary(wb, wb.viewer, **window(product_line=wb.other_line_code))
    denied = await wb.api.get(SUMMARY, headers=wb.engineer, params=window())
    if denied.is_success:
        assert denied.json().get("scope_status") == "no_access", denied.json()
    else:
        assert denied.status_code in {403, 404}
    assert metrics(available)["open_capa"]["count"] == 0


async def test_wb02_native_summary_does_not_count_capa_after_source_permission_revoked(wb):
    await wb.add_capa()
    before = await read_summary(wb, wb.engineer, product_line=wb.line)
    assert before["pending_breakdown"]["capa"] == 1
    actor = await wb.db.get(User, wb.engineer_id)
    await wb.db.execute(delete(RolePermission).where(
        RolePermission.role_id == actor.role_id, RolePermission.module == Module.CAPA,
    ))
    await wb.db.flush()

    source = await wb.api.get(CAPA, headers=wb.engineer, params={"product_line": wb.line})
    assert source.status_code in {403, 404}, source.text
    after = await read_summary(wb, wb.engineer, product_line=wb.line)
    assert after.get("pending_breakdown", {}).get("capa", 0) == 0, "源模块撤权后，工作台仍返回该模块的数量"


async def test_wb03_native_pending_count_excludes_closed_and_archived_capa(wb):
    await wb.add_capa(status="D4_ROOT_CAUSE")
    await wb.add_capa(status="D8_APPROVAL_PENDING")
    await wb.add_capa(status="D8_CLOSURE")
    await wb.add_capa(status="ARCHIVED")
    row = await read_summary(wb, wb.engineer, product_line=wb.line)
    assert row["pending_breakdown"]["capa"] == 2


async def test_wb03_rollup_counts_formal_sources_and_deduplicates_follow_up_inspections(wb):
    supplier = await add_supplier(wb)
    open_capa = await wb.add_capa(status="D4_ROOT_CAUSE", created_at=JUDGMENT)
    await wb.add_capa(status="D8_CLOSURE", created_at=JUDGMENT)
    original = await add_inspection(wb, supplier)
    await add_inspection(wb, supplier, inspection_result="concession", re_inspection=True,
                         parent_inspection_id=original.inspection_id)
    await add_inspection(wb, supplier, status="pending", inspection_result="pending", lot_no="L-PENDING")
    submitted = await add_scar(wb, supplier, status="pending_approval", source_id=original.inspection_id)
    in_progress = await add_scar(wb, supplier, status="in_progress")
    await add_scar(wb, supplier, status="draft")
    await add_scar(wb, supplier, status="closed", closed_date=date(2026, 11, 25))
    actual = metrics(await read_summary(wb, wb.engineer, **window(product_line=wb.line)))
    expected = {"open_capa": {str(open_capa.report_id)}, "abnormal_iqc": {str(original.inspection_id)},
                "active_scar": {str(submitted.scar_id), str(in_progress.scar_id)}}
    for key, identifiers in expected.items():
        assert actual[key]["count"] == len(identifiers)
        assert set(actual[key]["source_ids"]) == identifiers


async def test_wb03_native_scar_list_distinguishes_selected_states_and_other_line(wb):
    supplier = await add_supplier(wb)
    open_scar = await add_scar(wb, supplier, status="in_progress")
    await add_scar(wb, supplier, status="closed")
    await add_scar(wb, supplier, status="draft")
    await add_scar(wb, line=wb.other_line_code, status="in_progress")
    values = checked(await wb.api.get(SCAR, headers=wb.engineer, params={"status": "open,in_progress"}))
    assert [row["scar_id"] for row in values["items"]] == [str(open_scar.scar_id)] and values["total"] == 1


async def test_wb04_known_zero_is_numeric_and_has_empty_supporting_rows(wb):
    await add_scar(wb, status="in_progress")
    zero = metrics(await read_summary(wb, wb.viewer, **window(product_line=wb.other_line_code)))["active_scar"]
    assert (zero["status"], zero["count"], zero["source_ids"]) == ("known", 0, [])


@pytest.mark.parametrize("regions", ["single", "combined"])
async def test_wb04_source_timeout_is_not_zero_and_leaves_other_metrics_visible(wb, regions):
    await seed_scoped_metrics(wb)
    connection = await wb.db.connection()

    def fail_scar_source(_connection, _cursor, statement, parameters, _context, _many):
        if "from supplier_scars" not in " ".join(statement.lower().split()):
            return
        bound = str(parameters)
        targets_suzhou = str(wb.factory_id) in bound or wb.line in bound
        targets_ningbo = str(wb.other_factory_id) in bound or wb.other_factory_line in bound
        if regions == "combined" and targets_suzhou and not targets_ningbo:
            return
        raise TimeoutError("测试模拟 SCAR 来源查询超时")

    event.listen(connection.sync_connection, "before_cursor_execute", fail_scar_source)
    try:
        scope = {"factory_id": str(wb.other_factory_id), "product_line": wb.other_factory_line} if regions == "single" else {}
        actual = metrics(await read_summary(wb, **window(**scope)))
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", fail_scar_source)
    assert actual["active_scar"]["status"] == ("unavailable" if regions == "single" else "partial")
    assert actual["active_scar"]["count"] is None
    assert actual["open_capa"]["status"] == "known" and actual["abnormal_iqc"]["status"] == "known"
    if regions == "combined":
        assert actual["active_scar"]["known_count"] == 1
    recovered = metrics(await read_summary(wb, **window(**scope)))["active_scar"]
    assert recovered["status"] == "known" and recovered["count"] == (1 if regions == "single" else 2)


async def test_wb05_native_iqc_source_list_preserves_factory_line_and_period(wb):
    supplier = await add_supplier(wb)
    row = await add_inspection(wb, supplier)
    await add_inspection(wb, supplier, judged_at=datetime(2026, 12, 2, tzinfo=TZ))
    await add_inspection(wb, supplier, inspection_result="accepted", lot_no="L1201")
    await add_inspection(wb, line=wb.other_line_code)
    await add_inspection(wb, line=wb.other_factory_line)
    result = checked(await wb.api.get(IQC, headers=wb.manager, params={
        "factory_id": str(wb.factory_id), "product_line_code": wb.line,
        "date_from": START.isoformat(), "date_to": END.isoformat(), "status": "judged", "inspection_result": "rejected",
    }))
    assert result["total"] == 1 and [item["inspection_id"] for item in result["items"]] == [str(row.inspection_id)]


async def test_wb05_metric_drilldown_reconciles_to_same_business_record(wb):
    original = await add_inspection(wb)
    await add_inspection(wb, line=wb.other_line_code)
    await add_inspection(wb, line=wb.other_factory_line)
    await add_inspection(wb, judged_at=datetime(2026, 12, 2, tzinfo=TZ))
    actual = metrics(await read_summary(wb, **window(factory_id=str(wb.factory_id), product_line=wb.line)))["abnormal_iqc"]
    assert actual["count"] == 1 and actual["source_ids"] == [str(original.inspection_id)]
    assert (actual["period_start"], actual["period_end"]) == (START.isoformat(), END.isoformat())
    drilldown = parse_qs(urlsplit(actual["detail_url"]).query)
    assert drilldown["factory_id"] == [str(wb.factory_id)]
    assert drilldown.get("product_line_code", drilldown.get("product_line")) == [wb.line]
    assert drilldown.get("date_from", drilldown.get("period_start")) == [START.isoformat()]
    assert drilldown.get("date_to", drilldown.get("period_end")) == [END.isoformat()]
    # A normal API request to the source verifies the cited record is a real
    # inspection in the scoped period, without relying on the UI route shape.
    row = checked(await wb.api.get(f"{IQC}/{original.inspection_id}", headers=wb.manager))
    assert (row["lot_no"], row["product_line_code"], row["inspection_result"]) == ("L1120", wb.line, "rejected")


@pytest.mark.parametrize(("old_state", "new_state", "before_count"), [
    ("D8_APPROVAL_PENDING", "D8_CLOSURE", 1),
    ("D8_CLOSURE", "D4_ROOT_CAUSE", 0),
])
async def test_wb06_cutoff_replays_closure_and_approved_reopening(wb, old_state, new_state, before_count):
    changed_at = datetime(2026, 12, 1, 10, tzinfo=TZ)
    report = await wb.add_capa(status=new_state, created_at=JUDGMENT, updated_at=changed_at)
    wb.db.add(AuditLog(
        table_name="capa_eightd", record_id=report.report_id, factory_id=wb.factory_id,
        action="TRANSITION", changed_fields={"old_status": old_state, "new_status": new_state},
        operated_at=changed_at, operated_by=wb.manager_id,
    ))
    await wb.db.flush()
    before = metrics(await read_summary(wb, **window(product_line=wb.line)))["open_capa"]
    after = metrics(await read_summary(wb, **window(product_line=wb.line, as_of=changed_at.isoformat())))["open_capa"]
    ids = [str(report.report_id)]
    assert (before["count"], before["source_ids"]) == (before_count, ids if before_count else [])
    assert (after["count"], after["source_ids"]) == (1 - before_count, [] if before_count else ids)
    assert datetime.fromisoformat(before["as_of"]) == CUTOFF and datetime.fromisoformat(after["as_of"]) == changed_at


async def test_wb06_iqc_business_date_is_formal_judgment_at_local_month_boundary(wb):
    supplier = await add_supplier(wb)
    ready = await add_inspection(wb, supplier, judged_at=datetime(2026, 11, 30, 23, 59, tzinfo=TZ),
                                 inspection_date=date(2026, 11, 29), lot_no="L1129")
    await add_inspection(wb, supplier, judged_at=CUTOFF, inspection_date=date(2026, 11, 30), lot_no="L1130")
    earlier = await add_inspection(wb, supplier, judged_at=datetime(2026, 11, 1, 0, tzinfo=TZ),
                                   inspection_date=date(2026, 10, 31), lot_no="L1031")
    result = metrics(await read_summary(wb, **window(product_line=wb.line)))["abnormal_iqc"]
    assert set(result["source_ids"]) == {str(ready.inspection_id), str(earlier.inspection_id)}
    assert result["count"] == 2


async def test_wb06_judgment_period_filter_independently_reconciles_iqc_ledger(wb):
    supplier = await add_supplier(wb)
    first = await add_inspection(wb, supplier, judged_at=datetime(2026, 11, 1, 0, tzinfo=TZ),
                                 inspection_date=date(2026, 10, 31), lot_no="L1031")
    next_period = await add_inspection(wb, supplier, judged_at=CUTOFF,
                                       inspection_date=date(2026, 11, 30), lot_no="L1130")
    result = checked(await wb.api.get(IQC, headers=wb.engineer, params={
        "factory_id": str(wb.factory_id), "product_line_code": wb.line,
        "date_from": START.isoformat(), "date_to": END.isoformat(), "date_basis": "judged_at",
        "status": "judged", "inspection_result": "rejected",
    }))
    selected = {item["inspection_id"] for item in result["items"]}
    assert selected == {str(first.inspection_id)}, f"按正式判定归期时，错纳入次月 {next_period.inspection_id}: {selected}"


async def _set_dashboard_permissions(wb, permissions):
    user = await wb.db.get(User, wb.engineer_id)
    await wb.db.execute(delete(RolePermission).where(RolePermission.role_id == user.role_id))
    wb.db.add_all([
        RolePermission(role_id=user.role_id, module=module, permission_level=level)
        for module, level in permissions.items()
    ])
    await wb.db.flush()


async def _dashboard(wb, path="", **params):
    return checked(await wb.api.get("/api/dashboard" + path, headers=wb.engineer, params=params))


async def test_wb02_customer_qe_cannot_read_or_query_supplier_inspections(wb):
    from app.seed import PERMISSION_MATRIX

    supplier = await add_supplier(wb)
    await add_inspection(wb, supplier)
    await _set_dashboard_permissions(wb, PERMISSION_MATRIX["customer_qe"])
    statements = []
    connection = (await wb.db.connection()).sync_connection

    def observe(_conn, _cursor, statement, *_):
        statements.append(statement.lower())

    event.listen(connection, "before_cursor_execute", observe)
    try:
        assert (await _dashboard(wb, "/alerts"))["high_ppm_suppliers"] == []
        widgets = await _dashboard(wb, "/widgets", types="alert_high_ppm_suppliers,supplier_ppm_trend")
        assert not widgets["supplier"] and not widgets["alerts"] and not widgets["errors"]
        layout = await _dashboard(wb, "/layout")
        assert not any(w["type"] == "alert_high_ppm_suppliers" for w in layout["layout_config"]["lg"])
    finally:
        event.remove(connection, "before_cursor_execute", observe)
    assert statements and not any("iqc_inspections" in sql for sql in statements)


@pytest.mark.parametrize("revoked", ["supplier", "iqc", "customer_quality"])
async def test_wb02_ppm_checks_each_source_and_scope_on_every_request(wb, revoked):
    supplier = await add_supplier(wb)
    await add_inspection(wb, supplier)
    await add_inspection(wb, line=wb.other_line_code)
    await add_inspection(wb, line=wb.other_factory_line)
    permissions = dict.fromkeys(["dashboard", "supplier", "iqc", "customer_quality"], 1)
    await _set_dashboard_permissions(wb, permissions)
    expected = [{"supplier_id": str(supplier.supplier_id), "supplier_name": supplier.name, "ppm": 6000.0}]
    types = "supplier_ppm_trend,alert_high_ppm_suppliers"
    assert (await _dashboard(wb, "/alerts"))["high_ppm_suppliers"] == expected
    widgets = await _dashboard(wb, "/widgets", types=types)
    assert widgets["supplier"]["ppm_trend"] == widgets["alerts"]["high_ppm_suppliers"] == expected
    await _set_dashboard_permissions(wb, permissions | {revoked: 0})
    assert not (await _dashboard(wb, "/alerts"))["high_ppm_suppliers"]
    widgets = await _dashboard(wb, "/widgets", types=types)
    assert not widgets["alerts"] and not widgets["errors"]
    # Raw PPM uses supplier + IQC only. Comparing against a customer target needs all three.
    assert widgets["supplier"] == ({"ppm_trend": expected} if revoked == "customer_quality" else {})


async def test_wb02_legacy_kpi_trends_alerts_and_widgets_check_each_source(wb):
    from app.models.fmea import FMEADocument

    report = await wb.add_capa(due_date=date(2000, 1, 1))
    await wb.add_capa(factory_id=wb.other_factory_id, due_date=date(2000, 1, 1))
    await wb.add_capa(product_line_code=wb.other_line_code, due_date=date(2000, 1, 1))
    fmea = FMEADocument(
        document_no=f"WB-{uuid4().hex[:12]}", title="Failure record",
        product_line_code=wb.line, factory_id=wb.factory_id, created_by=wb.engineer_id,
        graph_data={
            "nodes": [
                {"id": "m", "type": "FailureMode", "name": "scoped-failure"},
                {"id": "e", "type": "FailureEffect", "severity": 10},
                {"id": "c", "type": "FailureCause", "occurrence": 5},
                {"id": "d", "type": "DetectionControl", "detection": 5},
            ],
            "edges": [
                {"source": "m", "target": "e", "type": "EFFECT_OF"},
                {"source": "c", "target": "m", "type": "CAUSE_OF"},
                {"source": "c", "target": "d", "type": "DETECTED_BY"},
            ],
        },
    )
    wb.db.add(fmea)
    permissions = dict.fromkeys(["dashboard", "fmea", "capa", "special_characteristic", "management_review"], 1)
    await _set_dashboard_permissions(wb, permissions)
    routes = await _dashboard(wb)
    assert routes["kpi"]["total_capa"] == routes["kpi"]["high_rpn_count"] == 1
    assert {"total_safety", "management_review"} <= routes["kpi"].keys()
    assert (await _dashboard(wb, "/trends"))["capa_by_status"]["open"] == 1
    alerts = await _dashboard(wb, "/alerts")
    assert alerts["high_rpn_fmeas"][0]["fmea_id"] == str(fmea.fmea_id)
    assert [item["report_id"] for item in alerts["overdue_capas"]] == [str(report.report_id)]

    await _set_dashboard_permissions(wb, {"dashboard": 1, "capa": 1})
    kpi = await _dashboard(wb, "/kpi")
    assert set(kpi) == {"total_capa", "open_capa", "overdue_capa"}
    alerts = await _dashboard(wb, "/alerts")
    assert not alerts["high_rpn_fmeas"] and len(alerts["overdue_capas"]) == 1
    await _set_dashboard_permissions(wb, {"dashboard": 1})
    assert await _dashboard(wb) == {"kpi": {}, "trends": {}, "alerts": []}
    assert await _dashboard(wb, "/trends") == {}
    assert not any((await _dashboard(wb, "/alerts")).values())
    widgets = await _dashboard(wb, "/widgets", types="kpi_pending_actions,alert_overdue_capa,alert_high_rpn_fmea")
    assert not widgets["alerts"] and not widgets["errors"]
    assert widgets["kpi"]["pending_actions"] == widgets["kpi"]["high_risk_items"] == 0
