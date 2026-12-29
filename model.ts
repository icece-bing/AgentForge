export type Job = {id:string, kind:string, actor?:string, status:string, created?:string, error?:string, payload:Record<string, any>, result:Record<string, any>}
export const suites: Record<string,string> = {
  'agent-regression':'跨文件基础回归','agent-event-values':'金额单位与零值','agent-event-routing':'字段新增与版本路由',
  v2:'文本审查 v2', v1:'文本审查 v1'
}
export const variants: Record<string,string> = {no_skill:'无 SOP', baseline:'原版 SOP',previous:'上次候选', candidate:'候选 SOP'}
export const roles={viewer:'只读成员',editor:'编辑成员',publisher:'发布管理员'}
export const statuses:Record<string,string>={done:'已完成',running:'运行中',queued:'排队中',cancelled:'已取消',failed:'失败',timeout:'超时',interrupted:'已中断'}
export const exercises:Record<string,string>={
 'event-legacy':'订单事件字段兼容性','event-compatible':'订单事件兼容分支','docs-global':'私有文档访问范围','docs-scoped':'仓储层权限过滤',
 'batch-nonnegative':'非负批次步长','batch-signed':'有符号批次步长','batch-zero':'零值批次步长','line-shift':'解压异常与行号',
 ...Object.fromEntries(['unit','net','retry','route'].flatMap((k,i)=>['a','b'].map(t=>[k+'-'+t,['金额换算','折后实付','投递标志','区域路由'][i]+' · '+t.toUpperCase()])))
}
export const number=(v?:number|null)=>v==null?'—':v.toLocaleString('en-US')
export const pct=(x?:number|null)=>x==null?'—':Number((x*100).toFixed(1))+'%'
export const revision=(v?:string)=>v==='legacy'?'初始版本':v==='no_skill'?'无 SOP':v?.slice(0,10)||'—'
export const date=(d?:string)=>d?d.replace('T',' ').slice(5,16):''
export const pending=(j?:Partial<Job>)=>['queued','running'].includes(j?.status||'')
export const json=(value:unknown)=>JSON.stringify(value,null,2)
export function title(j?:Job){
 if(!j)return ''
 const p=j.payload||{}
 if(j.kind==='judge')return '语义复核 · '+(p.source||'').slice(0,8)
 if(j.kind==='eval')return suites[p.dataset_version || j.result?.dataset_version || 'v1']||'独立验证'
 return exercises[p.exercise_id]||p.diff?.match(/^\+\+\+ (?:b\/)?([^\t\n]+)/m)?.[1]||'代码审查'
}
export function trialLimit(ds:any,hasBase:boolean,split:string){
 return ds?.max_calls??(ds?.counts?.[split]||0)*(hasBase?3:2)*3
}
export function metricRows(r:any){
 return Object.keys(variants).filter(k=>r.metrics?.[k]).map(key=>{
   const m=r.metrics[key], q=r.review_metrics?.[key]
   return {key,name:variants[key],...m,
    passed:m.passed??Math.round(m.task_success_rate*m.attempts),
    fp:m.false_positives??q?.fp,fn:m.false_negatives??q?.fn,
    invalid:m.invalid_outputs??q?.invalid??m.errors,
    tokens:m.known_tokens??(m.input_tokens!=null&&m.output_tokens!=null?m.input_tokens+m.output_tokens:null)}
 })
}
export function parseDiff(raw:string) {
 const files:{name:string,lines:{kind:string,old:number|null,num:number|null,text:string}[],plus:number,minus:number}[]=[]
 let file:typeof files[number]|undefined, a=0,b=0, inside=false
 const lines=raw.replace(/\r\n/g,'\n').split('\n')
 for(let i=0;i<lines.length;i++){
  const text=lines[i]
  if(text.startsWith('diff --git ')){inside=false;continue}
  if(text.startsWith('--- ')&&lines[i+1]?.startsWith('+++ ')&&(!inside||lines[i+2]?.startsWith('@@ '))){
   const from=text.slice(4).split('\t')[0], to=lines[++i].slice(4).split('\t')[0]
   file={name:(to==='/dev/null'?from:to).replace(/^[ab]\//,''),lines:[],plus:0,minus:0}
   files.push(file);inside=false;continue
  }
  const h=text.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/)
  if(h){a=+h[1];b=+h[2];inside=true}
  if(!file||!inside)continue
  const kind=h?'hunk':text[0]==='+'?'add':text[0]==='-'?'del':text[0]===' '?'same':'meta'
  if(kind==='meta'&&!text)continue
  if(kind==='add')file.plus++
  if(kind==='del')file.minus++
  file.lines.push({kind,old:['del','same'].includes(kind)?a++:null,num:['add','same'].includes(kind)?b++:null,text:['hunk','meta'].includes(kind)?text:text.slice(1)})
 }
 return files.filter(f=>f.lines.length)
}
export function colorize(line:string){
 return line.split(/("[^"\n]*"|'[^'\n]*'|#[^\n]*|\b(?:import|from|def|return|if|else|elif|class|try|except|in|or|and|not|for|as|True|False|None|\d+)\b|\b\w+(?=\())/g)
 .map((part,i)=>({part,kind:i%2===0?'':/^['"]/.test(part)?'str':part.startsWith('#')?'comment':/^(import|from|def|return|if|else|elif|class|try|except|in|or|and|not|for|as|True|False|None|\d+)$/.test(part)?'key':'fn'}))
}
export function validateFiles(files:{name:string,text:string}[]){
 if(files.length>5)throw Error('最多选择 5 个附件')
 const seen=new Set<string>()
 for(const f of files){
  if(!/^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,70}\.py$/i.test(f.name)||/^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\./i.test(f.name))throw Error('附件需为简单英文文件名的 .py 文件')
  if(seen.has(f.name.toLowerCase()))throw Error('存在重复文件名')
  if(new TextEncoder().encode(f.text).length>24576)throw Error(f.name+' 超过 24 KiB')
  seen.add(f.name.toLowerCase())
 }
}
