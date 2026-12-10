import json
import unittest
from types import SimpleNamespace
from agentforge import review_exercises as ex, review_locations as loc, jobs


class ReviewPracticeTests(unittest.TestCase):
    def test_shift_is_old_only(self):
        case = ex.public_case('line-shift')
        patch = loc.parse(case['diff'])
        self.assertEqual(patch.targets['decode.py'], {1, 2, 3})
        statuses = loc.inspect_locations(patch,[dict(file='decode.py',line=n) for n in (3,4,9)])
        self.assertEqual([s['status'] for s in statuses], ['visible_new_line','old_coordinate_only','outside_visible_hunks'])

    def test_hunks_files_and_zero_counts(self):
        diff = '--- a/a\n+++ b/a\n@@ -10,2 +8 @@\n-a\n b\n@@ -20 +18,2 @@\n c\n+d\n--- /dev/null\n+++ b/b\n@@ -0,0 +1 @@\n+e\n\\ No newline at end of file'
        patch = loc.parse(diff)
        self.assertEqual(patch.targets, {'a':{8,18,19},'b':{1}})
        self.assertIsNone(loc.parse(diff.replace('@@ -10,2 +8 @@','@@ -10,5 +8 @@')))

    def test_constraints_change_expected_behavior(self):
        samples=ex.exercises()
        self.assertEqual(samples['batch-nonnegative']['diff'],samples['batch-signed']['diff'])
        def starts(batch): return list(range(0,3,batch or 1))
        for b in (0,1,2,6): self.assertEqual(starts(b),list(range(0,3,max(b,1))))
        self.assertEqual(starts(-2),[])
        self.assertEqual(list(range(0,3,max(-2,1))),[0,1,2])
        self.assertTrue(ex.score('batch-nonnegative','{"findings":[]}')['passed'])
        self.assertFalse(ex.score('batch-signed','{"findings":[]}')['passed'])
        with self.assertRaises(ValueError):list(range(0,3,0))

    def test_dependency_swaps_change_reference_only_through_context(self):
        for clean, bad in [('docs-scoped','docs-global'),('event-compatible','event-legacy')]:
            a,b=ex.public_case(clean),ex.public_case(bad)
            self.assertEqual((a['diff'],a['context']),(b['diff'],b['context']))
            self.assertNotEqual(a['files'],b['files'])
            self.assertTrue(ex.score(clean,'{"findings":[]}')['passed'])
            self.assertFalse(ex.score(bad,'{"findings":[]}')['passed'])
            self.assertNotIn('expected',a)

    def test_read_requires_matching_result_and_id(self):
        agent=SimpleNamespace(use_openai=True,_openai_messages=[
            dict(role='assistant',tool_calls=[dict(id='a',function=dict(name='read_file',arguments=json.dumps({'file_path':'x.py'})))]),
            dict(role='tool',tool_call_id='a',content='Error reading file')])
        self.assertEqual(jobs.verified_reads(agent,{'x.py':'pass'}),[])
        agent._openai_messages[-1]['content']='   1 | pass'
        self.assertEqual(jobs.verified_reads(agent,{'x.py':'pass'}),['x.py'])

