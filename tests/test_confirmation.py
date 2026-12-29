"""Local contract witnesses and isolation for the one-use validation suite."""
from contextlib import chdir
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import AsyncMock, patch
from agentforge import attachment_validation as suite, judge_calibration as calibration
from agentforge import review_exercises as public, review_judge, jobs, store
from agents import skill_release as release, skill_benchmark as bench


class Messages:
    def __init__(self, ids=(1, 2, 1)):
        self.data = list(ids)

    def by_recipient(self, uid):
        return Messages([x for x in self.data if x == uid])

    def ids(self):
        return self.data


def evaluate(item, values):
    # Only local synthetic fixture sources. Never execute review inputs or generated output.
    sources = {f["name"][:-3]: f["text"] for f in item["files"]}
    modules = {name: ModuleType(name) for name in sources}
    with patch.dict(sys.modules, modules):
        for name in ("clock", "keys", "config", "converters", "router", "records", "inbox", "reader"):
            if name in modules:
                exec(sources[name], modules[name].__dict__)
        env = {}
        if "inbox" in modules:
            modules["records"].all_inbox_messages = Messages
            env["visible"] = modules["inbox"].visible
        for sign in ("-", "+"):
            code = "\n".join(line[1:] for line in item["diff"].splitlines()[3:] if line[0] in (" ", sign))
            exec(code, env)
            outcomes = []
            for x in values:
                try:
                    outcomes.append(modules["reader"].run(env["emit"](x)))
                except KeyError as exc:
                    outcomes.append(("missing", exc.args[0]))
            yield outcomes


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def test_reference_witnesses(self):
        truth = {"delay": (range(121), [i * 1000 for i in range(121)]),
                 "notify": ([False, True], [False, True]),
                 "export": (["csv", "json"], ["csv", "json"]),
                 "inbox": ([1, 2], [[1, 1], [2]])}
        fixtures = suite.fixtures()
        public_inputs = [public.public_case(k) for k in public.exercises()]
        for key, item in fixtures.items():
            self.assertNotIn(key, public.exercises())
            self.assertNotIn(item["diff"], [p["diff"] for p in public_inputs])
            inputs, expected = truth[key.split("-")[0]]
            before, after = evaluate(item, inputs)
            self.assertEqual(before, expected)
            self.assertEqual(after != expected, bool(item["expected"]))
            self.assertEqual(any(isinstance(v, tuple) for v in after), key == "export-b")
        for name in truth:
            a, b = [fixtures[name + "-" + k] for k in "ab"]
            self.assertEqual((a["diff"], a["context"]), (b["diff"], b["context"]))
            self.assertNotEqual(bool(a["expected"]), bool(b["expected"]))

    async def test_first_exposure_and_blinding(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(tmp))
        self.enterContext(patch.object(Path, "home", return_value=tmp / "home"))
        store.init()
        root = Path(".bear/skills/python-change-review")
        root.mkdir(parents=True)
        prefix = b"---\nname: python-change-review\ndescription: test\n---\n"
        (root / "SKILL.md").write_bytes(prefix + b"base")
        first, second = [release.stage_content(prefix + b)["candidate_id"] for b in (b"previous", b"new")]
        manifest, _, _ = suite.plan(first, second)
        self.assertEqual((manifest["tasks"], manifest["max_calls"]), (32, 224))
        async def run(p):
            self.assertEqual(set(p), {"diff", "context", "files", "version", "dataset_version", "check_locations"})
            return dict(decision="no_finding_in_scope", verified_reads=[f["name"] for f in p["files"]],
                        review={"findings": []})
        with patch.object(jobs, "_regression_review", side_effect=run) as mocked:
            with self.assertRaises(ValueError):
                await suite.validate(dict(manifest, max_calls=100))
            result = await suite.validate(manifest)
            self.assertFalse(result["release_eligible"])
            for m in result["metrics"].values():
                self.assertEqual((m["attempts"], m["passed"], m["false_negatives"]), (8, 4, 4))
            with self.assertRaises(FileExistsError):
                await suite.validate(manifest)
            self.assertEqual(mocked.await_count, 32)

    async def test_judge_reference_is_local_and_errors_count(self):
        rows = calibration.samples()
        self.assertEqual(len(rows), 16)
        for _, body, _ in rows:
            self.assertLessEqual(set(body), {"diff", "context", "files", "findings"})
        with patch.object(review_judge, "rate_records", new_callable=AsyncMock) as run:
            with self.assertRaises(ValueError):
                await calibration.calibrate(None, 15)
            run.assert_not_called()
        scores = calibration.agreement([
            dict(case_id="a", assessments=[dict(reason="pass", suggestion="uncertain")]),
            dict(case_id="b", error="invalid_judge_json"),
            dict(case_id="c", assessments=[dict(reason="fail", suggestion="pass")])],
            {"a": "fp", "b": "pp", "c": "fp"})
        self.assertEqual(scores["both_correct"], 1)
        self.assertEqual(scores["reason"]["wrong_pass"], 1)
        self.assertEqual(scores["suggestion"]["invalid"], 1)
        self.assertEqual(scores["suggestion"]["uncertain"], 1)
