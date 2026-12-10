"""Offline recovery tests; all checkpoints and projects live in temporary dirs."""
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
from unittest.mock import AsyncMock, patch

from agents import agent as runtime, main as cli, session, tools


class ProjectFixture:
    def setup_projects(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bear-resume-test-", dir=os.environ.get("BEAR_TEST_TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project_a, self.project_b = self.root / "项目 A", self.root / "project-b"
        self.project_a.mkdir()
        self.project_b.mkdir()
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.project_a)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(session, "SESSION_DIR", self.root / "sessions"))
        self.output = io.StringIO()
        self.stack.enter_context(contextlib.redirect_stdout(self.output))

    def snapshot(self, id="session-a", protocol="openai"):
        return {
            "metadata": {"id": id, "cwd": str(Path.cwd()), "model": "fixture", "startTime": "2026-01-01T00:00:00Z"},
            "openaiMessages": [{"role": "user", "content": "继续上次的中文任务"}] if protocol == "openai" else None,
            "anthropicMessages": [{"role": "user", "content": "继续上次的中文任务"}] if protocol == "anthropic" else None,
            "foldedSessionMemories": [{"next_actions": ["验证修改"]}],
        }


class StorageTests(ProjectFixture, unittest.TestCase):
    def setUp(self):
        self.setup_projects()

    def test_project_isolation_for_latest_list_and_explicit_load(self):
        session.save_session("a", self.snapshot("a"))
        os.chdir(self.project_b)
        session.save_session("b", self.snapshot("b"))
        self.assertIsNone(session.load_session("a"))
        self.assertEqual(session.get_latest_session_id(), "b")
        os.chdir(self.project_a)
        self.assertEqual([x["id"] for x in session.list_sessions()], ["a"])
        self.assertEqual(session.get_latest_session_id(), "a")

    def test_latest_means_last_update_not_original_creation(self):
        old = self.snapshot("old")
        recent = self.snapshot("recent")
        recent["metadata"]["startTime"] = "2026-09-01T00:00:00Z"
        session.save_session("old", old)
        session.save_session("recent", recent)
        session.save_session("old", old)
        self.assertEqual(session.get_latest_session_id(), "old")

    def test_legacy_same_project_loaded_and_upgraded_on_next_save(self):
        legacy = session.SESSION_DIR / "old.json"
        legacy.parent.mkdir()
        original = json.dumps(self.snapshot("old"), ensure_ascii=False).encode("utf-8")
        legacy.write_bytes(original)
        loaded = session.load_session("old")
        self.assertEqual(loaded["metadata"]["protocol"], "openai")
        session.save_session("old", loaded)
        self.assertEqual(session.load_session("old")["schemaVersion"], 2)
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(len(session.list_sessions()), 1)
        os.chdir(self.project_b)
        self.assertEqual(session.list_sessions(), [])
        with self.assertRaisesRegex(session.SessionError, "another project"):
            session.load_session("old")

    def test_atomic_replace_failure_keeps_previous_snapshot_and_cleans_temp(self):
        session.save_session("a", self.snapshot("a"))
        path = session._store_dir() / "a.json"
        before = path.read_bytes()
        with patch.object(session.os, "replace", side_effect=OSError("simulated disk failure")):
            with self.assertRaises(OSError):
                session.save_session("a", self.snapshot("a"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob("*.tmp")), [])
        self.assertEqual(session.load_session("a")["metadata"]["id"], "a")

    def test_corrupt_latest_is_reported_and_valid_session_still_listed(self):
        session.save_session("good", self.snapshot("good"))
        (session._store_dir() / "broken.json").write_text('{"metadata":', encoding="utf-8")
        with self.assertWarns(RuntimeWarning):
            self.assertEqual(session.get_latest_session_id(), "good")
        with self.assertRaises(session.SessionError):
            session.load_session("broken")

    def test_validation_rejects_unsafe_ids_future_versions_and_wrong_project(self):
        for id in ("../secret", "a/b", "a\\b", "", "."):
            with self.subTest(id=id), self.assertRaises(session.SessionError):
                session.load_session(id)
        for change in ({"schemaVersion": 999}, {"runtime": {"currentTurns": -1}},
                       {"runtime": {"totalInputTokens": True}}, {"runtime": {"foldLastTime": float("nan")}}):
            with self.subTest(change=change), self.assertRaises(session.SessionError):
                session.save_session("a", {**self.snapshot("a"), **change})
        data = self.snapshot("a")
        data["metadata"]["cwd"] = str(self.project_b)
        with self.assertRaises(session.SessionError):
            session.save_session("a", data)
        self.assertFalse(session.SESSION_DIR.exists())

    def test_utf8_and_equivalent_project_paths_round_trip(self):
        data = self.snapshot("a")
        data["metadata"]["cwd"] = str(self.project_a / ".." / self.project_a.name)
        session.save_session("a", data)
        self.assertEqual(session.load_session("a")["openaiMessages"], data["openaiMessages"])

    def test_read_only_listing_does_not_create_session_directory(self):
        self.assertEqual(session.list_sessions(), [])
        self.assertFalse(session.SESSION_DIR.exists())


class MessageRecoveryTests(unittest.TestCase):
    def test_openai_partial_batch_preserves_result_and_marks_missing_unknown(self):
        original = [
            {"role": "assistant", "tool_calls": [{"id": "one"}, {"id": "two"}]},
            {"role": "tool", "tool_call_id": "one", "content": "write completed"},
        ]
        fixed, count = session.repair_messages(original, "openai")
        self.assertEqual(count, 1)
        self.assertEqual(fixed[:2], original)
        self.assertEqual(fixed[2]["tool_call_id"], "two")
        self.assertIn("UNKNOWN", fixed[2]["content"])
        self.assertEqual(session.repair_messages(fixed, "openai"), (fixed, 0))
        self.assertEqual(len(original), 2)

    def test_anthropic_partial_batch_fills_same_result_message(self):
        original = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "one"}, {"type": "tool_use", "id": "two"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "one", "content": "done"}]},
        ]
        fixed, count = session.repair_messages(original, "anthropic")
        self.assertEqual(count, 1)
        self.assertEqual(len(fixed), 2)
        self.assertEqual(fixed[1]["content"][0], original[1]["content"][0])
        self.assertEqual(fixed[1]["content"][1]["tool_use_id"], "two")
        self.assertTrue(fixed[1]["content"][1]["is_error"])
        self.assertEqual(session.repair_messages(fixed, "anthropic"), (fixed, 0))

    def test_anthropic_interrupted_before_first_result_has_no_empty_message(self):
        original = [{"role": "assistant", "content": [{"type": "tool_use", "id": "one"}]},
                    {"role": "user", "content": []}]
        fixed, count = session.repair_messages(original, "anthropic")
        self.assertEqual(count, 1)
        self.assertEqual(len(fixed), 2)
        self.assertTrue(fixed[1]["content"])

    def test_orphan_results_rejected_in_both_protocols(self):
        for protocol, message in (
            ("openai", {"role": "tool", "tool_call_id": "missing", "content": "done"}),
            ("anthropic", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "missing"}]}),
        ):
            with self.subTest(protocol=protocol), self.assertRaises(session.SessionError):
                session.repair_messages([message], protocol)


class RuntimeRecoveryTests(ProjectFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_projects()
        self.clients = []
        self.stack.enter_context(patch.object(runtime, "build_system_prompt", return_value="current trusted system prompt"))
        self.stack.enter_context(patch.object(runtime.Agent, "_build_side_query", return_value=None))
        self.stack.enter_context(patch.object(tools, "load_permission_rules", return_value={"allow": [], "deny": []}))
        self.stack.enter_context(patch.object(Path, "home", return_value=self.root))

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()

    def make_agent(self, protocol="openai", **kwargs):
        args = {"api_base": "http://127.0.0.1:9/v1"} if protocol == "openai" else {"anthropic_base_url": "http://127.0.0.1:9"}
        agent = runtime.Agent(**args, api_key="offline-fixture", model="fixture", custom_tools=[], **kwargs)
        self.clients.append(agent._openai_client or agent._anthropic_client)
        return agent

    async def test_runtime_round_trip_preserves_progress_identity_and_folded_memory(self):
        for protocol in ("openai", "anthropic"):
            with self.subTest(protocol=protocol):
                first = self.make_agent(protocol)
                first.total_input_tokens, first.total_output_tokens = 234, 56
                first.current_turns, first.last_input_token_count = 3, 44
                first._folded_session_memories = [{"next_actions": ["继续测试"]}]
                first._fold_count, first._fold_last_time = 2, 123.5
                first._pending_skill_extraction_window = {"user": "任务"}
                first._already_surfaced_memories = {"project-fact"}
                first._session_memory_bytes = 42
                first._auto_save(required=True)
                restored = self.make_agent(protocol, max_turns=3)
                restored._confirmed_paths.add("old approval")
                restored._read_file_state["file"] = 3
                restored.restore_session(session.load_session(first.session_id))
                self.assertEqual(restored.session_id, first.session_id)
                self.assertEqual(restored.session_start_time, first.session_start_time)
                self.assertEqual(restored.get_token_usage(), {"input": 234, "output": 56})
                self.assertTrue(restored._check_budget()["exceeded"])
                self.assertEqual(restored._folded_session_memories, first._folded_session_memories)
                self.assertEqual(restored._fold_count, 2)
                self.assertEqual(restored._pending_skill_extraction_window, first._pending_skill_extraction_window)
                self.assertEqual(restored._already_surfaced_memories, {"project-fact"})
                self.assertEqual(restored._session_memory_bytes, 42)
                self.assertFalse(restored._confirmed_paths)
                self.assertFalse(restored._read_file_state)
                restored._auto_save(required=True)
                self.assertEqual(session.load_session(first.session_id)["runtime"]["currentTurns"], 3)

    async def test_wrong_project_protocol_or_schema_rejected_without_mutation(self):
        agent = self.make_agent()
        original_id, original_messages = agent.session_id, deepcopy(agent._openai_messages)
        wrong_project = self.snapshot()
        wrong_project["metadata"]["cwd"] = str(self.project_b)
        for data in (wrong_project, self.snapshot(protocol="anthropic"), {**self.snapshot(), "schemaVersion": 999}):
            with self.assertRaises(session.SessionError):
                agent.restore_session(data)
            self.assertEqual(agent.session_id, original_id)
            self.assertEqual(agent._openai_messages, original_messages)

    async def test_restore_rebuilds_system_prompt_and_does_not_restore_yolo(self):
        data = self.snapshot()
        data["runtime"] = {"permissionMode": "bypassPermissions"}
        data["openaiMessages"].insert(0, {"role": "system", "content": "old unsafe system prompt"})
        agent = self.make_agent()
        agent.restore_session(data)
        self.assertEqual(agent.permission_mode, "default")
        self.assertIn("current trusted system prompt", agent._openai_messages[0]["content"])
        self.assertNotIn("old unsafe", str(agent._openai_messages))
        self.assertEqual(agent.tools, [])

    async def test_plan_restored_with_safe_path_and_explicit_mode_override(self):
        data = self.snapshot()
        expected = self.root / ".bear" / "plans" / "plan-session-a.md"
        data["runtime"] = {"permissionMode": "plan", "planFilePath": str(expected), "prePlanMode": "bypassPermissions"}
        agent = self.make_agent()
        agent.restore_session(data)
        self.assertEqual(agent.permission_mode, "plan")
        self.assertEqual(agent._plan_file_path, str(expected))
        self.assertEqual(agent._pre_plan_mode, "default")
        self.assertIn(str(expected), agent._system_prompt)
        other = self.make_agent(permission_mode="dontAsk")
        other.restore_session(data, permission_mode_override=True)
        self.assertEqual(other.permission_mode, "dontAsk")
        data["runtime"]["planFilePath"] = str(self.project_a / "unrelated.txt")
        with self.assertRaises(session.SessionError):
            self.make_agent().restore_session(data)

    async def test_manual_compaction_saved_immediately_and_survives_restore(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(protocol)
            messages = [{"role": "user", "content": "任务"}, {"role": "assistant", "content": "第一步"},
                        {"role": "user", "content": "继续"}, {"role": "assistant", "content": "第二步"}]
            if protocol == "openai":
                agent._openai_messages += messages
            else:
                agent._anthropic_messages = messages
            await agent.compact()
            data = session.load_session(agent.session_id)
            self.assertEqual(len(data["foldedSessionMemories"]), 1)
            self.assertEqual(data["runtime"]["foldCount"], 1)
            fresh = self.make_agent(protocol)
            fresh.restore_session(data)
            restored_messages = fresh._openai_messages if protocol == "openai" else fresh._anthropic_messages
            self.assertIn("session-folded-memory", str(restored_messages))
            self.assertEqual(fresh._folded_session_memories, data["foldedSessionMemories"])

    async def test_clear_is_saved_and_does_not_resurrect_folded_progress(self):
        agent = self.make_agent()
        agent._folded_session_memories = [{"next_actions": ["old"]}]
        agent.current_turns = 9
        agent._already_surfaced_memories = {"old"}
        agent.clear_history()
        data = session.load_session(agent.session_id)
        self.assertEqual(data["foldedSessionMemories"], [])
        self.assertEqual(data["runtime"]["currentTurns"], 0)
        self.assertEqual(data["runtime"]["alreadySurfacedMemories"], [])

    async def test_plan_toggle_saved_before_another_chat(self):
        agent = self.make_agent()
        agent.toggle_plan_mode()
        self.assertEqual(session.load_session(agent.session_id)["runtime"]["permissionMode"], "plan")
        agent.toggle_plan_mode()
        self.assertEqual(session.load_session(agent.session_id)["runtime"]["permissionMode"], "default")

    async def test_compact_tool_loop_remains_valid_after_context_reset(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(protocol)
            agent._tool_registry.register([t for t in tools.tool_definitions if t["name"] == "compact_context"])
            history = [{"role": "user", "content": "task"}, {"role": "assistant", "content": "progress"}]
            if protocol == "openai":
                agent._openai_messages += history
                agent._call_openai_stream = AsyncMock(side_effect=[
                    {"choices": [{"message": {"role": "assistant", "tool_calls": [
                        {"id": "compact", "type": "function", "function": {"name": "compact_context", "arguments": "{}"}}
                    ]}}]},
                    {"choices": [{"message": {"role": "assistant", "content": "continued"}}]},
                ])
            else:
                agent._anthropic_messages = history
                usage = SimpleNamespace(input_tokens=1, output_tokens=1)
                agent._call_anthropic_stream = AsyncMock(side_effect=[
                    SimpleNamespace(content=[SimpleNamespace(type="tool_use", id="compact", name="compact_context", input={})], usage=usage),
                    SimpleNamespace(content=[SimpleNamespace(type="text", text="continued")], usage=usage),
                ])
            await getattr(agent, f"_chat_{protocol}")("continue")
            data = session.load_session(agent.session_id)
            self.assertEqual(data["runtime"]["foldCount"], 1)
            messages = data["openaiMessages"] if protocol == "openai" else data["anthropicMessages"]
            self.assertEqual(session.repair_messages(messages, protocol), (messages, 0))
            self.assertIn("continued", str(messages))

    async def test_chat_cancellation_saves_unknown_result_and_can_continue(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(protocol)
            agent._augment_user_message_with_skill_context = lambda text: (text, None)
            agent._check_tool_call = lambda *args: {"action": "allow"}
            agent._execute_tool_call = AsyncMock(side_effect=asyncio.CancelledError())
            if protocol == "openai":
                agent._call_openai_stream = AsyncMock(return_value={"choices": [{"message": {
                    "role": "assistant", "tool_calls": [{"id": "write", "type": "function",
                    "function": {"name": "write_file", "arguments": "{}"}}]}}]})
            else:
                agent._call_anthropic_stream = AsyncMock(return_value=SimpleNamespace(
                    content=[SimpleNamespace(type="tool_use", id="write", name="write_file", input={})],
                    usage=SimpleNamespace(input_tokens=1, output_tokens=1)))
            await agent.chat("task")
            fresh = self.make_agent(protocol)
            fresh.restore_session(session.load_session(agent.session_id))
            messages = fresh._openai_messages if protocol == "openai" else fresh._anthropic_messages
            self.assertIn("UNKNOWN", str(messages))
            self.assertNotIn("Tool execution skipped: request aborted", str(messages))
            if protocol == "openai":
                fresh._call_openai_stream = AsyncMock(return_value={"choices": [{"message": {"role": "assistant", "content": "continue after inspection"}}]})
            else:
                fresh._call_anthropic_stream = AsyncMock(return_value=SimpleNamespace(
                    content=[SimpleNamespace(type="text", text="continue after inspection")],
                    usage=SimpleNamespace(input_tokens=1, output_tokens=1)))
            fresh._execute_tool_call = AsyncMock()
            await getattr(fresh, f"_chat_{protocol}")("inspect before continuing")
            fresh._execute_tool_call.assert_not_awaited()
            saved = session.load_session(fresh.session_id)
            self.assertIn("continue after inspection", str(saved))

    async def test_directory_change_blocks_tools_and_checkpoint(self):
        agent = self.make_agent()
        os.chdir(self.project_b)
        with self.assertRaises(session.SessionError):
            await agent._execute_tool_call("read_file", {"file_path": "any"})
        with self.assertRaises(session.SessionError):
            agent._auto_save(required=True)
        self.assertEqual(session.list_sessions(), [])

    async def test_checkpoint_failure_prevents_model_request(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(protocol)
            call = AsyncMock()
            setattr(agent, f"_call_{protocol}_stream", call)
            with patch.object(runtime, "save_session", side_effect=OSError("disk full")):
                with self.assertRaises(session.SessionError):
                    await getattr(agent, f"_chat_{protocol}")("task")
            call.assert_not_awaited()

    async def test_interrupted_tool_batch_recovers_completed_result_without_replay(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(protocol)
            # Use the real loop, simulated model response, and cancellable side effects.
            calls = [{"id": str(i), "type": "function", "function": {"name": "write_file", "arguments": '{"file_path":"fixture","content":"x"}'}}
                     for i in range(2)]
            if protocol == "openai":
                agent._call_openai_stream = AsyncMock(return_value={"choices": [{"message": {"role": "assistant", "tool_calls": calls}}]})
            else:
                blocks = [SimpleNamespace(type="tool_use", id=str(i), name="write_file", input={"file_path": "fixture", "content": "x"}) for i in range(2)]
                agent._call_anthropic_stream = AsyncMock(return_value=SimpleNamespace(content=blocks, usage=SimpleNamespace(input_tokens=12, output_tokens=3)))
            agent._check_tool_call = lambda *args: {"action": "allow"}
            handler = AsyncMock(side_effect=["first write committed", asyncio.CancelledError()])
            agent._execute_tool_call = handler
            with self.assertRaises(asyncio.CancelledError):
                await getattr(agent, f"_chat_{protocol}")("task")
            data = session.load_session(agent.session_id)
            self.assertIn("first write committed", str(data))
            fresh = self.make_agent(protocol)
            with patch.object(runtime, "execute_tool", new_callable=AsyncMock) as execute:
                fresh.restore_session(data)
                execute.assert_not_awaited()
            messages = fresh._openai_messages if protocol == "openai" else fresh._anthropic_messages
            self.assertIn("UNKNOWN", str(messages))
            self.assertIn("first write committed", str(messages))
            self.assertEqual(fresh.current_turns, 1)
            self.assertEqual(handler.await_count, 2)


class CliTests(ProjectFixture, unittest.TestCase):
    def setUp(self):
        self.setup_projects()

    def test_list_sessions_requires_neither_credentials_nor_agent(self):
        session.save_session("a", self.snapshot("a"))
        with patch("sys.argv", ["bear", "--list-sessions"]), patch.object(cli, "Agent") as constructor, patch.object(cli, "_load_env_file") as env:
            cli.main()
        constructor.assert_not_called()
        env.assert_not_called()
        self.assertIn("fixture", self.output.getvalue())

    def test_project_selection_happens_before_listing(self):
        session.save_session("a", self.snapshot("a"))
        with patch("sys.argv", ["bear", "--project", str(self.project_b), "--list-sessions"]):
            cli.main()
        self.assertIn("No recoverable sessions", self.output.getvalue())
        self.assertEqual(Path.cwd(), self.project_b)

    def test_requested_missing_resume_exits_instead_of_silently_starting_new(self):
        with patch("sys.argv", ["bear", "--resume"]), patch.object(cli, "_load_env_file"), patch.object(cli, "Agent") as constructor:
            with self.assertRaises(SystemExit) as error:
                cli.main()
        self.assertEqual(error.exception.code, 1)
        constructor.assert_not_called()

    def test_cli_passes_complete_snapshot_including_folded_memory(self):
        saved = session.save_session("a", self.snapshot("a"))
        with patch("sys.argv", ["bear", "--resume-id", "a"]), patch.object(cli, "_load_env_file"), \
             patch.object(cli, "_resolve_api_config", return_value=("http://localhost", "fixture-key", True)), \
             patch.object(cli, "Agent") as constructor, patch.object(cli, "run_repl", new_callable=AsyncMock):
            cli.main()
        constructor.return_value.restore_session.assert_called_once_with(saved, permission_mode_override=False)


if __name__ == "__main__":
    unittest.main()
