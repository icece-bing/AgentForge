"""Offline fixtures validate the evaluator; they are NOT measured Skill gains."""
from __future__ import annotations

import asyncio
import contextlib
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agents import online_skill_eval as legacy, skill_benchmark as bench


def dataset(count=2, split="test"):
    return {"schema_version": 1, "name": "offline-fixture", "cases": [
        {"id": f"case-{i}", "group": f"group-{i}", "split": split, "origin": "independent",
         "messages": [{"role": "user", "content": f"Fixture task {i}; answer using the contract."}],
         "checks": [{"id": "correct", "kind": "text_equals", "expected": "PRIVATE_REFERENCE", "hard": True}]}
        for i in range(count)]}


def frozen(count=2, split="test"):
    body = bench.validate_dataset(dataset(count, split))
    return {"dataset_id": bench.digest(body), "dataset": body}


def variant(text):
    return {"instructions": text, "sha256": bench.digest(text), "source": None}


VARIANTS = {"no_skill": variant(""), "baseline": variant("old instructions"), "candidate": variant("new instructions")}
SETTINGS = {"model": "offline-fixture", "temperature": 0, "max_tokens": 32, "execution_mode": "unit_test_fixture"}


class TempFixture:
    def setup_temp(self):
        temp = tempfile.TemporaryDirectory(prefix="bear-eval-test-", dir=os.environ.get("BEAR_TEST_TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(self.output))


class DatasetTests(TempFixture, unittest.TestCase):
    def setUp(self):
        self.setup_temp()

    def test_freeze_is_idempotent_but_rejects_changes(self):
        source, target = self.root / "source.json", self.root / "frozen.json"
        source.write_text(json.dumps(dataset()), encoding="utf-8")
        first = bench.freeze_dataset(source, target)
        self.assertEqual(bench.freeze_dataset(source, target), first)
        self.assertEqual(bench.load_dataset(target), first)
        changed = dataset()
        changed["cases"][0]["checks"][0]["expected"] = "changed"
        source.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaises(bench.BenchmarkError):
            bench.freeze_dataset(source, target)
        self.assertEqual(bench.load_dataset(target), first)

    def test_checksum_detects_modified_reference(self):
        data = frozen()
        data["dataset"]["cases"][0]["checks"][0]["expected"] = "tampered"
        path = self.root / "frozen.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(bench.BenchmarkError, "checksum"):
            bench.load_dataset(path)

    def test_group_cannot_cross_split_and_source_cannot_be_test(self):
        data = dataset()
        data["cases"][0]["split"] = "dev"
        data["cases"][1]["group"] = data["cases"][0]["group"]
        with self.assertRaises(bench.BenchmarkError):
            bench.validate_dataset(data)
        data = dataset()
        data["cases"][0]["origin"] = "skill_source"
        with self.assertRaises(bench.BenchmarkError):
            bench.validate_dataset(data)

    def test_duplicate_ids_and_normalized_prompts_rejected(self):
        for change in ("id", "prompt"):
            data = dataset()
            if change == "id":
                data["cases"][1]["id"] = data["cases"][0]["id"]
            else:
                text = data["cases"][0]["messages"][0]["content"]
                data["cases"][1]["messages"][0]["content"] = "  " + text.upper() + "  "
            with self.assertRaises(bench.BenchmarkError):
                bench.validate_dataset(data)

    def test_prompt_must_end_before_answer_and_cannot_hide_labels_in_message_fields(self):
        data = dataset()
        data["cases"][0]["messages"].append({"role": "assistant", "content": "PRIVATE_REFERENCE"})
        with self.assertRaises(bench.BenchmarkError):
            bench.validate_dataset(data)
        data = dataset()
        data["cases"][0]["messages"][0]["expected"] = "PRIVATE_REFERENCE"
        with self.assertRaises(bench.BenchmarkError):
            bench.validate_dataset(data)

    def test_format_only_and_remote_schema_rules_rejected(self):
        data = dataset()
        schema = {"id": "shape", "kind": "json_schema", "schema": {"type": "object"}}
        data["cases"][0]["checks"] = [schema]
        with self.assertRaises(bench.BenchmarkError):
            bench.validate_dataset(data)
        data = dataset()
        schema["schema"] = {"$ref": "https://never-fetch.invalid/schema"}
        data["cases"][0]["checks"].append(schema)
        with self.assertRaises(bench.BenchmarkError):
            bench.validate_dataset(data)

    def test_json_exact_checks_meaning_and_distinguishes_bool_from_integer(self):
        check = [{"id": "facts", "kind": "json_equals", "expected": {"paid": True}, "hard": True}]
        self.assertTrue(bench.grade('{"paid":true}', check)["task_success"])
        self.assertFalse(bench.grade('{"paid":1}', check)["task_success"])
        self.assertFalse(bench.grade('```json\n{"paid":true}\n```', check)["task_success"])
        self.assertFalse(bench.grade('{"paid":NaN}', check)["task_success"])

    def test_json_schema_nested_constraints(self):
        check = [{"id": "shape", "kind": "json_schema", "schema": {
            "type": "object", "properties": {"n": {"type": "integer", "minimum": 1}}, "required": ["n"], "additionalProperties": False}}]
        self.assertTrue(bench.grade('{"n":1}', check)["task_success"])
        for text in ('{"n":true}', '{"n":0}', '{"n":1,"extra":0}'):
            self.assertFalse(bench.grade(text, check)["task_success"])

    def test_skill_snapshot_uses_body_and_freezes_content(self):
        path = self.root / "SKILL.md"
        path.write_text("---\nname: fixture\n---\nActual instructions", encoding="utf-8")
        snapshot = bench.skill_snapshot(path)
        self.assertEqual(snapshot["instructions"], "Actual instructions")
        self.assertEqual(snapshot["sha256"], bench.digest("Actual instructions"))


class LegacyTests(TempFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_temp()
        self.stack.enter_context(patch.object(legacy, "get_evolution_dir", return_value=self.root))

    async def test_trailing_feedback_does_not_replace_answered_question_or_leak_answer(self):
        rows = [{"messages": [{"role": "user", "content": "original task"},
                              {"role": "assistant", "content": "ANSWER_SENTINEL"},
                              {"role": "user", "content": "FUTURE_FEEDBACK"}]}]
        sample = legacy._build_replay_pool("fixture", rows, {}, freeze=False)[0]
        self.assertEqual(sample["latest_user"], "original task")
        self.assertEqual(sample["latest_assistant"], "ANSWER_SENTINEL")
        generator = AsyncMock(return_value="fresh output")
        await legacy._generate_variant_response_async(variant={"snapshot": {"instructions": "rule"}}, sample=sample, side_query=generator)
        request = str(generator.call_args)
        self.assertNotIn("ANSWER_SENTINEL", request)
        self.assertNotIn("FUTURE_FEEDBACK", request)

    async def test_unanswered_only_window_is_not_a_scored_pair(self):
        self.assertEqual(legacy._build_replay_pool("fixture", [{"messages": [{"role": "user", "content": "pending"}]}], {}, freeze=False), [])

    async def test_frozen_pool_never_rewrites_existing_content_or_split(self):
        sample = {"sample_id": "id1", "split": "promotion_test", "time": "2020", "messages": [], "latest_assistant": "original"}
        first = legacy._freeze_replay_pool(skill_name="fixture", samples=[sample])
        changed = {**sample, "split": "mutate_dev", "latest_assistant": "changed"}
        result = legacy._freeze_replay_pool(skill_name="fixture", samples=[changed, {"sample_id": "id2", "split": "mutate_dev"}])
        self.assertEqual(next(x for x in result if x["sample_id"] == "id1"), first[0])

    async def test_source_conversations_stay_dev_and_old_leaky_pool_is_not_loaded(self):
        path = legacy._lineage_dataset_dir(legacy._lineage_id_for_skill("fixture")) / "replay_pool.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text('{"sample_id":"old-leaky","split":"promotion_test"}\n', encoding="utf-8")
        rows = [{"messages": [{"role": "user", "content": "task"}, {"role": "assistant", "content": "answer"}]}]
        samples = legacy._build_replay_pool("fixture", rows, {}, freeze=True)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["split"], "mutate_dev")
        self.assertNotEqual(samples[0]["sample_id"], "old-leaky")

    async def test_judge_string_false_cannot_pass(self):
        result = await legacy._evaluate_rule_async({"kind": "llm_binary", "params": {"requirement_text": "facts"}}, "output",
            sample={}, skill_name="fixture", side_query=AsyncMock(return_value='{"pass":"false","reason":"bad"}'))
        self.assertFalse(result["passed"])
        self.assertTrue(result["error"])

    async def test_legacy_api_failure_is_not_a_nonempty_answer(self):
        with self.assertRaises(RuntimeError):
            await legacy._generate_variant_response_async(variant={}, sample={"evidence_role": "skill_source_diagnostic_only", "messages": [{"role": "user", "content": "task"}]},
                side_query=AsyncMock(side_effect=RuntimeError("offline failure")))

    async def test_diagnostics_cannot_promote_or_mutate_using_source_scores(self):
        verdict = legacy._promotion_decision(status="healthy", candidate={"average_score": 99}, champion={})
        self.assertFalse(verdict["promoted"])
        query = AsyncMock()
        bundle = await legacy._build_candidate_eval_bundle_async(lineage_id="fixture", snapshot={}, replay_pool=[{}], rules=[], rule_summary={}, side_query=query)
        query.assert_not_awaited()
        self.assertIn("disabled_reason", bundle)
        with patch.object(legacy, "_active_skill_snapshots", return_value={"fixture": {"name": "fixture", "instructions": "answer"}}), \
             patch.object(legacy, "load_skill_stats", return_value={}), patch.object(legacy, "_set_champion") as promote:
            report = await legacy.evaluate_online_skill_evolution_async(write_report=True, write_artifacts=True)
        promote.assert_not_called()
        self.assertEqual(report["mode"], "online_skill_diagnostics")
        self.assertIn("NOT evidence", legacy.format_online_skill_eval(report))


class RunnerTests(TempFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_temp()

    async def run_fixture(self, generate, data=None, **kwargs):
        return await bench.run_benchmark(data or frozen(), deepcopy(VARIANTS), generate, settings=SETTINGS,
                                          output=self.root / "artifacts", split="test", **kwargs)

    async def test_labels_never_reach_generator_and_all_arms_run_with_identical_settings(self):
        query = AsyncMock(return_value=bench.Generation("PRIVATE_REFERENCE", 10, 2, "stop"))
        report = await self.run_fixture(query)
        self.assertEqual(query.await_count, 18)
        for call in query.call_args_list:
            system, messages, settings = call.args
            self.assertNotIn("PRIVATE_REFERENCE", str(call.args))
            self.assertNotIn("checks", str(call.args))
            self.assertEqual(settings, SETTINGS)
            self.assertEqual(messages[-1]["role"], "user")
        self.assertEqual(report["metrics"]["candidate"]["input_tokens"], 60)
        self.assertTrue(all(c["verdict"] == "inconclusive" for c in report["comparisons"].values()))
        for name in ("dataset.json", "variants.json", "manifest.json", "outputs.jsonl", "report.json", "report.md"):
            self.assertTrue((Path(report["run_dir"]) / name).is_file())

    async def test_api_failure_and_empty_response_cannot_pass_or_disappear(self):
        async def query(system, messages, settings):
            if "new instructions" in system:
                raise RuntimeError("secret-like-message-must-not-be-logged")
            return bench.Generation("")
        report = await self.run_fixture(query)
        self.assertEqual(report["metrics"]["candidate"]["errors"], 6)
        self.assertEqual(report["metrics"]["candidate"]["task_success_rate"], 0)
        self.assertIsNone(report["metrics"]["candidate"]["input_tokens"])
        raw = (Path(report["run_dir"]) / "outputs.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("secret-like-message", raw)
        self.assertIn("generation_or_scoring_errors", report["comparisons"]["baseline"]["reasons"])

    async def test_truncated_correct_text_is_still_error(self):
        report = await self.run_fixture(AsyncMock(return_value=bench.Generation("PRIVATE_REFERENCE", finish_reason="length")))
        self.assertEqual(report["metrics"]["candidate"]["task_success_rate"], 0)

    async def test_group_count_not_repeats_controls_evidence(self):
        data = frozen(10)
        for case in data["dataset"]["cases"]:
            case["group"] = "same-family"
        data["dataset_id"] = bench.digest(data["dataset"])
        async def query(system, *args):
            return bench.Generation("PRIVATE_REFERENCE" if "new instructions" in system else "wrong")
        report = await self.run_fixture(query, data=data, repeats=5)
        comparison = report["comparisons"]["baseline"]
        self.assertEqual(comparison["independent_groups"], 1)
        self.assertEqual(comparison["verdict"], "inconclusive")

    async def test_synthetic_positive_gate_and_reused_holdout_becomes_exploratory(self):
        async def query(system, *args):
            return bench.Generation("PRIVATE_REFERENCE" if "new instructions" in system else "wrong")
        first = await self.run_fixture(query, data=frozen(10))
        self.assertEqual(first["comparisons"]["baseline"]["verdict"], "improved_on_this_benchmark")
        second = await self.run_fixture(query, data=frozen(10))
        self.assertTrue(second["test_reused"])
        self.assertEqual(second["comparisons"]["baseline"]["verdict"], "inconclusive")

    async def test_negative_gate_reports_regression(self):
        async def query(system, *args):
            return bench.Generation("wrong" if "new instructions" in system else "PRIVATE_REFERENCE")
        report = await self.run_fixture(query, data=frozen(10))
        self.assertEqual(report["comparisons"]["baseline"]["verdict"], "regressed")
        self.assertEqual(len(report["comparisons"]["baseline"]["hard_regressions"]), 30)

    async def test_hard_regression_blocks_promotion_even_if_mean_improves(self):
        async def query(system, messages, settings):
            first = "task 0;" in messages[0]["content"]
            correct = not first if "new instructions" in system else first
            return bench.Generation("PRIVATE_REFERENCE" if correct else "wrong")
        report = await self.run_fixture(query, data=frozen(10))
        comparison = report["comparisons"]["baseline"]
        self.assertGreater(comparison["bootstrap_95_percent_interval"][0], 0)
        self.assertEqual(comparison["verdict"], "inconclusive")
        self.assertTrue(comparison["hard_regressions"])

    async def test_both_sdk_adapters_use_fixed_parameters_and_capture_usage(self):
        for protocol in ("openai", "anthropic"):
            if protocol == "openai":
                response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="answer"), finish_reason="stop")],
                    usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2))
            else:
                response = SimpleNamespace(content=[SimpleNamespace(type="text", text="answer")],
                    usage=SimpleNamespace(input_tokens=5, output_tokens=2), stop_reason="end_turn")
            create = AsyncMock(return_value=response)
            endpoint = SimpleNamespace(create=create)
            client = SimpleNamespace(chat=SimpleNamespace(completions=endpoint), messages=endpoint)
            client.with_options = Mock(return_value=client)
            agent = SimpleNamespace(use_openai=protocol == "openai", model="fixture",
                _api_base="https://user:password@example.test/private?api_key=SECRET", _anthropic_base_url=None,
                _openai_client=client, _anthropic_client=client)
            settings = bench.settings_for(agent)
            self.assertNotIn("SECRET", str(settings))
            self.assertNotIn("password", str(settings))
            result = await bench.make_generator(agent)("system", [{"role": "user", "content": "task"}], settings)
            self.assertEqual(result.text, "answer")
            self.assertEqual((result.input_tokens, result.output_tokens), (5, 2))
            kwargs = create.call_args.kwargs
            self.assertEqual(kwargs["temperature"], 0)
            self.assertEqual(kwargs["max_tokens"], 1024)
            self.assertNotIn("tools", kwargs)
            client.with_options.assert_called_once_with(timeout=60.0, max_retries=0)

    async def test_dev_and_identical_skills_cannot_be_positive_confirmation(self):
        variants = {"no_skill": variant(""), "candidate": variant("")}
        report = await bench.run_benchmark(frozen(10, "dev"), variants, AsyncMock(return_value=bench.Generation("PRIVATE_REFERENCE")),
            settings=SETTINGS, output=self.root / "artifacts", split="dev")
        self.assertIn("development_split_only", report["comparisons"]["no_skill"]["reasons"])
        self.assertIn("identical_instructions", report["comparisons"]["no_skill"]["reasons"])

    async def test_call_limit_blocks_before_network_or_artifact_creation(self):
        query = AsyncMock()
        with self.assertRaises(bench.BenchmarkError):
            await self.run_fixture(query, max_calls=1)
        query.assert_not_awaited()
        self.assertFalse((self.root / "artifacts").exists())

    async def test_interrupted_run_retains_outputs_and_reserves_test_exposure(self):
        query = AsyncMock(side_effect=[bench.Generation("wrong"), asyncio.CancelledError()])
        with self.assertRaises(asyncio.CancelledError):
            await self.run_fixture(query)
        directory = next((self.root / "artifacts" / "runs").iterdir())
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "interrupted")
        self.assertEqual(manifest["completed_calls"], 1)
        self.assertEqual(len((directory / "outputs.jsonl").read_text(encoding="utf-8").splitlines()), 1)
        report = await self.run_fixture(AsyncMock(return_value=bench.Generation("PRIVATE_REFERENCE")))
        self.assertTrue(report["test_reused"])

    async def test_output_order_deterministic_but_not_fixed_variant_first(self):
        first = await self.run_fixture(AsyncMock(return_value=bench.Generation("PRIVATE_REFERENCE")))
        second = await self.run_fixture(AsyncMock(return_value=bench.Generation("PRIVATE_REFERENCE")))
        def order(report):
            return [json.loads(line)["variant"] for line in (Path(report["run_dir"]) / "outputs.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(order(first), order(second))
        self.assertGreater(len(set(order(first)[::3])), 1)


class CliTests(TempFixture, unittest.TestCase):
    def setUp(self):
        self.setup_temp()

    def test_plan_does_not_load_credentials_or_call_model(self):
        data = self.root / "frozen.json"
        data.write_text(json.dumps(frozen()), encoding="utf-8")
        skill = self.root / "SKILL.md"
        skill.write_text("new instructions", encoding="utf-8")
        with patch("agents.main._load_env_file") as load_env, patch.object(bench, "make_generator") as factory:
            bench.main(["plan", "--dataset", str(data), "--candidate", str(skill), "--split", "test"])
        load_env.assert_not_called()
        factory.assert_not_called()
        self.assertIn("calls=12", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
