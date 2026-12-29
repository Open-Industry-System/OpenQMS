import { useState } from 'react';
import { Button, Card, Tag, Typography } from 'antd';
import { useTranslation } from 'react-i18next';
import * as api from '../../api/capaR6';
import { useCapaCredentialIdentity } from './useCapaViewRequests';
import { useR6Resource } from './useR6Resource';
import './R6ResultPanel.css';

interface Props {
  capaId: string;
  kind: api.SourceKind;
  itemId: string;
  parentText?: string;
}

type Source = api.SourceDetail['sources'][number];
const projections: Record<string, string> = {
  'capa.d2.snapshot.v1': 'D2 问题描述',
  'capa.d3.snapshot.v1': 'D3 临时措施',
  'fmea.failure_cause.reference.v1': 'FMEA 失效原因',
};
const states: Record<string, string> = { current: '当前版本', stale: '已过时', unavailable: '不可用' };

export default function CapaSourceDetails(props: Props) {
  const { identity } = useCapaCredentialIdentity();
  return <Details key={JSON.stringify([identity, props.capaId, props.kind, props.itemId])} {...props} />;
}

function Details({ capaId, kind, itemId, parentText }: Props) {
  const { t } = useTranslation('capa');
  const resource = useR6Resource(capaId, kind + itemId, signal => api.getSourceDetails(capaId, kind, itemId, signal));
  const [evidence, setEvidence] = useState<{ epoch: number; source: Source } | null>(null);
  const detail = resource.data;
  const inline = parentText !== undefined;

  async function read(sourceId: string) {
    const request = resource.requests.begin();
    try {
      const source = await api.readEvidence(capaId, kind, itemId, sourceId, request.signal);
      if (request.current()) setEvidence({ epoch: resource.cleared, source });
    } catch {
      if (request.current()) {
        setEvidence(null);
        resource.refresh();
      }
    } finally {
      request.finish();
    }
  }

  return <Card size="small" variant={inline ? 'borderless' : 'outlined'} title={t('r6.sourceTitle')}
    className={inline ? 'r6-result-sources r6-result-sources--inline' : 'r6-result-sources'}
    extra={<Button type="link" onClick={resource.refresh}>刷新依据</Button>}>
    {detail && <>
      {detail.original_text !== parentText && <p className="r6-result-text">{detail.original_text}</p>}
      <Typography.Text type="secondary">
        {kind === 'd4-candidate' ? '确认根因不会签发来源证明，请在报告中单独验证。'
          : detail.proof.basis_current === true && detail.proof.state === 'active' && detail.proof.bound_to_item === true
            ? '当前措施依据有效。' : '请核对措施依据的有效性。'}
      </Typography.Text>
      <details>
        <summary>证明状态</summary>
        <pre>{JSON.stringify(detail.proof, null, 2)}</pre>
      </details>
      {detail.sources.map((item, index) => {
        const reviewed = evidence?.epoch === resource.cleared && evidence.source.source_id === item.source_id;
        const source = reviewed ? evidence.source : item;
        return <section key={item.source_id} className="r6-result-source">
          <div className="r6-result-heading">
            <h4>{index + 1}. {projections[source.projection_id] ?? source.projection_id}</h4>
            <Tag color={source.current_state === 'current' ? 'green' : 'gold'}>{states[source.current_state]}</Tag>
          </div>
          {source.evidence == null && <p>当前证据不可用，保留历史来源限制。</p>}
          <details open={reviewed}>
            <summary>查看证据与版本</summary>
            {source.evidence != null && <pre>{JSON.stringify(source.evidence, null, 2)}</pre>}
            <dl className="r6-result-source-meta">
              <dt>来源类型</dt><dd>{source.projection_id}</dd>
              <dt>版本</dt><dd>{source.version}</dd>
              <dt>状态</dt><dd>{source.current_state}</dd>
              <dt>来源编号</dt><dd>{source.source_id}</dd>
              {source.snapshot_id && <><dt>快照编号</dt><dd>{source.snapshot_id}</dd></>}
              {source.fmea_id && <><dt>FMEA 编号</dt><dd>{source.fmea_id}</dd></>}
              {source.node_id && <><dt>节点编号</dt><dd>{source.node_id}</dd></>}
            </dl>
          </details>
          <div className="r6-result-actions">
            <Button aria-label={`重新核对来源 ${item.source_id}`} onClick={() => void read(item.source_id)}>重新核对来源</Button>
          </div>
        </section>;
      })}
    </>}
    <p role="status" className="r6-result-status">{resource.notice}</p>
  </Card>;
}
