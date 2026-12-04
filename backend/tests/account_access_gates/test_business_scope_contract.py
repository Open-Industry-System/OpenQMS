"""AUTH-11–16 business authorization at the current authenticated endpoints."""

from datetime import UTC, date, datetime
from io import BytesIO
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import select, text

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.iqc_inspection import IqcInspection
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.product_line import ProductLine
from app.models.role import RolePermission
from app.models.supplier import Supplier, SupplierEvaluation
from app.models.user import User
from app.services.version_service import compute_pg_jsonb_hash

pytestmark = pytest.mark.requires_db

IQC = "/api/iqc/inspections"
CAPA = "/api/capa"
SUMMARY = "/api/dashboard/summary"
TASKS = "/api/dashboard/tasks"
SEARCH = "/api/search/semantic"
SUPPLIER_EXPORT = "/api/suppliers/quality/export"
DENIED = {403, 404}
WINDOW = {"start_date": "2026-11-01", "end_date": "2026-11-30"}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def assert_denied(response, *private_fields):
    detail = response.text[:300] if "json" in response.headers.get("content-type", "") else response.headers
    assert response.status_code in DENIED, f"HTTP {response.status_code}: {detail}"
    for field in private_fields:
        assert str(field) not in response.text


def region(case, name):
    return {
        "controls": (case.factory_id, case.other_line_code),
        "pump": (case.factory_id, case.line),
        "seals": (case.other_factory_id, case.other_factory_line),
    }[name]


async def add_inspection(case, name, *, status="judged"):
    factory, line = region(case, name)
    lot = {"controls": "C1125", "pump": "L1120", "seals": "N1118"}[name]
    supplier = Supplier(
        factory_id=factory, supplier_no=f"AUTH-S-{uuid4().hex[:10]}", name=f"{lot} 供方",
        short_name=f"AUTH-{lot}", status="approved", product_scope=line, created_by=case.admin_id,
    )
    case.db.add(supplier)
    await case.db.flush()
    judged = status == "judged"
    record = IqcInspection(
        inspection_no=f"AUTH-IQC-{uuid4().hex[:12]}", supplier_id=supplier.supplier_id,
        factory_id=factory, product_line_code=line, part_no=f"AUTH-{lot}", part_name=f"{lot} 来料", part_revision="B",
        lot_no=lot, lot_qty=500, sample_qty=32, status=status, inspection_result="rejected" if judged else "pending",
        defect_qty=3 if judged else 0, inspection_date=date(2026, 11, 25),
        judged_by=case.engineer_id if judged else None,
        judged_at=datetime(2026, 11, 25, 8, tzinfo=UTC) if judged else None,
    )
    case.db.add(record)
    await case.db.flush()
    return record, supplier


async def add_report(case, name, *, status="D4_ROOT_CAUSE"):
    factory, line = region(case, name)
    record = CAPAEightD(
        factory_id=factory, product_line_code=line, document_no=f"AUTH-8D-{uuid4().hex[:12]}",
        title=f"来料尺寸复核 {name}", status=status, severity="general", created_by=case.engineer_id,
        d1_team=[{"name": "林艳", "role": "负责人"}], d2_description="L1120 尺寸超限，影响 500 件",
        d3_interim="隔离库存并抽检", d4_root_cause="核验工装磨损", d5_correction="更换工装",
        d6_verification="连续三批无复发", d7_prevention="更新点检表", d8_closure="周敏批准",
    )
    case.db.add(record)
    await case.db.flush()
    return record


async def add_review_task(case, name, description="质量改善跟进"):
    factory, line = region(case, name)
    signed_at = datetime(2026, 11, 26, 8, tzinfo=UTC)
    review = ManagementReview(
        factory_id=factory, product_line_code=line, doc_no=f"AUTH-MR-{uuid4().hex[:12]}",
        title="来料异常评审", review_date=signed_at.date(), actual_date=signed_at.date(),
        status="closed", report_status="final",
        chair_person_id=case.manager_id, created_by=case.manager_id,
    )
    case.db.add(review)
    await case.db.flush()
    case.db.add(ReviewReport(
        review_id=review.review_id, version_no=1, content={"executive_summary": "来料异常评审与改善跟进"},
        created_by=case.manager_id, finalized_by=case.manager_id, finalized_at=signed_at,
    ))
    output = ReviewOutput(
        review_id=review.review_id, factory_id=factory, category="improvement_opportunity",
        description=description, responsible_id=case.viewer_id, status="in_progress",
        due_date=date(2026, 12, 15),
    )
    case.db.add(output)
    await case.db.flush()
    return f"/api/management-reviews/{review.review_id}/outputs", output


async def audit_entries(case, record_id):
    return (await case.db.scalars(
        select(AuditLog).where(AuditLog.record_id == record_id).order_by(AuditLog.operated_at)
    )).all()


@pytest.mark.parametrize("name", ["pump", "seals"])
async def test_auth11_iqc_details_follow_the_same_scope_as_list(auth_case, name):
    case = auth_case
    own, _ = await add_inspection(case, "controls")
    outside, _ = await add_inspection(case, name)
    own_url = f"{IQC}/{own.inspection_id}"
    outside_url = f"{IQC}/{outside.inspection_id}"
    assert checked(await case.api.get(own_url, headers=case.viewer))["lot_no"] == own.lot_no
    assert checked(await case.api.get(outside_url, headers=case.admin))["lot_no"] == outside.lot_no
    listing = checked(await case.api.get(IQC, headers=case.viewer))
    assert listing["total"] == 1 and {item["inspection_id"] for item in listing["items"]} == {str(own.inspection_id)}
    assert_denied(await case.api.get(outside_url, headers=case.viewer), outside.inspection_no, outside.part_name)


@pytest.mark.parametrize("name", ["pump", "seals"])
async def test_auth11_filters_and_stat_totals_exclude_ungranted_inspections(auth_case, name):
    case = auth_case
    own, _ = await add_inspection(case, "controls")
    outside, _ = await add_inspection(case, name)
    stats = checked(await case.api.get("/api/iqc/stats", headers=case.viewer))
    assert (stats["total_inspections"], stats["rejected_count"]) == (1, 1)
    found = checked(await case.api.get(IQC, headers=case.viewer, params={"keyword": own.lot_no}))
    assert found["total"] == 1 and found["items"][0]["inspection_id"] == str(own.inspection_id)
    empty = checked(await case.api.get(IQC, headers=case.viewer, params={"keyword": outside.lot_no}))
    assert empty["total"] == 0 and empty["items"] == []
    for endpoint in (IQC, "/api/iqc/stats"):
        filters = {"product_line_code": outside.product_line_code, "factory_id": str(outside.factory_id)}
        assert_denied(await case.api.get(endpoint, headers=case.viewer, params=filters), outside.inspection_no)


@pytest.mark.parametrize("name", ["pump", "seals"])
async def test_auth11_review_task_source_preserves_scope(auth_case, name):
    case = auth_case
    own_url, allowed = await add_review_task(case, "controls")
    outside_url, hidden = await add_review_task(case, name, description="非本人厂线的待办证据")
    assert checked(await case.api.get(own_url, headers=case.viewer))[0]["output_id"] == str(allowed.output_id)
    assert checked(await case.api.get(outside_url, headers=case.admin))[0]["output_id"] == str(hidden.output_id)
    assert_denied(await case.api.get(outside_url, headers=case.viewer), hidden.description, hidden.output_id)


@pytest.mark.parametrize("name", ["pump", "seals"])
async def test_auth11_assigned_task_inbox_lists_only_authorized_sources(auth_case, name):
    case = auth_case
    expected = set()
    for place in ("controls", name):
        url, task = await add_review_task(case, place)
        assert checked(await case.api.get(url, headers=case.admin))[0]["output_id"] == str(task.output_id)
        if place == "controls":
            expected.add(str(task.output_id))

    # Personal task projection follows the workbench gate route.
    page = checked(await case.api.get(TASKS, headers=case.viewer, params={"view": "mine"}))
    assert page["total"] == 1 and {item["source_id"] for item in page["items"]} == expected


@pytest.mark.parametrize("actor,name", [("viewer", "controls"), ("engineer", "controls"), ("engineer", "seals")])
async def test_auth12_draft_edit_checks_role_and_both_scope_dimensions(auth_case, actor, name):
    case = auth_case
    target, _ = await add_inspection(case, name, status="pending")
    url = f"{IQC}/{target.inspection_id}"
    revised_title = "客户尺寸及材料复核"
    old = checked(await case.api.get(url, headers=case.admin))
    assert old["status"] == "pending"
    response = await case.api.put(url, headers=getattr(case, actor), json={"part_name": revised_title})
    current = checked(await case.api.get(url, headers=case.admin))
    assert (current["part_name"], current["status"]) == (old["part_name"], old["status"])
    assert await audit_entries(case, target.inspection_id) == []
    assert_denied(response, target.inspection_no)


@pytest.mark.parametrize("actor,name", [("viewer", "controls"), ("engineer", "controls"), ("engineer", "seals")])
async def test_auth12_capa_draft_creation_checks_role_and_scope(auth_case, actor, name):
    case = auth_case
    request = {"document_no": f"AUTH-DRAFT-{uuid4().hex[:12]}", "title": "L1120 改善草稿", "product_line_code": case.line}
    created = checked(await case.api.post(CAPA, headers=case.engineer, json=request))
    assert (created["status"], created["product_line_code"]) == ("D1_TEAM", case.line)
    _, outside_line = region(case, name)
    rejected_request = request | {"document_no": f"AUTH-DRAFT-{uuid4().hex[:12]}", "product_line_code": outside_line}
    response = await case.api.post(CAPA, headers=getattr(case, actor), json=rejected_request)
    assert await case.db.scalar(
        select(CAPAEightD).where(CAPAEightD.document_no == rejected_request["document_no"])
    ) is None
    assert_denied(response)


@pytest.mark.parametrize("action", ["concession", "close"])
@pytest.mark.parametrize("actor,name", [("engineer", "pump"), ("manager", "controls"), ("engineer", "seals")])
async def test_auth12_ordered_approvals_and_closure_check_role_and_line(auth_case, action, actor, name, iqc_concession_payload):
    case = auth_case
    target, _ = await add_inspection(case, name)
    url = f"{IQC}/{target.inspection_id}"
    request = {"json": iqc_concession_payload | {"lot_no": target.lot_no}} if action == "concession" else {}
    before = checked(await case.api.get(url, headers=case.admin))
    assert (before["status"], before["inspection_result"]) == ("judged", "rejected")
    response = await case.api.post(f"{url}/{action}", headers=getattr(case, actor), **request)
    current = checked(await case.api.get(url, headers=case.admin))
    assert (current["status"], current["inspection_result"]) == ("judged", "rejected")
    assert current["concession"] is None
    assert await audit_entries(case, target.inspection_id) == []
    assert_denied(response, target.inspection_no)


@pytest.mark.parametrize("action", ["edit", "concession", "close"])
async def test_auth12_authorized_inspection_action_persists_reports_and_audits(auth_case, action, iqc_concession_payload):
    case = auth_case
    target, _ = await add_inspection(case, "pump", status="pending" if action == "edit" else "judged")
    url = f"{IQC}/{target.inspection_id}"
    if action == "close":
        target.inspection_result = "accepted"
        await case.db.flush()
    if action == "edit":
        changed_key, changed_value = "part_name", "有厂线授权的检验草稿"
        response = await case.api.put(url, headers=case.engineer, json={changed_key: changed_value})
        expected_actor = case.engineer_id
    elif action == "close":
        changed_key, changed_value = "status", "closed"
        response = await case.api.post(f"{url}/close", headers=case.manager)
        expected_actor = case.manager_id
    else:
        response = checked(await case.api.post(f"{url}/concession", headers=case.manager, json=iqc_concession_payload))
        persisted = checked(await case.api.get(url, headers=case.admin))
        assert persisted["inspection_result"] == response["original_inspection_result"] == "rejected"
        assert persisted["concession"] == response["concession"]
        event, = await audit_entries(case, target.inspection_id)
        assert event.operated_by == case.manager_id
        assert event.changed_fields["inventory_event_id"] == persisted["concession"]["authorization_id"]
        return
    persisted = checked(await case.api.get(url, headers=case.admin))
    assert persisted[changed_key] == changed_value
    event, = await audit_entries(case, target.inspection_id)
    assert event.operated_by == expected_actor
    assert event.changed_fields[changed_key]["after"] == changed_value
    assert checked(response)[changed_key] == changed_value


@pytest.mark.parametrize("related_name", ["controls", "seals"])
async def test_auth12_related_document_visibility_and_draft_scope_both_apply(auth_case, related_name):
    case = auth_case
    report = await add_report(case, "pump", status="D1_TEAM")
    doc_factory, doc_line = region(case, related_name)
    own_factory, own_line = region(case, "pump")
    documents = []
    for factory, line in ((own_factory, own_line), (doc_factory, doc_line)):
        doc = FMEADocument(
            factory_id=factory, product_line_code=line, document_no=f"AUTH-FMEA-{uuid4().hex[:10]}",
            title="质量改进关联 PFMEA", created_by=case.admin_id,
        )
        case.db.add(doc)
        documents.append(doc)
    await case.db.flush()
    own, hidden = documents
    url = f"{CAPA}/{report.report_id}"
    allowed = checked(await case.api.put(url, headers=case.engineer, json={"fmea_ref_id": str(own.fmea_id)}))
    assert allowed["fmea_ref_id"] == str(own.fmea_id)
    audit_before = {row.log_id for row in await audit_entries(case, report.report_id)}
    denied = await case.api.put(url, headers=case.engineer, json={"fmea_ref_id": str(hidden.fmea_id)})
    assert checked(await case.api.get(url, headers=case.admin))["fmea_ref_id"] == str(own.fmea_id)
    assert {row.log_id for row in await audit_entries(case, report.report_id)} == audit_before
    assert_denied(denied, hidden.document_no)


async def test_auth13_workbench_and_business_count_and_documents_match(auth_case):
    case = auth_case
    own = await add_report(case, "controls")
    await add_report(case, "pump")
    await add_report(case, "seals")
    rows = checked(await case.api.get(CAPA, headers=case.viewer))
    summary = checked(await case.api.get(SUMMARY, headers=case.viewer))
    assert rows["total"] == 1 and {item["report_id"] for item in rows["items"]} == {str(own.report_id)}
    assert summary["pending_breakdown"]["capa"] == rows["total"]


async def seed_search(case, monkeypatch):
    from app.main import app

    monkeypatch.setattr(app.state, "embedding_provider", None, raising=False)
    token = f"authgate{uuid4().hex[:9]}"
    dimension = await case.db.scalar(text(
        "SELECT atttypmod FROM pg_attribute "
        "WHERE attrelid = 'document_embeddings'::regclass AND attname = 'embedding'"
    ))
    vector = "[" + ",".join(["1", *(["0"] * (dimension - 1))]) + "]"
    reports = {}
    for name in ("controls", "pump", "seals"):
        report = await add_report(case, name)
        await case.db.execute(text(
            "INSERT INTO document_embeddings (entity_type, entity_id, entity_field, chunk_text, embedding, "
            "product_line_code, factory_id, embedding_model) VALUES "
            "('capa', :id, 'title', :body, CAST(:embedding AS vector), :line, :factory, 'auth-gate-fixture')"
        ), {"id": report.report_id, "body": f"{token} {report.title}", "embedding": vector,
            "line": report.product_line_code, "factory": report.factory_id})
        reports[name] = str(report.report_id)
    return {"q": token, "entity_types": "capa"}, reports


@pytest.mark.parametrize("selection", ["all", "controls", "pump", "seals"])
async def test_auth13_semantic_search_uses_scope_for_results_and_total(auth_case, monkeypatch, selection):
    case = auth_case
    args, reports = await seed_search(case, monkeypatch)
    reference = checked(await case.api.get(SEARCH, headers=case.admin, params=args))
    assert reference["total"] == 3 and {row["entity_id"] for row in reference["results"]} == set(reports.values())
    if selection != "all":
        args["product_line_code"] = region(case, selection)[1]
    result = checked(await case.api.get(SEARCH, headers=case.viewer, params=args))
    expected = {reports["controls"]} if selection in {"all", "controls"} else set()
    assert result["total"] == len(expected) and {row["entity_id"] for row in result["results"]} == expected


async def test_auth13_search_rechecks_active_product_line(auth_case, monkeypatch):
    case = auth_case
    args, reports = await seed_search(case, monkeypatch)
    args["product_line_code"] = case.other_line_code
    before = checked(await case.api.get(SEARCH, headers=case.viewer, params=args))
    assert {row["entity_id"] for row in before["results"]} == {reports["controls"]}
    line = await case.db.get(ProductLine, case.other_line_code)
    line.is_active = False
    await case.db.flush()
    result = checked(await case.api.get(SEARCH, headers=case.viewer, params=args))
    assert (result["results"], result["total"]) == ([], 0)


@pytest.mark.parametrize("name", ["pump", "seals"])
async def test_auth13_attachment_references_follow_source_scope(auth_case, name):
    case = auth_case
    for location, actor in (("controls", case.viewer), (name, case.admin)):
        report = await add_report(case, location)
        evidence = {"name": f"量测凭证-{location}.pdf", "url": f"/test-evidence/{location}.pdf"}
        case.db.add(CapaRootCauseVerification(
            capa_id=report.report_id, factory_id=report.factory_id, root_cause_text="经量测确认",
            evidence_attachments=[evidence],
        ))
        await case.db.flush()
        url = f"{CAPA}/{report.report_id}/root-cause-verifications"
        rows = checked(await case.api.get(url, headers=actor))
        assert rows[0]["evidence_attachments"] == [evidence]
        if location == name:
            assert_denied(await case.api.get(url, headers=case.viewer), evidence["name"], evidence["url"])


@pytest.mark.parametrize("name", ["pump", "seals"])
@pytest.mark.parametrize("path", ["", "/1/0"], ids=["history-list", "history-detail"])
async def test_auth13_historical_versions_keep_current_factory_and_line_gate(auth_case, name, path):
    case = auth_case
    factory, line = region(case, name)
    fmea = FMEADocument(
        factory_id=factory, product_line_code=line, document_no=f"AUTH-FMEA-{uuid4().hex[:10]}",
        title="历史质量计划", created_by=case.admin_id,
    )
    case.db.add(fmea)
    await case.db.flush()
    snapshot = {"nodes": [], "edges": [], "basis": "历史工艺失效评分依据"}
    version = FMEAVersion(
        fmea_id=fmea.fmea_id, factory_id=factory, major_no=1, minor_no=0, snapshot=snapshot,
        sha256_hash=await compute_pg_jsonb_hash(case.db, snapshot), change_type="approve",
        created_by=case.admin_id, change_summary="当前授权范围之外的版本依据",
    )
    case.db.add(version)
    await case.db.flush()
    endpoint = f"/api/fmea/{fmea.fmea_id}/versions{path}"
    initial = checked(await case.api.get(endpoint, headers=case.admin))
    if path:
        assert initial["snapshot"] == snapshot
    else:
        assert initial["total"] == 1 and initial["items"][0]["version_id"] == str(version.version_id)
    assert_denied(await case.api.get(endpoint, headers=case.viewer), version.change_summary, snapshot["basis"])


@pytest.mark.parametrize("scope_filter", ["any", "ungranted"])
async def test_auth13_mixed_supplier_export_contains_only_authorized_supplier_rows(auth_case, scope_filter):
    case = auth_case
    known = {}
    for name in ("controls", "pump", "seals"):
        _, supplier = await add_inspection(case, name)
        case.db.add(SupplierEvaluation(
            supplier_id=supplier.supplier_id, factory_id=supplier.factory_id, eval_period="2026-11",
            eval_type="monthly", quality_score=80, delivery_score=85, service_score=90, total_score=85,
            grade="B", evaluated_by=case.manager_id,
        ))
        known[name] = supplier.supplier_no
    await case.db.flush()

    def supplier_numbers(response):
        assert response.is_success, f"HTTP {response.status_code}: {response.text}"
        assert response.headers["content-type"].split(";")[0] == (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        with BytesIO(response.content) as content:
            book = load_workbook(content, read_only=True)
            try:
                return {row[1] for row in book["供应商质量排名"].iter_rows(min_row=2, values_only=True)}
            finally:
                book.close()

    reference = supplier_numbers(await case.api.get(SUPPLIER_EXPORT, headers=case.admin, params=WINDOW))
    assert set(known.values()) <= reference
    params = WINDOW | ({"product_line_code": case.line} if scope_filter == "ungranted" else {})
    response = await case.api.get(SUPPLIER_EXPORT, headers=case.viewer, params=params)
    if scope_filter == "ungranted" and not response.is_success:
        assert_denied(response, *known.values())
    else:
        expected = {known["controls"]} if scope_filter == "any" else set()
        assert supplier_numbers(response) == expected


async def set_line(case, actor_id, *, grant):
    endpoint = f"/api/admin/users/{actor_id}/product-lines"
    if grant:
        checked(await case.api.post(endpoint, headers=case.admin, json={"product_line_code": case.line}))
    else:
        checked(await case.api.delete(f"{endpoint}/{case.line}", headers=case.admin))


@pytest.mark.parametrize("operation", ["detail", "draft", "summary", "export", "approval"])
async def test_auth15_current_scope_applies_to_open_sessions_after_revoke_and_restore(auth_case, operation, iqc_concession_payload):
    case = auth_case
    inspection, _ = await add_inspection(case, "pump", status="judged" if operation == "approval" else "pending")
    report = await add_report(case, "pump", status="D8_CLOSURE" if operation == "export" else "D4_ROOT_CAUSE")
    url = f"{IQC}/{inspection.inspection_id}"
    actor, actor_id = (case.manager, case.manager_id) if operation == "approval" else (case.engineer, case.engineer_id)
    old_session = dict(actor)
    assert checked(await case.api.get(url, headers=old_session))["inspection_id"] == str(inspection.inspection_id)
    method, endpoint, args = {
        "detail": ("GET", url, {}),
        "draft": ("PUT", url, {"json": {"part_name": "撤权后禁止写入"}}),
        "summary": ("GET", SUMMARY, {"params": {"product_line": case.line}}),
        "export": ("POST", f"{CAPA}/{report.report_id}/ppt-export", {}),
        "approval": ("POST", f"{url}/concession", {"json": iqc_concession_payload}),
    }[operation]
    if operation == "summary":
        assert checked(await case.api.get(endpoint, headers=old_session, **args))["pending_breakdown"]["capa"] == 1

    await set_line(case, actor_id, grant=False)
    revoked = await case.api.request(method, endpoint, headers=old_session, **args)
    persisted = checked(await case.api.get(url, headers=case.admin))
    assert (persisted["part_name"], persisted["status"], persisted["inspection_result"]) == (
        inspection.part_name, inspection.status, inspection.inspection_result,
    )
    assert await audit_entries(case, inspection.inspection_id) == []
    assert await audit_entries(case, report.report_id) == []

    if operation == "summary" and revoked.is_success:
        empty = revoked.json()
        assert not empty.get("pending_breakdown", {}).get("capa") and not empty.get("my_tasks")
    else:
        assert_denied(revoked, inspection.inspection_no, report.document_no)

    await set_line(case, actor_id, grant=True)
    assert checked(await case.api.get(url, headers=old_session))["inspection_id"] == str(inspection.inspection_id)
    if operation == "draft":
        result = checked(await case.api.put(url, headers=old_session, json={"part_name": "恢复授权后保存草稿"}))
        assert result["part_name"] == "恢复授权后保存草稿" and result["status"] == "pending"
    elif operation == "approval":
        result = checked(await case.api.request(method, endpoint, headers=old_session, **args))
        assert result["inspection_result"] == "rejected"
        assert result["concession"]["approved_by"] == str(actor_id)
    elif operation == "export":
        result = await case.api.request(method, endpoint, headers=old_session, **args)
        assert result.is_success, result.text
        assert result.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )


async def test_auth16_existing_session_can_read_after_module_permission_downgrade(auth_case):
    case = auth_case
    inspection, _ = await add_inspection(case, "pump", status="pending")
    url = f"{IQC}/{inspection.inspection_id}"
    session = dict(case.engineer)
    user = await case.db.get(User, case.engineer_id)
    old_levels = dict((await case.db.execute(
        select(RolePermission.module, RolePermission.permission_level).where(RolePermission.role_id == user.role_id)
    )).all())
    before = checked(await case.api.get("/api/auth/me", headers=session))
    assert before["permissions"][Module.IQC] >= PermissionLevel.EDIT
    first = checked(await case.api.get(url, headers=session))
    unchanged = checked(await case.api.put(url, headers=session, json={"part_name": first["part_name"]}))
    assert unchanged["part_name"] == first["part_name"]

    new_levels = old_levels | {Module.IQC: PermissionLevel.VIEW}
    checked(await case.api.put(f"/api/admin/roles/{before['role_key']}/permissions", headers=case.admin, json={
        "permissions": [{"module": module, "level": level} for module, level in new_levels.items()],
    }))
    updated_me = checked(await case.api.get("/api/auth/me", headers=session))
    assert updated_me["permissions"] == new_levels
    current = checked(await case.api.get(url, headers=session))
    assert current["inspection_id"] == str(inspection.inspection_id)
    assert current["part_name"] == first["part_name"]
    forbidden = await case.api.put(url, headers=session, json={"part_name": "降权后不应保存"})
    assert_denied(forbidden, inspection.inspection_no)
    final = checked(await case.api.get(url, headers=case.admin))
    assert final["part_name"] == first["part_name"] and final["status"] == "pending"
    assert await audit_entries(case, inspection.inspection_id) == []
