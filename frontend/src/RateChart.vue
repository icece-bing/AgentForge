<script setup lang="ts">
import {ref,onMounted,onBeforeUnmount} from 'vue'
import {init,use,type ECharts} from 'echarts/core'
import {BarChart} from 'echarts/charts'
import {GridComponent} from 'echarts/components'
import {SVGRenderer} from 'echarts/renderers'
import {pct} from './model'
use([BarChart,GridComponent,SVGRenderer])
const props=defineProps<{rows:any[]}>()
const node=ref<HTMLDivElement>()
let chart:ECharts,observer:ResizeObserver
onMounted(()=>{
 chart=init(node.value,undefined,{renderer:'svg'})
 chart.setOption({animation:false,grid:{left:86,right:68,top:5,bottom:8},xAxis:{type:'value',min:0,max:1,show:false},
 yAxis:{type:'category',inverse:true,data:props.rows.map(x=>x.name),axisLine:{show:false},axisTick:{show:false},axisLabel:{color:'#4c5b74',fontSize:13}},
 series:[{type:'bar',barWidth:15,showBackground:true,backgroundStyle:{color:'#edf1f7',borderRadius:5},label:{show:true,position:'right',distance:9,formatter:(p:any)=>pct(p.value),fontWeight:600,color:'#26364f'},
 data:props.rows.map(m=>({value:m.task_success_rate,itemStyle:{borderRadius:5,color:({no_skill:'#afbdd2',baseline:'#6285be',previous:'#818cf8',candidate:'#2967ee'})[m.key]}}))}]})
 observer=new ResizeObserver(()=>chart.resize());observer.observe(node.value!)
})
onBeforeUnmount(()=>{observer?.disconnect();chart?.dispose()})
</script>
<template><div class="chart" ref="node" role="img" :aria-label="rows.map(m=>m.name+' '+pct(m.task_success_rate)).join('，')"></div></template>