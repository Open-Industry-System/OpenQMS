from datetime import datetime
from html import escape
from io import BytesIO
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.models.audit import AuditLog
from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.supplier import SupplierPPAPElement, SupplierPPAPSubmission
from app.services.ppap_service import PPAP_ELEMENTS, lock_editable_submission

MAX_EVIDENCE_BYTES = 10 * 1024 * 1024
MAX_PACKAGE_BYTES = 50 * 1024 * 1024
CUSTOMER_MATERIAL_NAMES = {number: name for number, name, _ in PPAP_ELEMENTS} | {17: "零件提交保证书（PSW）"}


def _valid_filename(filename: str) -> bool:
    return (
        0 < len(filename) <= 200
        and filename.casefold() != "manifest.md"
        and not filename.endswith(".")
        and not any(char in filename for char in '/\\:|*?"<>')
        and all(char.isprintable() for char in filename)
    )


async def store_evidence(
    db: AsyncSession, element: SupplierPPAPElement, filename: str, content: bytes, user_id: UUID,
) -> SupplierPPAPElement:
    filename = filename.strip()
    if not _valid_filename(filename):
        raise ValueError("证据文件名无效")
    if not content or len(content) > MAX_EVIDENCE_BYTES:
        raise ValueError("证据文件必须非空且不超过 10 MiB")

    parent = await lock_editable_submission(db, element.submission_id)
    await db.refresh(element)
    if element.document_revision != parent.revision:
        raise ValueError("历史版本的证据已归档")
    element.evidence_filename = filename
    element.evidence_content = content
    element.evidence_revision = parent.revision
    element.status = "pending"
    element.reviewed_by = None
    element.reviewed_at = None
    db.add(AuditLog(
        table_name="supplier_ppap_elements",
        record_id=element.element_id,
        action="UPLOAD_EVIDENCE",
        changed_fields={"filename": filename, "revision": parent.revision},
        operated_by=user_id,
        factory_id=parent.factory_id,
    ))
    await db.commit()
    await db.refresh(element)
    return element


async def read_evidence(db: AsyncSession, element: SupplierPPAPElement) -> tuple[str, bytes] | None:
    result = await db.execute(select(
        SupplierPPAPElement.evidence_filename, SupplierPPAPElement.evidence_content,
    ).where(SupplierPPAPElement.element_id == element.element_id))
    entry = result.one_or_none()
    if entry and entry.evidence_filename and entry.evidence_content:
        return entry.evidence_filename, entry.evidence_content
    return None


def _render_value(value: str) -> str:
    return escape(" ".join(value.splitlines()), quote=False).replace("|", "&#124;")


def _zip_bytes(fields: dict[str, str], materials: list[tuple[str, str, str, bytes]], approved_at: datetime) -> bytes:
    manifest = ["# PPAP 对客资料清单", ""]
    manifest.extend(f"- {key}　{_render_value(value)}" for key, value in fields.items())
    manifest.extend([
        "", "## 材料清单", "",
        "| 材料 | 处理 | 来源版本 | 附件 |", "| --- | --- | --- | --- |",
    ])
    approval_date = tuple(approved_at.timetuple()[:6])
    archive = BytesIO()
    with ZipFile(archive, "w") as zipped:
        for name, version, filename, content in materials:
            manifest.append(f"| {name} | 提交 | {_render_value(version)} | {filename} |")
            zipped.writestr(ZipInfo(filename, approval_date), content, compress_type=ZIP_DEFLATED, compresslevel=1)
        zipped.writestr(ZipInfo("manifest.md", approval_date), "\n".join(manifest) + "\n", compress_type=ZIP_DEFLATED)
    return archive.getvalue()


async def build_customer_package(db: AsyncSession, ppap: SupplierPPAPSubmission, revision: int) -> bytes:
    if ppap.revision != revision:
        raise ValueError("提交版本已变更，请刷新后下载")
    if ppap.status != "approved" or ppap.approved_by is None or ppap.approved_at is None:
        raise ValueError("仅可下载已通过内部评审的资料包")
    if ppap.submission_direction != "outbound":
        raise ValueError("仅对客提交支持下载对客资料包")

    factory = await db.scalar(
        select(Factory.name).join(ProductLine, ProductLine.factory_id == Factory.id).where(
            Factory.id == ppap.factory_id, ProductLine.code == ppap.product_line_code,
        )
    )
    fields = {
        "提交编号": ppap.ppap_no,
        "提交版本": f"V{revision}",
        "客户": ppap.customer_name,
        "工厂": factory,
        "产品线": ppap.product_line_code,
        "零件号": ppap.part_no,
        "图纸版本": ppap.drawing_revision,
        "试生产批次": ppap.trial_batch_no,
        "提交等级": f"Level {ppap.submission_level}",
        "客户要求版本": ppap.customer_requirement_version,
    }
    if any(not (value or "").strip() for value in fields.values()):
        raise ValueError("资料包缺少客户、厂线、图纸版本、试生产批次或客户要求版本")
    if ppap.supplier is None or ppap.supplier.factory_id != ppap.factory_id:
        raise ValueError("资料包的供应商与工厂范围不一致")
    if any(element.required and element.disposition not in {"submit", "retain"} for element in ppap.current_elements):
        raise ValueError("请核对所有必填材料的提交或留存分类")

    elements = [element for element in ppap.current_elements if element.disposition == "submit"]
    if not any(element.element_no == 17 for element in elements):
        raise ValueError("对客资料包缺少零件提交保证书（PSW）")
    filenames = set()
    for element in elements:
        filename = element.evidence_filename or ""
        if (
            element.element_no not in CUSTOMER_MATERIAL_NAMES
            or element.status != "approved"
            or element.reviewed_by is None
            or element.reviewed_at is None
            or element.reviewed_at > ppap.approved_at
            or element.evidence_revision != revision
            or not (element.source_version or "").strip()
            or not _valid_filename(filename)
        ):
            raise ValueError(f"{element.element_name} 缺少当前版本已评审的附件或来源版本")
        if filename.casefold() in filenames:
            raise ValueError("对客资料包的附件文件名重复")
        filenames.add(filename.casefold())

    element_ids = [element.element_id for element in elements]
    matching_items = SupplierPPAPElement.element_id.in_(element_ids)
    total = await db.scalar(select(func.sum(func.octet_length(SupplierPPAPElement.evidence_content))).where(matching_items))
    if total and total > MAX_PACKAGE_BYTES:
        raise ValueError("对客资料包的附件总大小不能超过 50 MiB")
    contents = dict((await db.execute(select(
        SupplierPPAPElement.element_id, SupplierPPAPElement.evidence_content,
    ).where(matching_items))).all())
    if any(not contents.get(element_id) for element_id in element_ids):
        raise ValueError("对客资料包含缺失或空的附件")
    materials = [
        (CUSTOMER_MATERIAL_NAMES[element.element_no], element.source_version, element.evidence_filename, contents[element.element_id])
        for element in elements
    ]
    return await run_in_threadpool(_zip_bytes, fields, materials, ppap.approved_at)
