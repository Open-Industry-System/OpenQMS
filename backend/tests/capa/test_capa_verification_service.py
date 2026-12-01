import uuid
import pytest
from sqlalchemy import select
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaAIAdoption, CapaRootCauseVerification
from app.schemas.capa_verification import AdoptRequest, VerificationCreate, VerificationUpdate
from app.services.capa_verification_service import (
    adopt_recommendation, create_verification, list_verifications, update_verification,
)

pytestmark = pytest.mark.requires_db


async def _make_capa(db, factory_id, user_id, doc_no="8D-ADOPT-001", d4=None):
    capa = CAPAEightD(
        report_id=uuid.uuid4(), document_no=doc_no, title="t",
        product_line_code="DC-DC-100", factory_id=factory_id,
        created_by=user_id, d4_root_cause=d4, status="D4_ROOT_CAUSE",
    )
    db.add(capa); await db.flush()
    return capa


@pytest.mark.asyncio
async def test_adopt_appends_to_existing_d4(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d4="Existing root cause A")
    req = AdoptRequest(d_step="d4", adopted_text="New root cause B", source="fmea_graph",
                       item_ref={"failure_cause_node_id": "c1"})
    adoption, new_value = await adopt_recommendation(db, capa, req, admin_user)
    assert new_value == "Existing root cause A\nNew root cause B"
    await db.refresh(capa)
    assert capa.d4_root_cause == "Existing root cause A\nNew root cause B"
    rows = (await db.execute(select(CapaAIAdoption).where(CapaAIAdoption.capa_id == capa.report_id))).scalars().all()
    assert len(rows) == 1
    assert rows[0].adopted_text == "New root cause B"
    assert rows[0].source == "fmea_graph"
    assert rows[0].stage_index is None
    audits = (await db.execute(select(AuditLog).where(
        AuditLog.record_id == capa.report_id, AuditLog.action == "ADOPT_RECOMMENDATION"))).scalars().all()
    assert len(audits) == 1
    assert audits[0].changed_fields["source"] == "fmea_graph"


@pytest.mark.asyncio
async def test_adopt_writes_to_empty_field(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d4=None)
    req = AdoptRequest(d_step="d4", adopted_text="Root cause B", source="rule")
    _, new_value = await adopt_recommendation(db, capa, req, admin_user)
    assert new_value == "Root cause B"
    await db.refresh(capa)
    assert capa.d4_root_cause == "Root cause B"


@pytest.mark.asyncio
async def test_adopt_d5_appends_to_d5_correction(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d4="rc")
    capa.d5_correction = "Action A"; capa.status = "D5_CORRECTION"; await db.flush()
    req = AdoptRequest(d_step="d5", adopted_text="Action B", source="historical_capa")
    _, new_value = await adopt_recommendation(db, capa, req, admin_user)
    assert new_value == "Action A\nAction B"


@pytest.mark.asyncio
async def test_adopt_idempotent_same_payload_no_duplicate(db, default_factory, admin_user):
    # double click/retry of the same recommendation: the second returns the existing adoption, no repeated d-step text, no new row, no new audit
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d4="rc")
    req = AdoptRequest(d_step="d4", adopted_text="Root cause B", source="fmea_graph",
                       item_ref={"failure_cause_node_id": "c1", "fmea_id": "f1"})
    first, v1 = await adopt_recommendation(db, capa, req, admin_user)
    second, v2 = await adopt_recommendation(db, capa, req, admin_user)
    assert second.adoption_id == first.adoption_id   # idempotent, returns the existing
    assert v2 == v1                                   # field value not doubled
    await db.refresh(capa)
    assert capa.d4_root_cause == "rc\nRoot cause B"           # appended only once
    rows = (await db.execute(select(CapaAIAdoption).where(CapaAIAdoption.capa_id == capa.report_id))).scalars().all()
    assert len(rows) == 1                              # only 1 adoption
    audits = (await db.execute(select(AuditLog).where(
        AuditLog.record_id == capa.report_id, AuditLog.action == "ADOPT_RECOMMENDATION"))).scalars().all()
    assert len(audits) == 1                            # only 1 audit


@pytest.mark.asyncio
async def test_adopt_idempotent_with_omitted_item_ref(db, default_factory, admin_user):
    # item_ref omitted (None): repeated adoption must return the existing one idempotently, no IntegrityError/500
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d4="rc")
    req = AdoptRequest(d_step="d4", adopted_text="Root cause B", source="rule")  # item_ref defaults None
    first, _ = await adopt_recommendation(db, capa, req, admin_user)
    second, _ = await adopt_recommendation(db, capa, req, admin_user)
    assert second.adoption_id == first.adoption_id


@pytest.mark.asyncio
async def test_adopt_different_item_ref_not_deduped(db, default_factory, admin_user):
    # different item_refs (different recommendations) each get a row and are not swallowed by the idempotent dedupe
    capa = await _make_capa(db, default_factory.id, admin_user.user_id, d4=None)
    req1 = AdoptRequest(d_step="d4", adopted_text="Root cause B", source="fmea_graph",
                         item_ref={"failure_cause_node_id": "c1", "fmea_id": "f1"})
    req2 = AdoptRequest(d_step="d4", adopted_text="Root cause B", source="fmea_graph",
                         item_ref={"failure_cause_node_id": "c2", "fmea_id": "f1"})
    await adopt_recommendation(db, capa, req1, admin_user)
    await adopt_recommendation(db, capa, req2, admin_user)
    rows = (await db.execute(select(CapaAIAdoption).where(CapaAIAdoption.capa_id == capa.report_id))).scalars().all()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_create_verification_passed_sets_verifier(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    req = VerificationCreate(root_cause_text="rc", method="measurement", result="r", conclusion="passed")
    rec = await create_verification(db, capa, req, admin_user)
    assert rec.is_verified is True
    assert rec.verified_by == admin_user.user_id
    assert rec.verified_at is not None


@pytest.mark.asyncio
async def test_create_verification_not_verified_no_verifier(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    req = VerificationCreate(root_cause_text="rc", conclusion="pending")
    rec = await create_verification(db, capa, req, admin_user)
    assert rec.is_verified is False
    assert rec.verified_by is None
    assert rec.verified_at is None


@pytest.mark.asyncio
async def test_update_flip_false_to_true_sets_verifier(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    rec = await create_verification(db, capa, VerificationCreate(root_cause_text="rc", method="measurement"), admin_user)
    assert rec.verified_by is None
    updated = await update_verification(db, capa, rec.verification_id,
                                        VerificationUpdate(conclusion="passed"), admin_user)
    assert updated.is_verified is True
    assert updated.verified_by == admin_user.user_id
    assert updated.verified_at is not None


@pytest.mark.asyncio
async def test_update_flip_true_to_false_clears_verifier(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    rec = await create_verification(db, capa, VerificationCreate(root_cause_text="rc", method="measurement", conclusion="passed"), admin_user)
    updated = await update_verification(db, capa, rec.verification_id,
                                        VerificationUpdate(conclusion="pending"), admin_user)
    assert updated.is_verified is False
    assert updated.verified_by is None
    assert updated.verified_at is None


@pytest.mark.asyncio
async def test_update_explicit_null_clears_method_and_result(db, default_factory, admin_user):
    # PATCH {method: null, result: null} must clear, not be skipped as omitted
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    rec = await create_verification(db, capa, VerificationCreate(
        root_cause_text="rc", method="measurement", result="Out of tolerance"), admin_user)
    updated = await update_verification(db, capa, rec.verification_id,
                                        VerificationUpdate(method=None, result=None), admin_user)
    assert updated.method is None
    assert updated.result is None


@pytest.mark.asyncio
async def test_update_omitted_fields_preserved(db, default_factory, admin_user):
    # PATCH only changes method; the omitted result keeps its value
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    rec = await create_verification(db, capa, VerificationCreate(
        root_cause_text="rc", method="measurement", result="Out of tolerance"), admin_user)
    updated = await update_verification(db, capa, rec.verification_id,
                                        VerificationUpdate(method="observation"), admin_user)
    assert updated.method == "observation"
    assert updated.result == "Out of tolerance"


@pytest.mark.asyncio
async def test_update_null_evidence_clears_to_empty_not_integrity_error(db, default_factory, admin_user):
    # column NOT NULL: PATCH {evidence_attachments: null} must clear to [] instead of IntegrityError/500
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    rec = await create_verification(db, capa, VerificationCreate(
        root_cause_text="rc",
        evidence_attachments=[{"filename": "a.jpg", "size": 10}]), admin_user)
    updated = await update_verification(db, capa, rec.verification_id,
                                        VerificationUpdate(evidence_attachments=None), admin_user)
    assert updated.evidence_attachments == []


@pytest.mark.asyncio
async def test_update_other_capa_record_returns_404_lookup(db, default_factory, admin_user):
    capa_a = await _make_capa(db, default_factory.id, admin_user.user_id, doc_no="8D-A")
    capa_b = await _make_capa(db, default_factory.id, admin_user.user_id, doc_no="8D-B")
    rec_b = await create_verification(db, capa_b, VerificationCreate(root_cause_text="b"), admin_user)
    # use capa_a's context to change capa_b's record → LookupError
    with pytest.raises(LookupError):
        await update_verification(db, capa_a, rec_b.verification_id,
                                  VerificationUpdate(conclusion="passed"), admin_user)


@pytest.mark.asyncio
async def test_list_verifications_desc_by_created(db, default_factory, admin_user):
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    await create_verification(db, capa, VerificationCreate(root_cause_text="first"), admin_user)
    await create_verification(db, capa, VerificationCreate(root_cause_text="second"), admin_user)
    items = await list_verifications(db, capa)
    assert [i.root_cause_text for i in items] == ["second", "first"]


def test_verification_create_rejects_empty_root_cause_text():
    # prevents the D4 gate from being bypassed by empty records: a blank root_cause_text must be rejected by the schema
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        VerificationCreate(root_cause_text="")
    with pytest.raises(ValidationError):
        VerificationCreate(root_cause_text="   ")
    # non-empty (visible characters) must pass
    VerificationCreate(root_cause_text="Bolt dimension out of tolerance")




@pytest.mark.asyncio
async def test_create_verification_rejects_verified_with_whitespace_only_details(db, default_factory, admin_user):
    # result a whitespace-only result is no verification detail either -> rejected (prevents bypass)
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    with pytest.raises(ValueError, match="method|result|evidence"):
        await create_verification(db, capa, VerificationCreate(
            root_cause_text="rc", result="  ", conclusion="passed"), admin_user)


@pytest.mark.asyncio
async def test_update_verification_rejects_flip_to_verified_without_details(db, default_factory, admin_user):
    # flipping to passed without method/result/evidence -> rejected
    capa = await _make_capa(db, default_factory.id, admin_user.user_id)
    rec = await create_verification(db, capa, VerificationCreate(root_cause_text="rc", conclusion="pending"), admin_user)
    with pytest.raises(ValueError, match="method|result|evidence"):
        await update_verification(db, capa, rec.verification_id,
                                  VerificationUpdate(conclusion="passed"), admin_user)
