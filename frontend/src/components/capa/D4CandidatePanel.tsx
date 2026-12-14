import {useTranslation} from 'react-i18next';
import {type ComponentRef,useEffect,useRef,useState} from 'react';
import {Button,Card,Checkbox,Input,Tag,Typography,theme} from 'antd';
import * as api from '../../api/capaR6';
import {useCapaCredentialIdentity} from './useCapaViewRequests';
import {boundedR6,useR6Resource} from './useR6Resource';
import CapaSourceDetails from './CapaSourceDetails';
import './R6ResultPanel.css';
interface Props {capaId:string;taskId?:string;onChanged?:()=>void;onLockChange?:(locked:boolean)=>void;}
const labels = {pending:'待确认',adopted:'已填入 D4',withdrawn:'已撤回',superseded:'已替代'};
export default function D4CandidatePanel(props:Props){
 const {identity}=useCapaCredentialIdentity();return <Panel key={JSON.stringify([identity,props.capaId,props.taskId])} {...props}/>;
}
function Panel({capaId,taskId,onChanged,onLockChange}:Props){
 const {t}=useTranslation('capa');
 const {token}=theme.useToken();
 const [page,setPage]=useState(1);
 const resource=useR6Resource(capaId,String(page),signal=>api.listD4Candidates(capaId,page,signal,taskId),taskId?'':undefined);
 useEffect(()=>{onLockChange?.(resource.busy||!!resource.retry);},[onLockChange,resource.busy,resource.retry]);
 const editor=useRef<ComponentRef<typeof Input.TextArea>>(null);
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

 const locked=resource.busy||!!resource.retry;

 function confirm(value:api.D4Confirmation){
  const body={
   operation_key:crypto.randomUUID(),
   expected_material_version:value.material_version,
   expected_candidate_version:value.candidate_version,
   mode,
   final_text:final,
  };
  void resource.execute(async signal=>{
   await api.confirmD4(capaId,value.candidate_id,body,signal);
   if(!signal.aborted)onChanged?.();
  });
 }

 return <Card className="r6-result-panel" size={taskId?'small':undefined} title={taskId?undefined:t('r6.candidateTitle')}>
  {!taskId&&<>
   <Typography.Text type="secondary">候选确认与验证、来源证明分别处理。新增事实请先维护 D2、D3 或 FMEA，再重新捕获。证明不足时请手工维护 D5。</Typography.Text>
   <div className="r6-result-actions"><Button disabled={locked} onClick={resource.refresh}>刷新候选</Button></div>
  </>}
  {resource.data?.items.length===0&&<p>{taskId?'当前任务没有可见候选。':'当前没有可见的根因候选。'}</p>}
  {(resource.data?.items??[]).map((item,index,items)=>{
   const id=item.candidate_id;
   const number=items.length>1||page>1?(page-1)*20+index+1:null;
   const confirmation=current?.candidate_id===id?current:null;
   const sourceOpen=source===id;
   const confirmDisabled=locked||!boundedR6(final)||(mode==='replace'&&!replace);
   const evidenceGroups=[
    {label:'支持依据',items:item.supporting},
    {label:'反对依据',items:item.opposing},
    {label:'待补充',items:item.missing_information},
   ].filter(group=>group.items.length);
   return <section key={id} className="r6-result-item">
    <div className="r6-result-heading">
     <h3>{item.state==='adopted'?'候选原文':'根因候选'} {number}</h3>
     <Tag color={item.state==='pending'?'gold':undefined}>{labels[item.state]}</Tag>
     {item.can_confirm&&confirmation?.can_confirm!==false&&<Button size="small" type={confirmation?'link':'primary'}
      aria-label={`核对并确认 ${id}`} disabled={locked} style={{color:locked||confirmation?undefined:token.colorBgContainer}}
      onClick={()=>confirmation?editor.current?.focus():void open(item)}>{confirmation?'编辑':'核对并确认'}</Button>}
     <Button size="small" type="link" aria-label={taskId?'查看依据':`依据详情 ${id}`} aria-expanded={sourceOpen} onClick={()=>setSource(sourceOpen?null:id)}>
      {sourceOpen?'收起依据':'查看依据'}
     </Button>
    </div>
    {confirmation
     ? <section className="r6-result-form" aria-label="根因确认表单">
      {mode==='replace'&&<div className="r6-result-confirm">
       <Typography.Text strong>当前全文</Typography.Text>
       <p className="r6-result-text">{confirmation.current_root_text||'当前没有正式根因。'}</p>
      </div>}
      <label className="r6-result-field">
       <Typography.Text strong>{mode==='replace'?'替换后全文':'最终根因'}</Typography.Text>
       <Input.TextArea ref={editor} className="r6-result-editor" aria-label="最终根因" autoSize={{minRows:2,maxRows:6}}
        value={final} disabled={locked||!confirmation.can_confirm} onChange={e=>{setFinal(e.target.value);setReplace(false);}}/>
      </label>
      {final!==item.original_text&&<details>
       <summary>查看候选原文</summary>
       <p className="r6-result-text">{item.original_text}</p>
      </details>}
      <div className="r6-result-confirm">
       <div className="r6-result-actions">
        <label className="r6-result-actions">
         <select className="r6-result-mode" aria-label="写入方式" value={mode} disabled={locked||!confirmation.can_confirm}
         style={{background:token.colorBgContainer,color:token.colorText,borderColor:token.colorBorder}}
         onChange={e=>{setMode(e.target.value as typeof mode);setReplace(false);}}>
         <option value="append">追加</option>
         <option value="replace">替换全文</option>
         </select>
        </label>
        {confirmation.can_confirm&&<Button type="primary" disabled={confirmDisabled}
         style={{color:confirmDisabled?undefined:token.colorBgContainer}}
         onClick={()=>confirm(confirmation)}>{taskId?'是，填入 D4':'确认正式根因'}</Button>}
        {taskId&&<Button disabled={locked} onClick={()=>{selectedCandidate.current=null;setContext(null);setFinal('');}}>暂不填入</Button>}
       </div>
       {mode==='replace'&&<Checkbox aria-label="已核对全文替换差异" disabled={locked||!confirmation.can_confirm}
        checked={replace} onChange={e=>setReplace(e.target.checked)}>已核对全文替换差异</Checkbox>}
       {!confirmation.can_confirm&&<Typography.Text type="secondary">当前材料或权限不允许填写此根因。</Typography.Text>}
       {taskId&&confirmation.can_confirm&&<p>填入后仍需在报告中验证根因。</p>}
      </div>
     </section>
     : <Typography.Paragraph className="r6-result-text" style={{margin:0}}
        ellipsis={{rows:3,expandable:true,symbol:'展开全文'}}>{item.original_text}</Typography.Paragraph>}
    {!taskId&&item.state==='adopted'&&<Typography.Text type="secondary">请在报告中查看最终根因和验证记录。</Typography.Text>}
    {evidenceGroups.length>0&&<details>
     <summary>{evidenceGroups.map(group=>group.label+' '+group.items.length+' 项').join(' · ')}</summary>
     <div className="r6-result-evidence">
      {evidenceGroups.map(group=><section key={group.label} aria-label={group.label}>
       <h4>{group.label}</h4>
       <ul>{group.items.map((entry,entryIndex)=><li key={entryIndex}>{entry}</li>)}</ul>
      </section>)}
     </div>
    </details>}
    {sourceOpen&&<CapaSourceDetails capaId={capaId} kind="d4-candidate" itemId={id} parentText={item.original_text}/>}
    {!taskId&&item.can_withdraw&&<>
     <label className="r6-result-field">撤回原因
      <Input.TextArea className="r6-result-editor" aria-label={`撤回原因 ${id}`} autoSize={{minRows:2,maxRows:6}}
       disabled={locked} value={reasons[id]??''} onChange={e=>setReasons({...reasons,[id]:e.target.value})}/>
     </label>
     <div className="r6-result-actions"><Button aria-label={`撤回 ${id}`} disabled={locked||!boundedR6(reasons[id]??'')}
      onClick={()=>{const body={operation_key:crypto.randomUUID(),reason:reasons[id]};void resource.execute(signal=>api.withdrawD4(capaId,id,body,signal));}}>撤回</Button></div>
    </>}
   </section>;
  })}
  {(!taskId||page>1||(resource.data?.items.length??0)>=20)&&<div className="r6-result-actions">
   <Typography.Text type="secondary">候选第 {page} 页</Typography.Text>
   <Button disabled={page===1||locked} onClick={()=>setPage(p=>p-1)}>上一页候选</Button>
   <Button disabled={(resource.data?.items.length??0)<20||locked} onClick={()=>setPage(p=>p+1)}>下一页候选</Button>
  </div>}
  {resource.data&&resource.retry&&<div className="r6-result-actions"><Button disabled={resource.busy}
   onClick={()=>void resource.execute(resource.retry!.run)}>重试原请求</Button></div>}
  <p role="status" className="r6-result-status">{resource.notice}</p>
 </Card>;
}
