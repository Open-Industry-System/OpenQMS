"""SCAR-16 file proof and the independent reference workbook reader."""

import json
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook
from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.role import RolePermission
from app.models.user import User
from app.services import scar_effectiveness_service
from tests.scar_gates.scar_workbook_gate import (
    ACTION,
    CONTAINMENT,
    DEADLINES,
    KEY,
    LINKS,
    RESULTS,
    REVISIONS,
    SUMMARY,
    check_workbook,
)
from tests.scar_gates.test_scar_issue_contract import issue, ok, record_reply
from tests.scar_gates.test_scar_validation_contract import add_verification_batch

SCAR_NO = "SCAR-PV42-L1120"
FIXTURE = Path(__file__).parent / "fixtures" / "pv42-scar-report.json"


@pytest.fixture
def report_rows():
    return json.loads(FIXTURE.read_text())


def save_report(file, tables, *, backwards=False):
    book = Workbook()
    book.remove(book.active)
    try:
        for name, rows in tables.items():
            sheet = book.create_sheet(name)
            for values in rows:
                sheet.append(list(reversed(values)) if backwards else values)
        book.save(file)
    finally:
        book.close()


@pytest.mark.parametrize("backwards", [False, True])
def test_scar16_independent_report_can_recompute_closure(report_rows, tmp_path, backwards):
    output = tmp_path / "report.xlsx"
    save_report(output, report_rows, backwards=backwards)
    verified = check_workbook(output, scar_no=SCAR_NO)
    summary, = verified[SUMMARY]
    assert summary["当前状态"] == "已关闭" and summary["关闭人"] == "周敏"
    assert sum(line["实抽数"] for line in verified[RESULTS]) == 240
    assert [(line["实际数量"], line["合规数"], line["报废数"]) for line in verified[CONTAINMENT]] == [(500, 498, 2)]


def test_scar16_in_progress_file_identifies_pending_evidence(report_rows, tmp_path):
    headlines, summary = report_rows[SUMMARY]
    for field in ("关闭人", "关闭时间", "关闭结论"):
        summary[headlines.index(field)] = None
    summary[headlines.index("当前状态")] = "待验证"
    summary[headlines.index("待补证据")] = "仍缺第三批验证记录"
    report_rows[RESULTS].pop()
    report_rows[DEADLINES][-1][-1] = None
    output = tmp_path / "verification-pending.xlsx"
    save_report(output, report_rows)
    verified = check_workbook(output, scar_no=SCAR_NO)
    assert verified[SUMMARY][0]["待补证据"] == "仍缺第三批验证记录"


@pytest.mark.parametrize(("sheet", "index", "field", "value", "reason"), [
    (RESULTS, 2, None, None, "缺少独立后续批次"),
    (RESULTS, 2, "制造批", "L1121", "缺少独立后续批次"),
    (RESULTS, 2, "制造批", "L1120", "原不合格批"),
    (RESULTS, 2, "制造地点", "无锡制造点", "验证范围不一致"),
    (RESULTS, 2, "物料版本", "A", "验证范围不一致"),
    (RESULTS, 2, "计划版本", 2, "另一验证计划"),
    (RESULTS, 2, "验证日期", "2026-11-25", "超出批准窗口"),
    (RESULTS, 2, "实抽数", 79, "未达到关闭条件"),
    (RESULTS, 2, "超差数", 1, "未达到关闭条件"),
    (RESULTS, 2, "首件记录", None, "首件记录"),
    (SUMMARY, 1, "采纳回复版本", 1, "旧版供应商回复"),
    (SUMMARY, 1, "当前状态", "处理中", "未关闭单据含本轮关闭结论"),
    (SUMMARY, 1, "关闭时间", "2026-11-22T16:00:00+08:00", "时间晚于关闭"),
    (REVISIONS, 3, "录入人员", " ", "录入人员"),
    (CONTAINMENT, 1, "合规数", 497, "遏制数量无法对账"),
    (DEADLINES, 2, "截止时间", None, "截止时间"),
    (ACTION, 2, None, None, "缺少发生原因或流出原因"),
    (ACTION, 2, "实施证据", None, "实施证据"),
    (LINKS, 4, None, None, "复发报告缺少原整改链接"),
])
def test_scar16_reader_rejects_incomplete_or_contradictory_evidence(report_rows, tmp_path, sheet, index, field, value, reason):
    if field is None:
        report_rows[sheet].pop(index)
    else:
        report_rows[sheet][index][report_rows[sheet][0].index(field)] = value
    output = tmp_path / "corrupt.xlsx"
    save_report(output, report_rows)
    with pytest.raises(AssertionError, match=reason):
        check_workbook(output, scar_no=SCAR_NO)


def _read_report(reply, scar_no):
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    assert reply.headers["content-type"].split(";", 1)[0] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert "attachment" in reply.headers["content-disposition"]
    with BytesIO(reply.content) as data:
        return check_workbook(data, scar_no=scar_no)


async def _issue_scar(case, source, **details):
    created = ok(await case.api.post("/api/scars", headers=case.engineer, json=case.scar_payload(
        source_type="iqc", source_id=str(source.inspection_id),
        manufacturing_site="苏州制造点", part_revision="B", **details,
    )))
    scar = SimpleNamespace(**created)
    ok(await issue(case, scar))
    return scar


@pytest.mark.requires_db
async def test_scar16_issued_report_explicitly_displays_pending_evidence(scar_case):
    case = scar_case
    source = await case.add_inspection()
    scar = await _issue_scar(case, source, description="=1+1 是客户登记的原始问题文本")
    reply = await case.api.get(f"/api/scars/{scar.scar_id}/report", headers=case.viewer)
    report = _read_report(reply, scar.scar_no)
    summary, = report[SUMMARY]
    assert summary["当前状态"] == "待处理" and summary["关闭人"] is None
    assert summary["原始问题"] == "=1+1 是客户登记的原始问题文本"
    assert "遏制结果待收件" in summary["待补证据"]
    assert report[ACTION] == [] and report[RESULTS] == []


@pytest.mark.requires_db
async def test_scar16_legacy_closed_status_cannot_substitute_for_formal_proof(scar_case):
    case = scar_case
    scar = await case.add_scar(status="closed", closed_date=date(2026, 10, 22), resolution_summary="旧结论")
    response = await case.api.get(f"/api/scars/{scar.scar_id}/report", headers=case.viewer)
    assert response.status_code == 409
    assert "spreadsheetml" not in response.headers.get("content-type", "")


@pytest.mark.requires_db
@pytest.mark.parametrize("amended_before_close", [False, True])
async def test_scar16_formal_report_reproduces_receipt_actions_effectiveness_and_provenance(
    scar_case, monkeypatch, amended_before_close,
):
    case = scar_case
    source = await case.add_inspection(judged_by=case.manager_id, judged_at=datetime(2026, 11, 1, tzinfo=UTC))
    capa = await case.add_capa()
    original = await case.add_scar(status="closed", closed_date=date(2026, 10, 22))
    scar = await _issue_scar(
        case, source, prior_scar_id=str(original.scar_id), recurrence_at="2026-11-01T18:00:00+08:00",
    )
    detail_path = f"/api/scars/{scar.scar_id}"
    endpoint = f"{detail_path}/transition"

    async def advance(action, **fields):
        return ok(await case.api.post(endpoint, headers=case.manager, json={"action": action, **fields}))

    ok(await case.api.post(f"{detail_path}/link-capa", headers=case.manager, json={"capa_ref_id": str(capa.report_id)}))
    await advance("start")
    reviewer = await case.db.get(User, case.manager_id)
    permissions = await case.db.scalars(select(RolePermission).where(RolePermission.role_id == reviewer.role_id))
    role_permissions = {permission.module: permission for permission in permissions}
    role_permissions[Module.IQC].permission_level = PermissionLevel.APPROVE
    role_permissions[Module.ERP].permission_level = PermissionLevel.EDIT
    await case.db.flush()
    dispositions = f"/api/iqc/inspections/{source.inspection_id}/dispositions"
    for kind, quantity, reference in (("scrap", 2, "PV42-SCRAP"), ("sort", 498, "PV42-SORT")):
        operation = ok(await case.api.post(dispositions, headers=case.manager, json={
            "lot_no": source.lot_no, "type": kind, "quantity": quantity, "reason": "拒收批处置", "reference": reference,
        }))
        ok(await case.api.post(f"{dispositions}/{operation['disposition_id']}/receipts", headers=case.manager, json={
            "lot_no": source.lot_no, "quantity": quantity, "event_id": f"WAREHOUSE-{kind}", "status": "succeeded",
            "reference": reference,
        }))
    ok(await record_reply(case, scar, stage="containment", containment={
        "source_inspection_id": str(source.inspection_id), "lot_no": source.lot_no,
        "affected_positions": {"supplier_stock": 0, "in_transit": 0, "receiving_stock": 500, "already_used": 0},
        "dispositions": [{"result": "conforming", "quantity": 498, "reference": "PV42-SORT"},
                         {"result": "scrapped", "quantity": 2, "reference": "PV42-SCRAP"}],
        "evidence_refs": ["PV42-SCRAP", "PV42-SORT"], "executed_at": "2026-11-03T15:30:00+08:00",
        "responsible_person": "接收工厂仓库",
    }))
    ok(await record_reply(
        case, scar, stage="corrective_plan", request_key="corrective-r1", replaces_reply_version=1,
        received_at="2026-11-09T16:00:00+08:00", supplier_response="拟更换定位销",
    ))
    await advance("reject", reply_version=2, reason="缺少实施证据",
                  resubmission_due_at="2026-11-11T17:00:00+08:00", responsible_user_id=str(case.engineer_id))
    await advance("start")
    ok(await record_reply(
        case, scar, stage="corrective_plan", request_key="corrective-r2", replaces_reply_version=2,
        received_at="2026-11-11T16:00:00+08:00", supplier_response="换定位销并执行换模首件检查",
    ))

    causes = [{"cause_id": "R-01", "kind": "occurrence", "statement": "定位销磨损", "evidence_refs": ["定位销测量 PV42-M01"]},
              {"cause_id": "R-02", "kind": "escape", "statement": "换模首件检查漏做", "evidence_refs": ["换模日志 PV42-L01"]}]
    actions = [{
        "cause_id": item["cause_id"], "description": description, "owner_id": str(case.engineer_id),
        "manufacturing_site": "苏州制造点", "completed_on": "2026-11-11", "evidence_reference": reference,
        "document_decision": "approved_update", "document_reference": document, "document_revision": "C",
        "document_approval_reference": f"SUPPLIER-APPROVED-{document}-C",
    } for item, (description, reference, document) in zip(causes, [
        ("更换定位销", "PV42-CHANGE-1111", "CP-PV42"), ("补首件", "PV42-FAI-1111", "WI-PV42"),
    ], strict=True)]
    corrective = {"causes": causes, "actions": actions, "similar_scope_review": "复核苏州相同定位结构的另一台模具；无锡无共用工序"}
    unapproved = actions[0] | {"document_approval_reference": None}
    rejected = await case.api.post(endpoint, headers=case.manager, json={
        "action": "record_corrective_review", "reply_version": 3, "corrective_review": corrective | {"actions": [unapproved, actions[1]]},
    })
    assert rejected.status_code == 400
    await advance("record_corrective_review", reply_version=3, corrective_review=corrective)

    monkeypatch.setattr(scar_effectiveness_service, "_now", lambda: datetime(2026, 11, 12, 0, tzinfo=UTC))
    await advance("approve_verification_plan", reply_version=3, verification_plan={
        "start_on": "2026-11-12", "end_on": "2026-11-23", "manufacturing_site": "苏州制造点", "part_no": case.part_no,
        "part_revision": "B", "distinct_lot_count": 3, "samples_per_lot": 80, "max_out_of_spec_per_lot": 0,
        "requires_first_article": True,
    })
    batches = [await add_verification_batch(case, f"L112{index}", date(2026, 11, 12 + index)) for index in range(1, 4)]
    monkeypatch.setattr(scar_effectiveness_service, "_now", lambda: datetime(2026, 11, 21, tzinfo=UTC))
    await advance("record_effectiveness_submission", reply_version=3, supplier_response="三批量测及首件记录",
                  received_at="2026-11-20T13:00:00+08:00", supplier_responder="供应商质量联系人",
                  manufacturing_site="苏州制造点", channel="邮件", source_message_id="PV42-VERIFY-EML",
                  evidence_refs=["PV42-VERIFY-EML"])
    await advance("verify", reply_version=3, verification_plan_version=1, verification_batches=batches)

    async def amend_batch():
        return ok(await case.api.post(f"/api/iqc/inspections/{batches[0]['inspection_id']}/amendments", headers=case.manager, json={
            "reason": "原始样件统计复核", "change": {"sample_defect_qty": {"before": 0, "after": 1}},
            "evidence_ref": "PV42-FAI-CORRECTION", "affected_lot": "L1121",
        }))

    summary_text = "三个后续批次验证通过"
    close_request = {"resolution_summary": summary_text, "reply_version": 3, "verification_plan_version": 1}
    refused = await case.api.post(endpoint, headers=case.manager, json={"action": "close", **close_request})
    assert refused.status_code == 400
    path = f"{detail_path}/report"
    close_request["monitoring_plan"] = "供应商每周复查首件记录，连续四周零外径异常"
    if amended_before_close:
        assert (await amend_batch())["impact_review"]["scar_ids"] == [scar.scar_id]
        refused = await case.api.post(endpoint, headers=case.manager, json={"action": "close", **close_request})
        assert refused.status_code == 400 and "已更正" in refused.json()["detail"]
        pending = _read_report(await case.api.get(path, headers=case.viewer), scar.scar_no)
        assert pending[SUMMARY][0]["当前状态"] == "待验证"
        assert "来料更正" in pending[SUMMARY][0]["待补证据"] and not pending[RESULTS]
        return

    closed = await advance("close", **close_request)
    assert closed["closure"]["signed_by"] == str(case.manager_id)
    report = _read_report(await case.api.get(path, headers=case.viewer, params={"format": "xlsx"}), scar.scar_no)
    summary, = report[SUMMARY]
    assert (summary[KEY], summary["供应商编号"], summary["料号"], summary["制造批"]) == (
        scar.scar_no, case.supplier_no, source.part_no, source.lot_no,
    )
    assert summary["制造地点"] == "苏州制造点"
    assert summary["接收工厂"] in {case.factory_id, "苏州接收工厂"}
    assert summary["产品线"] in {case.product_line_code, "泵阀线"}
    assert summary["物料版本"] == "B"
    assert summary["关闭人"] == reviewer.display_name and summary["关闭结论"] == summary_text
    assert summary["采纳回复版本"] == 3 and summary["复发"] == "是"
    assert [row["处理结果"] for row in report[REVISIONS] if row["类别"] == "供应商回复"] == ["已登记", "退回", "采纳"]
    contained, = [row for row in report[CONTAINMENT] if row["实际数量"] > 0]
    assert (contained["实际数量"], contained["合规数"], contained["报废数"]) == (500, 498, 2)
    assert len(report[CONTAINMENT]) == 4
    assert set(contained["IQC成功回执"].split(" / ")) == {"WAREHOUSE-scrap", "WAREHOUSE-sort"}
    assert {line["单据号"] for line in report[LINKS]} >= {source.inspection_no, capa.document_no, original.scar_no}
    assert {line["制造批"] for line in report[RESULTS]} == {"L1121", "L1122", "L1123"}
    assert sum(line["实抽数"] for line in report[RESULTS]) == 240
    assert all((line["首件规格下限"], line["首件规格上限"], line["首件结论"]) == (9.9, 10.1, "合格") for line in report[RESULTS])
    for denied in (case.other_line, case.other_factory, case.supplier_contact):
        forbidden = await case.api.get(path, headers=denied, params={"format": "xlsx"})
        assert forbidden.status_code in {403, 404}, forbidden.status_code
        assert "spreadsheetml" not in forbidden.headers.get("content-type", "")
    assert (await amend_batch())["impact_review"]["scar_ids"] == [scar.scar_id]
    refused = await case.api.get(path, headers=case.viewer)
    assert refused.status_code == 409 and "已更正" in refused.json()["detail"]
    reopened = await advance("reopen", prior_closure_version=1, reason="撤销受已更正批次影响的关闭结论")
    assert reopened["closure"] is None and reopened["closure_history"] == [closed["closure"]]
    assert reopened["effectiveness"] is None and reopened["corrective_review"] is None
    assert reopened["effectiveness_history"] == closed["effectiveness_history"]
    pending = _read_report(await case.api.get(path, headers=case.viewer), scar.scar_no)
    assert pending[SUMMARY][0]["当前状态"] == "已重开" and pending[SUMMARY][0]["关闭人"] is None
    assert not pending[RESULTS]


@pytest.mark.requires_db
async def test_scar16_report_requires_slot_before_lookup(scar_case):
    from uuid import uuid4

    from app.services.excel_jobs import excel_slot

    path = f"/api/scars/{uuid4()}/report"
    with excel_slot(scar_case.engineer_id):
        busy = await scar_case.api.get(path, headers=scar_case.engineer)
    assert busy.status_code == 429 and busy.json()["detail"] == "EXCEL_BUSY"
    assert busy.headers["Retry-After"] == "5"
    assert (await scar_case.api.get(path, headers=scar_case.engineer)).status_code == 404


@pytest.mark.requires_db
@pytest.mark.parametrize("limit", ["history", "bytes", "expanded"])
async def test_scar16_report_rejects_excess_evidence(scar_case, monkeypatch, limit):
    from app.api import scar as scar_api
    from app.services import excel_jobs
    from app.services.report_budget import ReportBudget

    if limit == "history":
        # The limit is shared across JSON columns and all levels of nested evidence.
        scar = await scar_case.add_scar(
            issuance_history={"containment_records": [{"dispositions": [{}] * 20}]},
            verification_history={"runs": [{"batches": [{"first_article": {"measurements": [{}] * 20}}]}]},
            reply_versions=[{"evidence_refs": ["ref"] * 20}],
        )
        monkeypatch.setattr(scar_api, "ReportBudget", lambda: ReportBudget(rows=50))
    elif limit == "bytes":
        scar = await scar_case.add_scar()
        monkeypatch.setattr(scar_api, "ReportBudget", lambda: ReportBudget(size=1))
    else:
        scar = await _issue_scar(scar_case, await scar_case.add_inspection())
        monkeypatch.setattr(excel_jobs, "MAX_EXPORT_ROWS", 4)
    path = f"/api/scars/{scar.scar_id}/report"
    response = await scar_case.api.get(path, headers=scar_case.viewer)
    assert response.status_code == 422, response.text
    expected = "EXCEL_EXPORT_LIMIT" if limit == "expanded" else "REPORT_LIMIT"
    assert response.json()["detail"] == expected
    hidden = await scar_case.api.get(path, headers=scar_case.other_factory)
    assert hidden.status_code in {403, 404}
