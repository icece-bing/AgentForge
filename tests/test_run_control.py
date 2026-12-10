"""Offline usage/cancellation tests; synthetic tokens are not benchmark results."""
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agents import agent as runtime, session, main
from agents.run_control import (RunLimits, TokenPrices, UsageLedger, RunStopped,
                                normalize_usage, run_shell, gather_owned)


class AccountingTests(unittest.TestCase):
    def test_cache_tokens_are_not_counted_twice(self):
        usage = normalize_usage({"prompt_tokens": 100, "completion_tokens": 10,
                                 "prompt_tokens_details": {"cached_tokens": 40}}, "openai")
        self.assertEqual(usage, {"input": 60, "output": 10, "cache_read": 40, "cache_write": 0})
        usage = normalize_usage(NS(input_tokens=60, output_tokens=10, cache_read_input_tokens=40,
                                  cache_creation_input_tokens=20), "anthropic")
        self.assertEqual(sum(usage.values()), 130)

    def test_missing_usage_is_unknown_and_bad_values_are_rejected(self):
        for usage in (None, {}, {"prompt_tokens": -1, "completion_tokens": 0},
                      {"prompt_tokens": True, "completion_tokens": 0}):
            self.assertIsNone(normalize_usage(usage, "openai"))

    def test_prices_require_explicit_configuration(self):
        with self.assertRaises(ValueError):
            UsageLedger(max_cost=1)
        for price in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                TokenPrices(input=price)
        for limit in (0, -1, float("nan")):
            with self.assertRaises(ValueError):
                RunLimits(request_timeout=limit)

    def test_missing_cache_price_is_not_free(self):
        ledger = UsageLedger(prices=TokenPrices(input=1, output=2), max_cost=10)
        row = ledger.begin("fixture", "openai", "main")
        ledger.finish(row, {"prompt_tokens": 100, "completion_tokens": 10,
                            "prompt_cache_hit_tokens": 20}, "complete", 0.5)
        self.assertIsNone(row["cost_usd"])
        with self.assertRaisesRegex(RunStopped, "Cost unknown"):
            ledger.begin("fixture", "openai", "main")

    def test_request_limit_reserves_before_response(self):
        ledger = UsageLedger(RunLimits(max_calls=1))
        ledger.begin("fixture", "openai", "main")
        with self.assertRaisesRegex(RunStopped, "count limit"):
            ledger.begin("fixture", "openai", "skill_evolution")

    def test_token_and_cost_thresholds_stop_next_request(self):
        for ledger in (UsageLedger(RunLimits(max_tokens=10)),
                       UsageLedger(prices=TokenPrices(input=1, output=1), max_cost=0.00001)):
            row = ledger.begin("fixture", "openai", "main")
            ledger.finish(row, {"prompt_tokens": 10, "completion_tokens": 1}, "complete", 0.1)
            with self.assertRaises(RunStopped):
                ledger.begin("fixture", "openai", "memory")

    def test_unknown_usage_stops_token_limited_run(self):
        ledger = UsageLedger(RunLimits(max_tokens=100))
        row = ledger.begin("fixture", "openai", "main")
        ledger.finish(row, None, "cancelled", 0.1)
        with self.assertRaisesRegex(RunStopped, "usage unknown"):
            ledger.check()
        self.assertEqual(ledger.summary()["unknown_usage_calls"], 1)

    def test_restore_marks_inflight_unknown_without_repricing(self):
        ledger = UsageLedger(prices=TokenPrices(input=1, output=2))
        row = ledger.begin("model-a", "openai", "main")
        ledger.finish(row, {"prompt_tokens": 100, "completion_tokens": 10}, "complete", 0.1)
        ledger.begin("model-a", "openai", "main")
        restored = UsageLedger(prices=TokenPrices(input=100, output=200))
        restored.restore(ledger.snapshot())
        self.assertEqual(restored.calls[0]["cost_usd"], row["cost_usd"])
        self.assertEqual(restored.calls[1]["status"], "interrupted")
        self.assertIsNone(restored.calls[1]["cost_usd"])

    def test_corrupt_accounting_cannot_be_restored(self):
        ledger = UsageLedger()
        row = ledger.begin("fixture", "openai", "main")
        row["cost_usd"] = -1
        with self.assertRaises(ValueError):
            ledger.restore(ledger.snapshot())


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bear-control-test-", dir=os.environ.get("BEAR_TEST_TMPDIR"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        old = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(session, "SESSION_DIR", self.root / "sessions"))
        self.stack.enter_context(patch.dict(os.environ, {"BEAR_AUTO_SKILL_EVOLUTION": "0"}))
        self.agents = []

    async def asyncTearDown(self):
        for agent in self.agents:
            await agent.aclose()

    def agent(self, protocol="openai", **kwargs):
        agent = runtime.Agent(api_key="offline-test", api_base="http://localhost.invalid/v1" if protocol == "openai" else None,
            custom_tools=[], custom_system_prompt="offline test", **kwargs)
        agent._augment_user_message_with_skill_context = lambda text: (text, None)
        agent._online_evolution_enabled = lambda: False
        self.agents.append(agent)
        return agent

    async def wait_until(self, predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)

    def stream(self, agent, *, usage=None, error=None, started=None, closed=None, hang=False):
        async def events():
            try:
                if started:
                    started.set()
                if usage is not None:
                    yield NS(usage=NS(**usage), choices=[])
                if error:
                    raise error
                if hang:
                    await asyncio.Event().wait()
            finally:
                if closed:
                    closed.set()
        agent._openai_client.chat.completions.create = AsyncMock(side_effect=lambda **kw: events())

    async def test_cancel_stream_closes_it_and_marks_unknown_usage(self):
        agent = self.agent()
        agent._build_side_query = lambda **kw: None
        started, closed = asyncio.Event(), asyncio.Event()
        self.stream(agent, started=started, closed=closed, hang=True)
        task = asyncio.create_task(agent.chat("fixture"))
        await started.wait()
        self.assertTrue(main.interrupt_running(agent))  # no run_once output buffer needed
        await asyncio.wait_for(task, 2)
        self.assertTrue(closed.is_set())
        self.assertEqual(agent.last_run["status"], "cancelled")
        self.assertEqual(agent.usage_ledger.summary()["unknown_usage_calls"], 1)
        self.assertFalse(agent.is_processing)

    async def test_usage_arriving_before_interruption_is_kept(self):
        agent = self.agent()
        self.stream(agent, usage={"prompt_tokens": 12, "completion_tokens": 3}, hang=True)
        task = asyncio.create_task(agent._call_openai_stream())
        await self.wait_until(lambda: len(agent.usage_ledger.calls) == 1)
        await asyncio.sleep(0.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(agent.usage_ledger.summary()["total_tokens"], 15)

    async def test_model_timeout_has_own_status(self):
        agent = self.agent(run_limits=RunLimits(request_timeout=0.04))
        agent._build_side_query = lambda **kw: None
        self.stream(agent, hang=True)
        await agent.chat("fixture")
        self.assertEqual(agent.last_run["status"], "timeout")
        self.assertIn("Model request", agent.last_run["reason"])
        self.assertEqual(agent.usage_ledger.calls[0]["status"], "timeout")

    async def test_task_deadline_includes_mcp_initialization(self):
        agent = self.agent(run_limits=RunLimits(task_timeout=0.04))
        agent._discover_mcp_tools = True
        agent._mcp_manager.load_and_connect = AsyncMock(side_effect=lambda: asyncio.sleep(20))
        async def hang():
            await asyncio.Event().wait()
        agent._mcp_manager.load_and_connect.side_effect = hang
        await agent.chat("fixture")
        self.assertEqual(agent.last_run["status"], "timeout")
        self.assertFalse(agent._mcp_initialized)
        self.assertEqual(agent.usage_ledger.summary()["calls"], 0)

    async def test_abort_cancels_prefetch_and_background_tasks(self):
        agent = self.agent()
        transient = asyncio.create_task(asyncio.sleep(20))
        background = asyncio.create_task(asyncio.sleep(20))
        agent._transient_tasks.add(transient)
        agent._background_skill_tasks.add(background)
        agent.abort()
        await asyncio.gather(transient, background, return_exceptions=True)
        self.assertTrue(transient.cancelled())
        self.assertTrue(background.cancelled())

    async def test_tool_timeout_stops_before_followup(self):
        agent = self.agent(run_limits=RunLimits(tool_timeout=0.03))
        agent._dispatch_tool_call = AsyncMock(side_effect=lambda *a: None)
        async def hang(*args):
            await asyncio.Event().wait()
        agent._dispatch_tool_call.side_effect = hang
        with self.assertRaisesRegex(RunStopped, "UNKNOWN"):
            await agent._execute_tool_call("fixture", {})

    async def test_stop_is_rechecked_after_confirmation(self):
        agent = self.agent()
        agent._check_tool_call = lambda *args: {"action": "confirm", "message": "fixture"}
        async def confirm(message):
            agent.abort()
            return True
        agent.confirm_fn = confirm
        with patch.object(runtime, "execute_tool", new_callable=AsyncMock) as execute:
            with self.assertRaises(RunStopped):
                await agent._execute_tool_call("fixture", {})
            execute.assert_not_awaited()

    async def test_auxiliary_calls_are_metered_for_both_protocols(self):
        for protocol in ("openai", "anthropic"):
            agent = self.agent(protocol)
            if protocol == "openai":
                agent._openai_client.chat.completions.create = AsyncMock(return_value=NS(
                    choices=[NS(message=NS(content="ok"))], usage=NS(prompt_tokens=20, completion_tokens=3)))
            else:
                agent._anthropic_client.messages.create = AsyncMock(return_value=NS(
                    content=[NS(type="text", text="ok")], usage=NS(input_tokens=20, output_tokens=3)))
            result = await agent._build_side_query(kind="compaction")("fixture", "fixture")
            self.assertEqual(result, "ok")
            self.assertEqual(agent.usage_ledger.summary()["total_tokens"], 23)
            self.assertEqual(agent.usage_ledger.summary()["by_kind"], {"compaction": 1})

    async def test_child_uses_same_budget_without_double_counting(self):
        parent = self.agent(run_limits=RunLimits(max_calls=1))
        child = self.agent(is_sub_agent=True, usage_ledger=parent.usage_ledger, run_limits=parent.run_limits)
        self.stream(child, usage={"prompt_tokens": 7, "completion_tokens": 2})
        await child._call_openai_stream()
        self.stream(parent)
        with self.assertRaises(RunStopped):
            await parent._call_openai_stream()
        parent._openai_client.chat.completions.create.assert_not_awaited()
        self.assertEqual(parent.usage_ledger.summary()["total_tokens"], 9)
        await child.aclose()
        self.assertFalse(parent.usage_ledger.stopped)

    async def test_retries_have_independent_accounting_rows(self):
        agent = self.agent()
        error = RuntimeError("overloaded")
        attempts = 0
        async def events():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise error
            yield NS(usage=NS(prompt_tokens=5, completion_tokens=1), choices=[])
        agent._openai_client.chat.completions.create = AsyncMock(side_effect=lambda **kw: events())
        with patch.object(runtime, "print_retry"), patch.object(runtime.asyncio, "sleep", new_callable=AsyncMock):
            await agent._call_openai_stream()
        self.assertEqual([r["status"] for r in agent.usage_ledger.calls], ["error", "complete"])
        self.assertEqual(agent.usage_ledger.summary()["unknown_usage_calls"], 1)

    async def test_clear_and_resume_preserve_usage_budget(self):
        agent = self.agent(run_limits=RunLimits(max_calls=1))
        self.stream(agent, usage={"prompt_tokens": 8, "completion_tokens": 2})
        await agent._call_openai_stream()
        agent.clear_history()
        fresh = self.agent(run_limits=RunLimits(max_calls=1))
        fresh.restore_session(session.load_session(agent.session_id))
        self.assertEqual(fresh.usage_ledger.summary()["total_tokens"], 10)
        with self.assertRaises(RunStopped):
            fresh.usage_ledger.check()

    async def test_concurrent_batch_cancels_siblings_on_failure(self):
        ended = asyncio.Event()
        async def sibling():
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()
        async def fail():
            await asyncio.sleep(0.02)
            raise RunStopped("fixture")
        with self.assertRaises(RunStopped):
            await gather_owned([sibling(), fail()])
        self.assertTrue(ended.is_set())

    async def test_mcp_cancellation_sends_notification_and_cleans_pending(self):
        from agents.mcp_client import McpConnection
        conn = McpConnection("fixture", "unused")
        conn._process = NS(stdin=NS(write=Mock(), drain=AsyncMock()))
        conn._send_notification = Mock()
        task = asyncio.create_task(conn._send_request("tools/call", {"name": "fixture"}))
        await self.wait_until(lambda: bool(conn._pending))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(conn._pending, {})
        self.assertEqual(conn._send_notification.call_args.args[0], "notifications/cancelled")

    async def test_shell_output_is_bounded(self):
        command = subprocess.list2cmdline([sys.executable, "-c", "print('x'*200000)"])
        output = await run_shell(command, timeout=5)
        self.assertLess(len(output), 101000)
        self.assertIn("truncated", output)

    async def test_cancel_shell_stops_descendant_side_effect(self):
        # A real child writes only to its temporary fixture directory after a delay.
        child = self.root / "child.py"
        child.write_text("from pathlib import Path\nimport time\nPath('ready').touch()\ntime.sleep(1.2)\nPath('late-write').touch()\n")
        parent = self.root / "parent.py"
        parent.write_text("import subprocess,sys\nsubprocess.run([sys.executable,'child.py'])\n")
        task = asyncio.create_task(run_shell(subprocess.list2cmdline([sys.executable, str(parent)]), timeout=5))
        await self.wait_until(lambda: (self.root / "ready").exists())
        started = time.monotonic()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertLess(time.monotonic() - started, 2)
        await asyncio.sleep(1.4)
        self.assertFalse((self.root / "late-write").exists())

    async def test_shell_timeout_returns_control(self):
        command = subprocess.list2cmdline([sys.executable, "-c", "import time; time.sleep(10)"])
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(run_shell(command, timeout=0.05), 2)

    async def test_anthropic_cancel_exits_stream_context(self):
        agent = self.agent("anthropic")
        started, closed = asyncio.Event(), asyncio.Event()
        class Stream:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                closed.set()
            def __aiter__(self):
                return self
            async def __anext__(self):
                started.set()
                await asyncio.Event().wait()
        agent._anthropic_client.messages.stream = Mock(return_value=Stream())
        task = asyncio.create_task(agent._call_anthropic_stream())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertEqual(agent.usage_ledger.calls[0]["status"], "cancelled")

    async def test_tool_timeout_ends_both_provider_loops_and_keeps_unknown(self):
        for protocol in ("openai", "anthropic"):
            agent = self.agent(protocol, run_limits=RunLimits(tool_timeout=0.03))
            agent._build_side_query = lambda **kw: None
            agent._check_tool_call = lambda *args: {"action": "allow"}
            async def hang(*args):
                await asyncio.Event().wait()
            agent._dispatch_tool_call = AsyncMock(side_effect=hang)
            if protocol == "openai":
                response = {"choices": [{"message": {"role": "assistant", "tool_calls": [
                    {"id": str(i), "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
                    for i in range(2)]}}]}
            else:
                response = NS(content=[NS(type="tool_use", id=str(i), name="write_file", input={}) for i in range(2)],
                              usage=NS(input_tokens=2, output_tokens=1))
            request = AsyncMock(return_value=response)
            setattr(agent, f"_call_{protocol}_stream", request)
            await agent.chat("fixture")
            self.assertEqual(agent.last_run["status"], "timeout")
            request.assert_awaited_once()
            agent._dispatch_tool_call.assert_awaited_once()
            self.assertIn("UNKNOWN", str(session.load_session(agent.session_id)))

    async def test_parallel_requests_cannot_both_pass_call_limit(self):
        agent = self.agent(run_limits=RunLimits(max_calls=1))
        self.stream(agent, usage={"prompt_tokens": 1, "completion_tokens": 1})
        results = await asyncio.gather(agent._call_openai_stream(), agent._call_openai_stream(), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, RunStopped) for result in results), 1)
        agent._openai_client.chat.completions.create.assert_awaited_once()

    async def test_manual_operation_is_owned_and_cancellable(self):
        agent = self.agent()
        started = asyncio.Event()
        async def operation():
            started.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(agent.run_operation(operation()))
        await started.wait()
        self.assertTrue(main.interrupt_running(agent))
        await task
        self.assertEqual(agent.last_run["status"], "cancelled")

    async def test_parent_cancellation_cleans_child_runtime(self):
        parent = self.agent()
        child = self.agent(is_sub_agent=True, usage_ledger=parent.usage_ledger, run_limits=parent.run_limits)
        started = asyncio.Event()
        async def hang(prompt):
            started.set()
            await asyncio.Event().wait()
        child._chat_openai = hang
        with patch.object(runtime, "Agent", return_value=child):
            task = asyncio.create_task(parent.run_operation(parent._execute_agent_tool({"prompt": "fixture"})))
            await started.wait()
            parent.abort()
            await asyncio.wait_for(task, 2)
        self.assertFalse(child.is_processing)
        self.assertTrue(child._openai_client.is_closed())
        self.assertEqual(parent.last_run["status"], "cancelled")

    async def test_stopped_one_shot_is_not_reported_as_success(self):
        agent = self.agent(run_limits=RunLimits(task_timeout=0.03))
        async def hang(prompt):
            await asyncio.Event().wait()
        agent._chat_body = hang
        with self.assertRaisesRegex(RuntimeError, "Run stopped"):
            await main.run_one_shot(agent, "fixture")

    async def test_only_token_or_cost_budget_serializes_requests(self):
        for budget, expected_peak in ((None, 2), (100, 1)):
            agent = self.agent(run_limits=RunLimits(max_tokens=budget))
            active = peak = 0
            async def call():
                nonlocal active, peak
                async with agent._model_span("memory") as span:
                    active += 1
                    peak = max(peak, active)
                    await asyncio.sleep(0.03)
                    span["usage"] = NS(prompt_tokens=1, completion_tokens=1)
                    active -= 1
            await asyncio.gather(call(), call())
            self.assertEqual(peak, expected_peak)
            self.assertEqual(agent.usage_ledger.summary()["total_tokens"], 4)

    async def test_abort_during_retry_backoff_prevents_next_request(self):
        agent = self.agent()
        agent._build_side_query = lambda **kw: None
        agent._openai_client.chat.completions.create = AsyncMock(side_effect=RuntimeError("overloaded"))
        retry = asyncio.Event()
        with patch.object(runtime, "print_retry", side_effect=lambda *args: retry.set()):
            task = asyncio.create_task(agent.chat("fixture"))
            await asyncio.wait_for(retry.wait(), 2)
            agent.abort()
            await asyncio.wait_for(task, 2)
        agent._openai_client.chat.completions.create.assert_awaited_once()
        self.assertEqual(agent.last_run["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
