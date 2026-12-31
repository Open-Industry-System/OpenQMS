"""Read-only lot investigation for the page assistant, independent of managed tasks."""
import hashlib
import json
import re
import time
from dataclasses import dataclass
from uuid import UUID

from jose import JWTError, jwt
from sqlalchemy import and_, func, select
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.models.capa import CAPAEightD
from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.schemas.agent import AssistantReply, LotChoice, LotInvestigation
from app.schemas.search import QASource
from app.services.agent import assistant_lot_evidence as evidence
from app.services.agent_runtime import task_service
from app.services.agent_runtime.control_authority_fence import ControlFenceBusy, lock_employee_acl
from app.services.capa_current_access import current_module_access
from app.services.iqc_inspection_service import readable_capa
from app.services.production_trace import trace_lot

_CODE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*")
_QUOTED = re.compile(r"(?:批号|批次|检验单号|lot)\s*[:：]?\s*[「“\"]([^」”\"]{1,50})[」”\"]", re.I)
_HINT = re.compile(r"批次|批号|来料|检验单|供应商历史|IQC|lot\b", re.I)
_AUDIENCE = "assistant-lot"
_TTL = 300


@dataclass(frozen=True)
class Lookup:
    codes: tuple[str, ...]
    choice: UUID | None = None

    def model_question(self, question: str) -> str:
        if not self.codes:
            return "请核对指定批次。"
        question = _QUOTED.sub("指定编号", question)
        return _CODE.sub(lambda match: "指定编号" if match[0] in self.codes else match[0], question)


def identify(question):
    # Use employee-provided whole tokens only. Never perform substring/LIKE matching.
    codes = _QUOTED.findall(question)
    for match in _CODE.finditer(_QUOTED.sub(" ", question) if codes else question):
        word = match[0]
        if len(word) > 50:
            continue
        if (word.upper().startswith("IQC-")
                or (any(c.isdigit() for c in word) and not word.isdigit() and word.upper() != "8D")
                or re.search(r"(?:批号|批次|lot)\s*[:：]?\s*$", match.string[:match.start()], re.I)
                or re.match(r"\s*(?:批次|批号)", match.string[match.end():])):
            codes.append(word)
    codes = tuple(dict.fromkeys(codes))
    if not codes or not (_HINT.search(question) or any(re.fullmatch(r"[Ll]\d{2,}", code) for code in codes)):
        return None
    return Lookup(codes) if len(codes) <= 8 else Lookup(())


class LotRead:
    def __init__(self, db, levels, lock, actor_id):
        self.db = db
        self.levels = levels
        self.lock = lock
        self.actor_id = actor_id
        self._readable_reports = {}
        self.sources = []
        self.digest = hashlib.sha256()
        self.limited = False

    def allowed(self, module):
        return self.levels.get(module, 0) >= PermissionLevel.VIEW

    async def can_reference(self, report_id):
        if report_id not in self._readable_reports:
            visible = await readable_capa(self.db, self.actor_id, report_id)
            self._readable_reports[report_id] = visible
            self.digest.update(report_id.bytes + bytes([visible]))
        return self._readable_reports[report_id]

    async def rows(self, query, limit):
        # Re-read exactly the projected fields for delivery and for later checks.
        if self.lock:
            query = query.with_for_update(read=True, nowait=True)
        rows = (await self.db.execute(query.limit(limit + 1))).all()
        for row in rows:
            self.digest.update(json.dumps(tuple(row), default=str, sort_keys=True, ensure_ascii=False).encode())
        self.digest.update(b"\n")
        if len(rows) > limit:
            self.limited = True
        return rows[:limit]

    def add(self, kind, key, number, updated, text):
        self.sources.append(QASource(
            entity_type=kind, entity_id=key, document_no=number, relevance_score=1,
            chunk_text=f"{text}\n更新于 {updated.astimezone(evidence.FACTORY_ZONE).isoformat(timespec='seconds')}",
        ))


async def _production(read, scope, row, panel):
    """Admit only a verified receipt for this inspection, never a lot-number coincidence."""
    if not read.allowed(Module.ERP) or not read.allowed(Module.SUPPLIER):
        return
    if not row.purchase_id:
        panel.unknown.append("尚未核实这张检验单对应的采购收货记录。")
        return
    try:
        trace = await trace_lot(read.db, scope, row.lot_no, product_line_code=row.product_line_code,
                                purchase_id=UUID(row.purchase_id))
    except ValueError:
        panel.unknown.append("无法完整核对投入记录，请在批次追溯页复核。")
        return
    for group in trace.groups:
        if (group.factory_id != row.factory_id or group.material_code != row.part_no
                or not any(f.kind == "inspection" and f.source_id == row.inspection_id for f in group.facts)):
            continue
        group.facts = [f for f in group.facts if f.kind != "inspection" or f.source_id == row.inspection_id]
        panel.production = trace
        read.digest.update(trace.model_dump_json().encode())
        if group.gaps or any(s.state != "current" for s in group.sync):
            panel.unknown.append("追溯链路有缺口或同步状态待核实，请查看追溯明细。")
        panel.followups.append("核对投入工单、过程不良和当时图纸")
        if group.lessons:
            panel.followups.append("查看同类结案措施和验证记录")
        return
    panel.unknown.append("尚未核实这张检验单对应的采购收货记录。")


async def _inspect(db, scope, lookup, *, lock):
    levels, factories, lines = await current_module_access(db, scope, Module.AGENT_TASK, PermissionLevel.CREATE)
    read = LotRead(db, levels, lock, scope.user.user_id)
    if not read.allowed(Module.IQC):
        raise PermissionError
    i = IqcInspection
    codes = [code.upper() for code in lookup.codes]
    query = select(
        i.inspection_id, i.inspection_no, i.lot_no, i.factory_id, i.product_line_code, i.part_no,
        i.workflow_data["receipt_source"]["erp_purchase_order_id"].astext.label("purchase_id"),
        i.part_name, i.supplier_id, i.linked_capa_id, i.sample_qty, i.defect_qty, i.status,
        i.inspection_result, i.updated_at, Factory.name.label("factory_name"), ProductLine.name.label("line_name"),
    ).join(Factory, Factory.id == i.factory_id).join(ProductLine, and_(
        ProductLine.factory_id == i.factory_id, ProductLine.code == i.product_line_code,
    )).where(
        Factory.is_active.is_(True), ProductLine.is_active.is_(True), func.btrim(i.lot_no) != "",
        (func.upper(i.lot_no).in_(codes) | func.upper(i.inspection_no).in_(codes)),
    )
    if scope.effective_factory_id is not None:
        query = query.where(i.factory_id == scope.effective_factory_id)
    for grants in (scope.factory_scope, factories):
        if grants.accessible_factory_ids is not None:
            query = query.where(i.factory_id.in_(grants.accessible_factory_ids))
    for grants in (scope.pl_scope, lines):
        if grants.mode != "ALL":
            query = query.where(i.product_line_code.in_(grants.allowed_codes or []))
    matches = await read.rows(query.order_by(i.inspection_no, i.inspection_id), 10)
    if lookup.choice:
        matches = [row for row in matches if row.inspection_id == lookup.choice]
        if not matches:
            raise PermissionError
    panel = LotInvestigation(receipt="", lot_no="")
    if not matches or read.limited:
        summary = "请提供一个准确的批号或检验单号，以便在当前范围内定位来料。"
    elif len(matches) > 1:
        summary = "找到多张匹配的检验单，请选择本次调查对象。"
        panel.choices = [LotChoice(inspection_id=row.inspection_id, label=(
            f"{row.inspection_no} · {row.lot_no} · {row.part_no or '料号待核对'} · {row.factory_name} / {row.line_name}"
        )) for row in matches]
    else:
        row = matches[0]
        panel.lot_no = row.lot_no
        panel.inspection_id = row.inspection_id
        if (row.linked_capa_id and read.allowed(Module.CAPA)
                and row.status in {"judged", "closed"} and row.inspection_result == "rejected"):
            # A similar report cited by failure_controls isn't a task target.
            c = CAPAEightD
            linked = await read.rows(select(c.report_id, c.document_no, c.updated_at).where(
                c.report_id == row.linked_capa_id, c.factory_id == row.factory_id,
                c.product_line_code == row.product_line_code,
            ), 1)
            if linked and await read.can_reference(row.linked_capa_id):
                panel.linked_report_id = linked[0].report_id
        amendment = (await evidence.latest_amendments(read, matches)).get(row.inspection_id)
        summary = f"{row.factory_name} / {row.line_name} · {evidence.inspection_text(row, amendment)}。"
        details = await evidence.measurements(read, row)
        if amendment and details:
            details.insert(0, "下列为原始实测记录，更正后的件数以更正单为准。")
        read.add("iqc", row.inspection_id, row.inspection_no, amendment.created_at if amendment else row.updated_at,
                 "\n".join([summary, row.part_name or "", *details]))
        supplier = await evidence.supplier_history(read, row)
        await evidence.failure_controls(read, row, supplier)
        panel.unknown = ["抽样结果不能代表整批。来料与现场异常的因果关系、影响数量仍需核实。"]
        if not details:
            panel.unknown.append("需补充检验项目与实测记录。")
        if read.limited:
            panel.unknown.append("部分结果超出展示范围，请回原单核对完整记录。")
        panel.checks = ["按原规格复测异常件与合格件，核对样件编号和量具。",
                        "固定工艺与工装，更换批次做对照，再单独改变工装，分别记录结果。"]
        panel.followups = ["核对实测值和规格限"]
        if supplier:
            summary += supplier + "。"
            panel.followups.append("查看供应商近 90 天同类异常")
        if any(source.entity_type in {"control_plan", "fmea"} for source in read.sources):
            panel.followups.append("核对失效原因与控制方法")
        if any(source.entity_type == "fmea" for source in read.sources):
            summary += "关联 PFMEA 中的潜在原因仅供排查，尚未验证。"
        await _production(read, scope, row, panel)
        if panel.production:
            summary += "已核对采购收货记录。" + _trace_summary(panel.production)
    reply = AssistantReply(answer=summary, sources=read.sources, investigation=panel,
                           llm_available=True, query_time_ms=0)
    return reply, read.digest.hexdigest()


def _owner(db, scope, tenant, report_id):
    binding = db.info.get("tenant_binding")
    context = [tenant, str(binding.tenant_id) if binding else "", binding.generation if binding else 0,
               str(scope.user.user_id), str(scope.effective_factory_id), str(report_id)]
    return hashlib.sha256(json.dumps(context).encode()).hexdigest()


async def investigate(db, scope, tenant, report_id, lookup, question):
    reply, digest = await _inspect(db, scope, lookup, lock=False)
    if reply.sources or reply.investigation.choices:
        reply.investigation.receipt = jwt.encode({
            "aud": _AUDIENCE, "type": "lot", "exp": int(time.time()) + _TTL,
            "owner": _owner(db, scope, tenant, report_id), "codes": list(lookup.codes),
            "choice": str(lookup.choice) if lookup.choice else None, "digest": digest,
        }, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
        if not reply.investigation.choices:
            _focus(reply, question)
    else:
        reply.investigation = None
    return reply


def _trace_summary(trace):
    lines = []
    for fact in trace.groups[0].facts:
        values = fact.fields
        if fact.kind == "order":
            labels = [str(values[key]) for key in ("order_no", "production_lot", "station_code", "equipment_code")
                      if values.get(key)]
            lines.append("投入工单 " + " · ".join(labels))
        elif fact.kind == "defect":
            count = values.get("defect_qty", "待核")
            total = values.get("total_qty", "待核")
            lines.append(f"过程记录 {values.get('defect_type') or '不良'} {count}/{total} 件")
        elif fact.kind == "drawing":
            lines.append(f"开工时图纸 {values['drawing_no']} {values['revision']}")
        elif fact.kind == "change":
            lines.append(f"后续变更 {values['change_number']}")
    if len(lines) > 6:
        lines = [*lines[:6], "其余记录见追溯明细"]
    return "".join(f"\n{line}" for line in lines)


def _focus(reply, question):
    """Summarize only cited facts. Never ask the ordinary model to process evidence."""
    primary = reply.sources[0]
    # A request in chat is never approval. Only offer the separately authorized
    # handoff on a direct, readable report relationship.
    if re.search(r"送审|提交|签发|发出|发布|确认根因|关闭报告|批准修订", question):
        reply.answer = f"{primary.document_no} · 本轮只核对了来料记录。正式提交、发出和审批请由有权人员在对应单据办理。"
        return
    if (re.search(r"起草|拟定|生成|准备|保存|写入|创建|修订", question)
            and re.search(r"草稿|SCAR|PFMEA|调查材料|待验证", question, re.I)):
        reply.answer = f"{primary.document_no} · 本轮未写入草稿。"
        if not reply.investigation.linked_report_id:
            reply.answer += "请先在检验单核对可用于取证的关联 8D。"
            return
        reply.answer += "请先核对关联 8D 的取证范围。获准的独立任务完成后，可用本次回执申请调查材料。"
        if re.search(r"SCAR", question, re.I):
            reply.answer += "在「SCAR 草稿」按拒收记录起草，核对供方和更正后的件数。"
        if re.search(r"PFMEA", question, re.I):
            reply.answer += "在「PFMEA 控制措施修订」选择工序和现行控制，预览差异与控制计划影响。"
        reply.answer += "跨模块保存须逐项人工确认。"
        return
    focus = []
    trace = reply.investigation.production
    if trace and "同类结案" in question and trace.groups[0].lessons:
        reply.answer = "历史措施仅供参考，须在本批验证。\n" + "\n".join(
            f"{item.document_no} · {item.symptom} · {item.action[:180]} · 验证 {item.verification[:180]}"
            for item in trace.groups[0].lessons)
        return
    if trace and re.search(r"投入工单|过程不良|当时图纸", question):
        reply.answer = "本检验单对应的生产追溯" + (_trace_summary(trace) or "尚无可核对的生产记录。")
        return
    if re.search(r"失效原因|控制方法|反应计划|失效链", question):
        focus = [source for source in reply.sources if source.entity_type in {"fmea", "control_plan"}]
    elif re.search(r"同类异常|供应商近|历史异常", question):
        focus = [source for source in reply.sources[1:] if source.entity_type in {"supplier", "iqc"}]
    elif re.search(r"实测|规格限|测量", question):
        focus = [primary]
    if focus:
        reply.sources = focus + [source for source in reply.sources if source not in focus]
        lines = [f"{primary.document_no} · 本次核对"]
        for source in focus:
            content = source.chunk_text.rsplit("\n更新于 ", 1)[0]
            lines.append(f"{source.document_no} · {content[:280]}" + ("…" if len(content) > 280 else ""))
        reply.answer = "\n".join(lines)


async def verify(db, scope, tenant, report_id, receipt, choice=None, *, lock=False):
    try:
        claims = jwt.decode(receipt, settings.SECRET_KEY, algorithms=[settings.ALGORITHM], audience=_AUDIENCE)
        if (claims.get("type") != "lot" or claims.get("owner") != _owner(db, scope, tenant, report_id)
                or claims["exp"] <= time.time()):
            raise PermissionError
        lookup = Lookup(tuple(claims["codes"]), UUID(claims["choice"]) if claims["choice"] else None)
    except (JWTError, ValueError, TypeError, KeyError):
        raise PermissionError from None
    try:
        if lock:
            await lock_employee_acl(db, [scope.user.user_id])
        if report_id:
            if lock:
                await db.execute(select(CAPAEightD.report_id).where(CAPAEightD.report_id == report_id)
                                 .with_for_update(read=True, nowait=True))
            await task_service.require_current_capa_view(db, scope, report_id)
        reply, digest = await _inspect(db, scope, lookup, lock=lock)
    except ControlFenceBusy:
        raise PermissionError from None
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        raise PermissionError from None
    if digest != claims["digest"] or claims["exp"] <= time.time():
        raise PermissionError
    if choice:
        if choice not in {item.inspection_id for item in reply.investigation.choices}:
            raise PermissionError
        return Lookup(lookup.codes, choice)
    return lookup
