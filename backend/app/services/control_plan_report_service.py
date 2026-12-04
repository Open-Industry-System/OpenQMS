from dataclasses import dataclass
from html import escape
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.control_plan import ControlPlan
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.services.version_service import get_latest_approved_cp_version

_PHASES = {"sample": "样件", "trial": "试生产", "production": "量产"}
_STATUSES = {"draft": "草稿", "review": "待评审", "approved": "已批准"}
_COLUMNS = (
    ("工序", "step_no"),
    ("过程名称", "process_name"),
    ("设备 / 工装", "equipment"),
    ("特性编号", "characteristic_no"),
    ("产品特性", "product_characteristic"),
    ("过程特性", "process_characteristic"),
    ("分类", "special_class"),
    ("规格", "specification_tolerance"),
    ("评价方法", "evaluation_method"),
    ("样本量", "sample_size"),
    ("频率", "sample_frequency"),
    ("控制方法", "control_method"),
    ("反应计划", "reaction_plan"),
)


@dataclass(frozen=True)
class ControlPlanReport:
    filename: str
    content: str
    product_line_code: str | None


def _text(value: object) -> str:
    return escape(" ".join(str(value).splitlines()), quote=False).replace("|", "&#124;") if value is not None else ""


def _version_label(major: int, minor: int = 0) -> str:
    return f"V{major}.{minor}" if minor else f"V{major}"


async def _pfmea_label(
    db: AsyncSession,
    factory_id: UUID,
    product_line_code: str | None,
    fmea_id: UUID | str | None,
    version_id: UUID | None,
    *,
    use_latest_approved: bool,
) -> str:
    if not fmea_id:
        return "未关联"
    document_filter = (
        FMEADocument.fmea_id == UUID(str(fmea_id)),
        FMEADocument.factory_id == factory_id,
        FMEADocument.product_line_code == product_line_code,
        FMEADocument.fmea_type == "PFMEA",
    )
    if version_id or use_latest_approved:
        query = (
            select(FMEADocument.document_no, FMEAVersion.major_no, FMEAVersion.minor_no)
            .join(FMEAVersion, FMEAVersion.fmea_id == FMEADocument.fmea_id)
            .where(*document_filter, FMEAVersion.factory_id == factory_id, FMEAVersion.change_type == "approve")
        )
        if version_id:
            query = query.where(FMEAVersion.version_id == version_id)
        version = (await db.execute(query.order_by(FMEAVersion.major_no.desc(), FMEAVersion.minor_no.desc()).limit(1))).first()
        if version:
            return f"{version.document_no} {_version_label(version.major_no, version.minor_no)}"
    document_no = await db.scalar(select(FMEADocument.document_no).where(*document_filter))
    return f"{document_no}（版本未记录）" if document_no else "来源不可用"


async def load_control_plan_report(
    db: AsyncSession, cp: ControlPlan, *, published: bool,
) -> ControlPlanReport:
    """Render saved draft content or the latest officially approved snapshot."""
    if published or cp.status == "approved":
        version = await get_latest_approved_cp_version(db, cp)
        if version is None:
            raise ValueError("控制计划没有可下载的批准版本。")
        header = version.header_snapshot
        items = version.items_snapshot
        label = _version_label(version.major_no, version.minor_no)
        source_version_id = version.source_fmea_version_id
        status = "approved"
    else:
        header = {
            field: getattr(cp, field)
            for field in ("document_no", "title", "part_no", "part_name", "drawing_rev", "org_factory",
                          "product_line_code", "phase", "fmea_ref_id", "contact_info", "core_group")
        }
        items = [{field: getattr(item, field) for _, field in _COLUMNS} for item in sorted(cp.items, key=lambda item: item.sort_order)]
        label = _version_label(cp.version)
        source_version_id = cp.source_fmea_version_id
        status = cp.status

    product_line = header.get("product_line_code") or cp.product_line_code
    factory = header.get("org_factory") or await db.scalar(select(Factory.name).where(Factory.id == cp.factory_id))
    source = await _pfmea_label(
        db, cp.factory_id, product_line, header.get("fmea_ref_id"), source_version_id,
        use_latest_approved=status != "approved",
    )
    state = _STATUSES.get(status, status)
    document_no = header.get("document_no") or cp.document_no
    phase = header.get("phase")
    lines = [
        f"# {_text(header.get('title') or document_no)} · 控制计划",
        "",
        f"- 编号及版本　{_text(document_no)} {label}",
        f"- 状态　{_text(state)}",
        f"- 工厂　{_text(factory)}",
        f"- 产品线　{_text(product_line)}",
        f"- 阶段　{_text(_PHASES.get(phase, phase))}",
        f"- 产品　{_text(header.get('part_no'))} {_text(header.get('part_name'))}，图纸 {_text(header.get('drawing_rev'))}",
        f"- 风险来源　{_text(source)}",
    ]
    for name, field in (("联系人", "contact_info"), ("核心小组", "core_group")):
        if header.get(field):
            lines.append(f"- {name}　{_text(header[field])}")

    lines.extend(("", "## 控制明细", "", "| " + " | ".join(name for name, _ in _COLUMNS) + " |",
                  "|" + "---|" * len(_COLUMNS)))
    lines.extend("| " + " | ".join(_text(item.get(field)) for _, field in _COLUMNS) + " |" for item in items)
    return ControlPlanReport(f"{document_no}-{label}-{state}.md", "\n".join(lines) + "\n", product_line)
