"""Authenticated group reads must aggregate only authorized factories and lines."""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from app.core.security import hash_password
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram, AuditProgramTargetFactory
from app.models.factory import Factory
from app.models.role import RoleDefinition, UserProductLine
from app.models.supplier import Supplier
from app.models.supplier_shared_profile import SupplierSharedProfile
from app.models.user import User

pytestmark = pytest.mark.requires_db


async def group_rows(wb, resource, **params):
    response = await wb.api.get(f"/api/group/{resource}", headers=wb.manager, params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
async def third_factory(wb):
    factory = Factory(code=uuid4().hex[:12], name="Outside group grant")
    wb.db.add(factory)
    await wb.db.flush()
    return factory.id


async def grant_all_lines(wb):
    # Privileged accounts require a valid non-demo password hash.
    await wb.db.execute(
        update(User).where(User.user_id == wb.manager_id).values(password_hash=hash_password(uuid4().hex))
    )
    await wb.db.execute(
        update(RoleDefinition)
        .where(RoleDefinition.id == select(User.role_id).where(User.user_id == wb.manager_id).scalar_subquery())
        .values(bypass_row_level_security=True)
    )


async def seed_shared(wb, name, entries):
    profile = SupplierSharedProfile(name=name)
    wb.db.add(profile)
    await wb.db.flush()
    for factory, line, status in entries:
        wb.db.add(Supplier(
            factory_id=factory, product_scope=line, status=status, shared_profile_id=profile.id,
            name=name, short_name=name, supplier_no=uuid4().hex, created_by=wb.manager_id,
        ))
    await wb.db.flush()


async def test_group_suppliers_scope_before_qualification_and_evaluations(wb, third_factory):
    first = (wb.factory_id, wb.line, "approved")
    second = (wb.other_factory_id, wb.other_factory_line, "approved")
    hidden = (wb.factory_id, wb.other_line_code, "rejected")
    outside = (third_factory, wb.line, "rejected")
    await seed_shared(wb, "visible", [first, second, hidden, outside, (wb.factory_id, None, "rejected")])
    await seed_shared(wb, "hidden_line", [second, hidden])
    await seed_shared(wb, "outside", [first, outside])
    await seed_shared(wb, "wrong_pair", [first, (wb.other_factory_id, wb.line, "approved")])
    await seed_shared(wb, "same_factory", [first, first])

    rows = await group_rows(wb, "suppliers")
    assert [row["name"] for row in rows] == ["visible"]
    ratings = rows[0]["factory_evaluations"]
    assert len(ratings) == 2
    assert {r["factory_id"] for r in ratings} == {str(wb.factory_id), str(wb.other_factory_id)}
    assert all(r["grade"] == "approved" for r in ratings)
    assert await group_rows(wb, "suppliers", factory_id=wb.factory_id) == []

    await grant_all_lines(wb)
    rows = await group_rows(wb, "suppliers")
    assert {row["name"]: len(row["factory_evaluations"]) for row in rows} == {
        "visible": 4, "hidden_line": 2, "wrong_pair": 2,
    }


async def seed_program(wb, targets, line=None):
    program = AuditProgram(
        program_no=uuid4().hex, program_year=2026, audit_type="internal", scope="scope", criteria="criteria",
        created_by=wb.manager_id, factory_id=wb.factory_id, product_line_code=line,
    )
    wb.db.add(program)
    await wb.db.flush()
    wb.db.add_all([AuditProgramTargetFactory(program_id=program.program_id, factory_id=fid) for fid in targets])
    await wb.db.flush()
    return program.program_id


async def add_finding(wb, program_id, factory, line, finding_factory=None):
    plan = AuditPlan(
        plan_no=uuid4().hex, program_id=program_id, audit_scope="scope", audit_criteria="criteria",
        planned_date=date(2026, 1, 1), created_by=wb.manager_id, factory_id=factory, product_line_code=line,
    )
    wb.db.add(plan)
    await wb.db.flush()
    wb.db.add(AuditFinding(
        audit_id=plan.audit_id, factory_id=finding_factory or factory, finding_type="major_nc",
        description="finding", created_by=wb.manager_id,
    ))
    await wb.db.flush()


async def test_group_audit_counts_only_matching_authorized_plans_and_findings(wb, third_factory):
    targets = [wb.factory_id, wb.other_factory_id, third_factory]
    program = await seed_program(wb, targets)
    hidden = await seed_program(wb, targets, wb.other_line_code)
    await seed_program(wb, [wb.factory_id, third_factory])
    await add_finding(wb, program, wb.factory_id, wb.line)
    await add_finding(wb, program, wb.other_factory_id, wb.other_factory_line)
    await add_finding(wb, program, wb.factory_id, wb.other_line_code)
    await add_finding(wb, program, wb.factory_id, None)
    await add_finding(wb, program, third_factory, wb.line)
    await add_finding(wb, program, wb.other_factory_id, wb.line)
    await add_finding(wb, program, wb.factory_id, wb.line, finding_factory=wb.other_factory_id)

    rows = await group_rows(wb, "audits")
    assert {r["program_id"]: r["finding_count"] for r in rows} == {str(program): 2}
    assert set(rows[0]["target_factory_ids"]) == {str(wb.factory_id), str(wb.other_factory_id)}
    assert len(rows[0]["target_factory_codes"]) == 2
    assert await group_rows(wb, "audits", factory_id=wb.factory_id) == []

    await grant_all_lines(wb)
    rows = await group_rows(wb, "audits")
    assert {r["program_id"]: r["finding_count"] for r in rows} == {str(program): 5, str(hidden): 0}


@pytest.mark.parametrize("resource", ["suppliers", "audits"])
async def test_group_reads_deny_missing_group_permission_and_empty_line_grants(wb, resource):
    await seed_shared(wb, "shared", [
        (wb.factory_id, wb.line, "approved"), (wb.other_factory_id, wb.other_factory_line, "approved"),
    ])
    await seed_program(wb, [wb.factory_id, wb.other_factory_id])
    assert (await wb.api.get(f"/api/group/{resource}", headers=wb.viewer)).status_code == 403
    assert len(await group_rows(wb, resource)) == 1
    await wb.db.execute(delete(UserProductLine).where(
        UserProductLine.user_id == wb.manager_id, UserProductLine.product_line_code == wb.other_factory_line,
    ))
    assert await group_rows(wb, resource) == []
    await wb.db.execute(delete(UserProductLine).where(UserProductLine.user_id == wb.manager_id))
    assert await group_rows(wb, resource) == []
