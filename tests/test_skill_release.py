"""Offline lifecycle fixtures, not measurements of real model/Skill quality."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from agents import skill_benchmark as bench, skill_release as release, skills


def content(body="NEW_RULES", *, name="demo", extra=""):
    return f"---\nname: {name}\ndescription: Release fixture\nversion: 0.1.0\n{extra}---\n{body}\n".encode()


class ReleaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bear-release-test-", dir=os.environ.get("BEAR_TEST_TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        old = Path.cwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.root)
        home = self.root / "home"
        home.mkdir()
        patcher = patch.object(Path, "home", return_value=home)
        patcher.start()
        self.addCleanup(patcher.stop)
        skills.reset_skill_cache()
        self.addCleanup(skills.reset_skill_cache)

    def legacy(self, *, extra=""):
        path = self.root / ".bear/skills/demo/SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content("OLD_RULES", extra=extra))
        skills.reset_skill_cache()
        return path

    def candidate(self, *, existing=True, extra=""):
        if existing:
            self.legacy()
        return release.stage_content(content(extra=extra))

    async def evaluate(self, candidate, *, improve=True, split="test", variants=None):
        data = bench.validate_dataset({"schema_version": 1, "name": "release-offline-fixture", "cases": [
            {"id": f"case-{i}", "group": f"group-{i}", "split": split, "origin": "independent",
             "messages": [{"role": "user", "content": f"Independent fixture task {i}"}],
             "checks": [{"id": "answer", "kind": "text_equals", "expected": "OK", "hard": True}]}
            for i in range(10)]})
        frozen = {"dataset_id": bench.digest(data), "dataset": data}
        if variants is None:
            variants = {"no_skill": bench.skill_snapshot(None), "candidate": bench.skill_snapshot(Path(candidate["file"]))}
            if candidate["baseline_file"]:
                variants["baseline"] = bench.skill_snapshot(Path(candidate["baseline_file"]))

        async def generator(system, messages, settings):
            return bench.Generation("OK" if improve and "NEW_RULES" in system else "wrong")

        # Emulate adapter metadata to exercise the production gate offline. These
        # artifacts live only in disposable test projects and are never real evidence.
        report = await bench.run_benchmark(frozen, variants, generator,
            settings={"model": "offline-fixture", "protocol": "openai", "temperature": 0,
                      "max_tokens": 32, "tools_enabled": False},
            output=self.root / "eval", split=split, repeats=3, max_calls=100)
        return Path(report["run_dir"])

    def mutate_json(self, path, change):
        value = json.loads(path.read_text(encoding="utf-8"))
        change(value)
        path.write_text(json.dumps(value), encoding="utf-8")

    async def validated(self, *, existing=True):
        candidate = self.candidate(existing=existing)
        run = await self.evaluate(candidate)
        receipt = release.validate_candidate(candidate["candidate_id"], run)
        self.assertTrue(receipt["ok"], receipt)
        return candidate, receipt

    def test_created_candidate_is_not_discoverable_or_executable(self):
        result = skills.create_skill("demo", "Release fixture", "NEW_RULES", allowed_tools=[], evidence="PRIVATE_FEEDBACK")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["activated"])
        self.assertIsNone(skills.execute_skill("demo", ""))
        self.assertFalse((self.root / ".bear/skills/demo/SKILL.md").exists())
        raw = Path(result["file"]).read_bytes()
        self.assertNotIn(b"PRIVATE_FEEDBACK", raw)
        parsed = release._validate_skill(raw)
        self.assertEqual(release.parse_allowed_tools(parsed.meta.get("allowed-tools")), [])

    def test_evolution_keeps_current_file_and_runtime_unchanged(self):
        path = self.legacy()
        old = path.read_bytes()
        result = skills.evolve_skill("demo", "durable lesson", instructions="NEW_RULES")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["activated"])
        self.assertEqual(path.read_bytes(), old)
        self.assertIn("OLD_RULES", skills.execute_skill("demo", "")["prompt"])
        self.assertEqual(Path(result["baseline_file"]).read_bytes(), old)

    def test_shared_user_target_cannot_bypass_project_gate(self):
        result = skills.create_skill("demo", "fixture", "NEW_RULES", target="user")
        self.assertFalse(result["ok"])
        self.assertFalse((Path.home() / ".bear/skills").exists())

    async def test_online_learning_only_stages(self):
        from agents.online_skill_evolution import OnlineSkillCandidate, maintain_online_skill_candidate
        result = await maintain_online_skill_candidate(
            candidate=OnlineSkillCandidate("demo", "Release fixture", instructions="NEW_RULES"),
            side_query=AsyncMock(return_value='{"action":"add","reason":"durable"}'))
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["activated"])
        self.assertIsNone(skills.get_skill_by_name("demo"))

    def test_unvalidated_candidate_cannot_publish(self):
        candidate = self.candidate()
        with self.assertRaises(release.ReleaseError):
            release.publish_candidate(candidate["candidate_id"])
        self.assertIn("OLD_RULES", skills.get_skill_by_name("demo").prompt_template)

    async def test_publication_and_rollback_refresh_cached_selection(self):
        candidate, _ = await self.validated()
        original = self.root / ".bear/skills/demo/SKILL.md"
        old = original.read_bytes()
        self.assertIn("OLD_RULES", skills.get_skill_by_name("demo").prompt_template)
        result = release.publish_candidate(candidate["candidate_id"])
        self.assertTrue(release.list_candidates()[0]["active"])
        self.assertIn("NEW_RULES", skills.get_skill_by_name("demo").prompt_template)
        self.assertEqual(original.read_bytes(), old)
        self.assertEqual(Path(skills.get_skill_by_name("demo").skill_dir), original.parent)
        rolled = release.rollback_skill("demo")
        self.assertFalse(release.list_candidates()[0]["active"])
        self.assertEqual(rolled["revision_id"], result["previous_revision"])
        self.assertEqual(release._current("demo")["raw"], old)
        self.assertIn("OLD_RULES", skills.get_skill_by_name("demo").prompt_template)
        release.rollback_skill("demo", to_revision=result["revision_id"])
        self.assertIn("NEW_RULES", skills.get_skill_by_name("demo").prompt_template)

    async def test_new_skill_can_be_deactivated_by_rollback(self):
        candidate, _ = await self.validated(existing=False)
        release.publish_candidate(candidate["candidate_id"])
        self.assertIsNotNone(skills.get_skill_by_name("demo"))
        self.assertEqual(release.rollback_skill("demo")["status"], "deactivated")
        self.assertIsNone(skills.get_skill_by_name("demo"))

    async def test_no_gain_blocks_publication(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate, improve=False)
        self.assertFalse(release.validate_candidate(candidate["candidate_id"], run)["ok"])
        with self.assertRaises(release.ReleaseError):
            release.publish_candidate(candidate["candidate_id"])

    async def test_changed_active_baseline_blocks_validation(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        (self.root / ".bear/skills/demo/SKILL.md").write_bytes(content("CHANGED"))
        receipt = release.validate_candidate(candidate["candidate_id"], run)
        self.assertFalse(receipt["ok"])
        self.assertIn("baseline changed", receipt["reason"])

    async def test_changed_active_baseline_blocks_publish_after_validation(self):
        candidate, _ = await self.validated()
        (self.root / ".bear/skills/demo/SKILL.md").write_bytes(content("CHANGED"))
        with self.assertRaisesRegex(release.ReleaseError, "baseline changed"):
            release.publish_candidate(candidate["candidate_id"])

    async def test_changed_candidate_requires_new_staging(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        Path(candidate["file"]).write_bytes(content("CHANGED"))
        with self.assertRaisesRegex(release.ReleaseError, "Candidate changed"):
            release.validate_candidate(candidate["candidate_id"], run)

    async def test_wrong_candidate_or_baseline_evaluation_rejected(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        path = run / "variants.json"
        original = path.read_bytes()
        for variant in ("candidate", "baseline"):
            with self.subTest(variant=variant):
                path.write_bytes(original)
                self.mutate_json(path, lambda value: value[variant].update(file_sha256="different"))
                receipt = release.validate_candidate(candidate["candidate_id"], run)
                self.assertFalse(receipt["ok"])
                self.assertIn(f"different {variant}", receipt["reason"])

    async def test_report_scores_are_recomputed(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        self.mutate_json(run / "report.json", lambda value: value["metrics"]["candidate"].update(task_success_rate=0.1))
        receipt = release.validate_candidate(candidate["candidate_id"], run)
        self.assertFalse(receipt["ok"])
        self.assertIn("recomputed", receipt["reason"])

    async def test_changed_response_cannot_keep_saved_grade(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        path = run / "outputs.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        next(row for row in rows if row["variant"] == "candidate")["response"] = "wrong"
        path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        receipt = release.validate_candidate(candidate["candidate_id"], run)
        self.assertFalse(receipt["ok"])
        self.assertIn("grades disagree", receipt["reason"])

    async def test_missing_and_duplicate_rows_rejected(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        path = run / "outputs.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        for rows in (lines[:-1], lines[:-1] + [lines[0]]):
            path.write_text("\n".join(rows), encoding="utf-8")
            self.assertFalse(release.validate_candidate(candidate["candidate_id"], run)["ok"])

    async def test_incomplete_or_provenance_free_run_rejected(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate)
        path = run / "manifest.json"
        original = path.read_bytes()
        for updates in ({"status": "interrupted"}, {"project": "other"}, {"runner_version": None}):
            path.write_bytes(original)
            self.mutate_json(path, lambda value: value.update(updates))
            self.assertFalse(release.validate_candidate(candidate["candidate_id"], run)["ok"])

    async def test_dev_set_cannot_authorize_publication(self):
        candidate = self.candidate()
        run = await self.evaluate(candidate, split="dev")
        self.assertFalse(release.validate_candidate(candidate["candidate_id"], run)["ok"])

    async def test_reused_holdout_is_rejected(self):
        candidate = self.candidate()
        await self.evaluate(candidate)
        reused = await self.evaluate(candidate)
        self.assertFalse(release.validate_candidate(candidate["candidate_id"], reused)["ok"])

    async def test_copied_evidence_tampering_blocks_publish(self):
        candidate, receipt = await self.validated()
        evidence = Path(candidate["file"]).parent / "evidence" / receipt["evidence_id"]
        (evidence / "outputs.jsonl").write_text("", encoding="utf-8")
        with self.assertRaisesRegex(release.ReleaseError, "evidence changed"):
            release.publish_candidate(candidate["candidate_id"])

    async def test_text_eval_cannot_approve_fork_or_tool_grant_change(self):
        self.legacy()
        for extra in ("context: fork\n", 'allowed-tools: ["bash"]\n'):
            with self.subTest(extra=extra):
                candidate = release.stage_content(content(extra=extra))
                # Independent output roots isolate the two fixture validations.
                with patch.object(self, "root", self.root / ("fork" if "fork" in extra else "tools")):
                    run = await self.evaluate(candidate)
                receipt = release.validate_candidate(candidate["candidate_id"], run)
                self.assertFalse(receipt["ok"])
                self.assertTrue("Fork" in receipt["reason"] or "Tool grant" in receipt["reason"], receipt)

    async def test_registry_write_failure_does_not_activate_revision(self):
        candidate, _ = await self.validated()
        atomic = release._atomic_json

        def fail_registry(path, value):
            if path.name == "registry.json":
                raise OSError("simulated disk failure")
            atomic(path, value)

        with patch.object(release, "_atomic_json", side_effect=fail_registry):
            with self.assertRaises(OSError):
                release.publish_candidate(candidate["candidate_id"])
        self.assertIn("OLD_RULES", skills.get_skill_by_name("demo").prompt_template)
        self.assertFalse((release.release_root() / "registry.json").exists())

    async def test_corrupt_active_snapshot_fails_closed_but_rollback_works(self):
        candidate, _ = await self.validated()
        release.publish_candidate(candidate["candidate_id"])
        skills.get_skill_by_name("demo")  # warm cache before modifying the snapshot
        release._current("demo")["file"].write_bytes(content("CORRUPT"))
        with self.assertRaisesRegex(release.ReleaseError, "snapshot was modified"):
            skills.get_skill_by_name("demo")
        release.rollback_skill("demo")
        self.assertIn("OLD_RULES", skills.get_skill_by_name("demo").prompt_template)

    async def test_rollback_rejects_unknown_revision(self):
        candidate, _ = await self.validated()
        release.publish_candidate(candidate["candidate_id"])
        with self.assertRaises(release.ReleaseError):
            release.rollback_skill("demo", to_revision="0" * 32)

    async def test_next_evolution_uses_published_snapshot_as_baseline(self):
        candidate, _ = await self.validated()
        release.publish_candidate(candidate["candidate_id"])
        active_raw = release._current("demo")["raw"]
        result = skills.evolve_skill("demo", "next lesson", instructions="NEXT_RULES")
        self.assertTrue(result["ok"], result)
        self.assertEqual(Path(result["baseline_file"]).read_bytes(), active_raw)
        self.assertEqual(release._current("demo")["raw"], active_raw)

    def test_legacy_user_precedence_matches_frozen_baseline(self):
        self.legacy()
        user_file = Path.home() / ".bear/skills/demo/SKILL.md"
        user_file.parent.mkdir(parents=True)
        user_file.write_bytes(content("USER_RULES"))
        result = skills.evolve_skill("demo", "durable", instructions="NEW_RULES")
        self.assertTrue(result["ok"], result)
        self.assertEqual(Path(result["baseline_file"]).read_bytes(), user_file.read_bytes())

    async def test_validation_receipt_is_bound_to_candidate_id(self):
        candidate, _ = await self.validated()
        receipt = Path(candidate["file"]).parent / "validation.json"
        self.mutate_json(receipt, lambda value: value.update(candidate_id="0" * 32))
        with self.assertRaisesRegex(release.ReleaseError, "validation receipt"):
            release.publish_candidate(candidate["candidate_id"])

    def test_overlapping_release_operations_are_rejected(self):
        with release._locked():
            with self.assertRaisesRegex(release.ReleaseError, "Another Skill"):
                with release._locked():
                    self.fail("second writer acquired lock")

    def test_candidate_project_identity_and_path_validation(self):
        candidate = self.candidate()
        path = Path(candidate["file"]).parent / "candidate.json"
        self.mutate_json(path, lambda value: value.update(project="different-project"))
        with self.assertRaises(release.ReleaseError):
            release._candidate(candidate["candidate_id"])
        with self.assertRaises(release.ReleaseError):
            release.publish_candidate("../../outside")


if __name__ == "__main__":
    unittest.main()
