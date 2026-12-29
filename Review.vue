<script setup lang="ts">
import {computed,ref,nextTick} from 'vue'
import {Check,CheckCheck,CheckCircle2,ChevronDown,ChevronUp,ChevronRight,FileCode2,GitPullRequest,Clock3,Cpu,Coins,Files,Braces,ClipboardList,ShieldCheck,TriangleAlert,ArrowUpRight,FileText,Paperclip,FileSearch,Lightbulb,Terminal,ScanLine,BookOpenText,Workflow,ArrowRight,Info,Code2,FilePenLine,CircleDot,AlignLeft,Activity,Layers,ScrollText} from 'lucide-vue-next'
import type {Job} from './model'
import {parseDiff,colorize,title,revision,number,date,json} from './model'
import {demo,dialog,editable,startDraft,navigate} from './store'
const props=defineProps<{job:Job}>()
const p=props.job.payload,r=props.job.result
const diff=parseDiff(p.diff||'')
const files=p.files||[], reads=r.verified_reads||[],usage=r.usage
const findings=r.review?.findings||[]
const chosen=ref(0),highlight=ref<number|null>(null),expand=ref(false),evidence=ref(0),raw=ref(!diff.length)
const selected=computed(()=>diff[chosen.value])
const pending=['needs_context','needs_review'].includes(r.decision)
const count=usage?.total_tokens??(r.input_tokens!=null&&r.output_tokens!=null?r.input_tokens+r.output_tokens:null)
const category={ownership:'权限与数据归属',contract:'接口契约',exception_path:'异常路径'}
const labels={visible_new_line:'新侧行号已核验',file_outside_patch:'文件不在补丁中',unmapped_diff:'补丁无法映射',old_coordinate_only:'仅在旧版可见',outside_visible_hunks:'超出可见范围'}
const valid=!!r.review
const stages=computed(()=>[
 {icon:FileSearch,name:'解析变更',desc:(diff.length?diff.length+' 个变更文件':'原始 Diff'),ok:!!diff.length},
 {icon:BookOpenText,name:'读取附件',desc:files.length?reads.length+' / '+files.length+' 已验证':'纯文本审查',ok:reads.length===files.length},
 {icon:Braces,name:'输出校验',desc:valid?'结构化结果有效':'未获得有效结果',ok:valid},
 {icon:ShieldCheck,name:pending?'等待复核':'完成审查',desc:pending?'证据或定位待确认':findings.length+' 条审查意见',ok:!pending&&valid}
])
const selectedFile=computed(()=>files[evidence.value])
function switchFile(idx:number){chosen.value=idx;highlight.value=null;raw.value=false}
async function locate(f:any){
 const idx=diff.findIndex(d=>d.name===f.file)
 if(idx<0)return
 switchFile(idx);highlight.value=f.line;await nextTick()
 document.querySelector('.code .highlight')?.scrollIntoView({behavior:'smooth',block:'nearest',inline:'nearest'})
}
</script>
<template>
 <div class="panel task">
   <span class="tile"><GitPullRequest/></span>
   <div class="task-title"><div class="flex"><h2>{{title(job)}}</h2><span class="tag" :class="pending?'amber':'green'"><CheckCircle2/>{{pending?'待复核':'已完成'}}</span></div>
    <small class="sub">{{demo?'公开练习':job.id.slice(0,10)}}<i/>{{files.length?'附件审查':'文本审查'}}<i/>{{revision(p.version?.revision)}}{{date(job.created)?' · '+date(job.created):''}}</small>
   </div>
   <div class="metrics">
    <div><small><Cpu/>模型</small><b>{{r.model||'未记录'}}</b></div>
    <div><small><Clock3/>请求耗时</small><b>{{usage?.request_seconds!=null?usage.request_seconds.toFixed(2)+' s':'—'}}</b></div>
    <div><small><Coins/>Token 用量</small><b>{{number(count)}}{{usage?.unknown_usage_calls?'*':''}}</b></div>
   </div>
   <button class="icon" @click="dialog('raw')" title="查看原始记录"><Braces/></button>
 </div>
 <div class="review-layout">
  <div class="col">
   <section class="panel diff">
    <div class="card-head"><Code2/><h2>代码变更</h2>
     <span class="badge">{{diff.length}}</span><span class="spacer"></span>
     <button v-if="diff.length" class="link gray" @click="raw=!raw">{{raw?'高亮视图':'原始 Diff'}} <ChevronRight/></button>
    </div>
    <pre v-if="raw" class="raw">{{p.diff}}</pre>
    <template v-else>
     <div class="filebar"><FileCode2/>
      <select v-if="diff.length>1" aria-label="选择变更文件" :value="chosen" @change="switchFile(+($event.target as HTMLSelectElement).value)"><option v-for="(d,i) in diff" :key="i" :value="i">{{d.name}}</option></select>
      <b class="mono clip" v-else>{{selected.name}}</b><span class="spacer"></span><b class="plus">+{{selected.plus}}</b><b class="minus">−{{selected.minus}}</b>
     </div>
     <div class="code">
      <div class="row" v-for="(l,i) in selected.lines" :key="i" :class="[l.kind,{highlight:highlight!=null&&l.num===highlight}]">
       <span class="ln">{{l.old}}</span><span class="ln">{{l.num}}</span><span class="sign">{{l.kind==='add'?'+':l.kind==='del'?'−':''}}</span>
       <code v-if="l.kind==='hunk'">{{l.text}}</code>
       <code v-else><span v-for="(bit,n) in colorize(l.text)" :key="n" :class="bit.kind">{{bit.part}}</span></code>
      </div>
     </div>
    </template>
    <div class="context"><h3><AlignLeft/>审查上下文</h3><p>{{p.context||'未提供额外上下文'}}</p></div>
   </section>
   <section class="panel" v-if="files.length">
    <div class="card-head"><Paperclip/><h2>关联附件</h2><span class="badge">{{files.length}}</span><span class="spacer"></span><small :class="reads.length===files.length?'good':'warn'"><CheckCheck/>已验证读取 {{reads.length}}/{{files.length}}</small></div>
    <div class="attachment-tabs"><button v-for="(file,i) in files" :key="file.name" :class="{selected:evidence===i}" @click="evidence=i"><FileCode2/>{{file.name}}<CheckCircle2 class="good" v-if="reads.includes(file.name)"/></button></div>
    <div class="code dep"><div v-for="(l,i) in selectedFile.text.split(/\r?\n/)" :key="i" class="row"><span class="ln">{{i+1}}</span><code><span v-for="(bit,n) in colorize(l)" :key="n" :class="bit.kind">{{bit.part}}</span></code></div></div>
   </section>
  </div>
  <section class="panel findings">
   <div class="card-head"><ClipboardList/><h2>审查结果</h2><span class="badge" :class="{warm:findings.length}">{{findings.length}}</span><div class="spacer"></div><span class="tag green" v-if="r.exercise_score?.passed"><Check/>回归通过</span><span class="tag amber" v-else-if="r.exercise_score">回归未通过</span></div>
   <div class="alert" v-if="pending">{{r.decision==='needs_context'?'上下文不足，请复核读取记录。'+(r.missing_reads||[]).join('、'):'行号或补丁未能核验，以下意见为草稿。'}}</div>
   <div v-if="!findings.length" class="blank"><component :is="pending?Info:ShieldCheck"/><h3>{{pending?'需要复核':valid?'本次范围内未发现问题':'暂无有效结果'}}</h3><small>{{r.output_error||''}}</small></div>
   <article v-for="(f,i) in findings" :key="i">
    <div class="issue-top"><span class="issue-icon"><TriangleAlert/></span><h3>{{category[f.category]||f.category}}</h3><span class="spacer"></span><small class="mono">#{{String(i+1).padStart(2,'0')}}</small></div>
    <button class="location" :disabled="!diff.some(d=>d.name===f.file&&d.lines.some(l=>l.num===f.line))" :title="labels[r.locations?.[i]?.status]||'定位到代码'" @click="locate(f)"><FileCode2/>{{f.file}}:{{f.line}} <ArrowUpRight/></button>
    <h4>问题依据</h4><p>{{f.reason}}</p>
    <div class="advice"><h3><Lightbulb/>修复建议</h3><p>{{f.suggestion}}</p></div>
    <small v-if="r.locations?.[i]" :class="r.locations[i].status==='visible_new_line'?'good':'warn'"><ScanLine/>{{labels[r.locations[i].status]}}</small>
   </article>
   <div class="card-foot" v-if="!pending&&valid&&(demo||editable)"><button class="btn wide" @click="startDraft(job)"><FilePenLine/>基于此审查起草 SOP</button></div>
  </section>
 </div>
 <section class="panel trace">
  <div class="card-head"><Workflow/><h2>执行记录</h2><small v-if="usage">{{usage.calls}} 次模型调用</small><span class="spacer"></span><button class="link gray" @click="expand=!expand">{{expand?'收起':'查看详情'}}<component :is="expand?ChevronUp:ChevronDown"/></button></div>
  <div class="steps"><div v-for="(s,i) in stages" class="step" :key="i"><span class="step-icon" :class="{bad:!s.ok}"><component :is="s.icon"/></span><div><b>{{s.name}}</b><small>{{s.desc}}</small></div></div></div>
  <div v-if="expand" class="tracebody">
    <div v-for="(request,i) in r.tool_requests" :key="i"><Terminal/> read_file <code>{{request}}</code></div>
    <div v-for="(c,i) in r.corrections" :key="'c'+i">纠错 {{i+1}} · {{c==='missing_reads'?'补读遗漏附件':'重新生成结构化结果'}}</div>
    <p>输出格式 {{r.output_format||'—'}}　结束原因 {{r.finish_reason||'—'}}　请求预算 {{r.max_calls??'—'}}　未知用量请求 {{usage?.unknown_usage_calls??'—'}}</p>
    <pre>{{json(usage?.tokens||{input:r.input_tokens,output:r.output_tokens})}}</pre>
  </div>
 </section>
</template>