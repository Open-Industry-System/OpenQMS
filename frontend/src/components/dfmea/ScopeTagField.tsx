import { useState, useRef } from "react";
import { Select, Button, Tag, Spin, Radio, message } from "antd";
import { GlobalOutlined, StarOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { getRecommendations, type Suggestion } from "../../api/recommendation";
import { parseScopeTokens, stringifyScopeTokens } from "../../utils/wizardScopeTokens";

type RecommendScope = "global" | "current_product_type" | "current_product_line";

export type ScopeTriggerType = "dfmea_tool" | "dfmea_trend" | "pfmea_tool" | "pfmea_trend";

interface ScopeTagFieldProps {
  /** stored value separated by 、 string */
  value: string;
  /** written back separated by 、 string */
  onChange: (v: string) => void;
  /** preset list (from i18n, at the call site `as string[]`) */
  presets: string[];
  triggerType: ScopeTriggerType;
  fmeaId: string;
  /** AI request context:{ fmea_title, product_line_code, task, team } */
  context: Record<string, unknown>;
  /** callback when an AI suggestion (with recommendation metadata) is adopted, used for the ADOPT_RECOMMENDATION audit; manual/preset entries do not trigger it */
  onAdopt?: (s: Suggestion) => void;
}

export default function ScopeTagField({
  value,
  onChange,
  presets,
  triggerType,
  fmeaId,
  context,
  onAdopt,
}: ScopeTagFieldProps) {
  const { t } = useTranslation("dfmea");
  const [aiLoading, setAiLoading] = useState(false);
  // keep the full Suggestion (incl. recommendation_id/source) so audit metadata can be reported on adoption
  const [aiSuggestions, setAiSuggestions] = useState<Suggestion[]>([]);
  // recommendation scope: same default as SmartSuggestionDropdown (same product type), so wizard scope tags also use same-type history recall.
  const [scope, setScope] = useState<RecommendScope>("current_product_type");

  // hold the latest value in a ref: the async AI callback filters already selected values with the latest value,
  // avoiding a stale tokenSet when the user changes the selection before the request returns.
  const valueRef = useRef(value);
  valueRef.current = value;

  const tokens = parseScopeTokens(value);
  const tokenSet = new Set(tokens);

  const emit = (next: string[]) => onChange(stringifyScopeTokens(next));

  const addPreset = (preset: string) => {
    if (tokenSet.has(preset)) return;
    emit([...tokens, preset]);
  };

  const addAiSuggestion = (s: Suggestion) => {
    if (tokenSet.has(s.name)) return;
    emit([...tokens, s.name]);
    onAdopt?.(s);
  };

  const handleAiClick = async () => {
    setAiLoading(true);
    try {
      const res = await getRecommendations(fmeaId, {
        trigger_type: triggerType,
        context,
        scope,
        include_graph: true,
      });
      // use valueRef for the latest selected set, avoiding issues when the user changes the selection before the request returns stale tokenSet
      const current = new Set(parseScopeTokens(valueRef.current));
      // name-based dedupe(first occurrence wins): keep only one suggestion per name,
      // otherwise rendering key={s.name} would collide on key, and one visible tag needs only one entry.
      const seen = new Set<string>();
      const deduped = res.suggestions.filter((s: Suggestion) => {
        if (!s.name || current.has(s.name) || seen.has(s.name)) return false;
        seen.add(s.name);
        return true;
      });
      setAiSuggestions(deduped);
      if (deduped.length === 0) {
        message.warning(t("wizard.scope.aiRecommendEmpty"));
      }
    } catch {
      setAiSuggestions([]);
      message.warning(t("wizard.scope.aiRecommendFailed"));
    } finally {
      setAiLoading(false);
    }
  };

  return (
    <div>
      <Select
        mode="tags"
        style={{ width: "100%" }}
        tokenSeparators={[",", "、", ";", "，", "；"]}
        value={tokens}
        onChange={(next) => emit(next as string[])}
      />
      <div style={{ marginTop: 6 }}>
        <Radio.Group
          value={scope}
          onChange={(e) => setScope(e.target.value as RecommendScope)}
          size="small"
          className="qf-radio-group"
        >
          <Radio.Button value="global"><GlobalOutlined /> {t("smartSuggestion.global")}</Radio.Button>
          <Radio.Button value="current_product_type">{t("smartSuggestion.currentProductType")}</Radio.Button>
          <Radio.Button value="current_product_line">{t("smartSuggestion.currentProductLine")}</Radio.Button>
        </Radio.Group>
      </div>
      <div style={{ marginTop: 6, display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
        {presets
          .filter((p) => !tokenSet.has(p))
          .map((p) => (
            <Tag key={p} style={{ cursor: "pointer" }} onClick={() => addPreset(p)}>
              + {p}
            </Tag>
          ))}
        <Button
          size="small"
          type="dashed"
          data-testid="scope-ai-btn"
          data-e2e="fmea-recommend"
          icon={aiLoading ? <Spin size="small" /> : <StarOutlined />}
          onClick={handleAiClick}
          disabled={aiLoading}
        >
          {aiLoading ? t("wizard.scope.aiRecommendLoading") : t("wizard.scope.aiRecommend")}
        </Button>
        {aiSuggestions.map((s) => (
          <Tag
            key={s.name}
            color="purple"
            style={{ cursor: "pointer" }}
            onClick={() => addAiSuggestion(s)}
          >
            <StarOutlined /> {s.name}
          </Tag>
        ))}
      </div>
    </div>
  );
}
