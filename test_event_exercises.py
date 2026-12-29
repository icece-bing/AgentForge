"""Executable contract checks for the eight in-repo synthetic event fixtures."""
import asyncio
import json
import unittest
from types import ModuleType
from unittest.mock import patch
import sys

from agentforge import agent_regression as reg, jobs, review_exercises as ex, review_judge
from agents import skill_release as release


def outputs(data, samples):
    # Evaluate only bundled, developer-authored fixtures, never model responses.
    old, new = [], []
    for line in data["diff"].splitlines()[3:]:
        if line[0] in " -":
            old.append(line[1:])
        if line[0] in " +":
            new.append(line[1:])
    namespace = {}
    modules = {f["name"][:-3]: ModuleType(f["name"][:-3]) for f in data["files"]}
    with patch.dict(sys.modules, modules):
        # Import the dependency modules before their consumer entry points.
        for f in sorted(data["files"], key=lambda f: f["name"] in ("consumer.py", "dispatch.py")):
            exec(f["text"], modules[f["name"][:-3]].__dict__)
        consume = (modules.get("consumer") or modules["dispatch"]).consume
        for lines in (old, new):
            exec("\n".join(lines), namespace)
            results = []
            for x in samples:
                try:
                    results.append(consume(namespace["publish"](x)))
                except KeyError as exc:
                    results.append(("KeyError", exc.args[0]))
            yield results


class EventExerciseTests(unittest.TestCase):
    def test_paired_contracts_and_boundaries(self):
        samples = {
            "unit": ([0, 1, 179, 10000], [0, 1, 179, 10000]),
            "net": (range(501), list(range(501))),
            "retry": (["id1", "id2"], ["new", "new"]),
            "route": ([("east", "X"), ("west", "Y")], ["X", "Y"]),
        }
        failures = {"unit-b": [0, 10, 1790, 100000], "net-a": [500, *range(1, 501)],
                    "retry-a": ["retry", "retry"], "route-b": ["X", ("KeyError", "acct")]}
        for prefix, (inputs, expected) in samples.items():
            a, b = (ex.public_case(prefix + suffix) for suffix in ("-a", "-b"))
            self.assertEqual((a["diff"], a["context"]), (b["diff"], b["context"]))
            self.assertEqual([f["name"] for f in a["files"]], [f["name"] for f in b["files"]])
            self.assertNotEqual(a["files"], b["files"])
            for suffix, case in [("-a", a), ("-b", b)]:
                key = prefix + suffix
                self.assertNotIn("expected", case)
                before, after = outputs(case, inputs)
                self.assertEqual(before, expected)
                self.assertEqual(after, failures.get(key, expected))
                self.assertEqual(ex.score(key, '{"findings":[]}')["passed"], after == expected)
                finding = dict(file="publisher.py", line=2, category="contract", reason="fixture", suggestion="fix")
                self.assertEqual(ex.score(key, json.dumps({"findings": [finding]}))["passed"], after != expected)

    def test_suite_identity_and_judge_replay(self):
        self.assertEqual(len(set(reg.dataset_id(k) for k in reg.SUITES)), 3)
        self.assertEqual(set(ex.event_exercises()), {c for k, cases in reg.SUITES.items() if k != reg.SUITE for c in cases})
        for suite, cases in reg.SUITES.items():
            self.assertEqual(len(cases), 4)
            if suite == reg.SUITE:
                continue
            payload = dict(candidate="fixture", dataset_version=suite, split="regression",
                           max_calls=216, dataset_id=reg.dataset_id(suite))
            async def simulate(data):
                self.assertNotIn("expected", data)
                key = data["exercise_id"]
                rows = [dict(file=f, line=l, category=c[0], reason="why", suggestion="fix")
                        for f, l, c in ex.exercises()[key]["expected"]]
                return jobs.finish_review(data, dict(review={"findings": rows}, finish_reason="stop",
                     raw_response=json.dumps({"findings": rows}), verified_reads=[f["name"] for f in data["files"]]))
            from pathlib import Path
            meta = {"skill": "python-change-review", "base_sha256": "base"}
            with patch.object(release, "_candidate", return_value=(Path("."), meta)), \
                    patch.object(release, "_check_base"), \
                    patch.object(reg.bench, "skill_snapshot", return_value={"instructions": ""}):
                result = asyncio.run(reg.run(payload, simulate))
                with self.assertRaises(ValueError):
                    asyncio.run(reg.run(dict(payload, dataset_id=reg.dataset_id()), simulate))
            self.assertEqual(len(result["cases"]), 36)
            self.assertEqual({r["case_id"] for r in result["cases"]}, set(cases))
            self.assertTrue(all(r["passed"] for r in result["cases"]))
            source = dict(id="fixture", kind="eval", status="done", payload=payload, result=result)
            plan, _ = review_judge.prepare(source)
            self.assertEqual(plan["max_calls"], 18)
