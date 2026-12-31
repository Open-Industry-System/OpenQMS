"""IA-09–16 use OpenQMS API requests and persistent internal audit records.

Checklist entries, reports, follow-up assignments, CAPA linking, effectiveness
verification and re-audit API shapes are proposed where the current internal
audit surface has no equivalent. The plan and finding close and CAPA create
requests use existing endpoints.
"""

from datetime import UTC, date, datetime
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.role import RolePermission
from app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PLANS = "/api/audit-plans"
FINDINGS = "/api/audit-findings"
AUDIT_DATE = "2026-11-30"
CRITERIA = "CP-PV42 B.2"
AUDIT_SCOPE = "PV-42 B / OP20 白班、夜班与交接"
MAJOR_FACT = "OP20 夜班 5 次换模中 2 次缺首件记录，1 次在首检完成前已放行"
REJECTED = {400, 409, 422}
DENIED = {403, 404}
CLOSED = {"closed", "completed"}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def plan_path(plan):
    return f"{PLANS}/{plan.audit_id}"


def finding_path(finding):
    return f"{FINDINGS}/{finding.finding_id}"


async def read_plan(case, plan):
    return checked(await case.api.get(plan_path(plan), headers=case.viewer))


async def read_finding(case, finding):
    return checked(await case.api.get(finding_path(finding), headers=case.viewer))


async def plan_findings(case, plan):
    return checked(await case.api.get(f"{plan_path(plan)}/findings", headers=case.viewer))["items"]


async def close_plan(case, plan, *, version=None, headers=None):
    return await case.api.post(f"{plan_path(plan)}/complete", headers=headers or case.manager,
                               json={"report_version": version})


def observation(case, *, sample_id="PV42-C01", shift="day", **overrides):
    sample_time = {"day": "10:20", "handover": "19:50", "night": "22:20"}[shift]
    sample = {
        "sample_id": sample_id, "taken_at": f"{AUDIT_DATE}T{sample_time}:00+08:00", "shift": shift,
        "examiner_id": str(case.engineer_id),
        "factory_id": case.factory_id, "product_line_code": case.product_line_code,
        "evidence_refs": [f"OP20-首件-{sample_id}"],
    }
    return {"item_no": "OP20-01", "process_code": "OP20", "shift": shift,
            "result": "conforming", "samples": [sample]} | overrides


def missing_night():
    return {"item_no": "OP20-02", "process_code": "OP20", "shift": "night", "result": "not_covered",
            "samples": [], "limitation_reason": "夜班设备停机", "follow_up_due_date": "2026-12-03"}


async def save_checklist(case, plan, *items):
    return await case.api.put(plan_path(plan), headers=case.engineer, json={"checklist": list(items)})


def checked_shifts(case, *, limited=False):
    return [
        observation(case),
        observation(case, shift="handover", sample_id="PV42-H01", item_no="OP20-H01"),
        missing_night() if limited else observation(case, shift="night", sample_id="PV42-N01", item_no="OP20-N01"),
    ]


async def draft_report(case, plan, *, findings=(), limited=False, **overrides):
    shifts = ("day", "handover") if limited else ("day", "handover", "night")
    body = {
        "report_date": AUDIT_DATE, "criteria_version": CRITERIA,
        "actual_scope": [{"process_code": "OP20", "shift": shift} for shift in shifts],
        "uncovered_scope": [{"process_code": "OP20", "shift": "night", "reason": "设备停机",
                             "follow_up_due_date": "2026-12-03"}] if limited else [],
        "finding_ids": [str(finding.finding_id) for finding in findings],
        "conclusion": "有不符合项待整改" if findings else "在实际审核范围内未发现不符合项",
    } | overrides
    return await case.api.post(f"{plan_path(plan)}/reports", headers=case.engineer, json=body)


async def publish_report(case, plan, version):
    return await case.api.post(f"{plan_path(plan)}/reports/{version}/publish", headers=case.engineer,
                               json={"recipient_ids": [str(case.manager_id)]})


async def signed_report(case, plan, *, findings=(), limited=False):
    checked(await save_checklist(case, plan, *checked_shifts(case, limited=limited)))
    draft = checked(await draft_report(case, plan, findings=findings, limited=limited))
    return checked(await publish_report(case, plan, draft["version"]))


async def record_verification(case, finding, *, records=None, implementation=None, as_rectifier=False):
    if records is None:
        records = [
            {"changeover_id": f"PV42-N-{index}", "shift": "night", "process_code": "OP20",
             "measured_at": f"2026-12-0{index + 2}T22:15:00+08:00", "spec_revision": "PV-42-B",
             "outer_diameter_mm": diameter, "reference": f"OP20-NIGHT-FIRST-{index}"}
            for index, diameter in enumerate((42.0, 42.01, 41.99), start=1)
        ]
    if implementation is None:
        implementation = {"document_no": "CP-PV42", "version": "B.2", "effective_date": "2026-12-02",
                          "reference": "OP20-联锁启用与受控文件发布-1202"}
    return await case.api.post(
        f"{finding_path(finding)}/effectiveness-verifications",
        headers=case.rectifier if as_rectifier else case.engineer,
        json={"implementation": implementation, "records": records,
              "criteria": {"minimum_changeovers": 3, "process_code": "OP20", "shift": "night",
                           "spec_revision": "PV-42-B", "lower_limit_mm": 41.95, "upper_limit_mm": 42.05},
              "release_block_check": {"blocked_before_inspection": True, "reference": "OP20-放行联锁验证-01"}},
    )


async def test_ia09_checklist_keeps_actual_samples_and_uncovered_shift(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    actual = observation(case)
    uncovered = missing_night()
    checked(await save_checklist(case, plan, actual, uncovered))
    assert (await read_plan(case, plan))["checklist"] == [actual, uncovered]


@pytest.mark.parametrize("bad_sample", ["foreign_line", "duplicate", "missing_evidence", "wrong_shift"])
async def test_ia09_wrong_duplicate_or_missing_proof_cannot_count_as_examined(ia_case, bad_sample):
    case = ia_case
    plan = await case.add_plan(status="in_progress", checklist=[missing_night()])
    invalid = observation(case, shift="night")
    if bad_sample == "duplicate":
        invalid["samples"].append(invalid["samples"][0].copy())
    elif bad_sample == "foreign_line":
        invalid["samples"][0]["product_line_code"] = case.other_line_code
    elif bad_sample == "missing_evidence":
        invalid["samples"][0]["evidence_refs"] = []
    else:
        invalid["samples"][0]["shift"] = "day"
    response = await save_checklist(case, plan, invalid)
    current, = (await read_plan(case, plan))["checklist"]
    if response.is_success and bad_sample == "duplicate":
        assert len(current["samples"]) == 1
    else:
        assert response.status_code in REJECTED, response.text
        assert current["result"] == "not_covered"


FINDING_CASES = [
    ("IA-F01", "major_nc", "CP-PV42 B.2 §OP20.1", MAJOR_FACT),
    ("IA-F02", "minor_nc", "WI-PV42 B.2 §OP20.3", "夜班岗位仍在使用旧版检查表"),
    ("IA-O01", "observation", "WI-PV42 B.2 §OP20.4", "交接板上的检查责任人标识不够醒目"),
]


def finding_evidence(case, plan, number, kind, clause, fact):
    return {
        "audit_id": str(plan.audit_id), "finding_no": number, "finding_type": kind,
        "clause_ref": clause, "description": fact, "process_code": "OP20", "shift": "night", "lot_no": "PV42-L1130",
        "evidence": [{"reference": f"PV42-{number}-原始证据", "product_line_code": case.product_line_code,
                      "factory_id": case.factory_id}],
    }


@pytest.mark.parametrize("number,kind,clause,fact", FINDING_CASES, ids=[case[0] for case in FINDING_CASES])
async def test_ia10_finding_persists_requirement_fact_evidence_and_grade(ia_case, number, kind, clause, fact):
    case = ia_case
    plan = await case.add_plan(status="in_progress", audit_criteria="CP-PV42 B.2 / WI-PV42 B.2")
    payload = finding_evidence(case, plan, number, kind, clause, fact)
    created = checked(await case.api.post(FINDINGS, headers=case.engineer, json=payload))
    current, = await plan_findings(case, plan)
    assert current["finding_id"] == created["finding_id"]
    assert {key: current.get(key) for key in ("finding_no", "finding_type", "clause_ref", "description", "evidence")} == {
        key: payload[key] for key in ("finding_no", "finding_type", "clause_ref", "description", "evidence")
    }


async def test_ia10_reimport_keeps_one_finding_but_a_distinct_defect_stays_separate(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress", audit_criteria="CP-PV42 B.2 / WI-PV42 B.2")
    first_payload = finding_evidence(case, plan, *FINDING_CASES[0])
    first = checked(await case.api.post(FINDINGS, headers=case.engineer, json=first_payload))
    repeat = await case.api.post(FINDINGS, headers=case.engineer, json=first_payload)
    if repeat.is_success:
        assert repeat.json()["finding_id"] == first["finding_id"]
    else:
        assert repeat.status_code in {400, 409}, repeat.text
    second_payload = finding_evidence(case, plan, *FINDING_CASES[1])
    second = checked(await case.api.post(FINDINGS, headers=case.engineer, json=second_payload))
    assert {row["finding_id"] for row in await plan_findings(case, plan)} == {first["finding_id"], second["finding_id"]}


async def test_ia10_inapplicable_clause_cannot_be_saved_as_a_confirmed_finding(ia_case):
    case = ia_case
    plan = await case.add_plan(audit_criteria="CP-PV42 B.2 / WI-PV42 B.2", audit_scope=AUDIT_SCOPE)
    payload = finding_evidence(case, plan, "IA-F01", "major_nc", "CP-OTHER-PART A.1 §OP90.4", MAJOR_FACT)
    denied = await case.api.post(FINDINGS, headers=case.engineer, json=payload)
    assert denied.status_code in REJECTED, denied.text
    assert not await plan_findings(case, plan)


async def test_ia10_grade_correction_keeps_the_reason_and_original_fact(ia_case):
    case = ia_case
    plan = await case.add_plan()
    finding = await case.add_finding(plan, finding_type="minor_nc", description=MAJOR_FACT)
    reason = "从放行日志确认首件检查前已有批次放行"
    checked(await case.api.put(finding_path(finding), headers=case.engineer,
                               json={"finding_type": "major_nc", "change_reason": reason}))
    current = await read_finding(case, finding)
    assert (current["finding_type"], current["description"]) == ("major_nc", MAJOR_FACT)
    event, = await case.db.scalars(select(AuditLog).where(AuditLog.record_id == finding.finding_id, AuditLog.action == "UPDATE"))
    assert event.operated_by == case.engineer_id and event.operated_at is not None
    assert event.changed_fields["finding_type"] == {"before": "minor_nc", "after": "major_nc"}
    assert event.changed_fields["change_reason"]["after"] == reason


async def update_follow_up(case, finding, payload):
    return await case.api.put(f"{finding_path(finding)}/follow-up", headers=case.engineer, json=payload)


@pytest.mark.parametrize("kind,action_required", [("major_nc", True), ("minor_nc", True), ("observation", False), ("ofi", True)])
async def test_ia11_my_tasks_shows_only_assigned_actionable_findings(ia_case, kind, action_required):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan, finding_type=kind)
    due = "2026-12-07"
    checked(await update_follow_up(case, finding, {
        "assignee_id": str(case.rectifier_id), "due_date": due, "action_required": action_required,
        "next_action": "提交夜班首件与放行改进证据" if action_required else None,
        "assessment": "接受并跟进" if action_required else "仅作观察留档，无需行动",
    }))
    for is_assigned, headers in ((True, case.rectifier), (False, case.viewer)):
        summary = checked(await case.api.get("/api/dashboard/summary", headers=headers))
        own = [item for item in summary.get("my_tasks", []) if item.get("source_id") == str(finding.finding_id)]
        if is_assigned and action_required:
            task, = own
            assert (task["due_date"], task["action"], task["detail_url"]) == (
                due, "提交夜班首件与放行改进证据", f"/internal-audits/{plan.audit_id}",
            )
        else:
            assert not own


async def test_ia11_transfer_and_repeat_reminder_keep_one_current_task_and_history(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan)
    original = {"assignee_id": str(case.rectifier_id), "due_date": "2026-12-03", "action_required": True,
                "next_action": "提交原始记录", "assessment": "已安排"}
    first = checked(await update_follow_up(case, finding, original))
    transfer = original | {"assignee_id": str(case.engineer_id), "due_date": "2026-12-10", "reason": "林艳换班"}
    updated = checked(await update_follow_up(case, finding, transfer))
    path = f"{finding_path(finding)}/follow-up/remind"
    reminders = [checked(await case.api.post(path, headers=case.engineer, json={"request_id": "IA-11-REMINDER"})) for _ in range(2)]
    assert first["task_id"] == updated["task_id"] == reminders[0]["task_id"] == reminders[1]["task_id"]
    assert reminders[0]["reminder_id"] == reminders[1]["reminder_id"]
    assert updated["assignment_history"][-1]["previous_assignee_id"] == str(case.rectifier_id)
    summary = checked(await case.api.get("/api/dashboard/summary", headers=case.engineer))
    current, = [item for item in summary["my_tasks"] if item["source_id"] == str(finding.finding_id)]
    assert current["due_date"] == transfer["due_date"]
    former = checked(await case.api.get("/api/dashboard/summary", headers=case.rectifier))
    assert all(item["source_id"] != str(finding.finding_id) for item in former["my_tasks"])


async def test_ia12_signed_report_does_not_close_open_corrective_action(ia_case):
    case = ia_case
    plan = await case.add_plan(audit_criteria=CRITERIA, audit_scope=AUDIT_SCOPE)
    finding = await case.add_finding(plan, finding_type="major_nc", description=MAJOR_FACT, status="in_progress")
    official = await signed_report(case, plan, findings=[finding])
    assert (official["status"], official["published_by"], official["recipient_ids"]) == (
        "published", str(case.engineer_id), [str(case.manager_id)],
    )
    assert official["published_at"] and official["criteria_version"] == CRITERIA
    assert (await read_finding(case, finding))["status"] == "in_progress"
    assert (await read_plan(case, plan))["status"] not in CLOSED


async def test_ia12_limited_report_preserves_unexamined_scope_and_signed_history(ia_case):
    case = ia_case
    plan = await case.add_plan(audit_criteria=CRITERIA, audit_scope=AUDIT_SCOPE)
    first = await signed_report(case, plan, limited=True)
    assert {entry["shift"] for entry in first["actual_scope"]} == {"day", "handover"}
    night, = first["uncovered_scope"]
    assert (night["shift"], night["follow_up_due_date"]) == ("night", "2026-12-03")
    assert night["reason"] and night["follow_up_task_id"]

    revised = checked(await draft_report(case, plan, limited=True, supersedes_version=first["version"],
                                        conclusion="补充交接抽查编号", change_reason="更正取证说明"))
    checked(await publish_report(case, plan, revised["version"]))
    versions = checked(await case.api.get(f"{plan_path(plan)}/reports", headers=case.viewer))["items"]
    by_version = {item["version"]: item for item in versions}
    assert by_version[first["version"]]["conclusion"] == first["conclusion"]
    assert by_version[revised["version"]]["supersedes_version"] == first["version"]
    assert (await close_plan(case, plan, version=revised["version"])).status_code in REJECTED


async def set_engineer_capa_level(case, level):
    await case.db.execute(update(RolePermission).where(
        RolePermission.role_id == select(User.role_id).where(User.user_id == case.engineer_id).scalar_subquery(),
        RolePermission.module == Module.CAPA,
    ).values(permission_level=level))


@pytest.mark.parametrize("category", ["internal", "supplier"])
async def test_ia13_creation_needs_capa_create_even_for_an_audit_editor(ia_case, category):
    case = ia_case
    plan = await case.add_plan(audit_category=category, status="in_progress")
    finding = await case.add_finding(plan)
    path = f"{finding_path(finding)}/create-capa"
    count = select(func.count()).select_from(CAPAEightD)
    before = await case.db.scalar(count)
    await set_engineer_capa_level(case, PermissionLevel.VIEW)
    assert (await case.api.post(path, headers=case.engineer)).status_code == 403
    assert await case.db.scalar(count) == before
    assert (await read_finding(case, finding))["capa_ref_id"] is None
    await set_engineer_capa_level(case, PermissionLevel.CREATE)
    created = checked(await case.api.post(path, headers=case.engineer))
    assert await case.db.scalar(count) == before + 1
    if category == "internal":
        await set_engineer_capa_level(case, PermissionLevel.NONE)
        retry = await case.api.post(path, headers=case.engineer)
        assert retry.status_code == 403
        assert created["document_no"] not in retry.text and created["capa_id"] not in retry.text


async def test_ia13_revocation_during_numbering_rolls_back_new_capa_and_link(ia_case, monkeypatch):
    from app.services import audit_service

    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan)
    issue_number = audit_service._generate_8d_no

    async def revoke_after_initial_check(db, year):
        number = await issue_number(db, year)
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == select(User.role_id).where(User.user_id == case.engineer_id).scalar_subquery(),
            RolePermission.module == Module.CAPA,
        ).values(permission_level=PermissionLevel.VIEW))
        return number

    monkeypatch.setattr(audit_service, "_generate_8d_no", revoke_after_initial_check)
    count = select(func.count()).select_from(CAPAEightD)
    before = await case.db.scalar(count)
    denied = await case.api.post(f"{finding_path(finding)}/create-capa", headers=case.engineer)
    assert denied.status_code == 403
    assert await case.db.scalar(count) == before
    assert (await read_finding(case, finding))["capa_ref_id"] is None


async def test_ia13_existing_link_requires_current_capa_view_on_initial_and_repeat_requests(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan)
    target = await case.add_capa()
    path = f"{finding_path(finding)}/capa-link"
    payload = {"capa_id": str(target.report_id)}
    await set_engineer_capa_level(case, PermissionLevel.NONE)
    assert (await case.api.put(path, headers=case.engineer, json=payload)).status_code == 403
    assert (await read_finding(case, finding))["capa_ref_id"] is None
    await set_engineer_capa_level(case, PermissionLevel.VIEW)
    linked = checked(await case.api.put(path, headers=case.engineer, json=payload))
    assert linked["capa_ref_id"] == str(target.report_id)
    await set_engineer_capa_level(case, PermissionLevel.NONE)
    assert (await case.api.put(path, headers=case.engineer, json=payload)).status_code == 403


async def test_ia13_major_capa_creation_reuses_the_link_and_keeps_source_scope(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan, finding_type="major_nc", description=MAJOR_FACT)
    path = f"{finding_path(finding)}/create-capa"
    created = checked(await case.api.post(path, headers=case.engineer))
    linked = checked(await case.api.get(f"/api/capa/{created['capa_id']}", headers=case.engineer))
    assert linked["product_line_code"] == case.product_line_code and MAJOR_FACT in linked["d2_description"]
    assert linked["source_finding_id"] == str(finding.finding_id)
    repeat = await case.api.post(path, headers=case.engineer)
    if repeat.is_success:
        assert repeat.json()["capa_id"] == created["capa_id"]
    else:
        assert repeat.status_code in {400, 409}, repeat.text
    assert (await read_finding(case, finding))["capa_ref_id"] == created["capa_id"]


async def test_ia13_existing_capa_can_be_linked_only_to_its_own_scope(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan, finding_type="major_nc", description=MAJOR_FACT)
    own = await case.add_capa(d2_description=MAJOR_FACT)
    wrong = await case.add_capa(factory_id=UUID(case.factory_id), product_line_code=case.other_line_code)
    link = f"{finding_path(finding)}/capa-link"
    linked = checked(await case.api.put(link, headers=case.engineer, json={"capa_id": str(own.report_id)}))
    assert linked["capa_ref_id"] == str(own.report_id)
    denied = await case.api.put(link, headers=case.engineer, json={"capa_id": str(wrong.report_id)})
    assert denied.status_code in REJECTED | DENIED, denied.text
    assert (await read_finding(case, finding))["capa_ref_id"] == str(own.report_id)


@pytest.mark.parametrize("capa_state", [None, "D3_INTERIM", "D8_CLOSURE"], ids=["missing", "open", "unverified-closed"])
@pytest.mark.parametrize("operation", ["close", "transition"])
async def test_ia13_major_finding_cannot_close_without_its_own_validated_evidence(ia_case, capa_state, operation):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    capa = await case.add_capa(status=capa_state, d2_description=MAJOR_FACT) if capa_state else None
    finding = await case.add_finding(plan, finding_type="major_nc", status="open", root_cause="未设首检放行联锁",
                                     corrective_action="增加联锁", capa_ref_id=capa.report_id if capa else None)
    body = {"action": "close"} if operation == "transition" else None
    refused = await case.api.post(f"{finding_path(finding)}/{operation}", headers=case.manager, json=body)
    assert refused.status_code in REJECTED, refused.text
    assert (await read_finding(case, finding))["status"] != "closed"


@pytest.mark.parametrize("bad_record", ["training_only", "duplicate", "before_change", "day_shift", "missing_sample", "out_of_spec"])
async def test_ia14_failed_verification_is_retained_and_returned_for_corrective_action(ia_case, bad_record):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan, status="in_progress", finding_type="minor_nc")
    records = [{"changeover_id": f"PV42-N{index}", "shift": "night", "process_code": "OP20",
                "measured_at": f"2026-12-0{index + 2}T22:15:00+08:00", "spec_revision": "PV-42-B",
                "outer_diameter_mm": 42.0, "reference": f"OP20-原始首件-{index}"} for index in range(1, 4)]
    changes = {
        "duplicate": {"changeover_id": records[0]["changeover_id"]},
        "before_change": {"measured_at": "2026-12-01T22:15:00+08:00"},
        "day_shift": {"shift": "day"}, "out_of_spec": {"outer_diameter_mm": 42.06},
    }
    implementation = None
    if bad_record == "training_only":
        records.clear()
        implementation = {"reference": "培训合照"}
    elif bad_record == "missing_sample":
        records.pop()
    else:
        records[-1].update(changes[bad_record])
    attempt = checked(await record_verification(case, finding, records=records, implementation=implementation))
    assert attempt["result"] == "failed"
    trail = checked(await case.api.get(f"{finding_path(finding)}/effectiveness-verifications", headers=case.viewer))
    assert trail["items"][-1]["verification_id"] == attempt["verification_id"]
    assert trail["items"][-1]["records"] == records
    assert (await read_finding(case, finding))["status"] in {"open", "in_progress"}


async def test_ia14_rectifier_cannot_record_independent_effectiveness_approval(ia_case):
    case = ia_case
    plan = await case.add_plan(status="in_progress")
    finding = await case.add_finding(plan, finding_type="minor_nc", status="in_progress")
    checked(await update_follow_up(case, finding, {"assignee_id": str(case.rectifier_id), "due_date": "2026-12-10",
        "action_required": True, "next_action": "提交整改证据", "assessment": "整改进行中"}))
    denied = await record_verification(case, finding, as_rectifier=True)
    assert denied.status_code == 403, denied.text
    accepted = checked(await record_verification(case, finding))
    assert accepted["result"] == "passed" and accepted["verified_by"] == str(case.engineer_id)


@pytest.mark.parametrize("blocker", ["report_missing", "major_open", "night_not_covered"])
async def test_ia15_close_requires_signed_report_all_mandatory_actions_and_committed_scope(ia_case, blocker):
    case = ia_case
    plan = await case.add_plan(audit_criteria=CRITERIA, audit_scope=AUDIT_SCOPE)
    if blocker == "major_open":
        finding = await case.add_finding(plan, finding_type="major_nc", status="in_progress")
        official = await signed_report(case, plan, findings=[finding])
    elif blocker == "night_not_covered":
        official = await signed_report(case, plan, limited=True)
    else:
        checked(await save_checklist(case, plan, *checked_shifts(case)))
        official = None
    refused = await close_plan(case, plan, version=official["version"] if official else None)
    assert refused.status_code in REJECTED, refused.text
    assert (await read_plan(case, plan))["status"] not in CLOSED


@pytest.mark.parametrize("outcome", ["zero_findings", "observation_only", "verified_major"])
async def test_ia15_quality_lead_closes_the_signed_version_for_valid_outcomes(ia_case, outcome):
    case = ia_case
    plan = await case.add_plan(audit_criteria=CRITERIA, audit_scope=AUDIT_SCOPE)
    findings = []
    if outcome == "observation_only":
        finding = await case.add_finding(plan, finding_type="observation", status="open", description=FINDING_CASES[2][3])
        checked(await update_follow_up(case, finding, {"action_required": False, "assessment": "保留观察，当前无需整改"}))
        findings.append(finding)
    elif outcome == "verified_major":
        capa = await case.add_capa(status="D8_CLOSURE", d2_description=MAJOR_FACT)
        finding = await case.add_finding(plan, finding_type="major_nc", status="in_progress", description=MAJOR_FACT,
            capa_ref_id=capa.report_id, root_cause="没有检查完成联锁", corrective_action="增加放行联锁")
        verification = checked(await record_verification(case, finding))
        assert verification["result"] == "passed" and len(verification["records"]) == 3
        closed = checked(await case.api.post(f"{finding_path(finding)}/close", headers=case.manager))
        assert closed["status"] == "closed"
        findings.append(finding)
    official = await signed_report(case, plan, findings=findings)
    denied = await close_plan(case, plan, version=official["version"], headers=case.engineer)
    assert denied.status_code == 403, denied.text
    closed = checked(await close_plan(case, plan, version=official["version"]))
    assert closed["status"] in CLOSED
    assert closed["closed_by"] == str(case.manager_id) and closed["closed_at"]
    assert closed["closed_report_version"] == official["version"]


@pytest.mark.parametrize("target", ["plan", "finding"])
async def test_ia16_completed_audit_keeps_original_scope_criteria_and_finding(ia_case, target):
    case = ia_case
    plan = await case.add_plan(status="completed", audit_criteria=CRITERIA)
    finding = await case.add_finding(plan, status="closed", description=MAJOR_FACT, closed_at=datetime(2026, 12, 8, tzinfo=UTC))
    original = await read_plan(case, plan)
    initial_finding = await read_finding(case, finding)
    if target == "plan":
        response = await case.api.put(plan_path(plan), headers=case.engineer,
                                      json={"audit_scope": "只剩白班", "audit_criteria": "CP-PV42 B.3"})
    else:
        response = await case.api.put(finding_path(finding), headers=case.engineer, json={"description": "替换原结论"})
    assert response.status_code in REJECTED | DENIED, response.text
    assert (await read_plan(case, plan))["audit_criteria"] == original["audit_criteria"]
    assert (await read_plan(case, plan))["audit_scope"] == original["audit_scope"]
    assert (await read_finding(case, finding))["description"] == initial_finding["description"]


@pytest.mark.parametrize("reason", ["wrong_evidence", "recurrence"])
async def test_ia16_reaudit_is_linked_idempotent_and_does_not_rewrite_the_original(ia_case, reason):
    case = ia_case
    plan = await case.add_plan(status="completed", audit_criteria=CRITERIA, actual_date=date(2026, 11, 30))
    finding = await case.add_finding(plan, status="closed", description=MAJOR_FACT, closed_at=datetime(2026, 12, 8, tzinfo=UTC))
    original = await read_finding(case, finding)
    body = {"reason": reason, "source_ref": f"PV42-REVIEW-{reason}", "related_finding_id": str(finding.finding_id),
            "previous_report_version": 1}
    path = f"{plan_path(plan)}/re-audits"
    follow_up = checked(await case.api.post(path, headers=case.manager, json=body))
    repeat = checked(await case.api.post(path, headers=case.manager, json=body))
    assert follow_up["audit_id"] == repeat["audit_id"] != str(plan.audit_id)
    assert repeat["parent_audit_id"] == str(plan.audit_id) and repeat["status"] == "planned"
    assert (await read_plan(case, plan))["status"] == "completed"
    assert (await read_finding(case, finding)) == original
