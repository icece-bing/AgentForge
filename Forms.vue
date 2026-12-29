<script setup lang="ts">
import {ref,computed,onMounted,watch} from 'vue'
import {Play,FileUp,X,Info,Save,FlaskConical,CheckCircle2} from 'lucide-vue-next'
import {modal,api,act,busy,dialog,state,draft,current,refresh,navigate,enqueue,error,releaseForm} from './store'
import {validateFiles,trialLimit,suites,exercises} from './model'
const example=ref('event-legacy'), loaded=ref(''),diff=ref(''),context=ref(''),files=ref<{name:string,text:string}[]>([])
const suite=ref('agent-regression'),split=ref('dev'),profile=ref('auto'),budget=ref<number>(),candidate=ref(releaseForm.value.candidate||state.value.candidates[0]?.candidate_id||'')
const selected=computed(()=>state.value.candidates.find(x=>x.candidate_id===candidate.value))
const ds=computed(()=>state.value.datasets[suite.value]),reg=computed(()=>suite.value.startsWith('agent-'))
const required=computed(()=>trialLimit(ds.value,selected.value?.has_baseline!==false,split.value))
watch([suite,split,candidate],()=>budget.value=undefined)
const versions=ref<any>(),plan=ref<any>(),source=current.value?.id
onMounted(()=>{
 if(modal.value==='judge')act(async()=>plan.value=await api('judge-plan',{source}))
 if(modal.value==='compare')act(async()=>versions.value=await api('version',{candidate:candidate.value}))
})
function loadExample(){act(async()=>{
 if((diff.value||context.value||files.value.length)&&!confirm('载入练习将替换本次表单内容，继续吗？'))return
 const id=example.value,d=await api('example',{exercise_id:id})
 loaded.value=id;diff.value=d.diff;context.value=d.context;files.value=d.files||[]
})}
function upload(e:Event){
 const target=e.target as HTMLInputElement, chosen=Array.from(target.files||[]);target.value=''
 act(async()=>{
  if(chosen.length+files.value.length>5)throw Error('最多 5 个附件')
  if(chosen.some(f=>f.size>24576))throw Error('单个附件不能超过 24 KiB')
  const next=[...files.value,...await Promise.all(chosen.map(async f=>({name:f.name,text:await f.text()})))]
  validateFiles(next);files.value=next
 })
}
function submit(){act(async()=>{
 if(!diff.value.trim())throw Error('请输入代码变更')
 validateFiles(files.value)
 if(!confirm('将 Diff、上下文与 '+files.value.length+' 个附件的内容发送给配置的模型，可能产生费用。确认提交？'))return
 await enqueue('review',{diff:diff.value,context:context.value,files:files.value,exercise_id:loaded.value||null})
})}
function stage(){act(async()=>{
 const res=await api('stage',draft.value)
 await refresh();releaseForm.value={candidate:res.candidate,job:'',revision:''}
 navigate('release')
})}
function run(){act(async()=>{
 if(!selected.value||!Number.isInteger(budget.value)||Number(budget.value)<required.value||Number(budget.value)>300)throw Error('请确认候选和预算')
 if(!confirm('将评测输入、附件和对应 SOP 发送给配置的模型，最多 '+required.value+' 次付费请求。'+(reg.value?'仅用于回归检查。':split.value==='test'?'此操作会曝光保留集。':'仅用于开发调试。')+'确认运行？'))return
 await enqueue('eval',{candidate:candidate.value,dataset_version:suite.value,split:reg.value?'regression':split.value,output_profile:suite.value==='v2'?profile.value:'auto',max_calls:budget.value})
})}
function judge(){act(async()=>{
 if(!confirm('将原题、附件和审查意见发送给配置的裁判模型，最多 '+plan.value.max_calls+' 次额外付费请求。确认继续？'))return
 await enqueue('judge',plan.value)
})}
</script>
<template>
<form v-if="modal==='create'" @submit.prevent="submit">
 <div class="actions"><select v-model="example" aria-label="审查练习"><option value="">基础练习</option><option v-for="(name,k) in exercises" :value="k" :key="k">{{name}}</option></select><button class="btn" type="button" @click="loadExample" :disabled="busy">载入练习</button></div>
 <label>代码变更 · Unified Diff<textarea v-model="diff" required rows="8" maxlength="60000" placeholder="粘贴 git diff 输出"></textarea></label>
 <label>调用方上下文<textarea v-model="context" maxlength="40000" rows="3" placeholder="说明输入约束、预期行为或部署条件"></textarea></label>
 <label class="upload"><FileUp/>添加只读附件 · 最多 5 个 .py 文件，每个 24 KiB<input type="file" multiple accept=".py" @change="upload" :disabled="busy"></label>
 <div v-for="(f,i) of files" :key="f.name" class="listrow"><span class="mono">{{f.name}}</span><span class="spacer"></span><button type="button" class="icon" @click="files.splice(i,1)" :aria-label="'删除 '+f.name"><X/></button></div>
 <div class="notice"><Info/>{{files.length?'所有附件均须完整读取，合计受上下文预算限制。':'未提供附件将执行文本审查。'}}提交的代码会发送给配置的模型。</div>
 <div class="actions right"><button type="button" class="btn" @click="dialog('')">取消</button><button class="btn primary" :disabled="busy||!diff.trim()"><Play/>提交审查</button></div>
</form>
<form v-if="modal==='draft'" @submit.prevent="stage">
 <label>来源审查 ID（可选）<input v-model.trim="draft.source"></label><label>候选规则正文<textarea v-model="draft.instructions" maxlength="16000" required rows="12"></textarea></label>
 <div class="notice">保存后生成独立候选，当前生效规则保持不变。</div>
 <div class="actions right"><button type="button" class="btn" @click="dialog('')">取消</button><button class="btn primary" :disabled="busy||!draft.instructions.trim()"><Save/>保存候选</button></div>
</form>
<form v-if="modal==='run'" @submit.prevent="run">
 <label>候选 SOP<select v-model="candidate" required><option v-for="c in state.candidates" :key="c.candidate_id" :value="c.candidate_id">{{c.candidate_id}} · {{c.status}}</option></select></label>
 <div class="notice" v-if="!selected">请先在版本管理中起草候选 SOP。</div>
 <label>评测规范<select v-model="suite"><option v-for="(v,k) in suites" :value="k" :key="k">{{v}}</option></select></label>
 <template v-if="!reg">
  <label>数据集<select v-model="split"><option value="dev">开发集</option><option value="test">保留集</option></select></label>
  <label v-if="suite==='v2'">输出方案<select v-model="profile"><option value="auto">自动</option><option value="portable-v2">通用模式</option><option value="deepseek-json-v2">DeepSeek JSON · 关闭思考</option></select></label>
 </template>
 <div class="notice">{{reg?(selected?.has_baseline===false?'此模式需要原版 SOP，请改选候选。':ds.tasks+' 个 Agent 任务，仅做公开回归，不参与发布核验。'):ds.counts[split]+' 题 × '+(selected?.has_baseline===false?2:3)+' 个版本 × 3 次重复。'+(ds.test_exposed?'保留集已曝光。':'保留集仅首次运行可用于核验。')}}</div>
 <label>模型请求预算 · 至少 {{required}} 次，上限 300 次<input v-model.number="budget" required type="number" step="1" :min="required" max="300" placeholder="请明确填写本次调用预算"></label>
 <div class="actions right"><button type="button" class="btn" @click="dialog('')">取消</button><button class="btn primary" :disabled="busy||!selected||(reg&&!selected.has_baseline)"><FlaskConical/>运行付费评测</button></div>
</form>
<template v-if="modal==='judge'&&plan"><p>独立复核每条审查意见的缺陷理由和修复建议。结果不改变原评分和发布资格。</p>
 <div class="notice">最多 {{plan.max_calls}} 次额外请求。跳过空结果 {{plan.skipped.no_findings||0}} 条、无效输出 {{plan.skipped.invalid_source||0}} 条、附件缺失 {{plan.skipped.missing_reads||0}} 条。</div>
 <div class="actions right"><button type="button" class="btn" @click="dialog('')">取消</button><button class="btn primary" :disabled="busy||!plan.max_calls" @click="judge">运行付费复核</button></div></template>
<div class="comparison" v-if="modal==='compare'&&versions"><div v-for="(name,k) in {baseline:'原版快照',candidate:'候选规则'}" :key="k"><h3>{{name}}</h3><pre><span v-for="(l,i) in (versions[k]||'无基线').split('\n')" :key="i" :class="(versions[k==='baseline'?'candidate':'baseline']||'').split('\n').includes(l)?'':k==='candidate'?'add':'del'">{{l+'\n'}}</span></pre></div></div>
<p v-if="busy">正在处理，请稍候…</p>
</template>