<script setup lang="ts">
import {computed,ref} from 'vue'
import {FlaskConical,ArrowUpRight,ShieldCheck,Scale,ChevronDown,ChevronRight,BarChart3,ClipboardList,Braces,FileCheck2,Layers3,TriangleAlert,CheckCircle2,ChartColumn,Search,ListFilter,GitCompareArrows,FileSearch} from 'lucide-vue-next'
import RateChart from './RateChart.vue'
import {title,variants,json,pct,number,metricRows,exercises} from './model'
import type {Job} from './model'
import {dialog,gated,editable,toRelease,navigate,demo,publisher} from './store'
const {job}=defineProps<{job:Job}>()
const r=job.result,p=job.payload, judge=job.kind==='judge',reg=(r.dataset_version||p.dataset_version||'').startsWith('agent-')
const metrics=judge?[]:metricRows(r), verdicts=Object.values<any>(r.comparisons||{})
const qualifies=!reg&&p.split==='test'&&r.test_reused===false&&verdicts.length>0&&verdicts.every(x=>x.verdict==='improved_on_this_benchmark'&&!x.hard_regressions?.length)
const compare=metrics.find(x=>x.key==='baseline')||metrics[0],candidate=metrics.find(x=>x.key==='candidate')
const delta=compare&&candidate?(candidate.task_success_rate-compare.task_success_rate)*100:null
const count=(key:string)=>metrics.some(m=>m[key]==null)?'—':number(metrics.reduce((n,m)=>n+m[key],0))
const filter=ref('all'),query=ref(''),which=ref('all'),limit=ref(12),expanded=ref('')
const passes=(c:any)=>judge?!c.skip&&!c.error&&!!c.assessments?.every(a=>a.reason==='pass'&&a.suggestion==='pass'):c.passed
const rows=computed(()=>(r.cases||[]).filter(c=>(which.value==='all'||c.variant===which.value)
 &&(filter.value==='all'||(filter.value==='skip'?c.skip:!c.skip&&passes(c)===(filter.value==='pass')))
 &&(c.case_id+' '+(exercises[c.case_id]||'')).toLowerCase().includes(query.value.toLowerCase())))
const labels={pass:'通过',fail:'错误',uncertain:'待确认',missing_reads:'缺少读取证据',no_findings:'未报告问题',invalid_source:'无效输出'}
const peers=(row:any)=>Object.keys(variants).map(k=>r.cases.find((c:any)=>c.case_id===row.case_id&&c.repeat===row.repeat&&c.variant===k)).filter(Boolean)
function findings(row:any){
 try{const f=JSON.parse(row.response.trim().replace(/^```(?:json)?\s*|\s*```$/gi,'')).findings
  return Array.isArray(f)&&f.every(x=>x&&typeof x.reason==='string')?f:null
 }catch{return null}
}
const pretty=(s:string)=>{try{return json(JSON.parse(s))}catch{return s}}
</script>
<template>
 <div class="panel task">
  <span class="tile"><component :is="judge?Scale:FlaskConical"/></span>
  <div class="task-title"><div class="flex"><h2>{{title(job)}}</h2><span class="tag green"><CheckCircle2/>已完成</span></div>
   <small class="sub">{{judge?'LLM Judge':reg?'跨文件回归':p.split==='test'?'保留集':'开发集'}}<i/>{{r.model||r.settings?.model||r.cases?.[0]?.model||'未记录'}}<i/>{{judge?r.calls:(r.cases||[]).length}} {{judge?'次复核':'个任务'}}</small>
  </div><span class="spacer"></span>
  <div class="actions"><button v-if="judge" class="btn" @click="navigate('eval',p.source)">查看原评测</button>
   <button v-else-if="demo||editable" class="btn" @click="gated('judge')"><Scale/>Judge 复核</button>
   <button v-if="!judge&&!reg&&p.split==='test'&&publisher" class="btn" @click="toRelease(job)"><FileCheck2/>转到发布核验</button>
   <button class="icon" title="原始记录" @click="dialog('raw')"><Braces/></button></div>
 </div>
 <template v-if="!judge">
  <div class="analysis-grid">
   <section class="panel"><div class="card-head"><ChartColumn/><h2>任务通过率</h2><span class="spacer"></span><small>按版本对比</small></div><RateChart :rows="metrics"/></section>
   <section class="panel"><div class="card-head"><GitCompareArrows/><h2>候选表现</h2><span class="spacer"></span><span class="tag" :class="qualifies?'green':'amber'">{{reg?'仅供回归':r.test_reused?'已曝光':qualifies?'待核验':'不可直接发布'}}</span></div>
    <div class="delta"><strong :class="delta&&delta<0?'negative':''">{{delta===null?'—':(delta>0?'+':'')+Number(delta.toFixed(2))}}</strong><span>个百分点</span><p>相对{{compare?.name}}的任务通过率变化</p></div>
    <p class="inset">{{reg?'公开练习用于定位差异，不能作为正式发布凭证。':p.split!=='test'?'开发集仅用于调试候选。':r.test_reused?'本次已复用曝光过的保留集。':qualifies?'请到版本管理核验证据后再发布。':'未通过全部对照组的改进条件。'}}</p>
   </section>
  </div>
  <section class="panel"><div class="card-head"><BarChart3/><h2>指标对照</h2><div class="spacer"></div><small>{{count('tokens')}} Tokens</small></div>
   <div class="tablewrap"><table><thead><tr><th>审查版本</th><th>通过 / 总数</th><th>通过率</th><th>误报</th><th>漏报</th><th>{{reg?'完整读取':'召回率'}}</th><th>无效输出</th><th>{{reg?'模型请求':'平均耗时'}}</th><th>Tokens</th></tr></thead>
    <tbody><tr v-for="m in metrics" :key="m.key" :class="{tint:m.key==='candidate'}"><th>{{m.name}}</th><td>{{m.passed}} / {{m.attempts}}</td><td><b>{{pct(m.task_success_rate)}}</b></td><td>{{number(m.fp)}}</td><td>{{number(m.fn)}}</td><td>{{pct(m.required_read_rate??r.review_metrics?.[m.key]?.recall)}}</td><td>{{number(m.invalid)}}</td><td>{{reg?number(m.model_calls):m.average_latency_ms!=null?Math.round(m.average_latency_ms)+' ms':'—'}}</td><td>{{number(m.tokens)}}{{m.usage_complete===false?'*':''}}</td></tr></tbody>
   </table></div>
   <div class="notes" v-if="metrics.some(m=>m.usage_complete===false||m.agent_errors)">* 用量可能不完整，执行异常请查看逐题记录。</div>
   <details v-if="r.comparisons"><summary>分组统计与未通过原因</summary><pre>{{json(r.comparisons)}}</pre></details>
  </section>
 </template>
 <section class="panel" v-else>
  <div class="card-head"><Scale/><h2>理由与建议复核</h2><span class="spacer"></span><small>{{number(r.known_tokens)}} Tokens</small></div>
  <div class="tablewrap"><table><thead><tr><th>版本</th><th>已评分 / 可评</th><th>理由通过</th><th>建议通过</th><th>均通过</th><th>错误</th><th>待确认</th><th>异常</th></tr></thead>
  <tbody><tr v-for="(m,k) in r.metrics" :key="k"><th>{{variants[k]||k}}</th><td>{{m.rated_findings}} / {{m.eligible_findings}}</td><td>{{m.reason_pass}}</td><td>{{m.suggestion_pass}}</td><td>{{m.both_pass}}</td><td>{{m.failed}}</td><td>{{m.uncertain}}</td><td>{{m.judge_errors}}</td></tr></tbody></table></div>
  <div class="notes">仅复核已报告的意见，空结果跳过，不改变发布资格。未记录用量的请求 {{r.unknown_usage_calls??0}} 次。</div>
 </section>
 <section class="panel">
  <div class="card-head"><ClipboardList/><h2>逐题结果</h2><span class="badge">{{rows.length}}</span><span class="spacer"></span>
   <div class="filters"><input aria-label="搜索案例" v-model="query" placeholder="搜索案例"><select v-model="which" aria-label="筛选版本"><option value="all">全部版本</option><option v-for="k in Object.keys(r.metrics||{})" :key="k" :value="k">{{variants[k]||k}}</option></select>
   <select v-model="filter" aria-label="筛选结果"><option value="all">全部结果</option><option value="fail">未通过</option><option value="pass">已通过</option><option v-if="judge" value="skip">已跳过</option></select></div>
  </div>
  <template v-for="(c,i) in rows.slice(0,limit)" :key="c.case_id+c.variant+c.repeat">
   <button class="resultrow" @click="expanded=expanded===c.case_id+c.variant+c.repeat?'':c.case_id+c.variant+c.repeat">
    <span class="tag" :class="c.skip?'':passes(c)?'green':'amber'">{{c.skip?'已跳过':passes(c)?'已通过':'未通过'}}</span>
    <b>{{exercises[c.case_id]||c.case_id}}</b><span>{{variants[c.variant]||c.variant}}</span><small>第 {{c.repeat+(reg||p.dataset_version?.startsWith('agent-')?0:1)}} 次</small>
    <span v-if="reg">{{c.missing_reads?.length?'缺少读取':c.score?'误报 '+c.score.fp+' · 漏报 '+c.score.fn:c.decision}}</span>
    <component :is="expanded===c.case_id+c.variant+c.repeat?ChevronDown:ChevronRight"/>
   </button>
   <div class="rowdetails" v-if="expanded===c.case_id+c.variant+c.repeat">
    <small>{{c.case_id}}　{{c.finish_reason}}　{{c.error||labels[c.skip]||''}}</small>
    <p v-if="reg">已读取 {{c.verified_reads?.join('、')||'无'}}　缺失 {{c.missing_reads?.join('、')||'无'}}　纠错 {{c.corrections?.length??'—'}} 次</p>
    <template v-if="judge"><article v-for="a in c.assessments" :key="a.index"><b>{{c.findings[a.index].file}}:{{c.findings[a.index].line}}</b>
    <p>理由（{{labels[a.reason]}}）{{c.findings[a.index].reason}}</p><p>建议（{{labels[a.suggestion]}}）{{c.findings[a.index].suggestion}}</p><p>裁判依据　{{a.evidence}}</p></article></template>
    <div v-else class="peer-grid">
     <section v-for="other in peers(c)" :key="other.variant" class="peer" :class="{focus:other.variant===c.variant}">
      <div class="flex"><b>{{variants[other.variant]}}</b><span class="spacer"></span><small :class="other.passed?'good':'warn'">{{other.passed?'通过':'未通过'}}</small></div>
      <template v-if="findings(other)">
       <p v-if="!findings(other)?.length">未报告问题</p>
       <div v-for="(item,idx) in findings(other)" :key="idx">
        <small class="mono">{{item.file}}:{{item.line}} · {{item.category}}</small>
        <p>{{item.reason}}</p><p class="fix">{{item.suggestion}}</p>
       </div>
      </template>
      <pre v-else>{{pretty(other.response)||other.error||'无模型输出'}}</pre>
     </section>
    </div>
   </div>
  </template><div class="notes" v-if="!rows.length">无匹配案例</div>
  <button class="link more" v-if="rows.length>limit" @click="limit+=24">加载更多结果 <ChevronDown/></button>
 </section>
</template>