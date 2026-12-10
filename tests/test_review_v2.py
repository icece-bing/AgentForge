"""Offline verification. Synthetic fixtures are not evidence of model gains."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from agentforge import review, review_v2 as v2, jobs, app, store
from agents import skill_benchmark as bench, skill_release as rel


def finding(file='x.py', line=2, category='exception_path'):
    return dict(file=file, line=line, category=category, reason='触发条件明确', suggestion='恢复保护')


def ref():
    return dict(id='root', file='x.py', lines=[2,3], categories=['exception_path','contract'], rationale='Both describe the same root cause')


class ContractTests(unittest.TestCase):
    def test_bounded_json_compatibility_and_v1_unchanged(self):
        raw='{"findings":[]}'
        self.assertEqual(v2.parse('```json\n'+raw+'\n```'), ({'findings':[]},'fenced_json'))
        for bad in ('Here is JSON: '+raw,raw+' '+raw,'```json\n'+raw, '{"findings":[],"findings":[]}', '{"findings":[],"x":NaN}'):
            with self.assertRaises(ValueError):v2.parse(bad)
        old=[dict(id='x',kind='review_findings',expected=[],hard=True)]
        self.assertFalse(bench.grade('```json\n'+raw+'\n```',old)['task_success'])
        self.assertTrue(bench.grade(raw,old)['task_success'])

    def test_equivalent_labels_and_locations_match_once(self):
        expected=[ref()]
        for category in ('exception_path','contract'):
            for line in (2,3):
                a=v2.assess(json.dumps({'findings':[finding(line=line,category=category)]}),expected)
                self.assertEqual((a['tp'],a['fp'],a['fn']),(1,0,0))
        result=v2.assess(json.dumps({'findings':[finding(),finding(category='contract')]}),expected)
        self.assertEqual((result['tp'],result['fp'],result['fn']),(1,1,0))
        wrong=v2.assess(json.dumps({'findings':[finding(line=7)]}),expected)
        self.assertEqual((wrong['tp'],wrong['fp'],wrong['fn']),(0,1,1))

    def test_maximum_matching_not_greedy(self):
        refs=[ref(),dict(ref(),id='second',lines=[2],categories=['contract'])]
        result=v2.match([finding(category='contract'),finding(line=3)],refs)
        self.assertEqual((result['tp'],result['fp'],result['fn']),(2,0,0))

    def test_multi_defect_missing_extra_and_blank_rejected(self):
        check=dict(id='bugs',kind='review_findings_v2',suite=v2.SUITE,expected=[ref(),dict(ref(),id='other',file='other.py')],hard=True)
        single=json.dumps({'findings':[finding()]})
        self.assertFalse(bench.grade(single,[check])['task_success'])
        both=json.dumps({'findings':[finding(),finding(file='other.py')]})
        self.assertTrue(bench.grade(both,[check])['task_success'])
        with self.assertRaises(ValueError):v2.parse(json.dumps({'findings':[dict(finding(),reason='  ')]}))
        with self.assertRaises(ValueError):v2.validate_reference(dict(check,suite='renamed-suite'))

    def test_quality_separates_format_and_incomplete_output(self):
        case={'id':'x','checks':[{'expected':[]}]}
        rows=[dict(case_id='x',variant='candidate',response='```json\n{"findings":[]}\n```',status='ok',finish_reason='stop'),
              dict(case_id='x',variant='candidate',response='{"findings":[]}',status='error',error='BenchmarkError',finish_reason='length')]
        q=v2.quality(rows,[case])['candidate']
        self.assertEqual((q['fenced_json'],q['truncated'],q['invalid']),(1,1,1))


class CorpusTests(unittest.TestCase):
    def test_new_corpus_split_and_no_label_leakage(self):
        corpus=review.dataset('v2'); old=review.dataset('v1')
        self.assertEqual(len(corpus['cases']),36)
        self.assertEqual(len({c['group'] for c in corpus['cases'] if c['split']=='test'}),12)
        self.assertTrue(set(c['group'] for c in corpus['cases']).isdisjoint(c['group'] for c in old['cases']))
        for c in corpus['cases']:
            prompt=c['messages'][0]['content']
            self.assertNotIn('"expected"',prompt)
            self.assertNotIn('"witnesses"',prompt)
            for e in c['checks'][0]['expected']:
                self.assertNotIn(e['rationale'],prompt)
            refs=c['checks'][0]['expected']
            raw=json.dumps({'findings':[finding(e['file'],e['lines'][0],e['categories'][0]) for e in refs]})
            self.assertTrue(bench.grade(raw,c['checks'])['task_success'])

    def test_all_cases_have_executable_regression_witnesses(self):
        # Trusted repository fixtures only; user-provided review code is NEVER
        # executed by the application. Explicit independent expected outcomes.
        source=json.loads(Path(v2.__file__).with_name('cases_v2.json').read_text(encoding='utf-8'))
        def decode(value):
            if isinstance(value,dict) and set(value)=={'$bytes'}:return bytes(value['$bytes'])
            if isinstance(value,dict) and set(value)=={'$set'}:return set(value['$set'])
            if isinstance(value,list):return [decode(x) for x in value]
            if isinstance(value,dict):return {k:decode(v) for k,v in value.items()}
            return value
        for case in source:
            for key in ('before','after'):
                namespace={}
                exec(compile(case[key],case['id'],'exec'),namespace)
                for witness in case['witnesses']:
                    args=decode(deepcopy(witness['args']))
                    defective=key=='after' and bool(case['expected'])
                    with self.subTest(case=case['id'],key=key,args=args):
                        if defective and 'error' in witness:
                            with self.assertRaises(Exception) as caught:namespace['run'](*args)
                            self.assertEqual(type(caught.exception).__name__,witness['error'])
                        else:
                            want=witness['after'] if defective else witness['before']
                            self.assertEqual(namespace['run'](*args),want)
            for e in case['expected']:
                for line in e['lines']:
                    self.assertLessEqual(line,len(case['after'].splitlines()))

    def test_hash_change_does_not_reset_suite_exposure(self):
        a=review.dataset('v2');b=deepcopy(a);b['cases'][0]['messages'][0]['content']+=' extra context'
        fa={'dataset':a,'dataset_id':bench.digest(a)};fb={'dataset':b,'dataset_id':bench.digest(b)}
        self.assertNotEqual(fa['dataset_id'],fb['dataset_id'])
        self.assertEqual(bench.exposure_key(fa),bench.exposure_key(fb))
        self.assertEqual(bench.exposure_key({'dataset':review.dataset(),'dataset_id':'legacy'}),'legacy')


class OutputTests(unittest.IsolatedAsyncioTestCase):
    def agent(self, official=True):
        response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"findings":[]}'),finish_reason='stop')],usage=SimpleNamespace(prompt_tokens=10,completion_tokens=5))
        client=Mock();client.with_options.return_value=client;client.chat.completions.create=AsyncMock(return_value=response)
        client.close=AsyncMock()
        return SimpleNamespace(use_openai=True,model='deepseek-flash',_api_base='https://api.deepseek.com' if official else 'http://localhost',_anthropic_base_url=None,_openai_client=client,_anthropic_client=None)

    async def test_structured_params_reach_every_request_no_fallback(self):
        agent=self.agent();cfg=v2.output_settings(agent);v2.validate_output_settings(cfg)
        generate=bench.make_generator(agent)
        for system in ('none','old','new'):
            await generate(system,[{'role':'user','content':'json'}],deepcopy(cfg))
        calls=agent._openai_client.chat.completions.create.call_args_list
        self.assertEqual(len(calls),3)
        for call in calls:
            self.assertEqual(call.kwargs['response_format'],{'type':'json_object'})
            self.assertEqual(call.kwargs['extra_body'],{'thinking':{'type':'disabled'}})
            self.assertEqual(call.kwargs['max_tokens'],4096)
        agent._openai_client.chat.completions.create.side_effect=ValueError('unsupported')
        with self.assertRaises(ValueError):await generate('a',[{'role':'user','content':'json'}],cfg)
        self.assertEqual(agent._openai_client.chat.completions.create.call_count,4)

    async def test_portable_profile_and_config_tamper(self):
        cfg=v2.output_settings(self.agent(False));v2.validate_output_settings(cfg)
        self.assertNotIn('response_format',cfg)
        with self.assertRaises(ValueError):v2.output_settings(self.agent(False),'deepseek-json-v2')
        with self.assertRaises(ValueError):v2.validate_output_settings(dict(cfg,max_tokens=8192))

    async def test_live_and_benchmark_parsers_share_contract(self):
        agent=self.agent(False)
        response=agent._openai_client.chat.completions.create.return_value
        response.choices[0].message.content='```json\n{"findings":[]}\n```'
        job={'kind':'review','payload':dict(diff='+pass',context='',version={'instructions':'','revision':'fixture','sha256':None},dataset_version='v2')}
        with patch.object(jobs,'make_agent',return_value=agent):result=await jobs.execute(job)
        self.assertEqual(result['output_format'],'fenced_json')
        self.assertEqual(result['raw_response'],response.choices[0].message.content)
        response.choices[0].finish_reason='length'
        with patch.object(jobs,'make_agent',return_value=agent):
            with self.assertRaises(jobs.ReviewOutputError) as e:await jobs.execute(job)
        self.assertEqual(e.exception.details['output_tokens'],5)
        self.assertEqual(e.exception.details['output_error'],'incomplete_output')


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.prev=Path.cwd();os.chdir(self.tmp.name);store.init()
    def tearDown(self):os.chdir(self.prev);self.tmp.cleanup()

    def test_v2_fixture_release_evidence_and_exposure(self):
        candidate=rel.stage_content(b'---\nname: python-change-review\ndescription: fixture\ncontext: inline\n---\nV2_FIXTURE',actor='test',evidence='')
        d,m=rel._candidate(candidate['candidate_id']);body=review.dataset('v2')
        frozen={'dataset':body,'dataset_id':bench.digest(body)}
        variants={'candidate':bench.skill_snapshot(d/'SKILL.md'),'no_skill':bench.skill_snapshot(None)}
        references={c['messages'][0]['content']:c['checks'][0]['expected'] for c in body['cases']}
        async def generate(system,messages,cfg):
            refs=references[messages[0]['content']]
            return bench.Generation(json.dumps({'findings':[finding(e['file'],e['lines'][0],e['categories'][0]) for e in refs]}) if 'V2_FIXTURE' in system else '{"findings":[]}',finish_reason='stop')
        cfg=dict(model='offline-fixture',protocol='openai',endpoint_host='localhost',temperature=0,tools_enabled=False,max_tokens=4096,sdk_retries=0,request_timeout_seconds=60,review_contract='v2',parser_version='review-json-v2',output_profile='portable-v2')
        output=Path('bench')
        report=asyncio.run(bench.run_benchmark(frozen,variants,generate,settings=cfg,output=output,split='test'))
        receipt=rel.validate_candidate(candidate['candidate_id'],Path(report['run_dir']))
        self.assertTrue(receipt['ok'],receipt)
        published=rel.publish_candidate(candidate['candidate_id']);self.assertEqual(published['status'],'published')
        changed=deepcopy(body);changed['cases'][0]['messages'][0]['content']+=' different prompt'
        async def empty(*_):return bench.Generation('{"findings":[]}',finish_reason='stop')
        second=asyncio.run(bench.run_benchmark({'dataset':changed,'dataset_id':bench.digest(changed)},variants,empty,settings=cfg,output=output,split='test'))
        self.assertTrue(second['test_reused'])

    def test_submission_records_suite_and_budget(self):
        actor={'name':'tester','role':'publisher'}
        candidate=app.dispatch('/api/stage',{'instructions':'rule'},actor)['candidate']
        queued=app.dispatch('/api/eval',{'candidate':candidate,'split':'test','max_calls':144,'dataset_version':'v2'},actor)
        payload=store.get(queued['id'])['payload']
        self.assertEqual(payload['dataset_version'],'v2')
        self.assertEqual(payload['dataset_id'],bench.digest(review.dataset('v2')))
        state=app.dispatch('/api/state',{},actor)
        self.assertEqual(state['datasets']['v2']['counts'],{'dev':12,'test':24})
        self.assertFalse(state['datasets']['v2']['test_exposed'])
        self.assertFalse(state['candidates'][0]['has_baseline'])

