import { expect, test } from "../../fixtures/contrast";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { dfmeaSession } from "../../helpers/dfmea-session";

const productLine = "DC-DC-100-E2E";
const sample = path.resolve("../backend/tests/fmea/fixtures/dfmea-pump.json");

test.use({ storageState: "e2e/.storage-state/engineer.json" });

for (const initialStatus of ["draft", "rework"] as const) {
  test(`DF-11 人工${initialStatus === "draft" ? "首次送审" : "退回重提"}校验当前失效后果`, async ({ page }) => {
    const engineer = await dfmeaSession("engineer");
    const manager = await dfmeaSession("manager");
    const documentNo = "DF11-" + randomUUID().slice(0, 12);
    const created = await engineer.post("/fmea", {
      document_no: documentNo, title: "泵体静密封送审验证", fmea_type: "DFMEA", product_line_code: productLine,
    });
    const documentPath = `/fmea/${created.data.fmea_id}`;
    try {
      const graph = JSON.parse(readFileSync(sample, "utf8"));
      await engineer.put(documentPath, { graph_data: graph });
      if (initialStatus === "rework") {
        await engineer.post(documentPath + "/transition", { target_status: "in_review" });
        await manager.post(documentPath + "/transition", { target_status: "rework", reason: "复核失效后果" });
      }

      graph.nodes = graph.nodes.filter((item: { id: string }) => item.id !== "effect");
      graph.edges = graph.edges.filter((edge: { source: string; target: string }) =>
        edge.source !== "effect" && edge.target !== "effect");
      await engineer.put(documentPath, { graph_data: graph });
      const beforeVersions = (await engineer.get(documentPath + "/versions")).data;
      expect(beforeVersions.total).toBe(initialStatus === "draft" ? 0 : 1);
      await page.addInitScript((code) => localStorage.setItem("openqms_product_line", code), productLine);
      await page.goto(documentPath);
      const submitLabel = initialStatus === "draft" ? /提交审核|提交评审|Submit for Review/i : /重新提交|Resubmit/i;
      await page.getByRole("button", { name: submitLabel }).click();
      await page.locator(".ant-popconfirm").getByRole("button", { name: /^确\s*[认定]$|^OK$|^Yes$/i }).click();

      // 允许页面直接拦截，也允许服务端返回校验结果。界面须告诉工程师具体漏了什么。
      await expect.soft(page.getByText(/缺少.*(后果|影响)|(后果|影响).*缺失|missing.*effect|effect.*required/i)
        .first(), "页面应提示当前链缺少后果").toBeVisible();
      const current = (await engineer.get(documentPath)).data;
      expect.soft(current.status, "送审被拦截后保留原状态").toBe(initialStatus);
      expect.soft((await engineer.get(documentPath + "/versions")).data).toEqual(beforeVersions);
      const queue = await manager.get("/fmea", { params: { search: documentNo, status: "in_review" } });
      expect(queue.data.total, "该文件不能进入主管的待评审列表").toBe(0);
    } finally {
      const admin = await dfmeaSession("admin");
      await admin.post("/e2e/cleanup", null, { params: { prefix: documentNo } });
    }
  });
}
