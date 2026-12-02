"""CP-11: parse actual downloads and verify that release uses the approved snapshot."""

from urllib.parse import unquote

import pytest
from sqlalchemy import update

from app.models.control_plan import ControlPlanItem
from app.services.version_service import create_fmea_version
from tests.control_plan.cp_contract_data import body, plan_items
from tests.control_plan.cp_report_gate import check_plan
from tests.control_plan.test_cp_sync_contract import make_fmea as make_fmea

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


def report_items():
    items = plan_items()
    items[0].update(
        control_method="到位确认",
        reaction_plan="暂停装配，通知班组长并隔离自上次合格确认以来的受影响产品，复核合格后恢复",
    )
    items[1].update(
        control_method="工装点检",
        reaction_plan="停用工装，设备人员调整，质量复核合格后恢复",
    )
    return items


async def test_cp11_editor_downloads_a_separate_draft_file(make_plan, make_fmea, request_as, tmp_path):
    source, _ = await make_fmea()
    plan = await make_plan(items=report_items(), fmea_ref_id=source.fmea_id)
    endpoint = f"/control-plans/{plan.cp_id}/export"

    response = await request_as("engineer", "GET", endpoint)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    disposition, filename = response.headers["content-disposition"].split("filename*=UTF-8''")
    assert disposition.strip() == "attachment;"
    assert unquote(filename) == f"{plan.document_no}-V1-草稿.md"
    target = tmp_path / unquote(filename)
    target.write_bytes(response.content)
    check_plan(target.read_text(encoding="utf-8"), plan.document_no, plan.org_factory, f"{source.document_no} V1", "草稿")

    assert (await request_as("viewer", "GET", endpoint)).status_code == 403
    assert (await request_as("outsider", "GET", endpoint)).status_code in {403, 404}
    assert (await request_as("viewer", "GET", endpoint, params={"published": True})).status_code == 409


async def test_cp11_published_download_uses_approval_snapshot_and_pinned_source(db, make_plan, make_fmea, request_as):
    source, approved_source = await make_fmea(graph={"nodes": [], "edges": []})
    plan = await make_plan(items=report_items(), fmea_ref_id=source.fmea_id, source_fmea_version_id=approved_source.version_id)
    path = f"/control-plans/{plan.cp_id}"
    body(await request_as("engineer", "POST", f"{path}/submit"))
    body(await request_as("manager", "POST", f"{path}/approve"))

    await create_fmea_version(db, source, "approve", "后续 PFMEA V2", source.approved_by)
    changed = "后续记录中的调整说明"
    await db.execute(update(ControlPlanItem).where(ControlPlanItem.cp_id == plan.cp_id).values(reaction_plan=changed))
    body(await request_as("manager", "POST", f"{path}/versions", json={"change_summary": "后续手工快照"}), 201)

    response = await request_as("viewer", "GET", f"{path}/export", params={"published": True})
    assert response.status_code == 200, response.text
    check_plan(response.text, plan.document_no, plan.org_factory, f"{source.document_no} V1", "已批准")
    assert changed not in response.text
    assert f"{source.document_no} V2" not in response.text
    assert (await request_as("viewer", "GET", f"{path}/export")).content == response.content
