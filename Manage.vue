<script setup lang="ts">
import {computed,ref} from 'vue'
import {ShieldCheck,ArrowUpRight,GitCompareArrows,FileCheck2,RotateCcw,Layers3,ClipboardList,Activity,ScrollText} from 'lucide-vue-next'
import {state,records,page,publisher,releaseForm as f,receipt,act,api,busy,dialog,refresh,navigate,formatTitle,demo} from './store'
import {json,pending,revision,statuses,date} from './model'
const candidates=computed(()=>state.value.candidates)
const counts=computed(()=>[['审查任务',records.value.filter(j=>j.kind==='review').length],['SOP 评测',records.value.filter(j=>j.kind==='eval').length],['语义复核',records.value.filter(j=>j.kind==='judge').length],['运行与排队',records.value.filter(j=>pending(j)).length]])
const result=ref<any>()
const versions=computed(()=>Array.from(new Set<string>(state.value.history.flatMap(e=>[e.from,e.to]).filter(Boolean))))
const canPublish=computed(()=>receipt.value?.candidate_id===f.value.candidate&&receipt.value?.ok&&receipt.value?.status==='validated')
const names={active:'生效中',pending_validation:'待验证',rejected:'未通过',published:'已发布',validated:'已验证'}
function update(action:string){
 if(!publisher.value)return
 const body={...f.value}
 if(action!=='validate'&&!confirm((action==='publish'?'确认发布候选 '+body.candidate:'确认回退至 '+(body.revision||'上一版本'))+'？只更新文本审查规则。'))return
 act(async()=>{
  receipt.value=undefined;result.value=null
  const res=await api(action,body)
  result.value=res
  if(action==='validate')receipt.value=res
  await refresh()
 })
}
</script>
<template>
 <template v-if="page==='overview'">
  <div class="stats"><section v-for="s in counts" :key="s[0]" class="panel"><small>{{s[0]}}</small><h1>{{s[1]}}</h1></section></div>
  <section class="panel"><div class="card-head"><Activity/><h2>近期任务</h2><span class="spacer"></span><small>{{demo?'演示快照':'统计范围为最近 100 条记录'}}</small></div>
   <button v-for="j in records" :key="j.id" class="listrow" @click="navigate(j.kind==='review'?'review':'eval',j.id)"><span :class="['dot',j.status]"/><b>{{formatTitle(j)}}</b><span class="mono">{{j.id.slice(0,9)}}</span><span class="spacer"></span><small>{{date(j.created)}}　{{statuses[j.status]}}</small><ArrowUpRight/></button>
   <p class="inset" v-if="!records.length">暂无任务</p>
  </section>
 </template>
 <template v-else>
  <div class="notice" v-if="demo">演示模式不加载成员的候选和发布记录。连接项目后可按权限查看或管理版本。</div>
  <div class="comparison" v-else>
   <button class="panel listrow" v-for="(r,i) in [state.active,state.active_attachments]" :key="i" @click="dialog('rules')"><ShieldCheck/><b>{{i?'附件':'文本'}}审查</b><span class="spacer"/>{{revision(r.revision)}}<ArrowUpRight/></button>
  </div>
  <section class="panel">
   <div class="card-head"><Layers3/><h2>候选规则</h2><span class="badge">{{candidates.length}}</span></div>
   <button v-for="c in candidates" :key="c.candidate_id" class="listrow" @click="f.candidate=c.candidate_id;dialog('compare')"><b class="mono clip">{{c.candidate_id}}</b><span class="tag">{{c.active?'生效中':names[c.status]||c.status}}</span><span class="spacer"></span>规则对比<GitCompareArrows/></button>
   <p v-if="!candidates.length" class="inset">暂无可查看的候选</p>
  </section>
  <div v-if="publisher" class="comparison">
   <section class="panel padded"><h2><FileCheck2/> 文本审查发布</h2>
    <label>候选版本<select v-model="f.candidate" @change="receipt=undefined;f.job=''"><option value="">选择候选</option><option v-for="c in candidates" :key="c.candidate_id">{{c.candidate_id}}</option></select></label>
    <label>已完成的保留集任务 ID<input v-model.trim="f.job" @input="receipt=undefined" placeholder="可从文本评测详情带入"></label>
    <div class="actions"><button class="btn" :disabled="busy||!f.job||!f.candidate" @click="update('validate')">核验证据</button><button class="btn primary" :disabled="busy||!canPublish" @click="update('publish')">发布到文本审查</button></div>
   </section>
   <section class="panel padded"><h2><RotateCcw/> 版本回退</h2>
    <label>目标版本<select v-model="f.revision"><option value="">上次切换前的版本</option><option v-for="v in versions" :key="v" :disabled="v===state.active.revision">{{v}}</option></select></label>
    <div class="notice">文本规则发布或回退不会改变附件审查规则。</div>
    <button class="btn" :disabled="busy||!state.history.length" @click="update('rollback')">确认回退</button>
   </section>
  </div>
  <div v-if="result" :class="result.ok?'notice':'alert'">{{result.ok?'操作完成 · '+result.status:result.reason}}<details><summary>查看返回信息</summary><pre>{{json(result)}}</pre></details></div>
  <section class="panel"><div class="card-head"><ScrollText/><h2>发布历史</h2></div>
   <div v-for="(h,i) in [...state.history].reverse()" :key="i" class="listrow"><b>{{h.operation==='publish'?'发布':'回退'}}</b><span class="mono">{{revision(h.from)}} → {{revision(h.to)}}</span><span class="spacer"/>{{h.time}}</div>
   <div class="notes" v-if="!state.history.length">暂无版本变更</div>
   <details v-if="!demo"><summary>操作审计</summary><pre>{{json(state.audit)}}</pre></details>
  </section>
 </template>
</template>