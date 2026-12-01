"""Review skill CRUD (admin managed, tenant isolated, falls back to the public global default)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_review_skill import AgentReviewSkill
from app.models.audit import AuditLog


async def get_by_name(db: AsyncSession, tenant_schema: str, name: str) -> AgentReviewSkill | None:
    """Look up (tenant, name) first; otherwise fall back to (public, name). Neither -> None."""
    result = await db.execute(select(AgentReviewSkill).where(
        AgentReviewSkill.tenant_schema == tenant_schema,
        AgentReviewSkill.name == name,
        AgentReviewSkill.is_active.is_(True),
    ))
    skill = result.scalar_one_or_none()
    if skill is not None:
        return skill
    # fall back to the public global default
    result = await db.execute(select(AgentReviewSkill).where(
        AgentReviewSkill.tenant_schema == "public",
        AgentReviewSkill.name == name,
        AgentReviewSkill.is_active.is_(True),
    ))
    return result.scalar_one_or_none()


async def list_skills(db: AsyncSession, tenant_schema: str) -> list[AgentReviewSkill]:
    """List the tenant's effective skills: tenant customizations override public skills of the same name (deduplicated by name, never two rows)."""
    result = await db.execute(select(AgentReviewSkill).where(
        AgentReviewSkill.tenant_schema.in_([tenant_schema, "public"]),
        AgentReviewSkill.is_active.is_(True),
    ))
    rows = list(result.scalars().all())
    # dedupe by name: tenant version wins over public version
    by_name: dict[str, AgentReviewSkill] = {}
    for r in rows:
        if r.name not in by_name or r.tenant_schema == tenant_schema:
            # tenant version overrides an existing public version
            if r.name in by_name and by_name[r.name].tenant_schema == tenant_schema:
                continue  # already the tenant version, do not override
            by_name[r.name] = r
    return list(by_name.values())


async def upsert(
    db: AsyncSession, tenant_schema: str, name: str, content: str, user_id
) -> AgentReviewSkill:
    """Update content + version+1 if it exists; otherwise create version=1."""
    result = await db.execute(select(AgentReviewSkill).where(
        AgentReviewSkill.tenant_schema == tenant_schema,
        AgentReviewSkill.name == name,
    ))
    skill = result.scalar_one_or_none()
    if skill is None:
        skill = AgentReviewSkill(
            tenant_schema=tenant_schema, name=name, content=content, version=1,
        )
        if user_id is not None:
            skill.updated_by = user_id
        db.add(skill)
    else:
        skill.content = content
        skill.version = skill.version + 1
        if user_id is not None:
            skill.updated_by = user_id
    await db.flush()
    # story §89: admin changes skill content -> SKILL_UPDATED audit event
    db.add(AuditLog(
        table_name="agent_review_skill",
        record_id=skill.skill_id,
        action="SKILL_UPDATED",
        changed_fields={"name": skill.name, "version": skill.version, "tenant_schema": tenant_schema},
        operated_by=user_id,
        tenant_schema=tenant_schema,
    ))
    return skill
