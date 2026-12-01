import pytest
from app.services import agent_review_skill_service

pytestmark = pytest.mark.requires_db


async def test_get_by_name_fallback_to_public(db):
    """tenant A has no customization -> falls back to the public global default (seed)."""
    skill = await agent_review_skill_service.get_by_name(db, "tenant_a", "capa_ppt_review")
    assert skill is not None
    assert skill.tenant_schema == "public"
    assert skill.name == "capa_ppt_review"


async def test_get_by_name_tenant_specific_wins(db):
    """tenant customized skill wins over the public fallback."""
    await agent_review_skill_service.upsert(db, "tenant_a", "capa_ppt_review", "tenant A content", None)
    skill = await agent_review_skill_service.get_by_name(db, "tenant_a", "capa_ppt_review")
    assert skill is not None
    assert skill.tenant_schema == "tenant_a"
    assert skill.content == "tenant A content"


async def test_upsert_new_version_increments(db):
    """upsert exists -> version+1; new -> version=1."""
    s1 = await agent_review_skill_service.upsert(db, "tenant_b", "capa_ppt_review", "v1 content", None)
    assert s1.version == 1
    s2 = await agent_review_skill_service.upsert(db, "tenant_b", "capa_ppt_review", "v2 content", None)
    assert s2.version == 2
    assert s2.content == "v2 content"


async def test_get_by_name_not_found(db):
    """Non-existent skill name -> None (fallback only applies to capa_ppt_review)."""
    skill = await agent_review_skill_service.get_by_name(db, "tenant_a", "nonexistent_skill")
    assert skill is None


async def test_list_skills_returns_public_default(db):
    """Without customization list returns the public default (exactly 1 row, no duplicate)."""
    skills = await agent_review_skill_service.list_skills(db, "tenant_c")
    names = [s.name for s in skills]
    assert "capa_ppt_review" in names
    # without customization only the public row exists, no duplicate
    assert names.count("capa_ppt_review") == 1


async def test_list_skills_tenant_overrides_public_no_dup(db):
    """After tenant customization list returns only the tenant row (tenant overrides public, never two rows with the same name)."""
    await agent_review_skill_service.upsert(db, "tenant_a", "capa_ppt_review", "tenant A content", None)
    skills = await agent_review_skill_service.list_skills(db, "tenant_a")
    names = [s.name for s in skills]
    assert names.count("capa_ppt_review") == 1
    assert skills[0].tenant_schema == "tenant_a"
