import { useEffect, useState } from "react";
import { Input, Button, Radio, Tag, Alert, App } from "antd";
import { useTranslation } from "react-i18next";
import { queryERPTraceability, queryProductionTrace } from "../../api/erp";
import type { ProductionTrace, TraceabilityResponse, TraceabilityNode } from "../../types/erp";
import { useAuthStore } from "../../store/authStore";
import { useProductLineStore } from "../../store/productLineStore";
import { getSessionId } from "../../utils/jwt";
import ProductionEvidence from "./ProductionEvidence";
import { PageShell, DataCard, StatusBadge } from "../../components/design";

const nodeVariant: Record<string, string> = {
  erp_lot: "info",
  po: "success",
  supplier: "info",
  shipment: "warning",
  customer: "info",
};

export default function ERPTraceabilityPage() {
  const line = useProductLineStore(s => s.selected);
  const factory = useAuthStore(s => s.currentFactoryId);
  const session = useAuthStore(s => getSessionId(s.token));
  const user = useAuthStore(s => s.user);
  const scope = JSON.stringify([session, user?.user_id, factory, line, user?.permissions, user?.product_lines]);
  return <TraceSearch key={scope} line={line} />;
}

function TraceSearch({ line }: { line: string | null }) {
  const { t } = useTranslation("erp");
  const { message } = App.useApp();
  const [lotNo, setLotNo] = useState("");
  const [direction, setDirection] = useState<"forward" | "backward" | "production">("forward");
  const [result, setResult] = useState<TraceabilityResponse | null>(null);
  const [trace, setTrace] = useState<ProductionTrace | null>(null);
  const [request, setRequest] = useState<{ lot: string } | null>(null);
  const [loading, setLoading] = useState(false);

  function clearResult() {
    setRequest(null);
    setTrace(null);
    setResult(null);
  }

  useEffect(() => {
    if (!request) return;
    const controller = new AbortController();
    let timer: number;
    async function refresh(lot: string) {
      try {
        const data = await queryProductionTrace(lot, line, controller.signal);
        if (controller.signal.aborted) return;
        setTrace(data);
        if (data.groups.length) timer = window.setTimeout(() => refresh(lot), 30000);
      } catch {
        if (controller.signal.aborted) return;
        setTrace(null);
        message.error(t("traceability.errors.queryFailed"));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    void refresh(request.lot);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [request, line, message, t]);

  const handleSearch = async () => {
    if (loading || !lotNo.trim()) return;
    setLoading(true);
    if (direction === "production") {
      setTrace(null);
      setRequest({ lot: lotNo.trim() });
      return;
    }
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
            onChange={(e) => { setLotNo(e.target.value); clearResult(); }}
            onPressEnter={handleSearch}
            style={{ width: 300, maxWidth: "100%" }}
          />
          <Radio.Group
            value={direction}
            disabled={loading}
            onChange={(e) => { setDirection(e.target.value); clearResult(); }}
          >
            <Radio.Button value="forward">{t("traceability.direction.forward", "正向（原料 → 客户）")}</Radio.Button>
            <Radio.Button value="backward">{t("traceability.direction.backward", "反向（客户 → 原料）")}</Radio.Button>
            <Radio.Button value="production">{t("production.title")}</Radio.Button>
          </Radio.Group>
          <Button type="primary" disabled={!lotNo.trim()} onClick={handleSearch} loading={loading}>
            {t("traceability.search")}
          </Button>
        </div>

        {trace && <ProductionEvidence trace={trace} />}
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
