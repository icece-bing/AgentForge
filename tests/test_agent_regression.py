"""Offline attachment regression. Simulate the provider, not the Agent or its tools."""
import asyncio
from collections import Counter
from contextlib import chdir, redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agentforge import agent_regression as reg, app, jobs, store
from agents import main, skill_release as release


class AgentRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(tmp))
        self.enterContext(patch.object(Path, "home", return_value=Path(tmp)))
        self.enterContext(redirect_stdout(io.StringIO()))
        store.init()
        self.actor = {"role": "publisher", "name": "tester"}
        path = Path(".bear/skills/python-change-review/SKILL.md")
        path.parent.mkdir(parents=True)
        path.write_text("---\nname: python-change-review\ndescription: test\n---\nORIGINAL", encoding="utf8")
        self.path = path
        cid = app.dispatch("/api/stage", {"instructions": "NEXT"}, self.actor)["candidate"]
        self.plan = dict(candidate=cid, split="regression", dataset_version=reg.SUITE, max_calls=216)

    def test_budget_and_regression_only(self):
        for bad in ({"max_calls": 215}, {"max_calls": True}, {"split": "test"}, {"split": "dev"}):
            with self.assertRaises(ValueError):
                app.dispatch("/api/eval", self.plan | bad, self.actor)
        with self.assertRaises(PermissionError):
            app.dispatch("/api/eval", self.plan, dict(self.actor, role="viewer"))
        with self.assertRaises(ValueError):
            reg.check_plan({"skill": "python-change-review", "base_sha256": None}, "regression", 216)
        self.assertFalse(app.dispatch("/api/state", {}, self.actor)["jobs"])

    def test_recheck_inputs_before_any_generation(self):
        key = app.dispatch("/api/eval", self.plan, self.actor)["id"]
        job = store.get(key)
        with patch.object(jobs, "make_agent") as make:
            with patch.object(reg, "dataset_id", return_value="changed"), self.assertRaises(ValueError):
                asyncio.run(jobs.execute(job))
            self.path.write_text("changed", encoding="utf8")
            with self.assertRaises(release.ReleaseError):
                asyncio.run(jobs.execute(job))
            make.assert_not_called()

    def simulate(self, generate):
        client = Mock()
        client.close = AsyncMock()
        client.chat.completions.create = AsyncMock(side_effect=generate)
        config = ("http://127.0.0.1:1", "offline", True)
        with patch.object(main, "_load_env_file"), patch.object(main, "_resolve_api_config", return_value=config), \
                patch("agents.agent.openai.AsyncOpenAI", return_value=client):
            submitted = app.dispatch("/api/eval", self.plan, self.actor)
            self.assertEqual((submitted["planned_tasks"], submitted["max_calls"]), (36, 216))
            jobs.perform(submitted["id"])
            job = store.get(submitted["id"])
            self.assertEqual(job["status"], "done", job["error"])
            self.assertEqual(client.close.await_count, 36)
            return job, client.chat.completions.create.await_args_list

    @staticmethod
    async def stream(content=None, tool=None, end="stop"):
        delta = NS(content=content, tool_calls=[tool] if tool else None)
        yield NS(choices=[NS(delta=delta, finish_reason=end)], usage=NS(prompt_tokens=12, completion_tokens=3))

    def test_all_36_real_loops_read_attachments_and_cannot_authorize_release(self):
        def provider(messages, tools=None, **kwargs):
            if messages[-1]["role"] != "tool":
                name = tools[0]["function"]["parameters"]["properties"]["file_path"]["enum"][0]
                fn = NS(name="read_file", arguments=json.dumps({"file_path": name}))
                return self.stream(tool=NS(index=0, id="read", function=fn), end="tool_calls")
            self.assertIsNone(tools)
            # Only the real tool response distinguishes the two cases in each pair.
            content = messages[-1]["content"]
            findings = []
            if 'return session.table("docs")' in content and "owner_id=" not in content:
                findings.append(dict(file="handler.py", line=4, category="ownership"))
            if 'event["amount"]' in content and "amount_cents" not in content:
                findings.append(dict(file="publisher.py", line=2, category="contract"))
            return self.stream(json.dumps({"findings": [dict(f, reason="fixture", suggestion="fixture") for f in findings]}))

        job, calls = self.simulate(provider)
        result = job["result"]
        self.assertEqual(len(calls), 72)
        first = [c.kwargs for c in calls if len(c.kwargs["messages"]) == 2]
        self.assertEqual(len(first), 36)
        self.assertEqual(Counter(r["messages"][0]["content"].split("\n")[-1] for r in first),
                         {"": 12, "ORIGINAL": 12, "NEXT": 12})
        for request in first:
            self.assertEqual([t["function"]["name"] for t in request["tools"]], ["read_file"])
            for forbidden in (*reg.CASES, '"expected"', 'return session.table', 'def consume('):
                self.assertNotIn(forbidden, request["messages"][1]["content"])
        identities = {(r["case_id"], r["variant"], r["repeat"]) for r in result["cases"]}
        self.assertEqual(identities, {(k, v, i) for k in reg.CASES for v in reg.VARIANTS for i in range(1, 4)})
        for variant in reg.VARIANTS:
            m = result["metrics"][variant]
            self.assertEqual((m["attempts"], m["passed"], m["model_calls"], m["known_tokens"]), (12, 12, 24, 360))
            self.assertEqual((m["required_read_rate"], m["finding_match_rate"], m["average_calls"]), (1, 1, 2))
        with self.assertRaises(ValueError):
            app.dispatch("/api/validate", {"job": job["id"], "candidate": self.plan["candidate"]}, self.actor)
        self.assertFalse((store.root() / "bench").exists())
        self.assertEqual(release.list_candidates()[0]["status"], "pending_validation")

    def test_unread_clean_answers_truncations_and_errors_stay_in_denominator(self):
        def provider(messages, **kwargs):
            system = messages[0]["content"]
            if system.endswith("NEXT"):
                raise ValueError("private provider error")
            return self.stream('{"findings":[]}', end="length" if system.endswith("ORIGINAL") else "stop")

        job, calls = self.simulate(provider)
        # Only the premature clean answers get two bounded corrections.
        self.assertEqual(len(calls), 36 + 2 * 12)
        self.assertEqual(job["result"]["metrics"]["no_skill"]["model_calls"], 36)
        self.assertNotIn("private provider error", json.dumps(job))
        metrics = job["result"]["metrics"]
        self.assertEqual(metrics["no_skill"]["finding_match_rate"], 0.5)
        self.assertEqual(metrics["no_skill"]["required_read_rate"], 0)
        self.assertEqual(metrics["baseline"]["invalid_outputs"], 12)
        self.assertEqual(metrics["candidate"]["agent_errors"], 12)
        self.assertFalse(metrics["candidate"]["usage_complete"])
        for variant, m in metrics.items():
            expected_calls = 36 if variant == "no_skill" else 12
            self.assertEqual((m["attempts"], m["passed"], m["model_calls"]), (12, 0, expected_calls))
