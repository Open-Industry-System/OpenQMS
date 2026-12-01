"""Fail-closed validation for structured D8 document-gate waivers."""
from __future__ import annotations

from collections import Counter
import json
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.capa_doc_gate import CapaDocgAnalysis, CapaDocgAudit, CapaDocgDecision
from app.services.version_service import (
    get_latest_cp_version,
    get_latest_fmea_version,
    lock_version_parents_in_order,
)


def _identity(doc_type, doc_id) -> tuple[str, str]:
    kind = str(doc_type or "").strip()
    try:
        canonical_id = str(uuid.UUID(str(doc_id)))
    except (TypeError, ValueError, AttributeError):
        raise ValueError(f"Invalid doc_id: {doc_id}")
    if kind not in {"control_plan", "fmea"}:
        raise ValueError(f"Unsupported document type for audit: {kind}")
    return kind, canonical_id


def item_ids_from_snapshot(items_snapshot) -> set[str]:
    """Return stable item_id values from legacy-wrapped or list snapshots."""
    if isinstance(items_snapshot, dict):
        items = items_snapshot.get("items", [])
    elif isinstance(items_snapshot, list):
        items = items_snapshot
    else:
        items = []
    return {
        str(item.get("item_id"))
        for item in items
        if isinstance(item, dict) and item.get("item_id")
    }


async def prepare_structured_waiver(
    db: AsyncSession,
    analysis: CapaDocgAnalysis,
    audit_run_id: uuid.UUID,
    raw_items: list[dict],
    *,
    lock_version_parents: bool = True,
) -> tuple[list[dict], list[dict]]:
    """Validate an exact blocked audit batch and return waiver items + C8 snapshot."""
    audits = (await db.execute(
        select(CapaDocgAudit).where(
            CapaDocgAudit.analysis_id == analysis.analysis_id,
            CapaDocgAudit.audit_run_id == audit_run_id,
        )
    )).scalars().all()
    if not audits:
        raise ValueError("Audit batch not found, please rerun the document audit")

    analysis_docs = analysis.affected_docs
    if not isinstance(analysis_docs, list) or not analysis_docs:
        raise ValueError("Impact analysis document list invalid, please regenerate")
    analysis_identities: list[tuple[str, str]] = []
    analysis_by_identity: dict[tuple[str, str], dict] = {}
    for doc in analysis_docs:
        if not isinstance(doc, dict):
            raise ValueError("Impact analysis document list invalid, please regenerate")
        identity = _identity(doc.get("doc_type"), doc.get("doc_id"))
        analysis_identities.append(identity)
        analysis_by_identity[identity] = doc
    audit_identities = [_identity(a.doc_type, a.doc_id) for a in audits]
    if (
        len(set(analysis_identities)) != len(analysis_identities)
        or len(set(audit_identities)) != len(audit_identities)
        or set(analysis_identities) != set(audit_identities)
    ):
        raise ValueError("Audit batch documents do not match the impact analysis, please rerun the audit")

    uncovered: dict[tuple[str, str, str, str], dict] = {}
    non_waivable: list[tuple[str, str]] = []
    for audit in audits:
        identity = _identity(audit.doc_type, audit.doc_id)
        coverage = audit.coverage
        if not isinstance(coverage, list):
            raise ValueError("Audit coverage details invalid, please rerun the audit")
        analysis_keypoints = analysis_by_identity[identity].get("key_points")
        if not isinstance(analysis_keypoints, list):
            raise ValueError("Impact analysis key_points invalid, please regenerate")
        if (
            len(coverage) != audit.total_count
            or audit.total_count != len(analysis_keypoints)
            or audit.covered_count
            != sum(1 for cov in coverage if isinstance(cov, dict) and cov.get("covered") is True)
        ):
            raise ValueError("Audit coverage details incomplete, please rerun the audit")
        coverage_keypoints = [cov.get("key_point") for cov in coverage if isinstance(cov, dict)]
        if (
            len(coverage_keypoints) != len(coverage)
            or any(not isinstance(kp, dict) for kp in coverage_keypoints)
            or Counter(json.dumps(kp, sort_keys=True) for kp in coverage_keypoints)
            != Counter(json.dumps(kp, sort_keys=True) for kp in analysis_keypoints)
        ):
            raise ValueError("Audit coverage key_points do not match the impact analysis, please rerun the audit")
        for cov in coverage:
            if not isinstance(cov, dict) or not isinstance(cov.get("covered"), bool):
                raise ValueError("Audit coverage details invalid, please rerun the audit")
            kp = cov.get("key_point")
            if not isinstance(kp, dict):
                raise ValueError("Audit coverage details invalid, please rerun the audit")
            if cov["covered"]:
                continue
            target_key = str(kp.get("target_key") or "").strip()
            field = str(kp.get("field") or "").strip()
            if (
                identity[0] != "control_plan"
                or kp.get("expected_action") != "modify"
                or kp.get("target_kind") != "cp_item"
                or not target_key
                or not field
            ):
                non_waivable.append(identity)
                continue
            key = (identity[0], identity[1], target_key, field)
            if key in uncovered:
                raise ValueError("Audit coverage details contain duplicate blocked_modify, please rerun the audit")
            uncovered[key] = {
                "doc_type": identity[0],
                "doc_id": identity[1],
                "target_key": target_key,
                "field": field,
            }
    if not uncovered:
        raise ValueError(
            "This batch has no waivable blocked_modify items (broken CP item_id links); "
            "pending_update/incomplete/add/delete/FMEA must fix the documents and re-audit first"
        )
    if non_waivable:
        doc_type, doc_id = non_waivable[0]
        raise ValueError(
            "Non-waivable blocking items remain (fix the documents and re-audit first): "
            f"doc_type={doc_type} doc_id={doc_id} ({len(non_waivable)} items in total)"
        )

    requested: dict[tuple[str, str, str, str], dict] = {}
    for raw in raw_items:
        if not isinstance(raw, dict):
            raise ValueError("Invalid waiver item format")
        doc_type = str(raw.get("doc_type") or "").strip()
        doc_id_s = str(raw.get("doc_id") or "").strip()
        target_key = str(raw.get("target_key") or "").strip()
        field = str(raw.get("field") or "").strip()
        if doc_type != "control_plan":
            raise ValueError("Only control_plan blocked_modify may be waived")
        if not doc_id_s or not target_key or not field:
            raise ValueError("waiver item missing doc_id/target_key/field")
        identity = _identity(doc_type, doc_id_s)
        key = (identity[0], identity[1], target_key, field)
        if key in requested:
            raise ValueError(f"Duplicate waiver item: {target_key}/{field}")
        requested[key] = {
            "doc_type": identity[0],
            "doc_id": identity[1],
            "target_key": target_key,
            "field": field,
        }

    extra = set(requested) - set(uncovered)
    if extra:
        kind, doc_id, target_key, field = next(iter(extra))
        raise ValueError(
            "keypoint not in the uncovered modify set of the blocked audit: "
            f"doc={doc_id} target_key={target_key} field={field}"
        )
    missing = set(uncovered) - set(requested)
    if missing:
        _, doc_id, target_key, field = next(iter(missing))
        raise ValueError(
            "Partial waiver rejected: uncovered blocked_modify items of the same batch are missing from items: "
            f"doc_id={doc_id} target_key={target_key} field={field} "
            f"({len(missing)} in total)"
        )

    # Shared serialization with production version writers. Acquire every parent
    # in deterministic order before any live latest read, then hold through the
    # caller's decision insert + commit.
    if lock_version_parents:
        await lock_version_parents_in_order(db, audit_identities)

    live_by_identity = {}
    c8_snapshot: list[dict] = []
    for audit in audits:
        doc_type, doc_id = _identity(audit.doc_type, audit.doc_id)
        live = (
            await get_latest_cp_version(db, uuid.UUID(doc_id))
            if doc_type == "control_plan"
            else await get_latest_fmea_version(db, uuid.UUID(doc_id))
        )
        version_after = audit.version_after
        if (
            live is None
            or not isinstance(version_after, dict)
            or str(live.version_id) != str(version_after.get("version_id") or "")
            or live.sha256_hash != version_after.get("sha256")
        ):
            raise ValueError("Document changed after audit, please rerun the audit")
        live_by_identity[(doc_type, doc_id)] = live
        c8_snapshot.append({
            "doc_type": doc_type,
            "doc_id": doc_id,
            "version_after_id": str(version_after["version_id"]),
            "sha256": version_after["sha256"],
        })

    enriched: list[dict] = []
    for key in requested:
        doc_type, doc_id, target_key, field = key
        live = live_by_identity[(doc_type, doc_id)]
        if target_key in item_ids_from_snapshot(live.items_snapshot):
            raise ValueError(
                f"target_key={target_key} already exists in the latest version and is not a broken blocked_modify link; "
                "please re-audit or fix the CP"
            )
        enriched.append({
            **requested[key],
            "latest_version_id": str(live.version_id),
            "latest_sha256": live.sha256_hash,
            "audit_run_id": str(audit_run_id),
        })
    return enriched, c8_snapshot


def _exact_json_rows(value, *, label: str) -> Counter:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} invalid")
    if any(not isinstance(row, dict) for row in value):
        raise ValueError(f"{label} invalid")
    encoded = [json.dumps(row, sort_keys=True) for row in value]
    if len(set(encoded)) != len(encoded):
        raise ValueError(f"{label} invalid: duplicate entries")
    return Counter(encoded)


async def validate_persisted_waiver(
    db: AsyncSession,
    analysis: CapaDocgAnalysis,
    decision: CapaDocgDecision,
    *,
    lock_version_parents: bool = True,
) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Strictly re-derive a waiver; caller guarantees ``decision`` is latest.

    Runtime callers hold the analysis row lock and retain parent locking. Read-only
    scanners pass ``lock_version_parents=False`` after selecting latest revisions.
    """
    if decision.analysis_id != analysis.analysis_id or decision.decision != "passed":
        raise ValueError("waiver_items invalid: not the latest passed decision")
    if not isinstance(decision.waiver_reason, str) or not decision.waiver_reason.strip():
        raise ValueError("waiver_items invalid: waiver_reason/items must both be present")
    if not isinstance(decision.waiver_items, list) or not decision.waiver_items:
        raise ValueError("waiver_items invalid: waiver_reason/items must both be present")
    if decision.audit_run_id is None:
        raise ValueError("waiver_items invalid: audit_run_id missing")

    decision_run_id = str(decision.audit_run_id)
    required = {
        "doc_type", "doc_id", "target_key", "field",
        "latest_version_id", "latest_sha256", "audit_run_id",
    }
    for item in decision.waiver_items:
        if not isinstance(item, dict) or set(item) != required:
            raise ValueError("waiver_items invalid: fields incomplete or extra fields present")
        if item.get("doc_type") != "control_plan":
            raise ValueError("waiver_items invalid: doc_type")
        try:
            uuid.UUID(str(item.get("doc_id")))
            uuid.UUID(str(item.get("latest_version_id")))
            item_run_id = str(uuid.UUID(str(item.get("audit_run_id"))))
        except (TypeError, ValueError, AttributeError):
            raise ValueError("waiver_items invalid: UUID")
        if item_run_id != decision_run_id:
            raise ValueError("waiver_items invalid: audit_run_id mismatch")
        if not all(
            isinstance(item.get(key), str) and item[key].strip()
            for key in ("target_key", "field", "latest_sha256")
        ):
            raise ValueError("waiver_items invalid: empty field")

    persisted_items = _exact_json_rows(decision.waiver_items, label="waiver_items")
    try:
        derived_items, derived_snapshot = await prepare_structured_waiver(
            db, analysis, decision.audit_run_id, decision.waiver_items,
            lock_version_parents=lock_version_parents,
        )
    except ValueError as exc:
        raise ValueError(f"Waiver audit incomplete: {exc}") from exc

    if persisted_items != _exact_json_rows(derived_items, label="waiver_items"):
        raise ValueError("waiver_items invalid: inconsistent with audit/live derivation")
    persisted_snapshot = _exact_json_rows(
        decision.version_snapshot, label="waiver version_snapshot"
    )
    if persisted_snapshot != _exact_json_rows(
        derived_snapshot, label="waiver version_snapshot"
    ):
        raise ValueError("Waiver audit incomplete: version_snapshot inconsistent")
    return {
        (item["doc_id"], item["target_key"], item["field"]): (
            item["latest_version_id"], item["latest_sha256"]
        )
        for item in derived_items
    }
