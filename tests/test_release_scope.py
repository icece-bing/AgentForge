"""Release gates use disposable projects and deterministic offline outputs only."""
import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agentforge import app, jobs, review, review_v2, store
from agents import skill_benchmark as bench, skill_release as rel


class ReviewScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(tmp))
        self.enterContext(patch.object(Path, "home", return_value=tmp / "home"))
        store.init()
        self.actor = {"name": "owner", "role": "publisher"}
        self.agent = SimpleNamespace(use_openai=True, model="fixture", _api_base="http://localhost",
                                     _openai_client=SimpleNamespace(close=AsyncMock()), _anthropic_client=None)
        self.cfg = review_v2.output_settings(self.agent)
        self.generate = AsyncMock(return_value=bench.Generation('{"findings":[]}', finish_reason="stop"))
        self.enterContext(patch.object(jobs, "make_agent", return_value=self.agent))
        self.enterContext(patch.object(bench, "make_generator", return_value=self.generate))

    async def validate(self, baseline=True):
        if baseline:
            path = Path(".bear/skills/python-change-review/SKILL.md")
            path.parent.mkdir(parents=True)
            path.write_text("---\nname: python-change-review\ndescription: old\n---\nORIGINAL", encoding="utf8")
        cid = app.dispatch("/api/stage", {"instructions": "TEXT_ONLY"}, self.actor)["candidate"]
        directory, meta = rel._candidate(cid)
        variants = {"no_skill": bench.skill_snapshot(None), "candidate": bench.skill_snapshot(directory / "SKILL.md")}
        if baseline:
            variants["baseline"] = bench.skill_snapshot(directory / "baseline.SKILL.md")
        body = review.dataset("v2")
        refs = {c["messages"][0]["content"]: c["checks"][0]["expected"] for c in body["cases"]}

        async def fixture(system, messages, cfg):
            items = refs[messages[0]["content"]] if "TEXT_ONLY" in system else []
            findings = [dict(file=e["file"], line=e["lines"][0], category=e["categories"][0],
                             reason="example", suggestion="example") for e in items]
            return bench.Generation(json.dumps({"findings": findings}), finish_reason="stop")

        report = await bench.run_benchmark({"dataset": body, "dataset_id": bench.digest(body)}, variants,
                                           fixture, settings=self.cfg, output=store.root() / "bench", split="test")
        receipt = rel.validate_candidate(cid, Path(report["run_dir"]))
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["scope"], review.text_scope(self.cfg))
        return cid, directory / "validation.json"

    def enqueue(self, files=None):
        data = {"diff": "+pass", "files": files or [], "execution_mode": "text"}
        return store.get(app.dispatch("/api/review", data, self.actor)["id"])

    async def test_publish_and_rollback_do_not_change_attachment_rule(self):
        cid, _ = await self.validate()
        original = jobs.snapshot("attachments")
        self.assertEqual(original["instructions"].strip(), "ORIGINAL")
        published = app.dispatch("/api/publish", {"candidate": cid}, self.actor)
        state = app.dispatch("/api/state", {}, self.actor)
        self.assertEqual(state["active"]["revision"], published["revision_id"])
        self.assertEqual(state["history"][0]["scope"], review.text_scope(self.cfg))
        job = self.enqueue([{"name": "a.py", "text": "pass"}])
        self.assertEqual(job["payload"]["execution_mode"], "attachments")
        pinned = job["payload"]["version"]
        self.assertEqual(pinned, state["active_attachments"])
        self.assertEqual(pinned["sha256"], original["sha256"])
        self.assertEqual(pinned["revision"], published["previous_revision"])
        jobs.check_review_scope(job["payload"])
        queued = self.enqueue()
        app.dispatch("/api/rollback", {}, self.actor)
        self.assertEqual(jobs.snapshot("attachments"), pinned)
        self.assertEqual(jobs.snapshot(), pinned)
        await jobs.execute(queued)
        self.assertIn("TEXT_ONLY", self.generate.await_args.args[0])
        rel.rollback_skill(review.SKILL, to_revision=published["revision_id"])
        self.assertEqual(jobs.snapshot("attachments"), pinned)

    async def test_no_previous_rule_and_unscoped_queue(self):
        cid, _ = await self.validate(baseline=False)
        rel.publish_candidate(cid)
        self.assertEqual(jobs.snapshot("attachments")["revision"], "no_skill")
        job = self.enqueue()
        del job["payload"]["execution_mode"]
        del job["payload"]["version"]["scope"]
        job["payload"]["files"] = [{"name": "x.py", "text": "pass"}]
        with patch.object(jobs, "review_with_tools") as tools:
            with self.assertRaisesRegex(jobs.ReviewOutputError, "review_scope_mismatch"):
                await jobs.execute(job)
            tools.assert_not_called()

    async def test_missing_or_modified_receipt_denied(self):
        cid, path = await self.validate()
        receipt = json.loads(path.read_text(encoding="utf8"))
        for scope in (None, dict(receipt["scope"], mode="attachments")):
            bad = dict(receipt, scope=scope)
            if scope is None:
                del bad["scope"]
            path.write_text(json.dumps(bad), encoding="utf8")
            with self.assertRaisesRegex(rel.ReleaseError, "execution scope"):
                rel.publish_candidate(cid)
            self.assertEqual(jobs.snapshot()["revision"], "legacy")

    async def test_profile_contract_mode_or_snapshot_drift_blocks_inference(self):
        cid, _ = await self.validate()
        rel.publish_candidate(cid)
        for field, value in (("execution_mode", "attachments"), ("dataset_version", "v1"),
                             ("instructions", "modified"), ("model", "different")):
            job = self.enqueue()
            if field == "model":
                self.agent.model = value
            elif field == "instructions":
                job["payload"]["version"][field] = value
            else:
                job["payload"][field] = value
            with self.assertRaises(jobs.ReviewOutputError):
                await jobs.execute(job)
        self.generate.assert_not_awaited()
