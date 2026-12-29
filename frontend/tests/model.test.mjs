import {test} from 'node:test'
import assert from 'node:assert/strict'
import {parseDiff,metricRows,trialLimit,validateFiles,colorize,title} from '../src/model.ts'
test('unified diff with line shifts, multiple files and hunk resets',()=>{
 const f=parseDiff('--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,3 @@\n keep\n-old\n+new\n+    return 1\n@@ -7 +8 @@\n-a\n+b\n--- /dev/null\n+++ b/y.py\n@@ -0,0 +1 @@\n+z')
 assert.deepEqual(f.map(x=>[x.name,x.plus,x.minus]),[['x.py',3,2],['y.py',1,0]])
 assert.deepEqual(f[0].lines.filter(l=>l.kind==='add').map(l=>l.num),[2,3,8])
 assert.equal(f[0].lines[4].text,'    return 1')
 assert.deepEqual(parseDiff('unstructured'),[])
})
test('highlighter retains literal text',()=>{
 const s='    return "<script>"  # note'
 assert.equal(colorize(s).map(x=>x.part).join(''),s)
})
test('attachment bounds in bytes and case-insensitive names',()=>{
 const f={name:'test.py',text:'文'.repeat(8192)}
 validateFiles([f])
 for(const bad of [[f,{...f,name:'Test.py'}],[{...f,text:f.text+'1'}],[{...f,name:'../x.py'}],[{...f,name:'aux.py'}],Array(6).fill(f)])assert.throws(()=>validateFiles(bad))
})
test('metrics support agent, text and missing data',()=>{
 const [a,b]=metricRows({metrics:{baseline:{attempts:10,task_success_rate:0.6,input_tokens:11,output_tokens:4},candidate:{attempts:3,task_success_rate:1,passed:3,false_positives:0}},review_metrics:{baseline:{fp:2,fn:0}}})
 assert.deepEqual([a.passed,a.fp,a.fn,a.tokens],[6,2,0,15])
 assert.equal(b.fp,0);assert.equal(b.tokens,null)
})
test('budgets include controls and repeats',()=>{
 const d={counts:{test:24,dev:12}}
 assert.equal(trialLimit(d,true,'test'),216);assert.equal(trialLimit(d,false,'dev'),72)
 assert.equal(trialLimit({max_calls:216},false,'regression'),216)
})
test('historical reviews and unknown suites have titles',()=>{
 assert.equal(title({kind:'review',payload:{diff:'+++ b/g.py'}}),'g.py')
 assert.equal(title({kind:'eval',payload:{dataset_version:'v2'}}),'文本审查 v2')
})