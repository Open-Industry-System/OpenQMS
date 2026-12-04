"""SCAR-08–13 under the approved PV-42 supplier correction scenarios.

The existing create, detail and transition routes are the test boundaries.
Structured evidence fields describe the acceptance contract for behavior
where the current API only accepts free text. Wire names can change with an
equivalent public contract.
"""

from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.role import RolePermission, UserProductLine
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.services import scar_effectiveness_service

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

SCARS = "/api/scars"
SITE = "苏州制造点"
LOT = "L1120"
PLAN_APPROVED = datetime(2026, 11, 9, 9, tzinfo=UTC)
EVIDENCE_REVIEWED = datetime(2026, 11, 24, 9, tzinfo=UTC)
IMPLEMENTED = "2026-11-11"
CONTINGENCY = "下一月持续核对换模首件和来料外径，由林艳复核"
ORIGINAL_REPLY = "原回复：换模后首件检查缺记录，定位销照片待提供。"
UPDATED_REPLY = "补充回复：已提交定位销测量、换模首件及措施证明。"
SUMMARY = "三批验证完成，换模首件控制已确认，按批准的计划继续监视。"
INVALID = {400, 409, 412, 422}


def path(scar):
    return f"{SCARS}/{scar.scar_id}"


def result(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


async def transition(case, scar, action, *, actor=None, **fields):
    return await case.api.post(
        f"{path(scar)}/transition",
        headers=actor if actor is not None else case.manager,
        json={"action": action} | fields,
    )


async def detail(case, scar):
    return result(await case.api.get(path(scar), headers=case.viewer))


async def decision_stayed_blocked(case, scar, reply, forbidden_statuses):
    observed = await detail(case, scar)
    assert (reply.status_code in INVALID, observed["status"] in forbidden_statuses) == (True, False), {
        "reply": f"{reply.status_code}: {reply.text}", "actual_status": observed["status"],
    }
    return observed


@pytest.fixture
async def review_scar(scar_case):
    source = await scar_case.add_inspection()
    scar = await scar_case.add_scar(
        status="responded", source_type="iqc", source_id=source.inspection_id,
        supplier_response=ORIGINAL_REPLY,
    )
    return scar, source


async def add_verification_batch(case, lot_no, inspected_on, **overrides):
    inspection = await case.add_inspection(**({
        "lot_no": lot_no, "status": "judged", "inspection_result": "accepted",
        "inspection_mode": "detailed", "defect_qty": 0, "lot_qty": 500, "sample_qty": 80,
        "inspection_date": inspected_on, "judged_by": case.manager_id,
        "judged_at": datetime.combine(inspected_on, time(9), tzinfo=UTC),
    } | overrides))
    first_article = IqcInspectionItem(
        inspection_id=inspection.inspection_id, factory_id=inspection.factory_id,
        category="first_article", item_name="换模首件外径", inspect_type="variable",
        spec_lower=9.9, spec_upper=10.1, sample_size=1, result="pass",
    )
    case.db.add(first_article)
    await case.db.flush()
    case.db.add(IqcItemMeasurement(
        item_id=first_article.item_id, factory_id=inspection.factory_id, sequence_no=1, measured_value=10,
    ))
    await case.db.flush()
    return {
        "inspection_id": str(inspection.inspection_id), "manufacturing_site": SITE,
        "part_revision": "B", "traceability_reference": f"TR-PV42-{lot_no}",
        "first_article_item_id": str(first_article.item_id),
    }


@pytest.fixture
def verification_clock(monkeypatch):
    current = [PLAN_APPROVED]

    def set_time(value):
        current[0] = value

    monkeypatch.setattr(scar_effectiveness_service, "_now", lambda: current[0])
    return set_time


@pytest.fixture
async def evidence(scar_case, review_scar):
    _, incoming = review_scar
    incoming_id = str(incoming.inspection_id)
    manager_id = str(scar_case.manager_id)
    engineer_id = str(scar_case.engineer_id)
    return {
        "reply_version": 1,
        "review_round": 1,
        "containment": {
            "source_inspection_id": incoming_id, "affected_lot": LOT, "quantity": 500,
            "conforming_quantity": 498, "scrap_quantity": 2, "disposition_reference": "DISP-PV42-L1120",
        },
        "root_causes": [
            {
                "cause_id": "R-01", "kind": "occurrence", "confirmation_status": "confirmed",
                "statement": "模具 M-PV42 的定位销磨损，换模后上下模定位错位",
                "evidence": [{"kind": "mold_measurement", "reference": "PV42-MOLD-PIN-01", "equipment": "M-PV42"}],
            },
            {
                "cause_id": "R-02", "kind": "escape", "confirmation_status": "confirmed",
                "statement": "换模后未执行首件外径检查，放行记录缺首件测量值",
                "evidence": [{"kind": "inspection_log", "reference": "PV42-SHIFT-LOG-L1120", "lot_no": LOT}],
            },
        ],
        "corrective_actions": [
            {
                "action_id": "A-01", "cause_id": "R-01", "description": "更换磨损定位销",
                "owner_id": engineer_id, "planned_on": "2026-11-10", "completed_on": IMPLEMENTED,
                "manufacturing_site": SITE, "evidence_reference": "PV42-MAINT-1111",
            },
            {
                "action_id": "A-02", "cause_id": "R-02", "description": "在换模后执行首件外径检查",
                "owner_id": manager_id, "planned_on": "2026-11-11", "completed_on": IMPLEMENTED,
                "manufacturing_site": SITE, "evidence_reference": "PV42-FIRST-ARTICLE-1111",
            },
        ],
        "similar_scope_review": {
            "reviewed_by": manager_id,
            "included": [{"scope": "苏州制造点同型模具 M-PV42-02", "reason": "共用定位销结构及换模规范"}],
            "not_applicable": [{"scope": "无锡制造点另型模具", "reason": "使用不同模具定位结构及独立换模工序"}],
        },
        "document_updates": [
            {"document": "CP-PV42", "revision": "C", "status": "approved", "required": True},
            {"document": "WI-PV42-MOLD", "revision": "B", "status": "approved", "required": True},
        ],
        "verification_plan": {
            "start_on": "2026-11-12", "end_on": "2026-11-23", "manufacturing_site": SITE,
            "part_no": scar_case.part_no, "part_revision": "B", "distinct_lot_count": 3,
            "samples_per_lot": 80, "max_out_of_spec_per_lot": 0, "requires_first_article": True,
        },
        "verification_batches": [
            await add_verification_batch(scar_case, f"L112{offset + 1}", date(2026, 11, 12) + timedelta(days=offset))
            for offset in range(3)
        ],
    }


@pytest.fixture
async def approved_evidence(scar_case, review_scar, evidence, verification_clock):
    scar, _ = review_scar
    criteria = evidence.pop("verification_plan")
    response = result(await transition(
        scar_case, scar, "approve_verification_plan", reply_version=1, verification_plan=criteria | {
            "approved_by": str(scar_case.engineer_id), "approved_at": "2026-10-01T09:00:00Z",
        },
    ))
    assert response["verification_plan"]["approved_by"] == str(scar_case.manager_id)
    assert datetime.fromisoformat(response["verification_plan"]["approved_at"]) == PLAN_APPROVED
    verification_clock(EVIDENCE_REVIEWED)
    return evidence | {"verification_plan_version": response["verification_plan"]["version"]}


async def test_scar08_supplier_reply_keeps_occurrence_and_escape_evidence(scar_case, evidence, review_scar):
    _, source = review_scar
    scar = await scar_case.add_scar(status="in_progress", source_type="iqc", source_id=source.inspection_id)
    reply = result(await transition(
        scar_case, scar, "respond", actor=scar_case.engineer, supplier_response=UPDATED_REPLY,
        root_causes=evidence["root_causes"], reply_version=1,
    ))
    assert reply["status"] == "responded" and reply["supplier_response"] == UPDATED_REPLY
    stored = await detail(scar_case, scar)
    causes = stored.get("root_causes")
    assert causes, "Reply has no separately stored occurrence and escape evidence"
    assert [(item["kind"], item["evidence"][0]["reference"]) for item in causes] == [
        ("occurrence", "PV42-MOLD-PIN-01"), ("escape", "PV42-SHIFT-LOG-L1120"),
    ]


@pytest.mark.parametrize("defect", ["generic", "fishbone-only", "no-escape", "wrong-mold", "untested-hypothesis"])
async def test_scar08_missing_or_unconfirmed_root_evidence_cannot_verify(scar_case, approved_evidence, review_scar, defect):
    scar, _ = review_scar
    causes = deepcopy(approved_evidence["root_causes"])
    if defect == "generic":
        causes[0].update(statement="员工疏忽", evidence=[])
    elif defect == "fishbone-only":
        causes[0]["evidence"] = [{"kind": "fishbone_diagram", "reference": "DRAFT-PV42-CAUSES"}]
    elif defect == "no-escape":
        causes.pop()
    elif defect == "wrong-mold":
        causes[0]["evidence"][0].update(reference="PV99-MOLD-PIN-01", equipment="M-PV99")
    else:
        causes[0].update(
            confirmation_status="hypothesis",
            validation_plan="拆机检查定位销并复测", validation_result=None,
        )
    reply = await transition(scar_case, scar, "verify", **(approved_evidence | {"root_causes": causes}))
    observed = await decision_stayed_blocked(scar_case, scar, reply, {"verified", "closed"})
    assert observed["supplier_response"] == ORIGINAL_REPLY


async def test_scar09_review_reports_cause_actions_and_similar_scope_decisions(scar_case, approved_evidence, review_scar):
    scar, _ = review_scar
    verified = result(await transition(scar_case, scar, "verify", **approved_evidence))
    assert verified["status"] == "verified"
    stored = await detail(scar_case, scar)
    actions = stored.get("corrective_actions")
    assert actions, "Verified SCAR lacks corrective actions distinct from the supplied reply"
    assert {(row["cause_id"], row["owner_id"], row["evidence_reference"]) for row in actions} == {
        ("R-01", str(scar_case.engineer_id), "PV42-MAINT-1111"),
        ("R-02", str(scar_case.manager_id), "PV42-FIRST-ARTICLE-1111"),
    }
    assert all(row["completed_on"] == IMPLEMENTED and row["manufacturing_site"] == SITE for row in actions)
    assert stored["similar_scope_review"] == approved_evidence["similar_scope_review"]


@pytest.mark.parametrize("defect", [
    "plans-only", "unimplemented-action", "sorting-only", "pending-document", "missing-ownership", "unreviewed-similar-scope",
])
async def test_scar09_incomplete_corrective_work_does_not_qualify_for_verification(
    scar_case, approved_evidence, review_scar, defect,
):
    scar, _ = review_scar
    supplied = deepcopy(approved_evidence)
    actions = supplied["corrective_actions"]
    if defect == "plans-only":
        for action in actions:
            action.update(completed_on=None, evidence_reference=None)
    elif defect == "unimplemented-action":
        actions[1]["completed_on"] = None
    elif defect == "sorting-only":
        supplied["corrective_actions"] = [actions[0] | {"description": "分选本批库存", "cause_id": None}]
    elif defect == "pending-document":
        supplied["document_updates"][0]["status"] = "pending_approval"
    elif defect == "missing-ownership":
        actions[0]["owner_id"] = None
    else:
        supplied.pop("similar_scope_review")
    reply = await transition(scar_case, scar, "verify", **supplied)
    await decision_stayed_blocked(scar_case, scar, reply, {"verified", "closed"})


async def test_scar10_valid_cohort_is_verified_against_the_approved_plan(scar_case, approved_evidence, review_scar):
    scar, _ = review_scar
    verified = result(await transition(scar_case, scar, "verify", **approved_evidence))
    assert verified["status"] == "verified"
    stored = await detail(scar_case, scar)
    effectiveness = stored.get("effectiveness")
    assert isinstance(effectiveness, dict), "Validation must leave a reviewable effectiveness record"
    assert effectiveness["result"] == "passed" and effectiveness["plan_version"] == 1
    assert effectiveness["verified_by"] == str(scar_case.manager_id)
    batches = effectiveness["batches"]
    assert len(batches) == 3
    assert {row["inspection_id"] for row in batches} == {
        row["inspection_id"] for row in approved_evidence["verification_batches"]
    }
    assert sum(row["sample_quantity"] for row in batches) == 240
    assert not any(row["out_of_spec_quantity"] for row in batches)
    assert all(row["first_article"]["passed"] and row["first_article"]["measurements"][0]["measured_value"] == 10 for row in batches)
    assert all(row["scope_source"] == "reviewer_confirmed" and row["traceability_reference"] for row in batches)


@pytest.mark.parametrize("already_verified", [False, True])
async def test_scar10_iqc_correction_preserves_prior_effectiveness_and_blocks_new_old_evidence(
    scar_case, approved_evidence, review_scar, already_verified,
):
    scar, _ = review_scar
    verification_batch = approved_evidence["verification_batches"][0]["inspection_id"]
    approver = await scar_case.db.get(User, scar_case.manager_id)
    iqc_grant = await scar_case.db.scalar(select(RolePermission).where(
        RolePermission.role_id == approver.role_id, RolePermission.module == Module.IQC,
    ))
    iqc_grant.permission_level = PermissionLevel.APPROVE
    await scar_case.db.flush()
    if already_verified:
        verified = result(await transition(scar_case, scar, "verify", **approved_evidence))["effectiveness"]
    amendment = result(await scar_case.api.post(
        f"/api/iqc/inspections/{verification_batch}/amendments", headers=scar_case.manager,
        json={"affected_lot": "L1121", "reason": "复核发现样本计数录错", "evidence_ref": "PV42-RECOUNT",
              "change": {"sample_defect_qty": {"before": 0, "after": 1}}},
    ))
    if already_verified:
        assert amendment["impact_review"]["scar_ids"] == [str(scar.scar_id)]
        assert (await detail(scar_case, scar))["effectiveness"] == verified
    else:
        denied = await transition(scar_case, scar, "verify", **approved_evidence)
        assert denied.status_code in INVALID and "来料检验已更正" in denied.text
        assert (await detail(scar_case, scar))["status"] == "responded"


async def test_scar10_revised_verification_plan_keeps_previous_version_and_approval_reason(
    scar_case, evidence, review_scar, verification_clock,
):
    scar, _ = review_scar
    today = PLAN_APPROVED.date()
    first_end = (today + timedelta(days=14)).isoformat()
    corrected_end = (today + timedelta(days=17)).isoformat()
    first = evidence["verification_plan"] | {
        "start_on": (today + timedelta(days=7)).isoformat(), "end_on": first_end,
    }
    create = await transition(scar_case, scar, "approve_verification_plan", reply_version=1, verification_plan=first)
    assert create.is_success, create.text
    correction = first | {"end_on": corrected_end}
    why = "因客户追加换模点检范围，验证开始前批准延后窗口结束"
    updated = result(await transition(
        scar_case, scar, "approve_verification_plan", verification_plan=correction,
        reply_version=1, expected_plan_version=1, reason=why,
    ))
    assert updated["verification_plan"]["version"] == 2
    stored = await detail(scar_case, scar)
    versions = stored["verification_plan_history"]
    assert [(row["version"], row["end_on"]) for row in versions] == [(1, first_end), (2, corrected_end)]
    assert versions[1]["approved_by"] == str(scar_case.manager_id)
    assert versions[1]["reason"] == why
    verification_clock(EVIDENCE_REVIEWED)
    change_after_start = await transition(
        scar_case, scar, "approve_verification_plan", reply_version=1, expected_plan_version=2, reason=why,
        verification_plan=first | {"start_on": "2026-11-25", "end_on": "2026-11-29"},
    )
    assert change_after_start.status_code in INVALID
    assert (await detail(scar_case, scar))["verification_plan_history"] == versions


@pytest.mark.parametrize("variant", [
    "two-lots", "replayed-lot", "wrong-manufacturing-site", "wrong-part-revision", "repeat-defect",
    "missing-first-article", "other-batch-first-article", "photo-only", "out-of-window", "below-sample",
    "different-iqc-same-lot", "other-factory", "other-product-line", "wrong-part", "before-approval", "original-lot",
])
async def test_scar10_effectiveness_rejects_unqualified_cohorts(scar_case, approved_evidence, review_scar, variant):
    scar, _ = review_scar
    submitted = deepcopy(approved_evidence)
    batches = submitted["verification_batches"]
    if variant == "two-lots":
        batches.pop()
    elif variant == "replayed-lot":
        batches[2] = deepcopy(batches[0])
    elif variant == "wrong-manufacturing-site":
        batches[2]["manufacturing_site"] = "无锡制造点"
    elif variant == "wrong-part-revision":
        batches[2]["part_revision"] = "A"
    elif variant == "repeat-defect":
        batches[2] = await add_verification_batch(
            scar_case, "L1123-REJECT", date(2026, 11, 14), inspection_result="rejected", defect_qty=1,
        )
    elif variant == "missing-first-article":
        batches[2].pop("first_article_item_id")
    elif variant == "other-batch-first-article":
        batches[2]["first_article_item_id"] = batches[0]["first_article_item_id"]
    elif variant == "photo-only":
        batches.clear()
        submitted["verification_photo_reference"] = "MOULD-REPAIRED.jpg"
    elif variant == "out-of-window":
        batches[2] = await add_verification_batch(scar_case, "L1124", date(2026, 11, 24))
    elif variant == "below-sample":
        batches[2] = await add_verification_batch(scar_case, "L1123-SHORT", date(2026, 11, 14), sample_qty=79)
        batches[2]["sample_quantity"] = 999
    elif variant == "different-iqc-same-lot":
        batches[2] = await add_verification_batch(scar_case, " l1121 ", date(2026, 11, 14))
    elif variant == "other-factory":
        batches[2] = await add_verification_batch(
            scar_case, "L1123-REMOTE", date(2026, 11, 14), factory_id=UUID(scar_case.other_factory_id),
        )
    elif variant == "other-product-line":
        batches[2] = await add_verification_batch(
            scar_case, "L1123-LINE", date(2026, 11, 14), product_line_code=scar_case.other_line_code,
        )
    elif variant == "wrong-part":
        batches[2] = await add_verification_batch(scar_case, "L1123-PART", date(2026, 11, 14), part_no="OTHER")
    elif variant == "before-approval":
        batches[2] = await add_verification_batch(
            scar_case, "L1123-EARLY", date(2026, 11, 14), judged_at=PLAN_APPROVED - timedelta(minutes=1),
        )
    else:
        batches[2] = await add_verification_batch(scar_case, LOT, date(2026, 11, 14))

    reply = await transition(scar_case, scar, "verify", **submitted)
    observed = await detail(scar_case, scar)
    assert observed["status"] not in {"verified", "closed"}, (variant, reply.text)
    if reply.is_success:
        assert observed["effectiveness"]["result"] in {"failed", "pending_evidence"}, observed
    else:
        assert reply.status_code in INVALID, reply.text


async def test_scar10_cannot_approve_after_window_or_smuggle_approval_into_verification(
    scar_case, evidence, review_scar, verification_clock,
):
    scar, _ = review_scar
    verification_clock(EVIDENCE_REVIEWED)
    for action, fields in (
        ("approve_verification_plan", {"reply_version": 1, "verification_plan": evidence["verification_plan"]}),
        ("verify", evidence | {"verification_plan_version": 1}),
        ("verify", {"reply_version": 1}),
    ):
        reply = await transition(scar_case, scar, action, **fields)
        stored = await decision_stayed_blocked(scar_case, scar, reply, {"verified", "closed"})
        assert stored["verification_plan"] is None and stored["effectiveness"] is None


async def test_scar10_iqc_trigger_preserves_scope_and_reuses_the_same_scar(scar_case):
    manager = await scar_case.db.get(User, scar_case.manager_id)
    iqc_permission = await scar_case.db.scalar(select(RolePermission).where(
        RolePermission.role_id == manager.role_id, RolePermission.module == Module.IQC,
    ))
    iqc_permission.permission_level = PermissionLevel.APPROVE
    await scar_case.db.flush()
    params = {"factory_id": scar_case.factory_id}
    created = result(await scar_case.api.post("/api/iqc/inspections", headers=scar_case.manager, params=params, json={
        "supplier_id": scar_case.supplier_id, "product_line_code": scar_case.product_line_code,
        "part_no": scar_case.part_no, "inspection_date": "2026-11-02", "lot_no": LOT, "lot_qty": 500,
    }))
    endpoint = f"/api/iqc/inspections/{created['inspection_id']}"
    premature = await scar_case.api.post(f"{endpoint}/trigger-scar", headers=scar_case.manager, params=params)
    assert premature.status_code in INVALID
    started = result(await scar_case.api.post(f"{endpoint}/start", headers=scar_case.manager, params=params, json={}))
    assert started["status"] == "inspecting"
    result(await scar_case.api.post(f"{endpoint}/judge", headers=scar_case.manager, params=params, json={
        "inspection_result": "rejected", "sample_qty": 80, "defect_qty": 2,
    }))
    replies = [result(await scar_case.api.post(f"{endpoint}/trigger-scar", headers=scar_case.manager, params=params)) for _ in range(2)]
    scar_id = UUID(replies[0]["linked_scar_id"])
    assert replies[1]["linked_scar_id"] == str(scar_id)
    rows = (await scar_case.db.scalars(select(SupplierSCAR).where(
        SupplierSCAR.source_id == UUID(created["inspection_id"]),
    ))).all()
    scar, = rows
    assert (scar.scar_id, scar.factory_id, scar.product_line_code, scar.supplier_id) == (
        scar_id, UUID(scar_case.factory_id), scar_case.product_line_code, UUID(scar_case.supplier_id),
    )


@pytest.mark.parametrize("missing", ["reason", "resubmission_due_at", "responsible_user_id"])
async def test_scar11_reject_requires_actionable_feedback(scar_case, review_scar, missing):
    scar, _ = review_scar
    metadata = {
        "reason": "缺少换模首件外径记录",
        "resubmission_due_at": "2026-11-16T17:00:00+08:00",
        "responsible_user_id": str(scar_case.engineer_id),
        "reply_version": 1,
    }
    metadata.pop(missing)
    reply = await transition(scar_case, scar, "reject", **metadata)
    observed = await detail(scar_case, scar)
    assert (reply.status_code in INVALID, observed["status"]) == (True, "responded"), reply.text


@pytest.mark.parametrize("assigned_line", ["other_line_code", "other_factory_line_code"])
async def test_scar11_return_owner_must_cover_the_scar_scope(scar_case, review_scar, assigned_line):
    scar, _ = review_scar
    user_id = await scar_case.db.scalar(select(UserProductLine.user_id).where(
        UserProductLine.product_line_code == getattr(scar_case, assigned_line),
    ))
    assert user_id is not None
    reply = await transition(
        scar_case, scar, "reject", reason="缺少同一批次的处置证明", reply_version=1,
        resubmission_due_at="2026-11-16T17:00:00+08:00", responsible_user_id=str(user_id),
    )
    observed = await decision_stayed_blocked(scar_case, scar, reply, {"open"})
    assert observed["status"] == "responded" and observed["reply_versions"][0]["review_feedback"] is None


async def return_and_resubmit(case, scar):
    returned = result(await transition(
        case, scar, "reject", reason="缺少换模首件外径记录", reply_version=1,
        resubmission_due_at="2026-11-16T17:00:00+08:00", responsible_user_id=str(case.engineer_id),
    ))
    assert returned["status"] in {"open", "in_progress", "returned"}
    if returned["status"] == "open":
        result(await transition(case, scar, "start", actor=case.engineer))
    return result(await transition(
        case, scar, "respond", actor=case.engineer, supplier_response=UPDATED_REPLY,
        reply_version=2, replaces_reply_version=1,
    ))


async def test_scar11_resubmission_does_not_erase_original_reply_and_feedback(scar_case, review_scar):
    scar, _ = review_scar
    updated = await return_and_resubmit(scar_case, scar)
    assert updated["status"] == "responded"
    stored = await detail(scar_case, scar)
    assert stored["supplier_response"] == UPDATED_REPLY
    revisions = stored.get("reply_versions")
    assert revisions, "Prior reply was overwritten without an accessible version"
    assert [(row["version"], row["content"]) for row in revisions] == [(1, ORIGINAL_REPLY), (2, UPDATED_REPLY)]
    historic, resubmitted = revisions
    assert historic["provenance"] == "historical_text" and historic["received_at"] is None
    assert historic["recorded_by"] is None and historic["evidence_refs"] == []
    assert resubmitted["replaces_reply_version"] == 1 and resubmitted["recorded_by"] == str(scar_case.engineer_id)
    feedback = historic["review_feedback"]
    assert feedback["reason"] == "缺少换模首件外径记录"
    assert feedback["reviewed_by"] == str(scar_case.manager_id)
    assert feedback["responsible_user_id"] == str(scar_case.engineer_id)


async def test_scar11_late_review_for_superseded_version_cannot_verify_current_reply(
    scar_case, approved_evidence, review_scar,
):
    scar, _ = review_scar
    await return_and_resubmit(scar_case, scar)
    stale = await transition(scar_case, scar, "verify", **approved_evidence)
    observed = await decision_stayed_blocked(scar_case, scar, stale, {"verified", "closed"})
    assert observed["supplier_response"] == UPDATED_REPLY
    wrong_plan = await transition(scar_case, scar, "verify", **(approved_evidence | {"reply_version": 2}))
    await decision_stayed_blocked(scar_case, scar, wrong_plan, {"verified", "closed"})
    stored = await detail(scar_case, scar)
    assert stored["verification_plan"] is None and stored["verification_plan_history"][0]["reply_version"] == 1


async def test_scar11_late_reply_does_not_replace_newer_version(scar_case, review_scar):
    scar, _ = review_scar
    await return_and_resubmit(scar_case, scar)
    reply = await transition(
        scar_case, scar, "respond", actor=scar_case.engineer,
        supplier_response=ORIGINAL_REPLY, reply_version=1,
    )
    assert reply.status_code in INVALID, reply.text
    stored = await detail(scar_case, scar)
    assert stored["status"] == "responded" and stored["supplier_response"] == UPDATED_REPLY


async def test_scar11_recorded_failed_verification_preserves_nonconforming_samples(
    scar_case, approved_evidence, review_scar,
):
    scar, _ = review_scar
    failed = await add_verification_batch(
        scar_case, "L1123-NG", date(2026, 11, 14), inspection_result="rejected", defect_qty=1,
    )
    run = deepcopy(approved_evidence)
    run["verification_batches"][2] = failed
    update = await transition(
        scar_case, scar, "verify", verification_result="passed",
        reason="验证批次 L1123-NG 一件外径超上限，扩大对定位销磨损的调查", **run,
    )
    assert update.is_success, update.text
    stored = await detail(scar_case, scar)
    assert stored["status"] not in {"verified", "closed"}, update.text
    verification = stored.get("effectiveness")
    assert verification and verification["result"] == "failed"
    sample = next(row for row in verification["batches"] if row["inspection_id"] == failed["inspection_id"])
    assert sample["out_of_spec_quantity"] == 1 and verification["reason"]
    assert verification["follow_up_required"] is True
    attempted_replacement = await transition(scar_case, scar, "verify", **approved_evidence)
    await decision_stayed_blocked(scar_case, scar, attempted_replacement, {"verified", "closed"})
    await return_and_resubmit(scar_case, scar)
    updated = await detail(scar_case, scar)
    assert updated["effectiveness"] is None and updated["effectiveness_history"] == [verification]


@pytest.mark.parametrize("status", ["open", "in_progress", "responded"])
async def test_scar12_closing_before_verification_is_refused(scar_case, status):
    scar = await scar_case.add_scar(status=status, supplier_response=ORIGINAL_REPLY if status == "responded" else None)
    reply = await transition(scar_case, scar, "close", resolution_summary=SUMMARY)
    observed = await decision_stayed_blocked(scar_case, scar, reply, {"closed"})
    assert (observed["status"], observed["closed_date"]) == (status, None)


@pytest.mark.parametrize("defect", ["no-verification-result", "failed-verification", "unapproved-control-plan", "missing-monitoring"])
async def test_scar12_verified_label_does_not_replace_closeout_evidence(scar_case, evidence, review_scar, defect):
    _, source = review_scar
    scar = await scar_case.add_scar(status="verified", source_type="iqc", source_id=source.inspection_id)
    closing = deepcopy(evidence) | {"verification_result": "passed", "monitoring_plan": CONTINGENCY}
    if defect == "no-verification-result":
        closing.pop("verification_result")
    elif defect == "failed-verification":
        closing["verification_result"] = "failed"
    elif defect == "unapproved-control-plan":
        closing["document_updates"][0]["status"] = "pending_approval"
    else:
        closing.pop("monitoring_plan")
    reply = await transition(scar_case, scar, "close", resolution_summary=SUMMARY, **closing)
    observed = await decision_stayed_blocked(scar_case, scar, reply, {"closed"})
    assert observed["closed_date"] is None


@pytest.mark.parametrize("role", ["engineer", "viewer"])
async def test_scar12_close_is_for_authorized_quality_reviewer_only(scar_case, role):
    scar = await scar_case.add_scar(status="verified")
    reply = await transition(
        scar_case, scar, "close", actor=getattr(scar_case, role),
        resolution_summary=SUMMARY, monitoring_plan=CONTINGENCY,
    )
    assert reply.status_code == 403, reply.text
    observed = await detail(scar_case, scar)
    assert observed["status"] == "verified" and observed["closed_date"] is None


async def test_scar12_close_records_formal_version_signer_monitoring_and_audit(scar_case, approved_evidence, review_scar):
    scar, _ = review_scar
    verified = result(await transition(scar_case, scar, "verify", **approved_evidence))
    assert verified["status"] == "verified"
    closed = result(await transition(
        scar_case, scar, "close", resolution_summary=SUMMARY, monitoring_plan=CONTINGENCY,
        reply_version=1, verification_plan_version=1,
    ))
    assert (closed["status"], closed["resolution_summary"]) == ("closed", SUMMARY)
    assert closed["closed_date"]
    audits = list(await scar_case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == scar.scar_id, AuditLog.table_name == SupplierSCAR.__tablename__,
        AuditLog.action == "TRANSITION",
    )))
    signoffs = [entry for entry in audits if (entry.new_values or {}).get("status") == "closed"]
    assert len(signoffs) == 1 and signoffs[0].operated_by == scar_case.manager_id
    formal = (await detail(scar_case, scar)).get("closure")
    assert isinstance(formal, dict), "A closed status and prose are insufficient to reproduce the signed decision"
    assert (
        formal["signed_by"], formal["reply_version"], formal["verification_plan_version"], formal["monitoring_plan"],
    ) == (str(scar_case.manager_id), 1, 1, CONTINGENCY)


async def test_scar13_recurrence_same_event_creates_one_linked_scar(scar_case):
    original = await scar_case.add_scar(
        status="closed", closed_date=date(2026, 11, 23), resolution_summary=SUMMARY,
    )
    incoming = await scar_case.add_inspection(
        lot_no="L1130", inspection_date=date(2026, 11, 30),
    )
    data = {
        "supplier_id": scar_case.supplier_id, "product_line_code": scar_case.product_line_code,
        "source_type": "iqc", "source_id": str(incoming.inspection_id),
        "description": "密封圈 L1130 同样出现外径超差，重新评估模具定位与首件检查",
        "requested_action": "检查原措施执行和相似模具范围", "prior_scar_id": str(original.scar_id),
        "recurrence_at": "2026-11-30T10:00:00+08:00",
    }
    headers = scar_case.engineer | {"Idempotency-Key": f"scar-recurrence-{incoming.inspection_id}"}
    first = await scar_case.api.post(SCARS, json=data, headers=headers)
    repeated = await scar_case.api.post(SCARS, json=data, headers=headers)
    rows = list(await scar_case.db.scalars(select(SupplierSCAR).where(
        SupplierSCAR.supplier_id == UUID(scar_case.supplier_id), SupplierSCAR.source_id == incoming.inspection_id,
    )))
    assert len(rows) == 1, {
        "first_status": first.status_code, "retry_status": repeated.status_code,
        "recurrence_record_count": len(rows),
    }
    created = result(first)
    assert created["scar_id"] != str(original.scar_id)
    if repeated.is_success:
        assert repeated.json()["scar_id"] == created["scar_id"]
    else:
        assert repeated.status_code == 409, repeated.text
    assert created.get("prior_scar_id") == str(original.scar_id)
    assert (await detail(scar_case, original))["status"] == "closed"


@pytest.mark.parametrize("actor", ["engineer", "viewer"])
async def test_scar13_closed_records_cannot_be_reopened_by_unapproved_users(scar_case, actor):
    scar = await scar_case.add_scar(status="closed", closed_date=date(2026, 11, 23), resolution_summary=SUMMARY)
    reply = await transition(
        scar_case, scar, "reopen", actor=getattr(scar_case, actor), reason="原验证错挂批次",
    )
    assert reply.status_code == 403, reply.text
    assert (await detail(scar_case, scar))["status"] == "closed"


async def test_scar13_reopen_retains_prior_close_and_corrects_evidence(scar_case):
    scar = await scar_case.add_scar(status="closed", closed_date=date(2026, 11, 23), resolution_summary=SUMMARY)
    before = await detail(scar_case, scar)
    reopened = result(await transition(
        scar_case, scar, "reopen", reason="原验证错挂 L1123，供应商更正了原始测量的批次编号",
        prior_closure_version=1,
    ))
    assert reopened["scar_id"] == before["scar_id"]
    assert reopened["status"] in {"in_progress", "reopened"}
    stored = await detail(scar_case, scar)
    prior = stored.get("closure_history")
    assert prior and prior[0]["closed_date"] == before["closed_date"]
    assert prior[0]["resolution_summary"] == SUMMARY
    assert "原验证错挂 L1123" in stored["reopen_reason"]
