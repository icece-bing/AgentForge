"""Offline regression tests. No API keys, model requests or shell execution."""
from __future__ import annotations

import asyncio
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from agents import agent as runtime
from agents import skills, subagent, tools
from agents.tool_policy import ToolRegistry, parse_allowed_tools


def definitions(*names):
    return deepcopy([item for item in tools.tool_definitions if item["name"] in names])


MCP_TOOL = {
    "name": "mcp__fixture__lookup", "description": "fixture",
    "input_schema": {"type": "object", "properties": {"count": {"type": "integer", "minimum": 1}}, "required": ["count"]},
}


class RegistryTests(unittest.TestCase):
    def test_required_types_enums_and_nonfinite_values(self):
        registry = ToolRegistry(definitions("read_file", "skill_evolve", "run_shell"))
        cases = [
            ("read_file", {}), ("read_file", {"file_path": 1}),
            ("read_file", []), ("read_file", None),
            ("skill_evolve", {"skill_name": "x", "lesson": "y", "target": "invalid"}),
            ("run_shell", {"command": "echo fixture", "timeout": True}),
            ("run_shell", {"command": "echo fixture", "timeout": float("nan")}),
        ]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                self.assertIsNotNone(registry.check_call(name, args))
        self.assertIsNone(registry.check_call("read_file", {"file_path": "fixture.txt"}))

    def test_nested_mcp_schema_and_local_references(self):
        schema = {
            "type": "object", "$defs": {"item": {"type": "integer", "minimum": 1}},
            "properties": {"items": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/item"}}},
            "required": ["items"], "additionalProperties": False,
        }
        registry = ToolRegistry([{**MCP_TOOL, "input_schema": schema}])
        self.assertIsNone(registry.check_call(MCP_TOOL["name"], {"items": [1, 2]}))
        for args in ({"items": [0]}, {"items": [True]}, {"items": []}, {"items": [1], "extra": 1}):
            self.assertIsNotNone(registry.check_call(MCP_TOOL["name"], args))

    def test_remote_schema_reference_fails_closed(self):
        registry = ToolRegistry([{**MCP_TOOL, "input_schema": {"$ref": "https://invalid.example/never-fetch"}}])
        self.assertIn("Cannot validate", registry.check_call(MCP_TOOL["name"], {}))

    def test_registration_is_atomic_and_duplicate_names_are_rejected(self):
        registry = ToolRegistry(definitions("read_file"))
        with self.assertRaises(ValueError):
            registry.register(definitions("write_file", "read_file"))
        self.assertEqual([item["name"] for item in registry.definitions], ["read_file"])

    def test_grants_cannot_change_by_mutating_input_or_snapshot(self):
        source = definitions("read_file")
        registry = ToolRegistry(source)
        source[0]["name"] = "write_file"
        snapshot = registry.definitions
        snapshot[0]["input_schema"] = {}
        snapshot.append(definitions("write_file")[0])
        self.assertIsNotNone(registry.check_call("write_file", {}))
        self.assertIsNotNone(registry.check_call("read_file", {}))

    def test_allowed_tools_none_empty_and_json_are_distinct(self):
        self.assertIsNone(parse_allowed_tools(None))
        for value in ("", "[]", [], " , "):
            self.assertEqual(parse_allowed_tools(value), [])
        self.assertEqual(parse_allowed_tools('["read_file", "read_file"]'), ["read_file"])
        self.assertEqual(parse_allowed_tools("read_file, list_files"), ["read_file", "list_files"])
        for value in (True, [1], "[invalid"):
            with self.assertRaises((ValueError, TypeError)):
                parse_allowed_tools(value)

    def test_custom_agent_empty_tools_and_unknown_agent(self):
        with patch.object(subagent, "_discover_custom_agents", return_value={
            "no-tools": {"allowed_tools": [], "system_prompt": "fixture"}
        }):
            self.assertEqual(subagent.get_sub_agent_config("no-tools")["tools"], [])
            with self.assertRaises(ValueError):
                subagent.get_sub_agent_config("unknown")

    def test_skill_parser_preserves_explicit_empty_tools(self):
        path = MagicMock()
        path.read_text.return_value = "---\nname: fixture\ncontext: fork\nallowed-tools: []\n---\nfixture"
        skill = skills._parse_skill_file(path, "project", "fixture-dir")
        self.assertEqual(skill.allowed_tools, [])


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(tools, "load_permission_rules", return_value={"allow": [], "deny": []}))
        self.handler = self.stack.enter_context(patch.object(runtime, "execute_tool", new=AsyncMock(return_value="fixture result")))
        self.clients = []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.close()
        self.stack.close()

    def make_agent(self, names=(), *, protocol="openai", custom=None, default_tools=False, mode="dontAsk"):
        kwargs = {"api_base": "http://127.0.0.1:9/v1"} if protocol == "openai" else {"anthropic_base_url": "http://127.0.0.1:9"}
        assigned = None if default_tools else (custom if custom is not None else definitions(*names))
        agent = runtime.Agent(**kwargs, api_key="offline-fixture", custom_tools=assigned,
                              custom_system_prompt="offline test", is_sub_agent=True, max_turns=5)
        agent.permission_mode = mode
        self.clients.append(agent._openai_client or agent._anthropic_client)
        return agent

    async def run_calls(self, agent, protocol, calls):
        """Run the real loop around two synthetic model responses."""
        if protocol == "openai":
            tool_calls = [{"id": f"call-{i}", "type": "function", "function": {"name": name, "arguments": args}}
                          for i, (name, args) in enumerate(calls)]
            agent._call_openai_stream = AsyncMock(side_effect=[
                {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tool_calls}}]},
                {"choices": [{"message": {"role": "assistant", "content": "done", "tool_calls": None}}]},
            ])
            await agent._chat_openai("fixture")
            return [m for m in agent._openai_messages if m.get("role") == "tool"]
        blocks = [SimpleNamespace(type="tool_use", id=f"call-{i}", name=name, input=args) for i, (name, args) in enumerate(calls)]
        usage = SimpleNamespace(input_tokens=0, output_tokens=0)
        agent._call_anthropic_stream = AsyncMock(side_effect=[
            SimpleNamespace(content=blocks, usage=usage),
            SimpleNamespace(content=[SimpleNamespace(type="text", text="done")], usage=usage),
        ])
        await agent._chat_anthropic("fixture")
        return [b for m in agent._anthropic_messages if m.get("role") == "user" and isinstance(m.get("content"), list)
                for b in m["content"] if b.get("type") == "tool_result"]

    async def test_openai_unassigned_calls_denied_with_matching_results(self):
        await self._unassigned_protocol("openai")

    async def test_anthropic_unassigned_calls_denied_with_matching_results(self):
        await self._unassigned_protocol("anthropic")

    async def _unassigned_protocol(self, protocol):
        agent = self.make_agent(protocol=protocol)
        names = ["read_file", "run_shell", "agent", "skill", "compact_context", "tool_search", MCP_TOOL["name"]]
        payload = json.dumps({"file_path": "fixture"}) if protocol == "openai" else {"file_path": "fixture"}
        results = await self.run_calls(agent, protocol, [(name, payload) for name in names])
        self.assertEqual(len(results), len(names))
        id_key = "tool_call_id" if protocol == "openai" else "tool_use_id"
        self.assertEqual([r[id_key] for r in results], [f"call-{i}" for i in range(len(names))])
        self.assertTrue(all("not assigned" in r["content"] for r in results))
        self.handler.assert_not_awaited()

    async def test_openai_authorized_tool_still_executes(self):
        await self._allowed_protocol("openai")

    async def test_anthropic_authorized_tool_still_executes(self):
        await self._allowed_protocol("anthropic")

    async def _allowed_protocol(self, protocol):
        agent = self.make_agent(("read_file",), protocol=protocol)
        args = {"file_path": "fixture.txt"}
        results = await self.run_calls(agent, protocol, [("read_file", json.dumps(args) if protocol == "openai" else args)])
        self.handler.assert_awaited_once_with("read_file", args, agent._read_file_state)
        self.assertEqual(results[0]["content"], "fixture result")

    async def test_openai_malformed_json_is_not_coerced_to_empty_object(self):
        agent = self.make_agent(("compact_context",))
        compact = AsyncMock()
        agent._execute_compact_context_tool = compact
        results = await self.run_calls(agent, "openai", [("compact_context", "{broken")])
        self.assertIn("valid JSON object", results[0]["content"])
        compact.assert_not_awaited()

    async def test_both_protocols_reject_invalid_arguments_without_handler(self):
        for protocol in ("openai", "anthropic"):
            for args in (None, [], "text", {}, {"file_path": 123}):
                with self.subTest(protocol=protocol, args=args):
                    agent = self.make_agent(("read_file",), protocol=protocol)
                    results = await self.run_calls(agent, protocol, [("read_file", json.dumps(args) if protocol == "openai" else args)])
                    self.assertIn("Action denied", results[0]["content"])
        self.handler.assert_not_awaited()

    async def test_empty_toolset_denied_even_in_yolo_and_direct_dispatch(self):
        agent = self.make_agent()
        for mode in ("default", "dontAsk", "acceptEdits", "plan", "bypassPermissions"):
            agent.permission_mode = mode
            self.assertIn("not assigned", await agent._execute_tool_call("read_file", {"file_path": "fixture"}))
        self.handler.assert_not_awaited()

    async def test_default_none_and_explicit_empty_are_different(self):
        default = self.make_agent(default_tools=True)
        empty = self.make_agent()
        self.assertEqual(default._check_tool_call("read_file", {"file_path": "fixture"})["action"], "allow")
        self.assertEqual(empty._check_tool_call("read_file", {"file_path": "fixture"})["action"], "deny")

    async def test_assigned_tool_still_obeys_deny_rules(self):
        agent = self.make_agent(("read_file",))
        rules = {"allow": [], "deny": [{"tool": "read_file", "pattern": None}]}
        with patch.object(tools, "load_permission_rules", return_value=rules):
            self.assertIn("Denied by permission rule", await agent._execute_tool_call("read_file", {"file_path": "fixture"}))
        self.handler.assert_not_awaited()

    async def test_actual_file_handler_still_reads_authorized_file(self):
        agent = self.make_agent(("read_file",))
        target = Path(__file__).resolve().parents[1] / "requirements.txt"
        with patch.object(runtime, "execute_tool", new=tools.execute_tool):
            result = await agent._execute_tool_call("read_file", {"file_path": str(target)})
        self.assertIn("openai>=", result)
        self.assertIn(str(target), agent._read_file_state)

    async def test_both_protocols_confirm_once_before_dispatch(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(custom=[MCP_TOOL], protocol=protocol, mode="default")
            agent.confirm_fn = AsyncMock(return_value=True)
            agent._mcp_manager.call_tool = AsyncMock(return_value="approved result")
            args = {"count": 1}
            results = await self.run_calls(agent, protocol, [(MCP_TOOL["name"], json.dumps(args) if protocol == "openai" else args)])
            self.assertEqual(agent.confirm_fn.await_count, 1)
            self.assertEqual(agent._mcp_manager.call_tool.await_count, 1)
            self.assertEqual(results[0]["content"], "approved result")

    async def test_dispatch_rechecks_plan_mode_after_preflight(self):
        agent = self.make_agent(("run_shell",))
        args = {"command": "echo fixture"}
        self.assertEqual(agent._check_tool_call("run_shell", args)["action"], "allow")
        agent.permission_mode = "plan"
        self.assertIn("blocked in plan mode", (await agent._execute_tool_call("run_shell", args)).lower())
        self.handler.assert_not_awaited()

    async def test_deferred_activation_is_scoped_and_search_cannot_expand_grants(self):
        first = self.make_agent(("tool_search", "exit_plan_mode"))
        second = self.make_agent(("tool_search", "exit_plan_mode"))
        restricted = self.make_agent(("tool_search",))
        self.assertEqual(first._check_tool_call("exit_plan_mode", {})["action"], "deny")
        found = await first._execute_tool_call("tool_search", {"query": "exit_plan"})
        self.assertIn("exit_plan_mode", found)
        self.assertEqual(first._check_tool_call("exit_plan_mode", {})["action"], "allow")
        self.assertEqual(second._check_tool_call("exit_plan_mode", {})["action"], "deny")
        self.assertEqual(await restricted._execute_tool_call("tool_search", {"query": "exit_plan"}), "No matching deferred tools found.")
        self.assertEqual(restricted._check_tool_call("exit_plan_mode", {})["action"], "deny")
        self.handler.assert_not_awaited()

    async def test_mcp_unknown_and_invalid_calls_never_reach_server(self):
        agent = self.make_agent(custom=[MCP_TOOL], mode="bypassPermissions")
        agent._mcp_manager.call_tool = AsyncMock(return_value="server result")
        self.assertIn("not assigned", await agent._execute_tool_call("mcp__other__lookup", {"count": 1}))
        self.assertIn("Invalid arguments", await agent._execute_tool_call(MCP_TOOL["name"], {"count": True}))
        agent._mcp_manager.call_tool.assert_not_awaited()
        self.assertEqual(await agent._execute_tool_call(MCP_TOOL["name"], {"count": 1}), "server result")
        agent._mcp_manager.call_tool.assert_awaited_once_with(MCP_TOOL["name"], {"count": 1})

    async def test_mcp_confirmation_is_required_and_not_duplicated(self):
        agent = self.make_agent(custom=[MCP_TOOL], mode="default")
        agent._mcp_manager.call_tool = AsyncMock(return_value="server result")
        agent.confirm_fn = AsyncMock(return_value=False)
        self.assertIn("denied", await agent._execute_tool_call(MCP_TOOL["name"], {"count": 1}))
        agent._mcp_manager.call_tool.assert_not_awaited()
        agent.confirm_fn = AsyncMock(return_value=True)
        await agent._execute_tool_call(MCP_TOOL["name"], {"count": 1})
        await agent._execute_tool_call(MCP_TOOL["name"], {"count": 1})
        self.assertEqual(agent.confirm_fn.await_count, 1)

    async def test_empty_explicit_grants_do_not_autodiscover_mcp(self):
        agent = self.make_agent()
        await self._fake_root_chat(agent)
        agent._mcp_manager.load_and_connect.assert_not_awaited()
        self.assertEqual(agent.tools, [])

    async def test_default_agent_can_register_discovered_mcp_tools(self):
        agent = self.make_agent(default_tools=True)
        await self._fake_root_chat(agent)
        agent._mcp_manager.load_and_connect.assert_awaited_once()
        self.assertIn(MCP_TOOL["name"], [t["name"] for t in agent.tools])

    async def test_explicit_mcp_grants_connect_without_widening(self):
        agent = self.make_agent(custom=[MCP_TOOL])
        await self._fake_root_chat(agent, extra={**MCP_TOOL, "name": "mcp__fixture__other"})
        agent._mcp_manager.load_and_connect.assert_awaited_once()
        self.assertEqual([t["name"] for t in agent.tools], [MCP_TOOL["name"]])

    async def _fake_root_chat(self, agent, extra=None):
        agent.is_sub_agent = False
        agent._mcp_manager.load_and_connect = AsyncMock()
        agent._mcp_manager.get_tool_definitions = MagicMock(return_value=[extra or MCP_TOOL])
        agent._chat_openai = AsyncMock()
        agent._augment_user_message_with_skill_context = MagicMock(return_value=("fixture", None))
        agent._auto_save = MagicMock()
        agent._online_evolution_enabled = lambda: False
        await agent.chat("fixture")
        await agent.drain_background_skill_tasks()

    async def test_subagent_tools_are_intersection_with_parent_grants(self):
        parent = self.make_agent(("agent", "read_file"))
        child = MagicMock()
        child.run_once = AsyncMock(return_value={"text": "child result", "tokens": {"input": 0, "output": 0}})
        with patch.object(runtime, "get_sub_agent_config", return_value={
            "system_prompt": "child", "tools": definitions("read_file", "write_file", "run_shell")
        }), patch.object(runtime, "Agent", return_value=child) as constructor:
            await parent._execute_tool_call("agent", {"description": "fixture", "prompt": "fixture"})
        self.assertEqual([t["name"] for t in constructor.call_args.kwargs["custom_tools"]], ["read_file"])
        self.assertEqual(constructor.call_args.kwargs["permission_mode"], parent.permission_mode)

    async def test_skill_fork_empty_and_requested_grants_cannot_expand_parent(self):
        parent = self.make_agent(("skill", "agent", "read_file"))
        for allowed, expected in (([], set()), (["write_file"], set()), (["read_file", "write_file"], {"read_file"}),
                                  (None, {"skill", "read_file"})):
            with self.subTest(allowed=allowed):
                child = MagicMock()
                child.run_once = AsyncMock(return_value={"text": "child", "tokens": {"input": 0, "output": 0}})
                with patch.object(skills, "execute_skill", return_value={"context": "fork", "prompt": "fixture", "allowed_tools": allowed}), patch.object(
                    runtime, "Agent", return_value=child
                ) as constructor:
                    await parent._execute_tool_call("skill", {"skill_name": "fixture"})
                self.assertEqual({t["name"] for t in constructor.call_args.kwargs["custom_tools"]}, expected)

    async def test_provider_requests_use_only_this_agents_active_definitions(self):
        for protocol in ("openai", "anthropic"):
            agent = self.make_agent(("read_file", "exit_plan_mode"), protocol=protocol)
            if protocol == "openai":
                async def stream():
                    if False:
                        yield None
                agent._openai_client.chat.completions.create = AsyncMock(return_value=stream())
                await agent._call_openai_stream()
                sent = agent._openai_client.chat.completions.create.call_args.kwargs["tools"]
                self.assertEqual([t["function"]["name"] for t in sent], ["read_file"])
            else:
                class FakeStream:
                    async def __aenter__(self):
                        return self
                    async def __aexit__(self, *args):
                        return False
                    def __aiter__(self):
                        return self
                    async def __anext__(self):
                        raise StopAsyncIteration
                    async def get_final_message(self):
                        return SimpleNamespace(content=[])
                agent._anthropic_client.messages.stream = MagicMock(return_value=FakeStream())
                await agent._call_anthropic_stream()
                sent = agent._anthropic_client.messages.stream.call_args.kwargs["tools"]
                self.assertEqual([t["name"] for t in sent], ["read_file"])


if __name__ == "__main__":
    unittest.main()
