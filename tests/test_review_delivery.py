"""Offline regression tests for review requests, delivery decisions and snapshots."""
import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agentforge import jobs, review_exercises as exercises, review_v2, store
from agents import main, skill_benchmark as bench, skill_release as release
from agents.agent import Agent

EMPTY = '{"findings":[]}'
VERSION = {"revision": "fixture", "sha256": None, "instructions": "first\r\nsecond"}


def payload(case="line-shift"):
    return dict(exercises.public_case(case), version=VERSION, dataset_version="v2", check_locations=True)


def finding(line=3, file="decode.py"):
    return dict(file=file, line=line, category="exception_path", reason="bad bytes", suggestion="catch zlib.error")


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_and_frozen_requests_match_for_all_v2_cases(self):
        source = json.loads(Path(review_v2.__file__).with_name("cases_v2.json").read_text(encoding="utf8"))
        dataset = review_v2.dataset()
        frozen = {"dataset": dataset, "dataset_id": bench.digest(dataset)}
        agent = SimpleNamespace(use_openai=True, model="fixture", _api_base="http://localhost",
                                _openai_client=SimpleNamespace(close=AsyncMock()), _anthropic_client=None)
        cfg = review_v2.output_settings(agent)
        generate = AsyncMock(return_value=bench.Generation(EMPTY, finish_reason="stop"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "SKILL.md"
            path.write_bytes(b"---\r\nname: fixture\r\n---\r\nfirst\r\nsecond\r\n")
            variants = {"candidate": bench.skill_snapshot(path), "no_skill": bench.skill_snapshot(None)}
            for split in ("dev", "test"):
                await bench.run_benchmark(frozen, variants, generate, settings=cfg, output=Path(tmp),
                                          split=split, repeats=1)
        expected = [call.args for call in generate.await_args_list if call.args[0] != bench.BASE_SYSTEM]
        self.assertEqual(len(expected), 36)
        generate.reset_mock()
        with patch.object(jobs, "make_agent", return_value=agent), patch.object(bench, "make_generator", return_value=generate):
            for item in source:
                data = dict(payload(), diff=item["diff"], context=item["context"])
                await jobs.execute({"kind": "review", "payload": data})
        self.assertCountEqual([call.args for call in generate.await_args_list], expected)
        for system, messages, _ in expected:
            self.assertIn("first\nsecond", system)
            self.assertIn("旧行号、新行号", messages[0]["content"])
            self.assertNotIn('"expected"', messages[0]["content"])

    def test_unversioned_annotated_request_keeps_v2_prompt(self):
        data = payload()
        del data["dataset_version"]
        self.assertEqual(jobs.live_prompt(data), review_v2.prompt(data["diff"], data["context"]))
        del data["check_locations"]
        self.assertEqual(jobs.live_prompt(data), jobs.prompt(data["diff"], data["context"]))

    def test_snapshot_cannot_mix_two_registry_reads(self):
        def registry(rev):
            return {"skills": {jobs.SKILL: {"active": rev}}}

        def content(rev, name):
            return {"sha256": "hash-" + rev, "parsed": SimpleNamespace(body="body-" + rev)}

        with patch.object(release, "_state", side_effect=[registry("A"), registry("B")]) as state, \
                patch.object(release, "_revision", side_effect=content):
            self.assertEqual(jobs.snapshot(), {"revision": "A", "sha256": "hash-A", "instructions": "body-A"})
            state.assert_called_once_with()
            self.assertEqual(jobs.snapshot()["revision"], "B")


class DecisionTests(unittest.TestCase):
    def test_positive_and_empty_results(self):
        for rows, decision in (([finding()], "findings_ready"), ([], "no_finding_in_scope")):
            result = jobs.assess_delivery(payload(), {"review": {"findings": rows}})
            self.assertEqual(result["decision"], decision)

    def test_one_bad_location_holds_entire_report(self):
        for issue, status in ((finding(4), "old_coordinate_only"), (finding(90), "outside_visible_hunks"),
                              (finding(file="other.py"), "file_outside_patch")):
            with self.subTest(status=status):
                rows = [finding(), issue]
                result = jobs.assess_delivery(payload(), {"review": {"findings": rows}})
                self.assertEqual(result["decision"], "needs_review")
                self.assertEqual(result["locations"][1]["status"], status)

    def test_unmappable_diff_even_with_empty_result(self):
        data = dict(payload(), diff="+no file header")
        result = jobs.assess_delivery(data, {"review": {"findings": []}})
        self.assertEqual(result["decision"], "needs_review")

    def test_text_truncation_cannot_deliver_a_parseable_fragment(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            store.init()
            key = store.enqueue("review", "test", payload())
            agent = SimpleNamespace(use_openai=True, model="fixture", _api_base="http://localhost",
                                    _openai_client=SimpleNamespace(close=AsyncMock()), _anthropic_client=None)
            gen = AsyncMock(return_value=bench.Generation(EMPTY, 3, 4, "length"))
            with patch.object(jobs, "make_agent", return_value=agent), patch.object(bench, "make_generator", return_value=gen):
                jobs.perform(key)
            row = store.get(key)
            self.assertEqual((row["status"], row["error"]), ("failed", "incomplete_output"))
            self.assertEqual(row["result"]["decision"], "invalid_output")
            self.assertEqual(row["result"]["output_tokens"], 4)
            self.assertNotIn("review", row["result"])


class AttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def run_review(self, data, *, protocol="openai", read=None, end=None, text=EMPTY):
        """Run real tool dispatch and final parsing, stubbing only the model boundary."""
        if protocol == "openai":
            calls = []
            if read:
                tool = {"id": "r1", "type": "function", "function": {
                    "name": "read_file", "arguments": json.dumps({"file_path": read})}}
                calls.append({"choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant", "tool_calls": [tool], "content": None}}]})
            calls.append({"choices": [{"finish_reason": end, "message": {"role": "assistant", "content": text}}]})
            method = "_call_openai_stream"
        else:
            usage = SimpleNamespace(input_tokens=2, output_tokens=1)
            calls = []
            if read:
                block = SimpleNamespace(type="tool_use", id="r1", name="read_file", input={"file_path": read})
                calls.append(SimpleNamespace(content=[block], stop_reason="tool_use", usage=usage))
            calls.append(SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=end, usage=usage))
            method = "_call_anthropic_stream"
        # A premature stop can be challenged twice. Preserve the same bad answer
        # on each retry so refusal and partial-evidence checks still run.
        calls.extend([calls[-1]] * 2)
        config = ("http://127.0.0.1:1", "offline", protocol == "openai")
        with patch.object(main, "_load_env_file"), patch.object(main, "_resolve_api_config", return_value=config), \
                patch.object(Agent, method, new=AsyncMock(side_effect=calls)):
            return await jobs.execute({"kind": "review", "payload": data})

    async def test_no_read_in_ordinary_task_is_not_a_clean_review(self):
        result = await self.run_review(payload("docs-global"), end="stop")
        self.assertEqual(result["decision"], "needs_context")
        self.assertEqual(result["missing_reads"], ["repository.py"])

    async def test_exercise_and_ordinary_tasks_share_read_requirement(self):
        data = dict(payload("docs-scoped"), exercise_id="docs-scoped")
        result = await self.run_review(data, end="stop")
        self.assertEqual(result["decision"], "needs_context")
        self.assertEqual(result["exercise_score"]["missing_reads"], ["repository.py"])
        self.assertFalse(result["exercise_score"]["passed"])

    async def test_failed_read_is_not_credited(self):
        with patch("agents.agent.execute_tool", new=AsyncMock(return_value="Error reading file")):
            result = await self.run_review(payload("docs-scoped"), read="repository.py", end="stop")
        self.assertEqual(result["verified_reads"], [])
        self.assertEqual(result["decision"], "needs_context")

    async def test_partial_coverage_blocks_even_nonempty_findings(self):
        data = payload("docs-global")
        data["files"].append({"name": "caller.py", "text": "pass"})
        raw = json.dumps({"findings": [finding(4, "handler.py")]})
        result = await self.run_review(data, read="repository.py", end="stop", text=raw)
        self.assertEqual(result["verified_reads"], ["repository.py"])
        self.assertEqual(result["missing_reads"], ["caller.py"])
        self.assertEqual(result["decision"], "needs_context")

    async def test_verified_crlf_attachment_on_both_protocols(self):
        data = payload("docs-scoped")
        data["files"][0]["text"] = data["files"][0]["text"].replace("\n", "\r\n")
        for protocol, end in (("openai", "stop"), ("anthropic", "end_turn")):
            with self.subTest(protocol=protocol):
                result = await self.run_review(data, protocol=protocol, read="repository.py", end=end)
                self.assertEqual(result["verified_reads"], ["repository.py"])
                self.assertEqual(result["decision"], "no_finding_in_scope")

    async def test_abnormal_final_turn_preserves_evidence_but_no_review(self):
        for protocol, end in (("openai", "length"), ("anthropic", "max_tokens"), ("openai", None)):
            with self.subTest(protocol=protocol), self.assertRaises(jobs.ReviewOutputError) as caught:
                await self.run_review(payload("docs-scoped"), protocol=protocol, read="repository.py", end=end)
            details = caught.exception.details
            self.assertEqual(details["verified_reads"], ["repository.py"])
            self.assertEqual(details["output_error"], "incomplete_output")
            self.assertEqual(details["raw_response"], EMPTY)
            self.assertNotIn("review", details)

    async def test_openai_stream_missing_final_event_is_not_stop(self):
        async def chunks():
            delta = SimpleNamespace(content=EMPTY, tool_calls=None)
            yield SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta, finish_reason=None)])

        agent = Agent(api_base="http://127.0.0.1:1", api_key="offline", model="fixture",
                      is_sub_agent=True, custom_system_prompt="fixture", custom_tools=[])
        try:
            with patch.object(agent._openai_client.chat.completions, "create", new=AsyncMock(return_value=chunks())):
                await agent.run_once("fixture")
            self.assertIsNone(agent.last_finish_reason)
        finally:
            await agent._openai_client.close()

    async def test_malformed_attachment_output_is_rejected(self):
        for text, error in (("", "empty_output"), ("not json", "invalid_review_json")):
            with self.subTest(text=text), self.assertRaises(jobs.ReviewOutputError) as caught:
                await self.run_review(payload("docs-scoped"), end="stop", text=text)
            self.assertEqual(caught.exception.details["output_error"], error)
