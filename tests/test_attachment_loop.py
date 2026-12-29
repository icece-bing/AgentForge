"""Review-only corrections with a real Agent and stubbed provider streams."""
import json
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from agents import main
from agentforge import jobs, review_exercises, review

EMPTY = '{"findings":[]}'


def read(name="repository.py", key="id1"):
    return NS(index=0, id=key, function=NS(name="read_file", arguments=json.dumps({"file_path": name})))


async def stream(answer):
    is_tool = not isinstance(answer, str)
    delta = NS(content=None if is_tool else answer, tool_calls=[answer] if is_tool else None)
    yield NS(choices=[NS(delta=delta, finish_reason="tool_calls" if is_tool else "stop")],
             usage=NS(prompt_tokens=10, completion_tokens=4))


class AttachmentLoopTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, answers, *, local=False, extra=False):
        data = review_exercises.public_case("docs-scoped")
        if isinstance(extra, list):
            data["files"].extend(extra)
        elif extra:
            data["files"].append({"name": "more.py", "text": "pass"})
        data.update(version={"sha256": None, "revision": "legacy", "instructions": ""},
                    dataset_version="v2", exercise_id="docs-scoped")
        client = Mock()
        client.close = AsyncMock()
        self.create = client.chat.completions.create = AsyncMock(side_effect=[stream(a) for a in answers])
        url = "http://127.0.0.1:11434/v1" if local else "https://api.deepseek.com"
        with patch.dict(os.environ, MODEL="qwen2.5:3b" if local else "deepseek-flash"), \
                patch.object(main, "_load_env_file"), \
                patch.object(main, "_resolve_api_config", return_value=(url, "offline", True)), \
                patch("agents.agent.openai.AsyncOpenAI", return_value=client):
            result = await jobs.execute({"kind": "review", "payload": data})
        client.close.assert_awaited_once()
        return result

    async def test_missing_then_read_then_json_repair(self):
        result = await self.run_case([EMPTY, read(), "[" + EMPTY + "]", EMPTY])
        self.assertEqual(result["corrections"], ["missing_reads", "invalid_output"])
        self.assertTrue(result["exercise_score"]["passed"])
        self.assertEqual(result["usage"]["calls"], 4)
        requests = [call.kwargs for call in self.create.await_args_list]
        self.assertIn("repository.py", requests[1]["messages"][-1]["content"])
        for i, req in enumerate(requests):
            self.assertEqual(req["temperature"], 0)
            self.assertEqual(req["max_tokens"], 4096)
            self.assertEqual(req["extra_body"], {"thinking": {"type": "disabled"}})
            if i < 2:
                self.assertNotIn("response_format", req)
                self.assertEqual(req["tools"][0]["function"]["name"], "read_file")
            else:
                self.assertNotIn("tools", req)
                self.assertEqual(req["response_format"], {"type": "json_object"})

    async def test_partial_read_only_requests_missing_file(self):
        result = await self.run_case([read(), EMPTY, read("more.py", "id2"), EMPTY], extra=True, local=True)
        self.assertTrue(result["exercise_score"]["passed"])
        reqs = self.create.await_args_list
        feedback = reqs[2].kwargs["messages"][-1]["content"]
        self.assertIn("more.py", feedback)
        self.assertNotIn("repository.py", feedback)
        self.assertNotIn("response_format", reqs[2].kwargs)
        self.assertEqual(reqs[3].kwargs["response_format"]["json_schema"]["schema"], review.SCHEMA)
        self.assertNotIn("extra_body", reqs[3].kwargs)

    async def test_ignored_feedback_never_earns_a_clean_result(self):
        result = await self.run_case([EMPTY] * 3)
        self.assertEqual(result["decision"], "needs_context")
        self.assertEqual(result["corrections"], ["missing_reads"] * 2)
        self.assertFalse(result["exercise_score"]["passed"])
        self.assertEqual(self.create.await_count, 3)

    async def test_bad_json_rejected_after_one_retry(self):
        with self.assertRaises(jobs.ReviewOutputError) as caught:
            await self.run_case([read(), "[]", "[]"])
        self.assertEqual(caught.exception.details["output_error"], "invalid_review_json")
        self.assertEqual(caught.exception.details["corrections"], ["invalid_output"])
        self.assertEqual(self.create.await_count, 3)

    async def test_invalid_tool_arguments_cannot_exceed_shared_budget(self):
        result = await self.run_case([read("wrong.py", str(i)) for i in range(6)])
        self.assertEqual(result["decision"], "needs_context")
        self.assertEqual(result["missing_reads"], ["repository.py"])
        self.assertNotIn("review", result)
        self.assertEqual(result["usage"]["calls"], 6)
        self.assertEqual(self.create.await_count, 6)

    async def test_sequential_reads_leave_repair_capacity(self):
        for n, limit in [(1, 6), (3, 7), (5, 9)]:
            extra = [{"name": f"extra{i}.py", "text": "中文 = 12"} for i in range(n-1)]
            calls = [read()] + [read(x["name"], str(i)) for i, x in enumerate(extra)]
            result = await self.run_case([EMPTY, EMPTY, *calls, "[]", EMPTY], extra=extra)
            self.assertEqual(result["max_calls"], limit)
            self.assertEqual(len(result["verified_reads"]), n)
            self.assertEqual(self.create.await_count, n + 4)
            self.assertEqual(result["decision"], "no_finding_in_scope")

    async def test_unreadable_input_rejected_before_call(self):
        for count, text in [(5, "x"), (1, "a"*24577), (1, "\n"*9000), (4, "x"*20000)]:
            with self.assertRaises(ValueError):
                await self.run_case([], extra=[{"name": f"f{i}.py", "text": text} for i in range(count)])
            self.create.assert_not_called()

    async def test_task_input_limit_preserves_read_without_calling_again(self):
        from agentforge import attachment_agent
        with patch.object(attachment_agent, "TASK_INPUT_LIMIT", 1):
            result = await self.run_case([])
        self.assertEqual(result["output_error"], "context_limit")
        self.assertEqual(result["decision"], "needs_context")
        self.assertNotIn("review", result)
        self.create.assert_not_called()

    async def test_numbered_file_over_preview_threshold_is_not_truncated(self):
        files = [{"name": "long.py", "text": "a\n"*4000}]
        result = await self.run_case([read(), read("long.py", "id2"), EMPTY], extra=files)
        self.assertEqual(result["verified_reads"], ["long.py", "repository.py"])
