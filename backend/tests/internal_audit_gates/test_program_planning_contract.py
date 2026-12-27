"""IA-01–08 through authenticated audit programme, plan and auditor operations.

Programme revisions, cycle coverage and shift rules, suspensions, qualification
history and approved plan revisions use proposed API shapes where the product
has no corresponding public action.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.audit_program import AuditChecklistTemplate
from app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PROGRAMS = "/api/audit-programs"
PLANS = "/api/audit-plans"
AUDITORS = "/api/auditors"
CRITERIA_V2 = "PV-42 OP20 过程审核准则 V2"
CRITERIA_V3 = "PV-42 OP20 过程审核准则 V3"
SCOPE = "PV-42 B 版 OP20 换模首件和交接班"
PLANNED = date(2026, 11, 30)
REJECTED = {400, 403, 409, 422}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def program_path(program):
    return f"{PROGRAMS}/{program.program_id}"


def plan_path(plan):
    return f"{PLANS}/{plan.audit_id}"


def checklist_item(*, process="OP20", shift="day", result="conforming", version=2, source="process", **overrides):
    return {
        "item_no": f"{process}-{shift}", "clause": "CP-OP20 首件检查",
        "question": "换模后首件完成且经复核后才放行", "audit_type": source,
        "template_version": version, "process_code": process, "shift": shift,
        "result": result, "evidence": f"PV42-{process}-{shift}-ORIGINAL",
    } | overrides


async def get_plan(case, plan):
    return checked(await case.api.get(plan_path(plan), headers=case.viewer))


async def plan_logs(case, plan):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == "audit_plans", AuditLog.record_id == plan.audit_id,
    )))


def qualification(*, types=("process",), processes=("OP20",), expired=False):
    age = timedelta(days=480 if expired else 30)
    return {
        "is_auditor": True, "qualifications": list(types), "process_codes": list(processes),
        "last_qualification_date": (date.today() - age).isoformat(),
    }


async def qualify(case, actor_id, **options):
    user = await case.db.get(User, actor_id)
    user.auditor_info = (user.auditor_info or {}) | qualification(**options)
    await case.db.flush()
    return user


async def coverage(case, program, *, process_codes, start=2025, end=2027, as_of=None, policy_version=None):
    params = {
        "cycle_start_year": start, "cycle_end_year": end, "process_code": process_codes,
        "product_line_code": case.product_line_code,
    }
    if as_of is not None:
        params["as_of"] = as_of.isoformat()
    body = checked(await case.api.get(f"{program_path(program)}/coverage", headers=case.viewer, params=params))
    assert (body["cycle_start_year"], body["cycle_end_year"]) == (start, end)
    if policy_version is not None:
        assert body["policy_version"] == policy_version
    return body["items"]


async def test_ia01_annual_programs_keep_each_type_and_year_in_their_own_record(ia_case):
    case = ia_case
    records = {}
    for audit_type, scope in (("system", "体系过程"), ("process", "OP20 白班和夜班"), ("product", "PV-42 B 型产品")):
        response = await case.api.post(PROGRAMS, headers=case.manager, json={
            "program_year": 2026, "audit_type": audit_type, "scope": scope, "criteria": CRITERIA_V2,
        })
        created = checked(response)
        records[audit_type] = created["program_id"]
        assert (created["program_year"], created["audit_type"], created["scope"], created["created_by"]) == (
            2026, audit_type, scope, str(case.manager_id),
        )
        listed = checked(await case.api.get(f"{PROGRAMS}/list", headers=case.viewer, params={
            "year": 2026, "audit_type": audit_type,
        }))
        assert created["program_id"] in {row["program_id"] for row in listed["items"]}
        assert {row["audit_type"] for row in listed["items"]} == {audit_type}
    assert len(set(records.values())) == len(records)


async def test_ia01_program_preserves_explicit_owner_process_scope_and_frequency_basis(ia_case):
    case = ia_case
    definition = {
        "program_year": 2026, "audit_type": "process", "scope": SCOPE, "criteria": CRITERIA_V2,
        "factory_id": case.factory_id, "product_line_code": case.product_line_code,
        "owner_id": str(case.engineer_id), "process_codes": ["OP20"], "priority": "high",
        "frequency_basis": "F01 首件漏检复发，季度复核",
    }
    created = checked(await case.api.post(PROGRAMS, headers=case.manager, json=definition))
    stored = checked(await case.api.get(f"{PROGRAMS}/{created['program_id']}", headers=case.viewer))
    assert {key: stored.get(key) for key in definition} == definition


@pytest.mark.parametrize("develops_software", [True, False], ids=["owns-software", "production-only"])
async def test_ia01_software_assessment_applies_to_the_responsible_org_scope(ia_case, develops_software):
    case = ia_case
    responsibilities = ["manufacturing", "embedded_software_development"] if develops_software else ["manufacturing"]
    created = checked(await case.api.post(PROGRAMS, headers=case.manager, json={
        "program_year": 2026, "audit_type": "system", "scope": "PV-42 生产及开发职责范围",
        "criteria": "IATF 16949 及 PV-42 组织职责矩阵", "factory_id": case.factory_id,
        "product_line_code": case.product_line_code, "organizational_responsibilities": responsibilities,
    }))
    programme = checked(await case.api.get(f"{PROGRAMS}/{created['program_id']}", headers=case.viewer))
    assert programme["organizational_responsibilities"] == responsibilities
    assert ("software_development_capability" in programme["applicable_assessments"]) is develops_software


@pytest.mark.parametrize(("trigger", "decision"), [
    ("major_recurrence", "add_audit"), ("tooling_change", "add_audit"),
    ("customer_complaint", "add_audit"), ("normal_operation", "retain_schedule"),
])
async def test_ia01_risk_review_records_why_schedule_changes_or_stays(ia_case, trigger, decision):
    case = ia_case
    program = await case.add_program(audit_type="process", program_year=2026, scope=SCOPE)
    reason = f"OP20 周期复核 {trigger}"
    review = {
        "trigger": {"kind": trigger, "reference": "PV42-RISK-REVIEW-26"},
        "decision": decision, "reason": reason, "process_code": "OP20",
        "additional_date": "2026-12-15" if decision == "add_audit" else None,
    }
    endpoint = f"{program_path(program)}/revisions"
    approved = checked(await case.api.post(endpoint, headers=case.manager, json=review))
    history = checked(await case.api.get(endpoint, headers=case.viewer))["items"]
    retained, = [row for row in history if row["revision_id"] == approved["revision_id"]]
    assert (retained["reason"], retained["approved_by"], retained["decision"]) == (
        reason, str(case.manager_id), decision,
    )
    assert retained["previous"]["scope"] == SCOPE
    assert retained["additional_date"] == review["additional_date"]


async def test_ia02_cycle_coverage_deduplicates_and_ignores_cancelled_and_wrong_factory(ia_case):
    case = ia_case
    programs = {year: await case.add_program(program_year=year, audit_type="system") for year in (2024, 2025, 2026, 2027)}
    valid = {}
    for year, process in ((2025, "PURCH"), (2026, "OP20"), (2027, "IQC")):
        day = date(year, 6, 5)
        valid[process] = await case.add_plan(
            programs[year], status="completed", planned_date=day, actual_date=day,
            checklist=[checklist_item(process=process, source="system")],
        )
    duplicate = await case.add_plan(
        programs[2027], status="completed", planned_date=date(2027, 7, 1), actual_date=date(2027, 7, 1),
        checklist=[checklist_item(process="OP20", source="system")],
    )
    await case.add_plan(programs[2027], status="cancelled", planned_date=date(2027, 9, 1), actual_date=None,
                        checklist=[checklist_item(process="RELEASE", source="system")])
    await case.add_plan(programs[2024], status="completed", planned_date=date(2024, 12, 31), actual_date=date(2024, 12, 31),
                        checklist=[checklist_item(process="RELEASE", source="system")])
    outside = await case.add_program(program_year=2027, audit_type="system", factory_id=UUID(case.other_factory_id),
                                     product_line_code=case.other_factory_line_code)
    await case.add_plan(outside, status="completed", planned_date=date(2027, 11, 1), actual_date=date(2027, 11, 1),
                        factory_id=UUID(case.other_factory_id), product_line_code=case.other_factory_line_code,
                        checklist=[checklist_item(process="RELEASE", source="system")])

    rows = await coverage(case, programs[2027], process_codes=["PURCH", "OP20", "IQC", "RELEASE"])
    by_process = {row["process_code"]: row for row in rows}
    assert len(rows) == len(by_process) == 4
    assert {code for code, row in by_process.items() if row["status"] == "covered"} == set(valid)
    for code, audit in valid.items():
        supporting_ids = set(by_process[code]["audit_ids"])
        expected = {str(audit.audit_id), str(duplicate.audit_id)} if code == "OP20" else {str(audit.audit_id)}
        assert supporting_ids == expected
    assert by_process["RELEASE"]["status"] == "missing" and not by_process["RELEASE"]["audit_ids"]


def sampled_item(case, shift, audit_date, *, sample_shift=None):
    observed_shift = sample_shift or shift
    sample_time = {"day": "10:30", "handover": "19:00", "night": "21:30"}[observed_shift]
    return checklist_item(shift=shift, samples=[{
        "sample_id": f"OP20-{audit_date}-{observed_shift}", "taken_at": f"{audit_date}T{sample_time}:00+08:00",
        "examiner_id": str(case.engineer_id), "factory_id": case.factory_id,
        "product_line_code": case.product_line_code, "process_code": "OP20", "shift": observed_shift,
        "evidence_refs": [f"PV42-OP20-{observed_shift}-{audit_date}"],
    }])


async def test_ia03_shift_coverage_uses_actual_evidence_and_excludes_next_cycle(ia_case):
    case = ia_case
    programme = await case.add_program(program_year=2026, audit_type="process")
    day = await case.add_plan(programme, status="completed", planned_date=PLANNED, actual_date=PLANNED,
                              checklist=[sampled_item(case, "day", PLANNED), sampled_item(case, "handover", PLANNED)])
    await case.add_plan(programme, status="planned", planned_date=date(2026, 12, 1), actual_date=None,
                        checklist=[checklist_item(shift="night", result="not_covered", evidence=None)])
    mismatched_date = date(2026, 12, 2)
    await case.add_plan(programme, status="completed", planned_date=mismatched_date, actual_date=mismatched_date,
                        checklist=[sampled_item(case, "night", mismatched_date, sample_shift="day")])
    future = await case.add_program(program_year=2028, audit_type="process")
    future_date = date(2028, 1, 1)
    await case.add_plan(future, status="completed", planned_date=future_date, actual_date=future_date,
                        checklist=[sampled_item(case, "night", future_date)])
    initial = await coverage(case, programme, process_codes=["OP20"])
    assert {row["shift"] for row in initial if row["status"] == "covered"} == {"day", "handover"}
    assert any(row["shift"] == "night" and row["status"] == "missing" for row in initial)
    assert all(row["audit_ids"] == [str(day.audit_id)] for row in initial if row["status"] == "covered")

    night_date = date(2026, 12, 3)
    night = await case.add_plan(programme, status="completed", planned_date=night_date, actual_date=night_date,
                                checklist=[sampled_item(case, "night", night_date)])
    after = await coverage(case, programme, process_codes=["OP20"])
    row, = [item for item in after if item["shift"] == "night"]
    assert (row["status"], row["audit_ids"]) == ("covered", [str(night.audit_id)])


async def test_ia03_new_shift_and_stricter_customer_frequency_apply_from_approved_date(ia_case):
    case = ia_case
    programme = await case.add_program(program_year=2026, audit_type="process")
    await case.add_plan(programme, status="completed", planned_date=PLANNED, actual_date=PLANNED,
                        checklist=[sampled_item(case, "day", PLANNED)])
    rules = [
        ("PV42-CSR-V1", "2026-01-01", {"day": 1, "handover": 1}),
        ("PV42-CSR-V2", "2026-12-01", {"day": 2, "handover": 1, "night": 1}),
        ("PV42-CSR-V3", "2027-01-01", {"day": 3, "handover": 2, "night": 2}),
    ]
    for version, effective_on, minimums in rules:
        approved = checked(await case.api.post(f"{program_path(programme)}/shift-rules", headers=case.manager, json={
            "process_code": "OP20", "customer_requirement_revision": version,
            "effective_on": effective_on, "minimum_audits_per_shift": minimums,
        }))
        assert approved["approved_by"] == str(case.manager_id)

    before = await coverage(case, programme, process_codes=["OP20"], as_of=PLANNED, policy_version="PV42-CSR-V1")
    before_counts = {row["shift"]: (row["completed_count"], row["minimum_audit_count"]) for row in before}
    assert before_counts == {"day": (1, 1), "handover": (0, 1)}
    after = await coverage(case, programme, process_codes=["OP20"], as_of=date(2026, 12, 2), policy_version="PV42-CSR-V2")
    after_counts = {row["shift"]: (row["completed_count"], row["minimum_audit_count"]) for row in after}
    assert after_counts == {"day": (1, 2), "handover": (0, 1), "night": (0, 1)}


async def test_ia04_distinct_template_rows_are_available_for_each_audit_type(ia_case):
    response = await ia_case.api.get(f"{PLANS}/checklist-templates", headers=ia_case.viewer)
    items = {row["audit_type"]: row["items"] for row in checked(response)}
    assert {"system", "process", "product"} <= set(items)
    scope = {key: {row["clause"] for row in items[key]} for key in ("system", "process", "product")}
    assert all(scope.values()) and len({frozenset(clauses) for clauses in scope.values()}) == 3
    assert all(row["item_no"] and row["question"] for rows in items.values() for row in rows)


@pytest.mark.parametrize("kind", ["system", "process"])
async def test_ia04_product_test_record_cannot_complete_system_or_process_audit(ia_case, kind):
    case = ia_case
    programme = await case.add_program(audit_type=kind)
    plan = await case.add_plan(programme, status="in_progress", checklist=[checklist_item(source=kind, result="")])
    response = await case.api.put(plan_path(plan), headers=case.engineer, json={"checklist": [
        checklist_item(source="product", evidence="IQC-PV42-L1120", evidence_type="routine_iqc"),
    ]})
    if response.status_code in REJECTED:
        assert (await get_plan(case, plan))["checklist"][0]["result"] != "conforming"
        return
    checked(response)
    completed = await case.api.post(f"{plan_path(plan)}/complete", headers=case.engineer)
    assert completed.status_code in REJECTED, completed.text
    assert (await get_plan(case, plan))["status"] == "in_progress"


async def test_ia05_rescheduling_preserves_prior_date_scope_and_actor(ia_case):
    case = ia_case
    plan = await case.add_plan(status="planned", planned_date=PLANNED, audit_scope=SCOPE)
    changes = {"planned_date": "2026-12-02", "audit_scope": "OP20 白班和夜班首件检查"}
    checked(await case.api.put(plan_path(plan), headers=case.manager, json=changes))
    stored = await get_plan(case, plan)
    assert {key: stored[key] for key in changes} == changes
    updated, = [row for row in await plan_logs(case, plan) if row.action == "UPDATE"]
    assert updated.operated_by == case.manager_id
    assert updated.changed_fields["planned_date"] == {"before": PLANNED.isoformat(), "after": changes["planned_date"]}
    assert updated.changed_fields["audit_scope"] == {"before": SCOPE, "after": changes["audit_scope"]}


async def test_ia05_cancellation_preserves_approved_reason_and_planned_date(ia_case):
    case = ia_case
    plan = await case.add_plan(status="planned", planned_date=PLANNED)
    reason = "设备停机，本周夜班生产取消"
    checked(await case.api.post(f"{plan_path(plan)}/cancel", headers=case.manager, json={"reason": reason}))
    current = await get_plan(case, plan)
    assert current["status"] == "cancelled" and current["planned_date"] == PLANNED.isoformat()
    cancellation, = [row for row in await plan_logs(case, plan) if row.action in {"TRANSITION", "CANCEL"}]
    assert cancellation.operated_by == case.manager_id
    assert cancellation.changed_fields.get("reason") == reason


async def test_ia05_suspending_started_audit_preserves_completed_sampling(ia_case):
    case = ia_case
    item = checklist_item()
    plan = await case.add_plan(status="in_progress", actual_date=PLANNED, checklist=[item])
    reason = "中途停机，夜班样本尚未取得"
    endpoint = f"{plan_path(plan)}/suspend"
    saved = checked(await case.api.post(endpoint, headers=case.manager, json={
        "reason": reason, "follow_up_date": "2026-12-05",
    }))
    assert saved["status"] == "suspended" and saved["reason"] == reason
    result = await get_plan(case, plan)
    assert result["checklist"] == [item] and result["actual_date"] == PLANNED.isoformat()
    resumed = checked(await case.api.post(f"{plan_path(plan)}/start", headers=case.engineer))
    assert resumed["status"] == "in_progress"
    assert resumed["checklist"] == [item] and resumed["actual_date"] == PLANNED.isoformat()


async def test_ia06_current_qualified_process_auditor_can_be_assigned_and_start(ia_case):
    case = ia_case
    await qualify(case, case.engineer_id)
    programme = await case.add_program(audit_type="process")
    plan = await case.add_plan(programme, status="planned", lead_auditor=None)
    result = checked(await case.api.put(plan_path(plan), headers=case.manager, json={
        "lead_auditor": str(case.engineer_id),
    }))
    assert result["lead_auditor"] == str(case.engineer_id)
    started = checked(await case.api.post(f"{plan_path(plan)}/start", headers=case.engineer))
    assert (started["status"], started["lead_auditor"], started["actual_date"]) == (
        "in_progress", str(case.engineer_id), date.today().isoformat(),
    )


@pytest.mark.parametrize("defect", ["wrong_type", "expired", "inactive", "other_line", "wrong_process"])
async def test_ia06_rejects_ineligible_auditor_assignment(ia_case, defect):
    case = ia_case
    candidate_id = case.other_line_id if defect == "other_line" else case.second_manager_id
    actor = await qualify(case, candidate_id,
                          types=("system",) if defect == "wrong_type" else ("process",),
                          processes=("OP30",) if defect == "wrong_process" else ("OP20",), expired=defect == "expired")
    if defect == "inactive":
        actor.is_active = False
        await case.db.flush()
    programme = await case.add_program(audit_type="process")
    plan = await case.add_plan(programme, status="planned", lead_auditor=case.engineer_id)
    response = await case.api.put(plan_path(plan), headers=case.manager, json={"lead_auditor": str(candidate_id)})
    denied = REJECTED | {404} if defect == "other_line" else REJECTED
    assert response.status_code in denied, response.text
    assert (await get_plan(case, plan))["lead_auditor"] == str(case.engineer_id)


async def test_ia06_revalidates_the_assigned_auditor_when_starting(ia_case):
    case = ia_case
    await qualify(case, case.engineer_id)
    programme = await case.add_program(audit_type="process")
    plan = await case.add_plan(programme, status="planned", lead_auditor=case.engineer_id)
    await qualify(case, case.engineer_id, expired=True)
    response = await case.api.post(f"{plan_path(plan)}/start", headers=case.manager)
    assert response.status_code in REJECTED, response.text
    assert (await get_plan(case, plan))["status"] == "planned"


async def test_ia06_qualification_history_retains_basis_and_counts_actual_participation_once(ia_case):
    case = ia_case
    qualification_v1 = {
        "qualifications": ["process"], "last_qualification_date": "2026-01-06",
        "qualification_basis": "QUAL-OP20-2026-V1", "minimum_annual_audits": 2,
    }
    qualification_v2 = qualification_v1 | {
        "last_qualification_date": "2026-06-08", "qualification_basis": "QUAL-OP20-2026-V2",
    }
    auditor = await case.db.get(User, case.engineer_id)
    auditor.auditor_info = qualification_v2
    for previous, current in ((None, qualification_v1), (qualification_v1, qualification_v2)):
        case.db.add(AuditLog(
            table_name="users", record_id=case.engineer_id, action="UPDATE", operated_by=case.manager_id,
            changed_fields={"auditor_info": {"before": previous, "after": current}},
            operated_at=datetime.fromisoformat(current["last_qualification_date"]).replace(tzinfo=UTC),
        ))

    programme = await case.add_program(program_year=2026, audit_type="process")
    member = {"user_id": str(case.engineer_id), "role": "auditor"}
    completed = await case.add_plan(programme, status="completed", actual_date=date(2026, 11, 3), team_members=[member])
    team_only = await case.add_plan(programme, status="completed", actual_date=date(2026, 11, 10),
                                    lead_auditor=case.second_manager_id, team_members=[member])
    await case.add_plan(programme, status="completed", actual_date=date(2026, 11, 17), lead_auditor=case.second_manager_id)
    await case.add_plan(programme, status="planned", planned_date=date(2026, 12, 23), team_members=[member])
    last_year = await case.add_program(program_year=2025, audit_type="process")
    await case.add_plan(last_year, status="completed", planned_date=date(2025, 12, 31), actual_date=date(2025, 12, 31))

    history = checked(await case.api.get(f"{AUDITORS}/{case.engineer_id}/qualification-history", headers=case.manager,
                                         params={"year": 2026, "product_line_code": case.product_line_code}))
    assert history["annual_audit_count"] == 2 and history["minimum_annual_audits"] == 2
    assert len(history["completed_audit_ids"]) == 2
    assert set(history["completed_audit_ids"]) == {str(completed.audit_id), str(team_only.audit_id)}
    assert [row["qualification_basis"] for row in history["versions"]] == [
        qualification_v1["qualification_basis"], qualification_v2["qualification_basis"],
    ]


async def test_ia07_direct_process_owner_can_supply_material_but_not_lead_own_audit(ia_case):
    case = ia_case
    await qualify(case, case.rectifier_id)
    programme = await case.add_program(audit_type="process")
    owner = {"user_id": str(case.rectifier_id), "role": "process_owner", "process_code": "OP20"}
    plan = await case.add_plan(programme, status="planned", lead_auditor=case.rectifier_id, team_members=[owner])
    start = await case.api.post(f"{plan_path(plan)}/start", headers=case.manager)
    assert start.status_code in REJECTED, start.text
    assert (await get_plan(case, plan))["status"] == "planned"

    await qualify(case, case.engineer_id)
    reassigned = checked(await case.api.put(plan_path(plan), headers=case.manager, json={"lead_auditor": str(case.engineer_id)}))
    assert reassigned["team_members"] == [owner]
    started = checked(await case.api.post(f"{plan_path(plan)}/start", headers=case.engineer))
    assert (started["status"], started["lead_auditor"]) == ("in_progress", str(case.engineer_id))


async def test_ia07_conflicted_team_member_cannot_sign_audit_result(ia_case):
    case = ia_case
    manager = await qualify(case, case.manager_id)
    manager.auditor_info = manager.auditor_info | {"responsible_processes": ["OP20"]}
    await case.db.flush()
    programme = await case.add_program(audit_type="process")
    plan = await case.add_plan(programme, status="in_progress", actual_date=PLANNED, lead_auditor=case.engineer_id,
                               team_members=[{"user_id": str(case.manager_id), "role": "process_owner", "process_code": "OP20"}],
                               checklist=[checklist_item()])
    attempted = await case.api.post(f"{plan_path(plan)}/complete", headers=case.manager)
    assert attempted.status_code in REJECTED, attempted.text
    assert (await get_plan(case, plan))["status"] == "in_progress"


async def test_ia08_changing_template_does_not_modify_in_progress_checklist_snapshot(ia_case):
    case = ia_case
    original = checklist_item()
    template = AuditChecklistTemplate(
        name="PV42 OP20", audit_type="process", items=[original],
        factory_id=UUID(case.factory_id), created_by=case.engineer_id,
    )
    case.db.add(template)
    await case.db.flush()
    snapshot = [original | {"template_id": str(template.template_id)}]
    plan = await case.add_plan(status="in_progress", audit_criteria=CRITERIA_V2, checklist=snapshot)
    template.items = [checklist_item(version=3, clause="CP-OP20 V3 首件检查")]
    await case.db.flush()
    found = await get_plan(case, plan)
    assert found["audit_criteria"] == CRITERIA_V2 and found["checklist"] == snapshot


@pytest.mark.parametrize("change", ["draft_criteria", "wrong_type", "unexplained_na"])
async def test_ia08_cannot_overwrite_approved_checklist_basis_or_skip_without_reason(ia_case, change):
    case = ia_case
    original = checklist_item()
    plan = await case.add_plan(status="in_progress", audit_criteria=CRITERIA_V2, checklist=[original])
    updates = {
        "draft_criteria": {"audit_criteria": CRITERIA_V3, "checklist": [checklist_item(version=3, basis_status="draft")]},
        "wrong_type": {"checklist": [checklist_item(source="product")]},
        "unexplained_na": {"checklist": [checklist_item(result="not_applicable", reason="")]},
    }
    changed = await case.api.put(plan_path(plan), headers=case.engineer, json=updates[change])
    assert changed.status_code in REJECTED, changed.text
    actual = await get_plan(case, plan)
    assert actual["audit_criteria"] == CRITERIA_V2 and actual["checklist"] == [original]


async def test_ia08_approved_criteria_revision_keeps_prior_results_and_bases(ia_case):
    case = ia_case
    original = checklist_item()
    plan = await case.add_plan(status="in_progress", audit_criteria=CRITERIA_V2, checklist=[original])
    revised = checklist_item(version=3, result="not_covered", evidence=None)
    endpoint = f"{plan_path(plan)}/revisions"
    approved = checked(await case.api.post(endpoint, headers=case.manager, json={
        "reason": "批准新版控制计划，新增夜班首件复核", "audit_criteria": CRITERIA_V3,
        "checklist": [revised], "approved_basis_refs": ["CP-PV42 V3"],
    }))
    history = checked(await case.api.get(endpoint, headers=case.viewer))["items"]
    persisted, = [row for row in history if row["revision_id"] == approved["revision_id"]]
    assert persisted["previous"]["audit_criteria"] == CRITERIA_V2
    assert persisted["previous"]["checklist"] == [original]
    assert persisted["approved_by"] == str(case.manager_id)
    actual = await get_plan(case, plan)
    assert actual["audit_criteria"] == CRITERIA_V3 and actual["checklist"] == [revised]


async def test_ia01_status_is_read_only_even_on_a_partial_program_update(ia_case):
    case = ia_case
    program = await case.add_program(status="planned")
    await case.add_plan(program, status="planned")
    path = f"{PROGRAMS}/{program.program_id}"
    for status in ("completed", "hidden", None):
        response = await case.api.put(path, headers=case.manager, json={
            "status": status, "criteria": CRITERIA_V3,
        })
        assert response.status_code == 422
    await case.db.refresh(program)
    assert program.status == "planned" and program.criteria != CRITERIA_V3
    logs = select(AuditLog).where(AuditLog.record_id == program.program_id)
    assert not (await case.db.scalars(logs)).all()

    updated = checked(await case.api.put(path, headers=case.manager, json={"criteria": CRITERIA_V3}))
    assert updated["criteria"] == CRITERIA_V3 and updated["status"] == "planned"
    assert set((await case.db.scalars(logs)).one().changed_fields) == {"criteria"}
