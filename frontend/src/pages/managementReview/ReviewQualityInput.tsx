import { useState } from "react";
import { Button, Descriptions, Modal, Space, Typography } from "antd";

type Data = Record<string, unknown>;

function records(value: unknown): Data[] {
  return Array.isArray(value) ? value.filter((row): row is Data => Boolean(row && typeof row === "object")) : [];
}

function displayRate(value: unknown) {
  if (value === null || value === undefined) return "待补";
  const text = String(value);
  return text.endsWith("%") ? text : `${text}%`;
}

export default function ReviewQualityInput({ input, asOf }: { input: Data; asOf?: string | null }) {
  const [selected, setSelected] = useState<Data | null>(null);
  const items = records(input.items);
  const rows = items.length ? items : [input];
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      {asOf && <Typography.Text>统计截止 {asOf.replace("T", " ").slice(0, 16)}</Typography.Text>}
      {rows.map((item, index) => {
        const code = item.source_ref || item.doc_no || item.goal_number;
        const hasDetails = item.numerator !== undefined || Boolean(item.source_document) || records(item.sources).length > 0;
        return (
          <Descriptions column={3} size="small" key={String(code || item.record_id || index)} bordered>
            {code !== undefined && <Descriptions.Item label="质量目标">{String(code)}</Descriptions.Item>}
            <Descriptions.Item label="实际值">{displayRate(item.actual_value)}</Descriptions.Item>
            <Descriptions.Item label="目标值">{displayRate(item.target_value)}</Descriptions.Item>
            {hasDetails && <Descriptions.Item label="复算">
              <Button size="small" type="link" onClick={() => setSelected(item)}>查看原始记录</Button>
            </Descriptions.Item>}
            {item.status != null && <Descriptions.Item label="状态">
              {item.status === "achieved" ? "已达标" : item.status === "not_achieved" ? "未达标" : "待补"}
            </Descriptions.Item>}
          </Descriptions>
        );
      })}
      <Modal title="复算依据与原始记录" open={Boolean(selected)} onCancel={() => setSelected(null)}
        footer={<Button onClick={() => setSelected(null)}>关闭</Button>}>
        {selected && <Space direction="vertical">
          {selected.numerator != null && selected.denominator != null && (
            <Typography.Text>{String(selected.numerator)} / {String(selected.denominator)} = {displayRate(selected.actual_value)}</Typography.Text>
          )}
          {selected.source_document != null && <Typography.Text>{String(selected.source_document)}</Typography.Text>}
          {records(selected.sources).map((source, index) => (
            <Typography.Text key={String(source.record_id || index)}>
              {String(source.source_number || source.reference || source.record_id)}
              {source.exclusion_reason ? ` · ${source.exclusion_reason}` : ""}
            </Typography.Text>
          ))}
          {Array.isArray(selected.source_ids) && selected.source_ids.map(id => (
            <Typography.Text key={String(id)}>{String(id)}</Typography.Text>
          ))}
        </Space>}
      </Modal>
    </Space>
  );
}
