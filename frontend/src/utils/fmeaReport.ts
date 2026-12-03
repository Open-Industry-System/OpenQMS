import type { FMEADocument, GraphData, GraphEdge, GraphNode } from "../types";
import { calculateAP, calculateRevisedAP, hasFmeaActionVerification } from "./fmea";
import { buildRows, getPfmeaRowSeverity, getRowEffectNodes, getRowSeverity, pfmeaEffectAudiences } from "./fmeaTable";
import { orderStructureNodes } from "./wizardStructureOrder";

const structureLabels: Record<string, string> = {
  System: "上一级",
  Subsystem: "关注要素",
  Component: "下一级",
  Interface: "接口",
  DesignParameter: "设计参数",
};

const statusLabels: Record<string, string> = {
  draft: "草稿",
  in_review: "评审中",
  approved: "已批准",
  rework: "返工中",
  archived: "已归档",
};

const workElementLabels: Record<string, string> = { Man: "人员", Machine: "设备", Material: "材料", Environment: "环境" };
const effectLabels = { plant: "本厂", customer: "发运至工厂", user: "终端用户" };
const assessmentLabels = { assessed: "已评估", pending_verification: "待核实", no_impact: "无影响", not_applicable: "不适用" };

interface ReportLocation {
  factory?: string;
  productLine?: string;
}

function markdown(value?: string): string {
  return value?.replace(/[\r\n]+/g, " ").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/\|/g, "&#124;").replace(/[\\`*_#[\]]/g, "\\$&").trim() || "—";
}

function ratingRow(stage: string, s: number, o: number, d: number): string {
  const ap = calculateAP(s, o, d);
  return `| ${stage} | ${s || "—"} | ${o || "—"} | ${d || "—"} | ${ap || "—"} | ${ap ? s * o * d : "—"} | 待定 |`;
}

function actionLine(action: GraphNode, verified: boolean): string {
  const result = [
    action.name && `措施 ${markdown(action.name)}`,
    action.responsible && `负责人 ${markdown(action.responsible)}`,
    action.due_date && `目标日期 ${markdown(action.due_date)}`,
    action.completion_date && `实际完成日期 ${markdown(action.completion_date)}`,
    action.action_taken && `实施内容 ${markdown(action.action_taken)}`,
    action.verification_evidence && `验证记录 ${markdown(action.verification_evidence)}`,
  ].filter(Boolean);
  const status = verified ? "已验证" : action.status === "not_executed" ? "不执行" : "待验证";
  return `- **措施与证据（${status}）**　${result.join("。") || "—"}`;
}

function linkedNodes(nodeMap: Map<string, GraphNode>, edges: GraphEdge[], id: string, relation: string): GraphNode[] {
  return edges.filter(edge => edge.type === relation && edge.source === id)
    .map(edge => nodeMap.get(edge.target))
    .filter((node): node is GraphNode => Boolean(node));
}

function describeFunctions(functions: GraphNode[], requirement?: string): string {
  return [requirement, ...functions.flatMap(node => [node.name, node.requirement])]
    .filter(Boolean).map(markdown).join("；") || "—";
}

function designStructure(nodes: GraphNode[], edges: GraphEdge[], nodeMap: Map<string, GraphNode>): string[] {
  const lines = [
    "## 产品结构与功能",
    "",
    "| 层级 | 产品要素 | 功能与要求 |",
    "|---|---|---|",
  ];
  const structure = orderStructureNodes(
    nodes.filter(node => Object.prototype.hasOwnProperty.call(structureLabels, node.type)), edges,
  );
  const structureRow = (element: GraphNode) => {
    const description = describeFunctions(linkedNodes(nodeMap, edges, element.id, "HAS_FUNCTION"), element.requirement);
    return `| ${structureLabels[element.type]} | ${markdown(element.name)} | ${description} |`;
  };
  const isDetail = (element: GraphNode) => element.type === "Interface" || element.type === "DesignParameter";
  lines.push(...structure.filter(node => !isDetail(node)).map(structureRow));
  const details = structure.filter(isDetail);
  if (details.length) lines.push("", "| 类型 | 项目 | 要求 |", "|---|---|---|", ...details.map(structureRow));
  return lines;
}

function processStructure(nodes: GraphNode[], edges: GraphEdge[], nodeMap: Map<string, GraphNode>): string[] {
  const structure = orderStructureNodes(nodes.filter(node => ["ProcessItem", "ProcessStep", "ProcessWorkElement"].includes(node.type)), edges);
  const items = structure.filter(node => node.type === "ProcessItem");
  const steps = structure.filter(node => node.type === "ProcessStep");
  const lines = [
    "## 过程结构与功能",
    "",
    ...items.map(item => `- **过程项目**　${markdown(item.name)} · ${describeFunctions(linkedNodes(nodeMap, edges, item.id, "HAS_FUNCTION"))}`),
    "",
    "| 工序 | 名称 | 功能要求 |",
    "|---|---|---|",
  ];
  for (const step of steps) {
    const description = describeFunctions(linkedNodes(nodeMap, edges, step.id, "HAS_FUNCTION"), step.requirement);
    lines.push(`| ${markdown(step.process_number)} | ${markdown(step.name)} | ${description} |`);
  }
  for (const step of steps) {
    const functions = linkedNodes(nodeMap, edges, step.id, "HAS_FUNCTION");
    const elements = linkedNodes(nodeMap, edges, step.id, "HAS_WORK_ELEMENT");
    lines.push("", `**${markdown(step.process_number)} ${markdown(step.name)}**`, "");
    for (const fn of functions.filter(fn => fn.classification || fn.specification)) {
      const category = fn.classification ? `（${markdown(fn.classification)}）` : "";
      lines.push(`- **产品特性**　${markdown(fn.name)}${category} · ${markdown(fn.specification)}`);
    }
    for (const element of elements) {
      const category = workElementLabels[element.classification ?? ""] ?? markdown(element.classification);
      lines.push(`- **${category}**　${markdown(element.name)}`);
      for (const fn of linkedNodes(nodeMap, edges, element.id, "HAS_FUNCTION")) {
        lines.push(`  - **过程特性**　${describeFunctions([fn])} · ${markdown(fn.specification)}`);
      }
    }
  }
  return lines;
}

export function buildFmeaReport(document: FMEADocument, graph: GraphData, location: ReportLocation = {}): string {
  const { nodes, edges, wizardScope, result } = graph;
  const nodeMap = new Map(nodes.map(node => [node.id, node]));
  const processFmea = document.fmea_type === "PFMEA";
  const lines = [
    `# ${markdown(document.title)} · ${processFmea ? "过程" : "设计"}失效模式及影响分析`,
    "",
    `**文件编号**　${markdown(document.document_no)}　　**修订**　V${document.version}（${statusLabels[document.status] ?? markdown(document.status)}）`,
    "",
    ...(location.factory ? [`**工厂**　${markdown(location.factory)}`] : []),
    `**产品线**　${markdown(location.productLine || document.product_line_code)}`,
    `**分析范围**　${markdown(wizardScope?.scope)}`,
    `**分析目的**　${markdown(wizardScope?.purpose)}`,
    `**团队**　${markdown(wizardScope?.team)}`,
    "",
    ...(processFmea ? processStructure(nodes, edges, nodeMap) : designStructure(nodes, edges, nodeMap)),
  ];

  const controlNames = (ids: string[]) => ids.map(id => {
    const control = nodeMap.get(id);
    const processNumber = control?.process_step_id ? nodeMap.get(control.process_step_id)?.process_number : undefined;
    const label = markdown(control?.name);
    return processNumber && !control?.name?.startsWith(processNumber) ? `${markdown(processNumber)} ${label}` : label;
  }).join("；") || "—";
  const firstAnalyzedFunctionIds = processFmea
    ? [...new Set(edges.filter(edge => edge.type === "HAS_FAILURE_MODE").map(edge => edge.source))]
    : undefined;
  const residualPriorities: string[] = [];
  const handoffs = new Map<string, string>();
  buildRows(nodes, edges, firstAnalyzedFunctionIds).forEach((row, index) => {
    const fn = nodeMap.get(row.functionNodeId);
    const mode = nodeMap.get(row.failureModeNodeId);
    const cause = row.failureCauseNodeId ? nodeMap.get(row.failureCauseNodeId) : undefined;
    const structureId = edges.find(edge => edge.type === "HAS_FUNCTION" && edge.target === row.functionNodeId)?.source
      ?? row.functionNodeId;
    const focus = nodeMap.get(structureId);
    const detection = nodeMap.get(row.detectionControlIds[0]);
    const s = processFmea ? getPfmeaRowSeverity(row, nodeMap) : getRowSeverity(row, nodeMap);
    const o = cause?.occurrence ?? 0;
    const d = detection?.detection ?? 0;
    const chain = index < 26 ? String.fromCharCode(65 + index) : String(index + 1);
    const actions = row.recommendedActionIds.map(id => nodeMap.get(id))
      .filter((node): node is GraphNode => Boolean(node));
    const verifiedActions = new Set(actions.filter(action =>
      action.status === "completed" && hasFmeaActionVerification(s, action),
    ));
    const effects = getRowEffectNodes(row, nodeMap);
    const workElement = cause?.work_element_id ? nodeMap.get(cause.work_element_id) : undefined;
    const causeLocation = workElement
      ? `${workElementLabels[workElement.classification ?? ""] ?? markdown(workElement.classification)} · ${markdown(workElement.name)} · `
      : "";
    const focusDescription = processFmea
      ? `${markdown(focus?.process_number)} ${markdown(focus?.name)}`
      : markdown(focus?.name);
    lines.push(
      "",
      `## 链 ${chain} · ${markdown(cause?.name ?? mode?.name)}`,
      "",
      `- **失效模式（FM）**　${focusDescription} · ${markdown(mode?.name)}`,
      `- **失效影响（FE）**　${effects.map(effect => `${markdown(effect.name)}（S=${effect.severity || "—"}）`).join("；") || "—"}`,
      `- **${processFmea ? "失效起因" : "失效原因"}（FC）**　${causeLocation}${markdown(cause?.name)}`,
      `- **现行预防控制（PC）**　${controlNames(row.preventionControlIds)}`,
      `- **现行探测控制（DC）**　${controlNames(row.detectionControlIds)}`,
    );
    if (processFmea) {
      for (const effect of effects) {
        for (const audience of pfmeaEffectAudiences) {
          const assessment = effect.effect_assessments?.[audience];
          const score = effect[`severity_${audience}`];
          const label = assessment?.status ? assessmentLabels[assessment.status] : "";
          const meaning = assessment?.effect ? markdown(assessment.effect) : label;
          const evidence = assessment?.evidence ? ` · 依据 ${markdown(assessment.evidence)}` : "";
          lines.push(`- **${effectLabels[audience]}**　${meaning || "—"} · S=${score || "—"}${evidence}`);
        }
      }
    }
    lines.push(
      "",
      "| 评估 | S | O | D | AP | RPN | 企业风险等级 |",
      "|---|---:|---:|---:|---|---:|---|",
      ratingRow("初评", s, o, d),
    );
    for (const action of verifiedActions) {
      lines.push(ratingRow("验证后复评", action.revised_severity || s, action.revised_occurrence ?? 0, action.revised_detection ?? 0));
    }
    lines.push("");
    for (const action of actions) lines.push(actionLine(action, verifiedActions.has(action)));
    if (processFmea && !verifiedActions.size && !actions.some(action => action.status !== "not_executed")) {
      lines.push("- **复评**　未开展");
    }
    if (cause?.control_sufficiency_reason || cause?.risk_acceptance_reason) {
      lines.push(`- **处置**　${[cause.control_sufficiency_reason, cause.risk_acceptance_reason].filter(Boolean).map(markdown).join("；")}`);
    }
    if (cause?.management_review_evidence) {
      lines.push(`- **管理层评审**　${markdown(cause.management_review_evidence)}`);
    }
    if (processFmea) {
      const afterActions = [...verifiedActions].map(action => calculateRevisedAP(s, action));
      const priority = afterActions.length ? [...new Set(afterActions)].join("、") : calculateAP(s, o, d);
      residualPriorities.push(`链 ${chain} ${priority || "待评估"}`);
      if (fn && ["CC", "SC"].includes(fn.classification ?? "")) {
        const key = fn.id + ":" + (cause?.id ?? "");
        handoffs.set(key, `- **控制计划传递项**　${markdown(focus?.process_number)} ${markdown(fn.name)}（${markdown(fn.classification)}）。预防控制 ${controlNames(row.preventionControlIds)}；探测控制 ${controlNames(row.detectionControlIds)}。`);
      }
    }
  });

  lines.push("", "## 结果与传递", "", markdown(result), "");
  if (processFmea) lines.push(`**剩余风险**　${residualPriorities.join("；") || "待评估"}`, "", ...handoffs.values(), "");
  lines.push("企业风险等级为待定。AP 按 S/O/D 查表，RPN 为 S × O × D。", "");
  return lines.join("\n");
}

export function downloadFmeaReport(fmea: FMEADocument, graph: GraphData, location?: ReportLocation): void {
  const report = buildFmeaReport(fmea, graph, location);
  const url = URL.createObjectURL(new Blob([report], { type: "text/markdown;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `${fmea.document_no}-V${fmea.version}.md`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
