import {computed,ref,shallowRef} from 'vue'
import type {Job} from './model'
import {pending,roles,title} from './model'
import samples from './sample.json'

const exampleJobs = samples as unknown as Job[]
const mock = {project:'AgentForge',actor:{name:'演示工作区',role:'viewer'},jobs:exampleJobs,history:[],audit:[],candidates:[],active:{revision:'legacy'},active_attachments:{revision:'legacy'}}
let token='', epoch=0, generation=0, refreshId=0
const cache=new Map<string,Job>()
export const state=shallowRef<any>(mock), demo=ref(true), page=ref('review'), modal=ref(''), current=shallowRef<Job>(), loading=ref(false)
export const error=ref(''),busy=ref(false), offline=ref(''), receipt=ref<any>(), draft=ref({instructions:'',source:''})
export const releaseForm=ref({candidate:'',job:'',revision:''})
export const editable=computed(()=>!demo.value&&['editor','publisher'].includes(state.value.actor.role))
export const publisher=computed(()=>!demo.value&&state.value.actor.role==='publisher')
export const role=computed(()=>roles[state.value.actor.role as keyof typeof roles]||'访客')
export const records=computed<Job[]>(()=>state.value.jobs.map((j:Job)=>cache.get(j.id)||j))
export const isRecord=(j:Job,kind:string)=>kind==='review'?j.kind==='review':j.kind!=='review'
export const recent=computed(()=>records.value.filter(j=>isRecord(j,page.value)))
const last:Record<string,string>={}
export const formatTitle=(j?:Job)=>j?.payload?title(j):j?.kind==='judge'?'语义复核':j?.kind==='review'?'代码审查':'SOP 评测'
export function dialog(name:string){error.value='';modal.value=name}
export function gated(name:string){dialog(demo.value?'login':name)}
export async function api(path:string,data:any={},key=token){
 if(!key)throw Error('请先连接项目')
 const version=epoch
 const response=await fetch('/api/'+path,{method:'POST',headers:{'Authorization':'Bearer '+key,'Content-Type':'application/json'},body:JSON.stringify(data),cache:'no-store',signal:AbortSignal.timeout(30000)})
 if(version!==epoch)throw Error('连接已切换')
 if(response.status===401)throw Error('成员密钥无效，请重新连接')
 const body=await response.json()
 if(!response.ok)throw Error(body.error||'请求失败')
 return body
}
export async function act(fn:()=>Promise<unknown>){
 if(busy.value)return
 busy.value=true;error.value=''
 try{await fn()}catch(e){error.value=e instanceof Error?e.message:'操作失败'}finally{busy.value=false}
}
export async function refresh(){
 if(demo.value)return
 const request=++refreshId, data=await api('state')
 if(request!==refreshId)return
 state.value=data;offline.value=''
 const now=current.value
 if(now&&pending(now))await select(now.id,true)
}
export async function select(id:string,silent=false){
 const seq=++generation
 if(!silent){loading.value=true;current.value=undefined;error.value=''}
 try{
  const job=demo.value?exampleJobs.find(j=>j.id===id):(cache.get(id)||await api('job',{id}))
  if(seq!==generation||!job)return
  if(!demo.value&&!pending(job)){
    if(cache.size>=24)cache.delete(cache.keys().next().value!)
    cache.set(job.id,job)
    state.value={...state.value}
  }
  current.value=job;last[page.value]=id
 }catch(e){if(seq===generation)error.value=(e as Error).message}
 finally{if(seq===generation)loading.value=false}
}
export function navigate(target:string,id?:string){
 ++generation;loading.value=false;dialog('');page.value=target;current.value=undefined
 if(['review','eval'].includes(target)){
   const next=id||last[target]||(demo.value&&target==='review'?'sample-event-legacy':recent.value[0]?.id)
   if(next)void select(next)
 }
 window.scrollTo(0,0)
}
function clear(){
 epoch++;generation++;cache.clear();delete last.review;delete last.eval
 receipt.value=undefined;releaseForm.value={candidate:'',job:'',revision:''};draft.value={instructions:'',source:''}
 offline.value=''
}
export async function login(value:string){
 const data=await api('state',{},value.trim())
 clear();token=value.trim();demo.value=false;state.value=data;navigate(page.value)
}
export function logout(){
 clear();token='';demo.value=true;state.value=mock;navigate('review')
}
export function startDraft(from?:Job){
 draft.value={source:from?.id||'',instructions:state.value.active.instructions||''}
 gated('draft')
}
export async function enqueue(endpoint:string,payload:any){
 const result=await api(endpoint,payload)
 navigate(endpoint==='review'?'review':'eval',result.id)
 await refresh()
}
export function toRelease(j:Job){
 releaseForm.value={candidate:j.payload.candidate,job:j.id,revision:''}
 receipt.value=undefined;navigate('release')
}
export async function poll(){
 if(demo.value||busy.value||document.hidden||loading.value)return
 try{await refresh()}catch(e){if(!demo.value)offline.value=(e as Error).message}
}
