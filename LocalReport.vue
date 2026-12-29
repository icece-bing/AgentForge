<script setup lang="ts">
import {ref,shallowRef} from 'vue'
import {FileUp,Info} from 'lucide-vue-next'
import {metricRows,number,pct,variants} from './model'
import RateChart from './RateChart.vue'
const report=shallowRef<any>(),file=ref(''),problem=ref('')
async function open(e:Event){
 const control=e.target as HTMLInputElement,data=control.files?.[0];control.value=''
 if(!data)return
 problem.value='';report.value=null
 try{
  if(data.size>8*1024*1024)throw Error('请选择 8 MiB 以内的 JSON')
  const r=JSON.parse(await data.text())
  if(r.agreement?.reason&&r.agreement?.suggestion&&r.agreement.count>0&&Array.isArray(r.cases)&&r.reference){
    report.value={judge:true,...r.agreement,calls:r.calls,tokens:r.known_tokens,model:r.settings?.model}
  }else{
   const rows=metricRows({metrics:r.combined||r.metrics})
   if(!rows.length||!rows.every(m=>Number.isFinite(m.task_success_rate)&&Number.isInteger(m.attempts)))throw Error('不支持该报告格式')
   report.value={rows}
  }
  file.value=data.name
 }catch{problem.value='未能读取有效报告，请检查文件类型、内容和大小。'}
}
</script>
<template>
<div class="notice"><Info/>选择独立验证、回归汇总或 Judge 校准 JSON。仅在此页面读取，不上传、不写入发布凭证。</div>
<label class="upload"><FileUp/>选择本地报告（最多 8 MiB）<input type="file" accept=".json,application/json" @change="open"></label>
<p class="alert" v-if="problem">{{problem}}</p>
<template v-if="report"><h3>{{file}}</h3>
<template v-if="report.judge">
 <p>参考标签一致率 · {{report.model}} · {{report.calls}} 次请求 · {{number(report.tokens)}} Tokens</p>
 <div class="tablewrap"><table><thead><tr><th>维度</th><th>一致率</th><th>错误放行</th><th>错误否决</th><th>待确认</th><th>无效</th></tr></thead>
 <tbody><tr v-for="(label,k) in {reason:'理由',suggestion:'修复建议'}" :key="k"><th>{{label}}</th><td>{{pct(report[k].correct/report.count)}}</td><td>{{report[k].wrong_pass}}</td><td>{{report[k].wrong_fail}}</td><td>{{report[k].uncertain}}</td><td>{{report[k].invalid}}</td></tr></tbody></table></div>
 <p class="inset">两项均一致 {{report.both_correct}} / {{report.count}}（{{pct(report.both_correct/report.count)}}）</p>
</template>
<template v-else>
 <RateChart :rows="report.rows" :key="file"/>
 <div class="tablewrap"><table><thead><tr><th>版本</th><th>通过 / 总数</th><th>误报</th><th>漏报</th><th>完整读取</th><th>Tokens</th></tr></thead>
 <tbody><tr v-for="m in report.rows" :key="m.key"><th>{{m.name}}</th><td>{{m.passed}} / {{m.attempts}}</td><td>{{number(m.fp)}}</td><td>{{number(m.fn)}}</td><td>{{pct(m.required_read_rate)}}</td><td>{{number(m.tokens)}}</td></tr></tbody></table></div>
</template></template>
</template>