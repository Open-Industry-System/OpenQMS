"""MR-16, MR-17 and MR-20 report gates through the native HTTP routes.

Snapshot IDs, draft versions and revision reasons are proposed request fields.
"""

import asyncio

import pytest
from sqlalchemy import select, text

from app.models.audit import AuditLog
from app.models.management_review import ManagementReview

pytestmark = pytest.mark.requires_db
REVIEWS = "/api/management-reviews"
REJECTED = {400, 403, 409, 422}
SIGNOFF = {"snapshot_id": "MR-INPUT-01", "draft_version": 1}
QG = {"doc_no": "QG-2026-014", "numerator": 48, "denominator": 50, "actual_value": 96, "target_value": 98,
      "status": "not_achieved", "source_version": 1}
AUDIT = {"doc_no": "AUD-2026-011", "night": "待补审", "finding": "IA-F01", "status": "待验证"}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def review_path(review):
    return f"{REVIEWS}/{review.review_id}"


def input_snapshot(line, *, snapshot_id="MR-INPUT-01"):
    return {
        "snapshot_id": snapshot_id, "period_start": "2026-10-01", "period_end": "2026-11-30",
        "as_of": "2026-11-30T23:59:00+08:00",
        "quality_goals": QG | {"product_line_code": line}, "internal_audits": AUDIT,
    }


def report_content(line, *, label="PV-42 本期评审", snapshot_id="MR-INPUT-01"):
    return {
        "executive_summary": f"{label}。体系适宜、充分，来料过程有效性待改善。",
        "overall_recommendations": ["质量工程师跟进 L1120，按下一周期数据验证效果"],
        "sections": [
            {"key": "quality_goals", "title": "质量目标实现程度", "source": "data_package",
             "base_text": "QG-2026-014 实际 96%，目标 98%，本期未达标。", "ai_analysis": "",
             "manual_text": "按首次正式判定复算，48／50 = 96%，目标 98%。", "findings": ["来料批次合格率未达标"],
             "recommendations": ["核对 L1120 原始判定"],
             "data_snapshot": QG | {"product_line_code": line, "snapshot_id": snapshot_id}},
            {"key": "internal_audits", "title": "审核结果", "source": "data_package",
             "base_text": "AUD-2026-011 夜班待补审，IA-F01 待验证。", "ai_analysis": "", "manual_text": "",
             "findings": ["夜班待补审"], "recommendations": ["补审后登记原始证据"],
             "data_snapshot": AUDIT | {"snapshot_id": snapshot_id}},
        ],
    }


async def save_draft(case, review, report, *, headers=None):
    return await case.api.post(f"{review_path(review)}/report/save-draft", headers=headers or case.editor,
                               json={"generated_report": report})


async def finalize(case, review, *, headers=None, payload=SIGNOFF):
    return await case.api.post(f"{review_path(review)}/report/finalize", headers=headers or case.chair, json=payload)


async def signed_versions(case, review, *, headers=None):
    return checked(await case.api.get(f"{review_path(review)}/report/versions", headers=headers or case.chair))


async def report_events(case, review, action):
    return list(await case.db.scalars(select(AuditLog).where(AuditLog.record_id == review.review_id, AuditLog.action == action)))


async def test_mr16_rule_generated_report_remains_unsigned_and_uses_source_numbers(mr):
    review = await mr.add_review(status="data_collected", data_package=input_snapshot(mr.line))
    response = checked(await mr.api.post(f"{review_path(review)}/report/generate", headers=mr.editor, json={"use_llm": False}))
    assert response["report_status"] == "draft"
    report = response["generated_report"]
    assert report["llm_enriched"] is False
    sections = {section["key"]: section for section in report["sections"]}
    assert (sections["quality_goals"]["data_snapshot"]["actual_value"], sections["internal_audits"]["data_snapshot"]["night"]) == (96, "待补审")
    assert await signed_versions(mr, review) == []


async def test_mr16_human_records_and_locks_a_manually_prepared_report(mr):
    review = await mr.add_review(status="in_review", data_package=input_snapshot(mr.line), meeting_minutes="周敏主持，会议核对资料。")
    await mr.add_output(review, status="in_progress")
    draft = checked(await save_draft(mr, review, report_content(mr.line)))
    assert draft["report_status"] == "draft"
    denied = await finalize(mr, review, headers=mr.editor)
    assert denied.status_code == 403, denied.text
    finalized = checked(await finalize(mr, review))
    assert finalized["version_no"] == 1 and finalized["finalized_by"] == str(mr.chair_id) and finalized["finalized_at"]
    assert finalized["content"]["sections"][0]["data_snapshot"]["snapshot_id"] == SIGNOFF["snapshot_id"]
    edited = await save_draft(mr, review, report_content(mr.line, label="越权改变已签结论"))
    assert edited.status_code in REJECTED, edited.text
    stored, = await signed_versions(mr, review)
    assert stored == finalized


@pytest.mark.parametrize("problem", ["false_achievement", "missing_night", "foreign_line", "stale_snapshot"])
async def test_mr16_invalid_materials_cannot_be_human_signed(mr, problem):
    review = await mr.add_review(status="in_review", data_package=input_snapshot(mr.line), meeting_minutes="核对了本期评审资料。")
    await mr.add_output(review, status="in_progress")
    report = report_content(mr.line)
    quality, audit = report["sections"]
    if problem == "false_achievement":
        quality["data_snapshot"] |= {"actual_value": 98, "status": "achieved"}
        quality["base_text"] = "实际 98%，达标。"
    elif problem == "missing_night":
        audit["data_snapshot"].pop("night")
        audit.update(base_text="本期审核正常。", findings=[], recommendations=[])
    elif problem == "foreign_line":
        quality["data_snapshot"]["product_line_code"] = mr.other_line_code
    saved = await save_draft(mr, review, report)
    if saved.is_success:
        if problem == "stale_snapshot":
            review.data_package = input_snapshot(mr.line, snapshot_id="MR-INPUT-02")
            await mr.db.flush()
        outcome = await finalize(mr, review)
    else:
        outcome = saved
    assert outcome.status_code in REJECTED, outcome.text
    assert await signed_versions(mr, review) == []


async def test_mr16_an_approved_manager_still_cannot_sign_for_the_designated_chair(mr):
    review = await mr.add_review(status="in_review", data_package=input_snapshot(mr.line), meeting_minutes="主席审定待签。")
    await mr.add_output(review)
    checked(await save_draft(mr, review, report_content(mr.line)))
    response = await finalize(mr, review, headers=mr.manager)
    assert response.status_code in {403, 409, 422}, response.text
    assert await signed_versions(mr, review) == []


async def test_mr17_reopen_requires_a_reason_and_preserves_signed_content(mr):
    version_one = report_content(mr.line)
    review = await mr.add_review(status="in_review", report_status="final", generated_report=version_one)
    await mr.add_report(review, version_one)
    before, = await signed_versions(mr, review)
    response = await mr.api.post(f"{review_path(review)}/report/reopen", headers=mr.chair, json={})
    await mr.db.refresh(review, ["report_status"])
    assert (response.status_code in REJECTED, review.report_status) == (True, "final"), response.text
    assert await signed_versions(mr, review) == [before]


async def test_mr17_valid_revision_retains_old_signature_snapshot_and_action_identity(mr):
    original = report_content(mr.line, label="十一月原版")
    review = await mr.add_review(status="in_review", report_status="final", generated_report=original,
                                 data_package=input_snapshot(mr.line), meeting_minutes="保留原次评审纪要。")
    output = await mr.add_output(review, status="in_progress")
    await mr.add_report(review, original)
    before, = await signed_versions(mr, review)
    reopened = await mr.api.post(f"{review_path(review)}/report/reopen", headers=mr.chair,
                                 json={"reason": "收到晚到夜班凭证", "base_version": 1, "affected_scope": [mr.line]})
    await mr.db.refresh(review, ["report_status"])
    assert review.report_status == "draft", reopened.text

    new_snapshot = "MR-INPUT-02"
    supplemental = AUDIT | {"night": "已补审", "source_ref": "NIGHT-OP20-01"}
    review.data_package = input_snapshot(mr.line, snapshot_id=new_snapshot) | {"internal_audits": supplemental}
    await mr.db.flush()
    revised = report_content(mr.line, label="新增夜班证据版", snapshot_id=new_snapshot)
    revised["sections"][1].update(
        base_text="AUD-2026-011 夜班已补审，IA-F01 仍待验证。", findings=["夜班补审已登记"],
        data_snapshot=supplemental | {"snapshot_id": new_snapshot},
    )
    checked(await save_draft(mr, review, revised))
    assert await signed_versions(mr, review) == [before]
    finalized = checked(await finalize(mr, review, payload={"snapshot_id": new_snapshot, "draft_version": 2}))
    assert finalized["version_no"] == 2 and finalized["content"]["sections"][0]["data_snapshot"]["snapshot_id"] == new_snapshot
    assert finalized["content"]["sections"][1]["data_snapshot"]["night"] == "已补审"
    assert await signed_versions(mr, review) == [finalized, before]
    stored_output, = checked(await mr.api.get(f"{review_path(review)}/outputs", headers=mr.chair))
    assert (stored_output["output_id"], stored_output["status"]) == (str(output.output_id), "in_progress")
    events = await report_events(mr, review, "REPORT_REOPEN")
    assert reopened.is_success, reopened.text
    assert any(event.changed_fields.get("reason") == "收到晚到夜班凭证" for event in events)


async def test_mr17_closed_review_does_not_reopen_without_reason(mr):
    report = report_content(mr.line)
    review = await mr.add_review(status="closed", report_status="final", generated_report=report)
    await mr.add_report(review, report)
    before = await signed_versions(mr, review)
    response = await mr.api.post(f"{review_path(review)}/reopen", headers=mr.chair, json={})
    await mr.db.refresh(review, ["status", "report_status"])
    assert (response.status_code in REJECTED, review.status, review.report_status) == (True, "closed", "final"), response.text
    assert await signed_versions(mr, review) == before


async def compete_on_review_row(case, review, first, second):
    """Hold the row until both requests reach PostgreSQL or one is refused."""
    await case.db.execute(select(ManagementReview.review_id).where(ManagementReview.review_id == review.review_id).with_for_update())
    pending = [asyncio.create_task(request()) for request in (first, second)]
    try:
        async with asyncio.timeout(8):
            while True:
                await case.db.execute(text("SELECT pg_stat_clear_snapshot()"))
                waiting = await case.db.scalar(text("""
                    WITH RECURSIVE waiters(pid) AS (
                        SELECT pg_backend_pid()
                        UNION
                        SELECT activity.pid FROM pg_stat_activity AS activity
                        JOIN waiters ON waiters.pid = ANY(pg_blocking_pids(activity.pid))
                        WHERE activity.datname = current_database()
                    )
                    SELECT count(*) - 1 FROM waiters
                """))
                if waiting + sum(request.done() for request in pending) >= len(pending):
                    break
                await asyncio.sleep(0.02)
    finally:
        await case.db.commit()
        responses = await asyncio.gather(*pending)
    return responses


async def test_mr20_two_signatures_for_the_same_draft_commit_one_version(mr_committed):
    case = mr_committed
    review = await case.add_review(status="in_review", report_status="draft", generated_report=report_content(case.line),
                                   data_package=input_snapshot(case.line), meeting_minutes="材料和决定已核对。")
    await case.add_output(review)
    await case.db.commit()

    async def sign():
        return await finalize(case, review)

    responses = await compete_on_review_row(case, review, sign, sign)

    versions = await signed_versions(case, review)
    assert [version["version_no"] for version in versions] == [1], [response.text for response in responses]
    assert len(await report_events(case, review, "REPORT_FINALIZE")) == 1
    assert any(response.is_success for response in responses)
    assert all(response.status_code in REJECTED or (
        response.is_success and response.json().get("report_id") == versions[0]["report_id"]
    ) for response in responses)


async def test_mr20_two_meeting_closures_do_not_duplicate_the_transition(mr_committed):
    case = mr_committed
    report = report_content(case.line)
    review = await case.add_review(status="in_review", report_status="final", generated_report=report,
                                   data_package=input_snapshot(case.line), meeting_minutes="与会人员已核对结论和决定。")
    await case.add_report(review, report)
    action = await case.add_output(review, status="in_progress")
    await case.db.commit()

    async def close():
        return await case.api.post(f"{review_path(review)}/close", headers=case.chair, json={"report_version": 1})

    responses = await compete_on_review_row(case, review, close, close)
    await case.db.refresh(review, ["status"])
    transitions = await report_events(case, review, "TRANSITION")
    closures = [event for event in transitions if event.changed_fields["status"]["after"] == "closed"]
    stored, = checked(await case.api.get(f"{review_path(review)}/outputs", headers=case.chair))
    assert (review.status, len(closures), stored["output_id"], stored["status"]) == (
        "closed", 1, str(action.output_id), "in_progress",
    )
    assert any(response.is_success for response in responses), [response.status_code for response in responses]


async def test_mr20_failed_signoff_rolls_back_report_state_version_and_audit_then_retries(mr_committed):
    case = mr_committed
    review = await case.add_review(status="in_review", report_status="draft", generated_report=report_content(case.line),
                                   data_package=input_snapshot(case.line), meeting_minutes="已人工核对现场数据。")
    await case.add_output(review)
    await case.db.execute(text("ALTER TABLE audit_logs ADD CONSTRAINT mr_signoff_block CHECK (action <> 'REPORT_FINALIZE')"))
    await case.db.commit()
    failure = await finalize(case, review)
    assert not failure.is_success, failure.text
    await case.db.refresh(review, ["report_status"])
    assert review.report_status == "draft" and not await signed_versions(case, review)
    assert not await report_events(case, review, "REPORT_FINALIZE")
    await case.db.execute(text("ALTER TABLE audit_logs DROP CONSTRAINT mr_signoff_block"))
    await case.db.commit()
    assert checked(await finalize(case, review))["version_no"] == 1
    assert len(await report_events(case, review, "REPORT_FINALIZE")) == 1
