"""MR-19 role, factory, product line and tenant gates on native routes."""

import pytest
from sqlalchemy import delete

from app.models.role import UserProductLine
from tests.management_review_gates.test_report_contract import (
    REVIEWS,
    checked,
    report_content,
    review_path,
    signed_versions,
)

pytestmark = pytest.mark.requires_db
DENIED = {403, 404}


async def test_mr19_list_includes_authorized_records_and_rejects_a_foreign_line_filter(mr):
    authorized = await mr.add_review(status="closed")
    foreign = await mr.add_review(product_line_code=mr.other_line_code, chair_person_id=mr.other_line_id, status="closed")
    page = await mr.api.get(REVIEWS, headers=mr.chair)
    forced = await mr.api.get(REVIEWS, headers=mr.chair, params={"product_line_code": mr.other_line_code})
    items = checked(page)["items"]
    assert {item["review_id"] for item in items} == {str(authorized.review_id)}
    if forced.is_success:
        assert str(foreign.review_id) not in {item["review_id"] for item in forced.json()["items"]}
    else:
        assert forced.status_code in DENIED, forced.text
    factory_review = await mr.add_review(
        status="closed", product_line_code=None,
        workflow_data={"product_line_codes": [mr.line, mr.other_line_code]},
    )
    manager_page = checked(await mr.api.get(REVIEWS, headers=mr.manager, params={"product_line_code": mr.line}))
    assert str(factory_review.review_id) in {item["review_id"] for item in manager_page["items"]}
    chair_page = checked(await mr.api.get(REVIEWS, headers=mr.chair, params={"product_line_code": mr.line}))
    assert str(factory_review.review_id) not in {item["review_id"] for item in chair_page["items"]}


@pytest.mark.parametrize("endpoint", ["outputs", "report/versions", "report/export"])
@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
async def test_mr19_direct_review_resources_require_factory_and_line_grants(mr, actor, endpoint):
    content = report_content(mr.line)
    review = await mr.add_review(status="closed", report_status="final", generated_report=content)
    await mr.add_report(review, content)
    await mr.add_output(review)
    path = f"{review_path(review)}/{endpoint}"
    assert (await mr.api.get(path, headers=mr.chair)).is_success
    response = await mr.api.get(path, headers=getattr(mr, actor))
    assert response.status_code in DENIED, response.text


@pytest.mark.parametrize("actor", ["viewer", "engineer", "other_line", "other_factory"])
async def test_mr19_cannot_finalize_by_submitting_a_direct_request(mr, actor):
    review = await mr.add_review(status="in_review", report_status="draft", generated_report=report_content(mr.line),
                                 meeting_minutes="主席尚未批准。")
    response = await mr.api.post(f"{review_path(review)}/report/finalize", headers=getattr(mr, actor),
                                 json={"snapshot_id": "MR-INPUT-01", "draft_version": 1})
    stored = await signed_versions(mr, review)
    assert response.status_code in DENIED and not stored, response.text


@pytest.mark.parametrize("status", ["draft", "closed"])
async def test_mr19_viewer_cannot_fetch_the_unshared_full_report(mr, status):
    report = report_content(mr.line)
    review = await mr.add_review(status=status, report_status="draft" if status == "draft" else "final",
                                 generated_report=report)
    if status == "closed":
        await mr.add_report(review, report)
    path = f"{review_path(review)}/report/export"
    if status == "closed":
        assert (await mr.api.get(path, headers=mr.chair)).is_success
    response = await mr.api.get(path, headers=mr.viewer)
    assert response.status_code in DENIED, response.text


async def test_mr19_assigned_context_does_not_expose_other_actions(mr):
    review = await mr.add_review(status="closed", report_status="final")
    mine = await mr.add_output(review)
    private = await mr.add_output(review, responsible_id=mr.editor_id, description="其他行动的受限调查材料")
    path = f"{review_path(review)}/outputs"
    authorized = checked(await mr.api.get(path, headers=mr.chair))
    assert {row["output_id"] for row in authorized} == {str(mine.output_id), str(private.output_id)}
    mine_only = checked(await mr.api.get(path, headers=mr.engineer))
    assert [row["output_id"] for row in mine_only] == [str(mine.output_id)]


async def test_mr19_revoked_line_cannot_reuse_an_existing_session_for_history(mr):
    report = report_content(mr.line)
    review = await mr.add_review(status="closed", report_status="final", generated_report=report)
    saved = await mr.add_report(review, report)
    path = f"{review_path(review)}/report/versions/{saved.report_id}"
    assert (await mr.api.get(path, headers=mr.chair)).is_success
    await mr.db.execute(delete(UserProductLine).where(
        UserProductLine.user_id == mr.chair_id, UserProductLine.product_line_code == mr.line,
    ))
    await mr.db.flush()
    response = await mr.api.get(path, headers=mr.chair)
    assert response.status_code in DENIED, response.text


async def test_mr19_same_tenant_cannot_attach_another_reviews_report_version(mr):
    old = await mr.add_review(status="closed")
    current = await mr.add_review(status="closed")
    version = await mr.add_report(old, report_content(mr.line))
    native = await mr.api.get(f"{review_path(old)}/report/versions/{version.report_id}", headers=mr.chair)
    assert native.is_success, native.text
    mismatched = await mr.api.get(f"{review_path(current)}/report/versions/{version.report_id}", headers=mr.chair)
    assert mismatched.status_code in DENIED, mismatched.text


async def test_mr19_real_tenant_boundary_applies_to_report_and_close(mr_tenants):
    (inside, current), (outside, own) = mr_tenants
    for actor, review in ((inside, current), (outside, own)):
        response = await actor.api.get(f"{review_path(review)}/outputs", headers=actor.chair)
        assert response.is_success, response.text
    for endpoint in ("outputs", "report/versions"):
        response = await outside.api.get(f"{review_path(current)}/{endpoint}", headers=outside.chair)
        assert response.status_code in DENIED, response.text
    response = await outside.api.post(f"{review_path(current)}/close", headers=outside.chair, json={"report_version": 1})
    assert response.status_code in DENIED, response.text
