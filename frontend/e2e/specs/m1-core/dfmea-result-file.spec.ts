import { expect, test } from "../../fixtures/contrast";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { dfmeaSession } from "../../helpers/dfmea-session";
import type { GraphData } from "../../../src/types";

const fixtureDir = path.resolve("../backend/tests/fmea");
const productLine = "DC-DC-100-E2E";

function reportGraph(pumpExample: boolean): GraphData {
  const graph: GraphData = JSON.parse(readFileSync(path.join(fixtureDir, "fixtures/dfmea-pump.json"), "utf8"));
  if (pumpExample) {
    // Keep the result readable through the existing HTTP draft fields as well.
    const action = graph.nodes.find(n => n.id === "action-a")!;
    action.action_taken += "。DV-017 确认极限样件满足要求，修订后的密封接口公差要求交过程设计复核。";
    graph.nodes.push(
      { id: "cause-b", type: "FailureCause", name: "密封圈材料压缩永久变形过大，密封力衰减", severity: 0, occurrence: 2, detection: 0,
        risk_acceptance_reason: "团队维持现行控制" },
      { id: "pc-b", type: "PreventionControl", name: "选材规范", severity: 0, occurrence: 0, detection: 0 },
      { id: "dc-b", type: "DetectionControl", name: "热老化后的密封力保持试验", severity: 0, occurrence: 0, detection: 4 },
    );
    graph.edges.push(
      { source: "cause-b", target: "mode", type: "CAUSE_OF" },
      { source: "cause-b", target: "pc-b", type: "PREVENTED_BY" },
      { source: "cause-b", target: "dc-b", type: "DETECTED_BY" },
    );
    return graph;
  }
  const riskIds = new Set(["mode", "effect", "cause-a", "pc-a", "dc-a", "action-a"]);
  const nodes = graph.nodes.filter(n => !riskIds.has(n.id));
  const edges = graph.edges.filter(e => !riskIds.has(e.source) && !riskIds.has(e.target));
  // Each score has a separate effect, cause and control. The generated report
  // must compute AP/RPN from the submitted dimensions, with no stored answer.
  for (const [s, o, d] of [[7, 5, 2], [9, 8, 1], [3, 8, 3], [5, 5, 3]]) {
    const suffix = `-${s}-${o}-${d}`;
    for (const n of graph.nodes.filter(n => riskIds.has(n.id) && n.id !== "action-a")) {
      nodes.push({ ...n, id: n.id + suffix, name: n.name + suffix, ap: undefined,
        severity: n.id === "effect" ? s : 0, occurrence: n.id === "cause-a" ? o : 0,
        detection: n.id === "dc-a" ? d : 0,
        ...(n.id === "cause-a" && {
          risk_acceptance_reason: "试验记录 DV-021 支持维持现行控制",
          control_sufficiency_reason: "已核对极限工况验证 DV-021",
          management_review_evidence: "主管已复核 DV-021，接受现行控制",
        }),
      });
    }
    for (const e of graph.edges.filter(e => riskIds.has(e.target) && e.target !== "action-a")) {
      edges.push({ ...e, source: riskIds.has(e.source) ? e.source + suffix : e.source, target: e.target + suffix });
    }
  }
  return { wizardScope: graph.wizardScope, nodes, edges };
}

test.use({ storageState: "e2e/.storage-state/engineer.json" });

for (const example of ["pump", "no-bands"] as const) {
  const title = example === "pump" ? "DF-10 泵体两条失效链及验证后复评" : "DF-18 未设企业阈值仍显示 RPN 和 AP";
  test(title, async ({ page }, testInfo) => {
    const api = await dfmeaSession("engineer");
    const documentNo = `E2E-DFMEA-PV42-${randomUUID().slice(0, 8)}`;
    const { data: draft } = await api.post("/fmea", {
      document_no: documentNo, title: "泵体总成", fmea_type: "DFMEA", product_line_code: productLine,
    });
    const endpoint = `/fmea/${draft.fmea_id}`;
    try {
      await api.put(endpoint, { graph_data: reportGraph(example === "pump"), lock_version: draft.lock_version });
      await page.addInitScript(code => {
        localStorage.setItem("openqms_locale", "zh-CN");
        localStorage.setItem("openqms_product_line", code);
      }, productLine);
      await page.goto(`/fmea/wizard/${draft.fmea_id}`);
      await expect(page.getByRole("heading").filter({ hasText: documentNo })).toBeVisible();
      await page.getByText(/确认.*第七步|结果文件化|Confirm.*Step 7/i).first().click();
      const name = /生成.*(文件|报告)|导出|下载.*(文件|报告)|export|download|generate.*report/i;
      const generate = page.getByRole("button", { name }).or(page.getByRole("link", { name })).first();
      await expect(generate, "第七步应提供生成可独立阅读的 DFMEA 文件入口").toBeVisible();
      const [download] = await Promise.all([page.waitForEvent("download"), generate.click()]);
      const file = testInfo.outputPath(path.basename(download.suggestedFilename()));
      await download.saveAs(file);
      await page.close();
      expect((await api.get(endpoint)).data.status).toBe("draft");
      // The reader uses only the saved bytes, after the editor has closed.
      execFileSync("python3", [path.join(fixtureDir, "dfmea_report_gate.py"), example, file, "--document-no", documentNo]);
    } finally {
      await api.delete(endpoint);
    }
  });
}
