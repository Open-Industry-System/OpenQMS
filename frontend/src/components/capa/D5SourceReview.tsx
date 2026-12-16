import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Radio, Space } from 'antd';
import { useTranslation } from 'react-i18next';
import { confirmD5Source, getD5SourceConfirmation, type D5SourceConfirmation } from '../../api/capaR6';
import { useCapaChildRequests } from './useCapaViewRequests';

const reasons = {
  missing_source: '已通过的验证缺少 FMEA 来源，无法生成建议。请先手工维护 D5。',
  missing_verification: '当前正式根因缺少通过的验证，或由其他员工验证。请由原验证人核对，或手工维护 D5。',
  unavailable: '当前无法确认完整来源。请核对 FMEA 访问权限、关联记录和分析授权，或手工维护 D5。',
};

export default function D5SourceReview({ reportId, reload, onConfirmed }: {
  reportId: string;
  reload: () => void;
  onConfirmed?: () => void;
}) {
  const { t } = useTranslation('capa');
  const requests = useCapaChildRequests(reportId, 'd5-source');
  const [review, setReview] = useState<D5SourceConfirmation>();
  const [selected, setSelected] = useState<string>();
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const busy = useRef(false);

  useEffect(() => {
    const request = requests.begin();
    void getD5SourceConfirmation(reportId, request.signal).then(value => {
      if (request.current()) setReview(value);
    }).catch(() => {
      if (request.current()) setError('无法读取验证来源，请核对权限或稍后重试。');
    }).finally(request.finish);
    return request.cancel;
  }, [requests, reportId]);

  const choice = review?.items.length === 1 ? review.items[0] : review?.items.find(item => item.verification_id === selected);
  async function confirm() {
    if (busy.current || !choice || review?.state !== 'confirmable') return;
    const request = requests.begin();
    if (!request.current()) return;
    busy.current = true;
    setSaving(true);
    try {
      await confirmD5Source(reportId, choice, request.signal);
      if (request.current()) {
        onConfirmed?.();
        reload();
      }
    } catch {
      if (!request.current()) return;
      setReview(undefined);
      setError('未能确认来源。验证记录、关联原因或权限可能已变化，请重新核对。');
    } finally {
      request.finish();
    }
  }

  if (error) return <Space direction="vertical">
    <Alert type="warning" message={error} />
    <Button onClick={reload}>重新核对并继续生成</Button>
  </Space>;
  if (!review) return <div role="status">正在核对 D4 验证来源。</div>;
  if (review.state !== 'confirmable') return <Alert type="info" message={reasons[review.state]} />;
  return <section aria-label="核对 D5 来源" style={{ overflowWrap: 'anywhere' }}>
    <p>还需确认 D4 验证来源。{review.items.length > 1 && '请选择一条已通过的验证。'}</p>
    {review.items.map((item, index) => <div key={item.verification_id} style={{ marginBottom: 12 }}>
      {review.items.length > 1 && <Radio name="d5-verification" checked={selected === item.verification_id}
        disabled={saving} onChange={() => setSelected(item.verification_id)}>验证 {index + 1}</Radio>}
      <div>正式根因：{item.root_cause_text}</div>
      <div>验证方法：{item.method ? t('verification.method.' + item.method, item.method) : '未填写'}</div>
      <div>验证结果：{item.result || '未填写'}（通过）</div>
      <div>FMEA 失效原因：{item.cause_label}（{item.cause_node_id}）</div>
    </div>)}
    <p>请核对所选 FMEA 失效原因是否完整支撑本次根因验证。若不完整，请返回报告手工维护。</p>
    <Button type="primary" loading={saving} disabled={!choice} onClick={confirm}>确认来源完整覆盖并继续生成</Button>
  </section>;
}
