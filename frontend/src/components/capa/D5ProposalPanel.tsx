import D5MeasureCorrection from './D5MeasureCorrection';
import CapaSourceDetails from './CapaSourceDetails';
import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { Button, Card, Checkbox, Input, Tag, theme, Typography } from 'antd';
import './R6ResultPanel.css';
import { adoptD5Proposal, checkpointProposals, listD5Proposals, listD5Measures, withdrawCheckpointProposals, withdrawD5Proposal } from '../../api/d5Proposals';
import type { D5BatchResult, D5Proposal, D5Measure } from '../../api/d5Proposals';
import { useAuthStore } from '../../store/authStore';
import { readAgentIdentity, readAgentCredential } from '../agent/useAgentTaskActivity';
import { useCapaChildRequests } from './useCapaViewRequests';
interface Props {capaId:string; checkpoint?:{taskId:string;checkpointId:string}; onChanged?:()=>void; suggestionsOnly?:boolean;}
type Operation = {kind:'adopt'|'withdraw';id:string;key:string;value:string} | {kind:'batch';key:string;value:string;ids:string[]};
const labels = {pending:'待审',adopted:'已采纳',withdrawn:'已撤回',superseded:'已替代'};
const readSession=()=>JSON.stringify([readAgentIdentity(),readAgentCredential()]);
function subscribeSession(callback:()=>void){
  const unsubscribe=useAuthStore.subscribe(callback);
  window.addEventListener('storage',callback);
  const timer=setInterval(callback,250);
  return ()=>{unsubscribe();window.removeEventListener('storage',callback);clearInterval(timer);};
}
const bounded = (s:string) => !!s.trim() && new TextEncoder().encode(s).length<=16384;
export default function D5ProposalPanel({capaId,checkpoint,onChanged,suggestionsOnly}:Props) {
  const { token } = theme.useToken();
  const session=useSyncExternalStore(subscribeSession,readSession,readSession);
  const [measureSelection,setMeasureSelection]=useState<string|null>(null);
  const [sourceSelection,setSourceSelection]=useState<string|null>(null);
  const [page,setPage]=useState(1);
  const [measurePage,setMeasurePage]=useState(1);
  const requests=useCapaChildRequests(capaId,JSON.stringify([checkpoint,page,measurePage,session]));
  const [snapshot,setSnapshot]=useState<{owner:typeof requests;items:D5Proposal[];total:number;measures:D5Measure[];measureTotal:number}|null>(null);
  const [edits,setEdits]=useState<Record<string,string>>({});
  const [reasons,setReasons]=useState<Record<string,string>>({});
  const [selected,setSelected]=useState<string[]>([]);
  const [reason,setReason]=useState('');
  const [results,setResults]=useState<D5BatchResult[]>([]);
  const [notice,setNotice]=useState('');
  const [busy,setBusy]=useState(false);
  const [retry,setRetry]=useState<Operation|null>(null);
  const busyRef=useRef(false);
  const [version,setVersion]=useState(0);
  const items=snapshot?.owner===requests?snapshot.items:[];
  useEffect(()=>{
    setMeasureSelection(null);setSourceSelection(null);setSnapshot(null);setEdits({});setReasons({});setSelected([]);setReason('');setResults([]);setRetry(null);setNotice('');setBusy(false);busyRef.current=false;
  },[requests]);
  useEffect(()=>{
    let timer:ReturnType<typeof setTimeout>;
    const request=requests.begin();
    async function load(){
      try {
        const [data,formal]=await Promise.all([listD5Proposals(capaId,page,request.signal),
          suggestionsOnly ? {items:[],total:0} : listD5Measures(capaId,measurePage,request.signal)]);
        const range=checkpoint?await checkpointProposals(checkpoint.taskId,checkpoint.checkpointId,request.signal):null;
        if(!request.current()) return;
        const visible=range?data.items.filter(item=>range.some(ref=>ref.proposal_id===item.proposal_id)):data.items;
        setSnapshot({owner:requests,items:visible,total:data.total,measures:formal.items,measureTotal:formal.total});
        const editableIds=new Set(visible.filter(item=>item.state==='pending' && item.can_adopt && item.basis_current).map(item=>item.proposal_id));
        const withdrawableIds=new Set(visible.filter(item=>item.state==='pending' && item.can_withdraw).map(item=>item.proposal_id));
        setRetry(old=>{
          if(!old)return null;
          const eligible=(id:string)=>visible.some(item=>item.proposal_id===id && item.state==='pending' && (old.kind==='adopt'?item.can_adopt && item.basis_current:item.can_withdraw));
          return (old.kind==='batch'?old.ids.every(eligible):eligible(old.id))?old:null;
        });
        setEdits(old=>Object.fromEntries(Object.entries(old).filter(([id])=>editableIds.has(id))));
        setReasons(old=>Object.fromEntries(Object.entries(old).filter(([id])=>withdrawableIds.has(id))));
        setSelected(old=>old.filter(id=>visible.some(item=>item.proposal_id===id && item.can_withdraw)));
      } catch(error) {
        if(request.current()){
          setSnapshot(null);setEdits({});setReasons({});setSelected([]);
          setRetry(null);
          setNotice('建议不可用；已清除旧文本，请检查当前权限。');
        }
      } finally {if(request.current()) timer=setTimeout(load,2000);}
    }
    void load();
    return ()=>{clearTimeout(timer);request.cancel();};
  },[capaId,checkpoint?.taskId,checkpoint?.checkpointId,page,measurePage,requests,version,suggestionsOnly]);
  async function execute(op:Operation){
    if(busyRef.current || snapshot?.owner!==requests) return;
    const request=requests.begin();
    if(!request.current()) return;
    busyRef.current=true;setBusy(true);setNotice('提交中');
    try {
      if(op.kind==='batch'){
        if(!checkpoint)return;
        const value=await withdrawCheckpointProposals(checkpoint.taskId,checkpoint.checkpointId,{operation_key:op.key,reason:op.value,proposal_ids:op.ids},request.signal);
        if(request.current())setResults(value);
      }else if(op.kind==='adopt') await adoptD5Proposal(capaId,op.id,{operation_key:op.key,final_text:op.value},request.signal);
      else await withdrawD5Proposal(capaId,op.id,{operation_key:op.key,reason:op.value},request.signal);
      if(request.current()){setRetry(null);setNotice('处理已确认');setSnapshot(null);setEdits({});setReasons({});setSelected([]);setVersion(n=>n+1);onChanged?.();}
    }catch(error){
      if(!request.current())return;
      const status=(error as {response?:{status?:number}})?.response?.status;
      if(status && [401,403,404,409,422].includes(status)){
        setRetry(null);setSnapshot(null);setEdits({});setReasons({});setSelected([]);setResults([]);setNotice('资格或状态已变化，正在刷新建议。');setVersion(n=>n+1);
      }else{setRetry(op);setNotice('操作尚未确认；重试会发送原请求。');}
    }finally{if(request.current()){busyRef.current=false;setBusy(false);}request.finish();}
  }
  const locked = busy || !!retry;

  return <Card className="r6-result-panel" size="small" title="Agent D5 建议" style={{marginBottom:16}}>
    <Typography.Text type="secondary">任务结束后，仍可按当前权限逐项处理本报告的建议。</Typography.Text>
    <div className="r6-result-actions">
      <Button disabled={locked} onClick={()=>{requests.invalidate();setSnapshot(null);setEdits({});setReasons({});setSelected([]);setResults([]);setRetry(null);setVersion(v=>v+1);}}>刷新建议</Button>
    </div>
    {suggestionsOnly && snapshot?.owner === requests && !items.length && <p>当前没有可见的措施建议。</p>}
    {items.map((item, index) => {
      const id = item.proposal_id;
      const sourceOpen = sourceSelection === id;
      const text = edits[id] ?? item.original_text;
      const reasonText = reasons[id] ?? '';
      const canAdopt = item.can_adopt && item.basis_current;
      const adoptDisabled = locked || !canAdopt || !bounded(text);
      return <section key={id} className="r6-result-item" aria-label={`建议 ${id}`}>
        <div className="r6-result-heading">
          <h3>措施建议 {(page - 1) * 20 + index + 1}</h3>
          <Tag color={item.state === 'pending' ? 'gold' : undefined}>{labels[item.state]}</Tag>
          {!item.basis_current && <Tag color="orange">依据过时</Tag>}
        </div>
        {!suggestionsOnly && <Typography.Text type="secondary">建议 {id} · 任务 {item.task_id}</Typography.Text>}
        <div>
          <Typography.Text type="secondary">建议原文</Typography.Text>
          <p className="r6-result-text">{item.original_text}</p>
        </div>
        <div className="r6-result-actions">
          <Button aria-label={`查看建议依据 ${id}`} aria-expanded={sourceOpen}
            onClick={() => setSourceSelection(sourceOpen ? null : id)}>{sourceOpen ? '收起建议依据' : '查看建议依据'}</Button>
          {checkpoint && <Checkbox aria-label={`选择建议 ${id}`} disabled={locked || !item.can_withdraw}
            checked={selected.includes(id)}
            onChange={e => setSelected(old => e.target.checked ? [...old, id] : old.filter(value => value !== id))}>选择建议</Checkbox>}
        </div>
        {sourceOpen && <CapaSourceDetails capaId={capaId} kind="d5-proposal" itemId={id} parentText={item.original_text} />}
        {item.state === 'pending' && <>
          <label className="r6-result-field">
            <strong>最终措施</strong>
            <Input.TextArea className="r6-result-editor" autoSize={{minRows: 3, maxRows: 12}}
              aria-label={`最终措施 ${id}`} value={text} disabled={locked || !canAdopt}
              onChange={e => setEdits({...edits, [id]: e.target.value})} />
          </label>
          <div className="r6-result-actions">
            <Button type="primary" aria-label={`采纳 ${id}`} disabled={adoptDisabled}
              style={{ color: adoptDisabled ? undefined : token.colorBgContainer }}
              onClick={() => void execute({kind:'adopt', id, key:crypto.randomUUID(), value:text})}>采纳</Button>
          </div>
          <label className="r6-result-field">撤回原因
            <Input.TextArea className="r6-result-editor" autoSize={{minRows: 2, maxRows: 6}}
              aria-label={`撤回原因 ${id}`} value={reasonText} disabled={locked || !item.can_withdraw}
              onChange={e => setReasons({...reasons, [id]: e.target.value})} />
          </label>
          <div className="r6-result-actions">
            <Button aria-label={`撤回 ${id}`} disabled={locked || !item.can_withdraw || !bounded(reasonText)}
              onClick={() => void execute({kind:'withdraw', id, key:crypto.randomUUID(), value:reasonText})}>撤回</Button>
          </div>
        </>}
      </section>;
    })}
    {checkpoint && <section className="r6-result-item" aria-label="检查点部分撤回">
      <p>仅撤回当前检查点之后选中的建议，逐项返回结果。</p>
      <label className="r6-result-field">批量撤回原因
        <Input.TextArea className="r6-result-editor" autoSize={{minRows: 2, maxRows: 6}}
          aria-label="批量撤回原因" value={snapshot?.owner === requests ? reason : ''} disabled={locked} onChange={e => setReason(e.target.value)} />
      </label>
      <div className="r6-result-actions">
        <Button disabled={snapshot?.owner !== requests || locked || !selected.length || !bounded(reason)}
          onClick={() => void execute({kind:'batch', ids:[...selected], key:crypto.randomUUID(), value:reason})}>撤回选中建议</Button>
      </div>
      {(snapshot?.owner === requests ? results : []).map(result => <p key={result.proposal_id}>{result.proposal_id}：{result.outcome}</p>)}
    </section>}
    <div className="r6-result-actions">
      <Typography.Text type="secondary">建议第 {page} 页</Typography.Text>
      <Button disabled={page <= 1 || locked} onClick={() => setPage(p => p - 1)}>上一页建议</Button>
      <Button disabled={!snapshot || page * 20 >= snapshot.total || locked} onClick={() => setPage(p => p + 1)}>下一页建议</Button>
    </div>
    {!suggestionsOnly && <section className="r6-result-item" aria-label="正式 D5 措施">
      <h4>员工确认的正式措施</h4>
      {(snapshot?.owner === requests ? snapshot.measures : []).map(measure =>
        <section key={measure.measure_id} className="r6-result-item" aria-label={`正式措施 ${measure.measure_id}`}>
          <p className="r6-result-text">{measure.final_text}</p>
          <Typography.Text type="secondary">对应建议 {measure.proposal_id}</Typography.Text>
          <Typography.Text type="secondary">采纳人 {measure.adopted_by} · {measure.adopted_at}</Typography.Text>
          <div className="r6-result-actions">
            <Button aria-label={`更正与历史 ${measure.measure_id}`} onClick={() => setMeasureSelection(measure.measure_id)}>更正与历史</Button>
          </div>
        </section>)}
      <div className="r6-result-actions">
        <Typography.Text type="secondary">正式措施第 {measurePage} 页</Typography.Text>
        <Button disabled={measurePage <= 1 || locked} onClick={() => setMeasurePage(p => p - 1)}>上一页正式措施</Button>
        <Button disabled={!snapshot || measurePage * 20 >= snapshot.measureTotal || locked} onClick={() => setMeasurePage(p => p + 1)}>下一页正式措施</Button>
      </div>
    </section>}
    {snapshot?.owner===requests && measureSelection && snapshot.measures.some(item=>item.measure_id===measureSelection) && <D5MeasureCorrection capaId={capaId} measureId={measureSelection} onChanged={onChanged}/>}
    {snapshot?.owner===requests && retry && <Button disabled={busy} onClick={()=>void execute(retry)}>重试原处理</Button>}
    <p aria-live="polite" className="r6-result-status">{notice}</p>
  </Card>;
}
