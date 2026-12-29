<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref,watch} from 'vue'
import {ElDialog} from 'element-plus'
import {PanelLeft,ChevronsUpDown,ChevronRight,FileCode2,ChartNoAxesCombined,Layers3,LayoutDashboard,History,Plus,PlugZap,LogOut,CheckCircle2,Clock3,FolderGit2,Radio,TriangleAlert,RefreshCw,KeyRound,ShieldCheck,Search,LoaderCircle,ArrowUpRight,FlaskConical,X,FileSearch,GitBranch,GitCompareArrows,Server,ChevronDown} from 'lucide-vue-next'
import {state,demo,page,current,loading,modal,error,busy,offline,role,records,recent,login,logout,poll,act,refresh,select,navigate,dialog,gated,editable,formatTitle,api,publisher} from './store'
import {date,pending,statuses,revision,json} from './model'
import Review from './Review.vue'
import Evaluation from './Evaluation.vue'
import Manage from './Manage.vue'
import Forms from './Forms.vue'
import LocalReport from './LocalReport.vue'

const fromDisk=location.protocol==='file:'
const pages=[{k:'review',name:'审查工作台',icon:FileCode2},{k:'eval',name:'SOP 评测中心',icon:ChartNoAxesCombined},{k:'release',name:'版本管理',icon:Layers3},{k:'overview',name:'项目概览',icon:LayoutDashboard}]
const labels:Record<string,string>={local:'本地评测报告',login:'连接本地项目',history:'任务记录',create:'新建代码审查',run:'新建对照评测',draft:'起草候选 SOP',compare:'规则版本对比',judge:'语义复核确认',raw:'任务原始记录',rules:'生效规则'}
const menu=ref(false), key=ref(''), search=ref(''), tab=ref('all')
const section=computed(()=>pages.find(x=>x.k===page.value)!)
const list=computed(()=>recent.value.filter(j=>(tab.value==='all'||tab.value===j.status)&&(j.id+' '+formatTitle(j)+' '+(j.actor||'')).toLowerCase().includes(search.value.toLowerCase())))
let timer:number
watch(modal,()=>{key.value='';search.value='';tab.value='all';menu.value=false})
watch(page,()=>{menu.value=false})
onMounted(()=>{navigate('review');timer=window.setInterval(poll,5000)})
onUnmounted(()=>clearInterval(timer))
function open(id:string){menu.value=false;navigate(page.value,id)}
function cancel(){const id=current.value?.id;if(id&&confirm('取消此任务？已发出的请求仍可能计费。'))act(async()=>{await api('cancel',{id});await refresh()})}
</script>
<template>
<div class="layout" :class="{expanded:menu}">
  <div class="shade" v-if="menu" @click="menu=false"/>
  <aside>
    <div class="brand"><svg width="34" height="34" viewBox="0 0 36 36" fill="none" aria-hidden="true"><path d="M2 30 15 6h7L9 30Z" fill="#5288ff"/><path d="m21 6 13 24h-8L17 13Z" fill="#94b9ff"/><path d="m12 26 3.5-6.5H27L23.5 26Z" fill="#407aff"/></svg>AgentForge</div>
    <button class="workspace" @click="dialog('rules')"><span class="folder"><FolderGit2/></span><span><b>{{state.project}}</b><small>Python 代码审查</small></span><ChevronDown/></button>
    <div class="side-label">工作空间</div>
    <nav><button v-for="x in pages" :key="x.k" :class="{chosen:page===x.k}" @click="navigate(x.k)"><component :is="x.icon"/>{{x.name}}</button></nav>
    <template v-if="['review','eval'].includes(page)">
     <div class="side-label line">最近{{page==='review'?'审查':'评测'}}<button class="mini" title="全部任务" @click="dialog('history')"><History/></button></div>
     <div class="recents">
      <button v-for="j in recent.slice(0,6)" :key="j.id" :title="formatTitle(j)+' · '+j.id" :class="{picked:j.id===current?.id}" @click="open(j.id)">
       <span :class="['dot',j.status]"/><span class="clip">{{formatTitle(j)}}</span><small v-if="!demo">{{j.id.slice(0,5)}}</small>
      </button><small v-if="!recent.length">暂无任务</small>
     </div>
    </template>
    <div class="spacer"></div>
    <div class="account"><span class="avatar">{{demo?'AF':state.actor.name.slice(0,2).toUpperCase()}}</span><span><b>{{state.actor.name}}</b><small>{{demo?'只读快照':role}}</small></span><button class="mini" :title="demo?'连接项目':'断开连接'" @click="demo?dialog('login'):logout()"><component :is="demo?PlugZap:LogOut"/></button></div>
  </aside>
  <div class="body">
   <header><button class="icon mobile" aria-label="展开导航" @click="menu=true"><PanelLeft/></button>
    <span class="crumb"><FolderGit2/>{{state.project}}<ChevronRight/></span><b>{{section.name}}</b>
    <div class="spacer"></div>
    <template v-if="demo"><span class="indicator demo"><i/>演示模式</span><button class="btn topbtn" @click="dialog('login')"><PlugZap/>连接项目</button></template>
    <template v-else><span class="indicator" :class="{demo:offline}"><i/>{{offline?'连接异常':'已连接'}}</span><button class="icon" @click="act(refresh)" title="刷新"><RefreshCw/></button></template>
   </header>
   <main>
    <div v-if="offline" class="alert">{{offline}}<button class="link" @click="dialog('login')">重新连接</button></div>
    <div v-if="error&&!modal" role="alert" class="alert">{{error}}<button class="icon" @click="error=''"><X/></button></div>
    <div class="pagebar">
      <div><h1>{{section.name}}</h1><p>{{page==='review'?'查看代码变更、关联文件与 Agent 审查结论':page==='eval'?'对比审查规则的任务表现与运行成本':page==='release'?'管理候选规则、发布凭证与版本回退':'当前工作空间的任务和规则概况'}}</p></div>
      <div class="actions" v-if="['review','eval'].includes(page)">
       <button v-if="page==='eval'" class="btn" @click="dialog('local')"><FileSearch/>本地报告</button>
       <button class="btn" @click="dialog('history')"><History/>{{page==='review'?'审查':'评测'}}记录</button>
       <button v-if="demo||editable" class="btn primary" @click="gated(page==='review'?'create':'run')"><Plus/>新建{{page==='review'?'审查':'评测'}}</button>
      </div>
      <button v-else-if="page==='release'&&(demo||editable)" class="btn primary" @click="gated('draft')"><Plus/>起草候选</button>
    </div>
    <template v-if="['review','eval'].includes(page)">
     <div class="panel blank" v-if="loading"><LoaderCircle class="spin"/>正在加载任务…</div>
     <div class="panel blank" v-else-if="!current"><FileSearch/><h2>暂无可展示的任务</h2><p>{{editable?'点击右上方按钮新建任务。':'请从任务记录中选择已有任务。'}}</p></div>
     <div v-else-if="current.status!=='done'" class="panel blank">
      <LoaderCircle v-if="pending(current)" class="spin"/><TriangleAlert v-else/>
      <h2>{{formatTitle(current)}} · {{statuses[current.status]}}</h2>
      <span class="mono">{{current.id}}</span>
      <p>{{current.error||(pending(current)?'任务正在处理，页面会自动刷新。':'任务未完成')}}</p>
      <div class="actions"><button class="btn" @click="dialog('raw')">查看详情</button><button class="btn" v-if="pending(current)&&(publisher||current.actor===state.actor.name)" @click="cancel">取消任务</button></div>
     </div>
     <Review v-else-if="page==='review'" :key="current.id" :job="current"/>
     <Evaluation v-else :key="current.id" :job="current"/>
    </template>
    <Manage v-else :key="page"/>
    <div class="foot" v-if="demo"><ShieldCheck/>公开练习 · 历史结果只读展示，不会发起模型请求</div>
   </main>
  </div>
  <ElDialog :model-value="!!modal" :title="labels[modal]" :width="['raw','compare','rules','local'].includes(modal)?'920px':'650px'" align-center destroy-on-close :close-on-click-modal="false" :close-on-press-escape="!busy" :show-close="!busy" @update:model-value="v=>!v&&dialog('')">
   <div v-if="error" role="alert" class="alert">{{error}}</div>
   <template v-if="modal==='login'&&fromDisk">
     <p>当前打开的是离线演示文件。要连接项目，请在项目根目录启动本地服务，再从浏览器打开工作台。</p>
     <pre>.\.venv\Scripts\python.exe -m agentforge.app serve</pre>
     <a class="link" href="http://127.0.0.1:8765/" rel="noreferrer">打开本地工作台 <ArrowUpRight/></a>
   </template>
   <form v-else-if="modal==='login'" @submit.prevent="act(()=>login(key))">
     <div class="notice"><Server/>连接现有的 AgentForge 服务后，可按成员权限操作。密钥仅用于本次页面会话。</div>
     <label>成员密钥<input v-model="key" type="password" autocomplete="off" required placeholder="输入项目成员密钥"></label>
     <div class="actions right"><button type="button" class="btn" @click="dialog('')">取消</button><button class="btn primary" :disabled="busy||!key.trim()"><KeyRound/>连接工作台</button></div>
   </form>
   <template v-if="modal==='history'">
     <div class="filters"><input v-model="search" placeholder="搜索任务 ID、名称或成员"><select v-model="tab"><option value="all">全部状态</option><option v-for="(v,k) in statuses" :key="k" :value="k">{{v}}</option></select></div>
     <button class="listrow" v-for="j in list" :key="j.id" @click="open(j.id)"><span :class="['dot',j.status]"/><b>{{formatTitle(j)}}</b><span class="mono">{{j.id.slice(0,10)}}</span><span class="spacer"></span>{{date(j.created)}} {{statuses[j.status]}}<ChevronRight/></button>
     <p v-if="!list.length">无匹配的任务</p>
     <form v-if="!demo" @submit.prevent="act(async()=>{const j=await api('job',{id:search.trim()});navigate(j.kind==='review'?'review':'eval',j.id)})">
      <button type="submit" class="link" v-if="search.trim().length===32">按完整 ID 查找历史任务</button>
     </form>
   </template>
   <pre v-if="modal==='raw'">{{json(current)}}</pre>
   <template v-if="modal==='rules'"><template v-for="(v,i) in [state.active,state.active_attachments]" :key="i"><h3>{{i?'附件审查':'文本审查'}} · {{demo?'演示模式':revision(v.revision)}}</h3><pre>{{demo?'请连接项目查看实际生效的 SOP。':v.instructions||'无附加规则'}}</pre></template></template>
   <LocalReport v-if="modal==='local'"/>
   <Forms v-if="['create','draft','compare','run','judge'].includes(modal)" :key="modal"/>
  </ElDialog>
</div>
</template>