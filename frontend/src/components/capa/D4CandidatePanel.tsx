import {useTranslation} from 'react-i18next';
import {useEffect,useRef,useState} from 'react';
import {Button,Card,Input} from 'antd';
import * as api from '../../api/capaR6';
import {useCapaCredentialIdentity} from './useCapaViewRequests';
import {boundedR6,useR6Resource} from './useR6Resource';
import CapaSourceDetails from './CapaSourceDetails';
interface Props {capaId:string;taskId?:string;onChanged?:()=>void;onLockChange?:(locked:boolean)=>void;}
const labels = {pending:'待确认',adopted:'已确认',withdrawn:'已撤回',superseded:'已替代'};
export default function D4CandidatePanel(props:Props){
 const {identity}=useCapaCredentialIdentity();return <Panel key={JSON.stringify([identity,props.capaId,props.taskId])} {...props}/>;
}
function Panel({capaId,taskId,onChanged,onLockChange}:Props){
 const {t}=useTranslation('capa');
 const [page,setPage]=useState(1);
 const resource=useR6Resource(capaId,String(page),signal=>api.listD4Candidates(capaId,page,signal,taskId));
 useEffect(()=>{onLockChange?.(resource.busy||!!resource.retry);},[onLockChange,resource.busy,resource.retry]);
 const selectedCandidate=useRef<string|null>(null);
 const promptedCandidate=useRef<string|null>(null);
 const contextRequest=useRef<{cancel:()=>void}|null>(null);
 const [context,setContext]=useState<{value:api.D4Confirmation;epoch:number}|null>(null);
 const [final,setFinal]=useState('');const [mode,setMode]=useState<'append'|'replace'>('append');const [replace,setReplace]=useState(false);
 const [reasons,setReasons]=useState<Record<string,string>>({});const [source,setSource]=useState<string|null>(null);
 useEffect(()=>{contextRequest.current?.cancel();selectedCandidate.current=null;setContext(null);setFinal('');setReasons({});setSource(null);},[resource.cleared]);
 useEffect(()=>()=>contextRequest.current?.cancel(),[]);
 const current=context?.epoch===resource.cleared&&context.value.candidate_id===selectedCandidate.current?context.value:null;
 async function open(item:api.D4Candidate, automatic=false){
  contextRequest.current?.cancel();
  selectedCandidate.current=item.candidate_id;
  setContext(null);setFinal('');setMode('append');setReplace(false);
  const req=resource.requests.begin();contextRequest.current=req;
  const currentSelection=()=>req.current()&&selectedCandidate.current===item.candidate_id&&contextRequest.current===req;
  try{
   const value=await api.getD4Confirmation(capaId,item.candidate_id,req.signal);
   if(currentSelection()){setContext({value,epoch:resource.cleared});setFinal(item.original_text);}
  }catch{if(currentSelection()){setContext(null);setFinal('');if(!automatic)resource.refresh();}}
  finally{req.finish();}
 }
 useEffect(()=>{
  const items=resource.data?.items;
  if(taskId&&items?.length===1&&items[0].can_confirm){
   const key=JSON.stringify([items[0].candidate_id,resource.cleared]);
   if(resource.cleared>0&&promptedCandidate.current!==key){
    promptedCandidate.current=key;
    void open(items[0],true);
   }
  }
 },[taskId,resource.data,resource.cleared]);

 return <Card size={taskId?'small':undefined} title={taskId?'核对根因候选':t("r6.candidateTitle")}>
 {taskId?<p>填写根因后，请在报告中独立录入验证。</p>:<>
 <p>候选确认与验证、来源证明分别处理。新增事实请先维护 D2/D3/FMEA，再重新捕获；证明不足时请手工维护 D5。</p>
 <Button disabled={resource.busy||!!resource.retry} onClick={resource.refresh}>刷新候选</Button></>}
 {resource.data?.items.length===0&&<p>{taskId?'当前任务没有可见候选。':'当前没有可见的根因候选。'}</p>}
 {(resource.data?.items??[]).map((item,index)=><section key={item.candidate_id} style={{marginBlock:16,overflowWrap:'anywhere'}}>
 <strong>根因候选 {(page-1)*20+index+1} · {labels[item.state]}</strong>
 <p style={{whiteSpace:'pre-wrap'}}>{item.original_text}</p>
 {!!item.supporting.length&&<p>支持依据 · {item.supporting.join('；')}</p>}
 {!!item.opposing.length&&<p>反对依据 · {item.opposing.join('；')}</p>}
 {!!item.missing_information.length&&<p>待补充 · {item.missing_information.join('；')}</p>}
 <Button aria-label={taskId?'查看依据':`依据详情 ${item.candidate_id}`} onClick={()=>setSource(item.candidate_id)}>查看依据</Button>
 {item.can_confirm&&<Button aria-label={`核对并确认 ${item.candidate_id}`} disabled={resource.busy||!!resource.retry} onClick={()=>void open(item)}>核对并确认</Button>}
 {!taskId&&item.can_withdraw&&<><textarea aria-label={`撤回原因 ${item.candidate_id}`} disabled={resource.busy||!!resource.retry} value={reasons[item.candidate_id]??''} onChange={e=>setReasons({...reasons,[item.candidate_id]:e.target.value})}/><Button aria-label={`撤回 ${item.candidate_id}`} disabled={resource.busy||!!resource.retry||!boundedR6(reasons[item.candidate_id]??'')} onClick={()=>{const body={operation_key:crypto.randomUUID(),reason:reasons[item.candidate_id]};void resource.execute(signal=>api.withdrawD4(capaId,item.candidate_id,body,signal));}}>撤回</Button></>}
 </section>)}
 {resource.data&&current&&<section aria-label="根因确认表单">
 <label>最终根因<Input.TextArea aria-label="最终根因" autoSize={{minRows:3}} value={final} disabled={resource.busy||!!resource.retry||!current.can_confirm} onChange={e=>setFinal(e.target.value)}/></label>
 <label>写入方式<select aria-label="写入方式" value={mode} disabled={resource.busy||!!resource.retry} onChange={e=>{setMode(e.target.value as typeof mode);setReplace(false);}}><option value="append">追加</option><option value="replace">替换全文</option></select></label>
 {mode==='replace'&&<><h4>当前全文 → 替换后全文</h4><pre>{current.current_root_text}</pre><pre>{final}</pre><label><input type="checkbox" aria-label="已核对全文替换差异" checked={replace} onChange={e=>setReplace(e.target.checked)}/>已核对全文替换差异</label></>}
 {taskId&&<p>将上述根因填入 D4 吗？</p>}
 {current.can_confirm&&<Button type={taskId?'primary':undefined} disabled={resource.busy||!!resource.retry||!boundedR6(final)||(mode==='replace'&&!replace)} onClick={()=>{const body={operation_key:crypto.randomUUID(),expected_material_version:current.material_version,expected_candidate_version:current.candidate_version,mode,final_text:final};void resource.execute(async signal=>{await api.confirmD4(capaId,current.candidate_id,body,signal);if(!signal.aborted)onChanged?.();});}}>{taskId?'是，填入 D4':'确认正式根因'}</Button>}
 {taskId&&<Button disabled={resource.busy||!!resource.retry} onClick={()=>{selectedCandidate.current=null;setContext(null);setFinal('');}}>暂不填入</Button>}
 </section>}
 {resource.data&&source&&<CapaSourceDetails capaId={capaId} kind="d4-candidate" itemId={source}/>}
 {(!taskId||page>1||(resource.data?.items.length??0)>=20)&&<><p>候选第 {page} 页</p><Button disabled={page===1||resource.busy||!!resource.retry} onClick={()=>setPage(p=>p-1)}>上一页候选</Button><Button disabled={(resource.data?.items.length??0)<20||resource.busy||!!resource.retry} onClick={()=>setPage(p=>p+1)}>下一页候选</Button></>}
 {resource.data&&resource.retry&&<Button disabled={resource.busy} onClick={()=>void resource.execute(resource.retry!.run)}>重试原请求</Button>}<p role="status">{resource.notice}</p>
 </Card>;
}
