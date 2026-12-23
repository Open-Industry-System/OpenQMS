import { useState } from "react";
import { Input, Button, Radio, Tag, Alert, App } from "antd";
import { useTranslation } from "react-i18next";
import { queryERPTraceability } from "../../api/erp";
import type { TraceabilityResponse, TraceabilityNode } from "../../types/erp";
import { PageShell, DataCard, StatusBadge } from "../../components/design";

const nodeVariant: Record<string, string> = {
  erp_lot: "info",
  po: "success",
  supplier: "info",
  shipment: "warning",
  customer: "info",
};

export default function ERPTraceabilityPage() {
  const { t } = useTranslation("erp");
  const { message } = App.useApp();
  const [lotNo, setLotNo] = useState("");
  const [direction, setDirection] = useState<"forward" | "backward">("forward");
  const [result, setResult] = useState<TraceabilityResponse | null>(null);
  const [loading, setLoading] = useState(false);

  const handleSearch = async () => {
    if (loading || !lotNo.trim()) return;
    setLoading(true);
    try {
      const res = await queryERPTraceability(lotNo.trim(), direction);
      setResult(res);
    } catch {
      message.error(t("traceability.errors.queryFailed", "追溯查询失败"));
      setResult(null);
    } finally {
      setLoading(false);
    }
  };

  // Build a lookup for edge display labels
  const nodeLookup = result
    ? new Map(result.nodes.map((n: TraceabilityNode) => [n.id, n.label]))
    : new Map();

  return (
    <PageShell title={t("traceability.title", "批次追溯")}>
      <DataCard title={t("traceability.cardTitle", "追溯查询")}>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 16, marginBottom: 16, alignItems: "center" }}>
          <Input
            placeholder={t("traceability.lotPlaceholder")}
            value={lotNo}
            disabled={loading}
            onChange={(e) => { setLotNo(e.target.value); setResult(null); }}
            onPressEnter={handleSearch}
            style={{ width: 300, maxWidth: "100%" }}
          />
          <Radio.Group
            value={direction}
            disabled={loading}
            onChange={(e) => { setDirection(e.target.value); setResult(null); }}
          >
            <Radio.Button value="forward">{t("traceability.direction.forward", "正向（原料 → 客户）")}</Radio.Button>
            <Radio.Button value="backward">{t("traceability.direction.backward", "反向（客户 → 原料）")}</Radio.Button>
          </Radio.Group>
          <Button type="primary" disabled={!lotNo.trim()} onClick={handleSearch} loading={loading}>
            {t("traceability.search")}
          </Button>
        </div>

        {result?.gaps && result.gaps.length > 0 && (
          <div style={{ marginBottom: 16 }}>
            {result.gaps.map((gap, i) => (
              <Alert
                key={`${gap.type}-${i}`}
                type="warning"
                message={gap.message}
                style={{ marginBottom: 8 }}
                showIcon
              />
            ))}
          </div>
        )}

        {result && (
          <>
            <h3 style={{ marginBottom: 16 }}>{t("traceability.nodesTitle", "追溯节点")}</h3>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 24 }}>
              {result.nodes.map((node) => (
                <DataCard
                  key={node.id}
                  title={node.label}
                  style={{ width: 200 }}
                >
                  <StatusBadge status={nodeVariant[node.type] || "info"}>
                    {node.type}
                  </StatusBadge>
                </DataCard>
              ))}
            </div>

            {result.edges.length > 0 && (
              <>
                <h3 style={{ marginBottom: 16 }}>{t("traceability.edgesTitle", "追溯关系")}</h3>
                <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                  {result.edges.map((edge, i) => (
                    <div key={i}>
                      <Tag>{nodeLookup.get(edge.from) || edge.from}</Tag>
                      <span style={{ margin: "0 8px" }}>&rarr;</span>
                      <Tag>{nodeLookup.get(edge.to) || edge.to}</Tag>
                      <span style={{ marginLeft: 8, color: "#999" }}>
                        ({edge.type})
                      </span>
                    </div>
                  ))}
                </div>
              </>
            )}

            {result.nodes.length === 0 && (
              <Alert type="info" message={t("traceability.noData", "未找到追溯数据")} />
            )}
          </>
        )}
      </DataCard>
    </PageShell>
  );
}