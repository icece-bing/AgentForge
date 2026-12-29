#!/usr/bin/env python3
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
import json
import logging
import inspect
import os
import re
import time
import uuid
from pathlib import Path
from typing import Callable, Awaitable, Any

import anthropic
import openai

from agents.mcp_client import McpManager
from agents.memory import MemoryPrefetch, start_memory_prefetch, format_memories_for_injection
from agents.prompt import build_system_prompt
from agents.session_memory import (
    FOLD_SESSION_MEMORY_SYSTEM,
    build_anthropic_transcript,
    build_folding_user_prompt,
    build_openai_transcript,
    fallback_folded_memory,
    format_folded_memory,
    parse_folded_memory,
)
from agents.session import (SessionError, UNKNOWN_TOOL_RESULT, canonical_project, repair_messages,
                            save_folded_session_memory, save_session, validate_session)
from agents.subagent import get_sub_agent_config
from agents.tools import ToolDef, tool_definitions, execute_tool, CONCURRENCY_SAFE_TOOLS, check_permission
from agents.run_control import RunLimits, TokenPrices, UsageLedger, RunStopped, console_input, gather_owned
from agents.tool_policy import ToolRegistry
from agents.ui import print_info, print_divider, print_assistant_text, print_sub_agent_start, print_sub_agent_end, \
    start_spinner, stop_spinner, print_cost, print_tool_call, print_tool_result, print_confirmation, print_retry, \
    print_error


# 指数退避重试


def _is_retryable(error: Exception) -> bool:
    status = getattr(error, "status_code", None) or getattr(error, "status", None)
    if status in (429, 503, 529):
        return True
    msg = str(error)
    if "overloaded" in msg or "ECONNRESET" in msg or "ETIMEDOUT" in msg:
        return True
    return False


def _safe_utf8_text(value: object) -> str:
    return str(value).encode("utf-8", errors="replace").decode("utf-8")


def _sanitize_for_utf8(value: Any) -> Any:
    if isinstance(value, str):
        return _safe_utf8_text(value)
    if isinstance(value, list):
        return [_sanitize_for_utf8(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_for_utf8(item) for item in value)
    if isinstance(value, dict):
        return {
            _sanitize_for_utf8(key): _sanitize_for_utf8(item)
            for key, item in value.items()
        }
    return value


async def _with_retry(fn, max_retries: int = 3):
    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except Exception as error:
            if attempt >= max_retries or not _is_retryable(error):
                raise
            delay = min(1000 * (2 ** attempt), 30000) / 1000 + (hash(str(time.time())) % 1000) / 1000
            status = getattr(error, "status_code", None) or getattr(error, "status", None)
            reason = f"HTTP {status}" if status else (getattr(error, "code", None) or "network error")
            print_retry(attempt + 1, max_retries, reason)
            await asyncio.sleep(delay)

MODEL_CONTEXT = {
    "claude-opus-4-6": 200000,
    "claude-sonnet-4-6": 200000,
    "claude-sonnet-4-20250514": 200000,
    "claude-haiku-4-5-20251001": 200000,
    "claude-opus-4-20250514": 200000,
    "gpt-4o": 128000,
    "gpt-4o-mini": 128000,
    "deepseek-chat":200000
}

def _get_context_windows(model:str)->int:
    return MODEL_CONTEXT.get(model, 200000)


#多层级压缩常数
SNIP_THRESHOLD = 0.60
AUTO_COMPACT_THRESHOLD = 0.70
SNIP_PLACEHOLDER = "[Content snipped - re-read if needed]"
SNIPPABLE_TOOLS = {"read_file", "grep_search", "list_files", "run_shell"}
MICROCOMPACT_IDLE_S = 5 * 60  # 5 minutes

KEEP_RECENT_RESULTS = 3



def _get_max_output_tokens(model: str) -> int:
    m = model.lower()
    if "opus-4-6" in m:
        return 64000
    if "sonnet-4-6" in m:
        return 32000
    if any(x in m for x in ("opus-4", "sonnet-4", "haiku-4")):
        return 32000
    return 16384

#转换tool的形式到openai
def _to_openai_tools(tools: list[ToolDef]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in tools
    ]


class Agent:
    def __init__(self,
                 *,
                 permission_mode:str="default",
                 model:str="deepseek-chat",
                 api_base: str | None=None,
                 anthropic_base_url: str | None=None,
                 api_key: str | None=None,
                 thinking: bool=False,
                 max_cost_usd: float | None=None,
                 max_turns: int | None=None,
                 confirm_fn:Callable[[str], Awaitable[bool]] | None=None,
                 custom_system_prompt: str | None=None,
                 custom_tools: list[ToolDef] | None=None,
                 is_sub_agent: bool=False,
                 run_limits: RunLimits | None=None,
                 token_prices: TokenPrices | None=None,
                 usage_ledger: UsageLedger | None=None,):
        self.permission_mode = permission_mode
        self.thinking = thinking
        self.model = model
        self.use_openai = bool(api_base)
        self.is_sub_agent = is_sub_agent
        self._api_base = api_base
        self._anthropic_base_url = anthropic_base_url
        self._api_key = api_key
        self._tool_registry = ToolRegistry(tool_definitions if custom_tools is None else custom_tools)
        self._discover_mcp_tools = custom_tools is None
        self.run_limits = run_limits or RunLimits()
        self.usage_ledger = usage_ledger or UsageLedger(self.run_limits, token_prices, max_cost_usd)
        self._transient_tasks: set[asyncio.Task] = set()
        if usage_ledger is None:
            self.usage_ledger.checkpoint = lambda: self._auto_save()
        self.last_run: dict | None = None
        self.last_finish_reason: str | None = None
        self.max_cost_usd = self.usage_ledger.max_cost
        self.max_turns = max_turns
        self.confirm_fn = confirm_fn
        self._custom_system_prompt = custom_system_prompt
        self.effective_window=_get_context_windows(model) -20000
        self.session_id = uuid.uuid4().hex[:8]
        self.session_start_time= time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())
        self.project_dir = canonical_project()

        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.last_input_token_count = 0
        self.current_turns = 0
        self.last_api_call_time = 0


        self._aborted = False
        #存储异步任务
        self._current_task:asyncio.Task | None = None
        #权限白名单
        self._confirmed_paths: set[str] = set()


        # 计划模式”（Plan Mode）状态的变量
        self._pre_plan_mode: str | None=None
        self._plan_file_path: str | None=None
        self._plan_approval_fn : Callable[[str], Awaitable[dict[str, Any]]] | None=None
        self._context_cleared : bool=False

        #思考模式
        self._thinking_mode = self._resolve_thinking_mode()

        #子agent的输出缓存
        self._output_buffer: list[str] | None=None
        self._turn_output_buffer: list[str] | None = None

        # 编辑前读取
        self._read_file_state: dict[str, float] ={}

        #MCP集成
        self._mcp_manager = McpManager()
        self._mcp_initialized = False

        #记忆回溯
        #记忆agent已经回答过的信息
        self._already_surfaced_memories: set[str] = set()
        #当前会话占用的字节数
        self._session_memory_bytes = 0

        #区分message的历史消息
        self._anthropic_messages: list[str] = []
        self._openai_messages: list[str] = []
        self._last_retrieved_skill_reference: dict[str, Any] | None = None
        self._last_retrieved_skill_hits: list[dict[str, Any]] = []
        self._pending_skill_extraction_window: dict[str, Any] | None = None
        self._background_skill_tasks: set[asyncio.Task] = set()
        self._folded_session_memories: list[dict[str, Any]] = []
        self._fold_last_time: float = 0.0
        self._fold_count: int = 0
        self._tool_error_streak: int = 0
        self._same_tool_repeat_count: int = 0
        self._last_tool_name: str = ""

        #构建系统提示词
        self._base_system_prompt = custom_system_prompt or build_system_prompt()

        if self.permission_mode == "plan":
            self._plan_file_path = self._generate_plan_file_path()
            self._system_prompt = self._base_system_prompt + self._build_plan_mode_prompt()
        else:
            self._system_prompt = self._base_system_prompt

        #初始化大模型客户端
        if self.use_openai:
            self._openai_client = openai.AsyncOpenAI(base_url=api_base, api_key=api_key, max_retries=0, timeout=self.run_limits.request_timeout)
            self._anthropic_client = None
            self._openai_messages.append({"role": "system", "content": self._system_prompt})
        else:
            kwargs : dict[str,Any] = {"max_retries": 0, "timeout": self.run_limits.request_timeout}
            if api_key:
                kwargs["api_key"] = api_key
            if anthropic_base_url:
                kwargs["base_url"] = anthropic_base_url
            self._anthropic_client = anthropic.AsyncAnthropic(**kwargs)
            self._openai_client = None

        self._refresh_runtime_system_prompt()

    #判断返回模型的思考模式
    def _resolve_thinking_mode(self) -> str:
        if not self.thinking:
            return "disabled"
        if not self._model_supports_thinking():
            return "disabled"

        if self._model_supports_adaptive_thinking():
            return "adaptive"
        return "enabled"

    def _model_supports_thinking(self) -> bool:
        m = self.model.lower()
        if "claude-3-" in m or "3-5-" in m or "3-7-" in m:
            return False
        if "claude" in m and any(x in m for x in ("opus", "sonnet", "haiku")):
            return True
        return False
    def _model_supports_adaptive_thinking(self) -> bool:
        m = self.model.lower()
        return "opus-4-6" in m or "sonnet-4-6" in m

    #生成一个用于保存 AI 计划（Plan）的 Markdown 文件的绝对路径。
    def _generate_plan_file_path(self) -> str:
        d = Path.home() / ".bear" / "plans"
        d.mkdir(parents=True, exist_ok=True)
        return str(d / f"plan-{self.session_id}.md")

    def _build_plan_mode_prompt(self) -> str:
        return f"""

    # Plan Mode Active

    Plan mode is active. You MUST NOT make any edits (except the plan file below), run non-readonly tools, or make any changes to the system.

    ## Plan File: {self._plan_file_path}
    Write your plan incrementally to this file using write_file or edit_file. This is the ONLY file you are allowed to edit.

    ## Workflow
    1. **Explore**: Read code to understand the task. Use read_file, list_files, grep_search.
    2. **Design**: Design your implementation approach. Use the agent tool with type="plan" if the task is complex.
    3. **Write Plan**: Write a structured plan to the plan file including:
       - **Context**: Why this change is needed
       - **Steps**: Implementation steps with critical file paths
       - **Verification**: How to test the changes
    4. **Exit**: Call exit_plan_mode when your plan is ready for user review.

    IMPORTANT: When your plan is complete, you MUST call exit_plan_mode. Do NOT ask the user to approve — exit_plan_mode handles that."""

    #判断当前的任务所有的任务是否完成
    @property
    def is_processing(self)->bool:
        return self._current_task is not None and not self._current_task.done()

    #大模型调用的工厂方法,构建一个用于记忆召回（memory recall）的 sideQuery 可调用对象，兼容anthropic, openai。
    def _build_side_query(self, *, max_tokens: int = 256, kind: str = "memory"):
        if self._anthropic_client:
            client = self._anthropic_client
            model = self.model
            async def _sq(system:str, user_message:str)->str:

                async with self._model_span(kind) as span:
                    resp = await client.messages.create(
                        model=model, max_tokens=max(1, int(max_tokens)), system=system,
                    messages=[{"role": "user", "content": user_message}],
                    )
                    span["usage"] = getattr(resp, "usage", None)
                usage = span.get("normalized_usage")
                if usage:
                    self.total_input_tokens += usage["input"] + usage["cache_read"] + usage["cache_write"]
                    self.total_output_tokens += usage["output"]
                text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
                if not text.strip():
                    block_types = [str(getattr(b, "type", "")) for b in getattr(resp, "content", [])]
                    logging.warning(
                        "side_query returned empty Anthropic-compatible response: model=%s stop_reason=%s content_block_types=%s",
                        getattr(resp, "model", model),
                        getattr(resp, "stop_reason", ""),
                        block_types,
                    )
                return text
            return _sq
        if self._openai_client:
            client = self._openai_client
            model = self.model
            async def _sq_openai(system:str, user_message:str)->str:
                async with self._model_span(kind) as span:
                    resp = await client.chat.completions.create(
                        model=model,
                        max_tokens=max(1, int(max_tokens)),
                        messages=[
                            {"role": "system", "content": system},
                            {"role": "user", "content": user_message},
                        ],

                    )
                    span["usage"] = getattr(resp, "usage", None)
                usage = span.get("normalized_usage")
                if usage:
                    self.total_input_tokens += usage["input"] + usage["cache_read"] + usage["cache_write"]
                    self.total_output_tokens += usage["output"]
                if not resp.choices:
                    logging.warning("side_query returned no OpenAI-compatible choices: model=%s", model)
                    return ""
                choice = resp.choices[0]
                content = choice.message.content or ""
                if not content.strip():
                    logging.warning(
                        "side_query returned empty OpenAI-compatible response: model=%s finish_reason=%s message=%s",
                        model,
                        getattr(choice, "finish_reason", ""),
                        choice.message,
                    )
                return content
            return _sq_openai
        return None
    #异步任务取消（Abort）
    def abort(self) -> None:
        self._aborted = True
        self.usage_ledger.stopped = True
        if self._current_task and not self._current_task.done():
            self._current_task.cancel()
        for task in self._background_skill_tasks | self._transient_tasks:
            if not task.done():
                task.cancel()

    def set_confirm_fn(self, fn:Callable[[str], Awaitable[bool]]) -> None:
        self.confirm_fn = fn

    def set_plan_approval_fn(self, fn:Callable[[str], Awaitable[dict[str, Any]]]) -> None:
        self._plan_approval_fn = fn


    #计划模式开关（“状态切换与现场保护”机制）
    def toggle_plan_mode(self) -> str:
        """
               1. 退出计划模式（从 plan 切回原模式）
               当当前模式已经是 plan 时，执行 if 分支：
               恢复之前的状态：self.permission_mode = self._pre_plan_mode or "default"。
                   在进入计划模式时，程序会把原本的模式保存在 _pre_plan_mode 里。退出时，就把它重新拿出来赋值回去，恢复到切换前的状态。
               清理计划模式的痕迹：把 _pre_plan_mode 和 _plan_file_path（计划文件路径）清空，并将系统提示词 _system_prompt 恢复为最基础的 _base_system_prompt。
               同步 OpenAI 消息：如果底层使用的是 OpenAI 接口，它还会同步更新消息列表里的第一条系统提示词，确保 AI 的上下文也跟着切换回来。
               反馈返回：打印退出提示，并返回恢复后的模式名称。

               2. 进入计划模式（从其他模式切入 plan）
       当当前模式不是 plan 时，执行 else 分支：
       保护当前现场：self._pre_plan_mode = self.permission_mode。先把当前正在使用的模式（比如正常模式或自动接受模式）暂存起来，方便以后能原路返回。
       切换并初始化：将当前模式设为 "plan"，生成一个专属的计划文件路径，并扩展系统提示词。通过拼接 _build_plan_mode_prompt()，给 AI 注入“只动脑不动手、输出结构化计划”的专属指令。
       同步 OpenAI 消息：同样地，如果使用 OpenAI，也会实时更新上下文里的系统提示词。
       反馈与返回：打印进入提示（包含计划文件的路径），并返回 "plan"。
        """
        if self.permission_mode == "plan":
            self.permission_mode = self._pre_plan_mode or "default"
            self._pre_plan_mode = None
            self._plan_file_path = None
            self._system_prompt = self._base_system_prompt
            if self.use_openai and self._openai_messages:
                self._openai_messages[0]["content"] =self._system_prompt
            print_info(f"Exited plan mode -> {self.permission_mode} mode")
            self._auto_save()
            return self.permission_mode
        else:
            self._pre_plan_mode = self.permission_mode
            self.permission_mode = "plan"
            self._plan_file_path = self._generate_plan_file_path()
            self._system_prompt = self._base_system_prompt + self._build_plan_mode_prompt()
            self._refresh_runtime_system_prompt()
            print_info(f"Entered plan mode. Plan file: {self._plan_file_path}")
            self._auto_save()
            return "plan"

    def get_token_usage(self) -> dict:
        return {"input":self.total_input_tokens, "output":self.total_output_tokens}

    #主入口

    @asynccontextmanager
    async def _model_span(self, kind):
        # Monetary/token thresholds need complete prior usage. With only a call
        # limit, begin() reserves a slot synchronously and prefetch can stay parallel.
        slot = (self.usage_ledger.lock if self.usage_ledger.max_cost is not None
                or self.usage_ledger.limits.max_tokens is not None else nullcontext())
        async with slot:
            row = self.usage_ledger.begin(self.model, "openai" if self.use_openai else "anthropic", kind)
            span = {"usage": None}
            started, status = time.monotonic(), "error"
            try:
                self.usage_ledger.checkpoint()
                async with asyncio.timeout(self.run_limits.request_timeout):
                    yield span
                status = "complete"
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except TimeoutError:
                status = "timeout"
                raise RunStopped("Model request timed out", status="timeout") from None
            finally:
                self.usage_ledger.finish(row, span["usage"], status, time.monotonic() - started)
                span["normalized_usage"] = row["usage"]
                self.usage_ledger.checkpoint()

    async def chat(self, user_message: str) -> None:
        await self.run_operation(self._chat_body(user_message))

    async def run_operation(self, coro):
        if self.is_processing:
            coro.close()
            raise RuntimeError("This Agent already has an active task")
        if not self.is_sub_agent:
            self.usage_ledger.stopped = False
        self._aborted = False
        started, status, reason = time.monotonic(), "completed", ""
        before = len(self.usage_ledger.calls)
        result = None
        self._current_task = asyncio.create_task(coro)
        try:
            async with asyncio.timeout(self.run_limits.task_timeout):
                result = await self._current_task
        except TimeoutError:
            status, reason = "timeout", "Task deadline reached"
            self.abort()
        except RunStopped as exc:
            status, reason = exc.status, str(exc)
            self.abort()
        except asyncio.CancelledError:
            status, reason = "cancelled", "Task cancelled; inspect any interrupted side effects"
            self.abort()
            if self.is_sub_agent:
                raise
        except Exception:
            status, reason = "error", "Task failed; see the error above"
            self.abort()
            raise
        finally:
            for task in self._transient_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._transient_tasks, return_exceptions=True)
            self._transient_tasks.clear()
            if self._aborted:
                await asyncio.gather(*self._background_skill_tasks, return_exceptions=True)
            self._current_task = None
            self.last_run = {"status": status, "reason": reason, "duration_s": round(time.monotonic() - started, 3),
                             "calls_started": len(self.usage_ledger.calls) - before}
            if not self.is_sub_agent:
                self.usage_ledger.runs.append(self.last_run)
                stop_spinner()
                print_info(f"Run: {status} | {self.last_run['duration_s']}s | {reason}")
            self._auto_save()
        return result

    async def _chat_body(self, user_message: str) -> None:
        self.last_finish_reason = None
        self._assert_project()
        #懒加载MCP服务在第一次chat的时候
        if not self._mcp_initialized and not self.is_sub_agent:
            try:
                # Explicit custom_tools is an upper bound, including an empty list.
                if self._discover_mcp_tools or any(t["name"].startswith("mcp__") for t in self.tools):
                    await self._mcp_manager.load_and_connect()
                    if self._discover_mcp_tools:
                        self._tool_registry.register(self._mcp_manager.get_tool_definitions())
                self._mcp_initialized = True
            except RunStopped:
                raise
            except Exception as e:
                print_error(f"MCP init failed: {e}")

        original_user_message = _safe_utf8_text(user_message)
        ready_skill_extraction_window: dict[str, Any] | None = None
        self._last_retrieved_skill_reference = None
        self._last_retrieved_skill_hits = []
        if not self.is_sub_agent:
            ready_skill_extraction_window = self._pop_pending_skill_extraction_window(original_user_message)
            user_message, self._last_retrieved_skill_reference = self._augment_user_message_with_skill_context(
                original_user_message
            )

        self._turn_output_buffer = []
        coro = self._chat_openai(user_message) if self.use_openai else self._chat_anthropic(user_message)
        try:
            await coro
        finally:
            self._auto_save()
        assistant_text = "".join(self._turn_output_buffer or []).strip()
        self._turn_output_buffer = None
        if not self.is_sub_agent and not self._aborted:
            self._schedule_background_skill_task(self._run_skill_usage_tracking(original_user_message, assistant_text))
            if ready_skill_extraction_window:
                self._schedule_background_skill_task(self._run_online_skill_evolution(ready_skill_extraction_window))
            self._set_pending_skill_extraction_window(
                original_user_message=original_user_message,
                assistant_text=assistant_text,
                retrieved_reference=self._last_retrieved_skill_reference,
            )
        if not self.is_sub_agent:
            print_divider()
            self._auto_save()



   #执行一次对话，收集本轮模型输出文本，并返回本轮消耗的 token 数
    async def run_once(self, prompt:str)->None:
        self._output_buffer = []
        prev_in = self.total_input_tokens
        prev_out = self.total_output_tokens
        await self.chat(prompt)
        text = "".join(self._output_buffer)
        self._output_buffer = None
        return {
            "text": text,
            "tokens":{
                "input":self.total_input_tokens-prev_in,
                "output":self.total_output_tokens-prev_out
            },
        }

    #输出工具：统一处理模型输出文本。根据当前是否处于“收集输出”的模式
    # 决定是把文本存进缓冲区，还是直接打印到终端。
    def _emit_text(self, text:str)->None:
        text = _safe_utf8_text(text)
        if self._turn_output_buffer is not None:
            self._turn_output_buffer.append(text)
        if self._output_buffer is not None:
            self._output_buffer.append(text)
        else:
            print_assistant_text(text)

    def _build_fold_guidance_section(self) -> str:
        if self._custom_system_prompt is not None:
            return ""
        utilization = self.last_input_token_count / self.effective_window if self.effective_window else 0.0
        last_fold = "never" if not self._fold_last_time else f"{int((time.time() - self._fold_last_time) / 60)}m ago"
        return (
            "\n\n# Runtime Fold Guidance\n"
            f"- Current context utilization: {utilization:.0%}\n"
            f"- Recent tool error streak: {self._tool_error_streak}\n"
            f"- Same tool repeat count: {self._same_tool_repeat_count}\n"
            f"- Last fold: {last_fold}\n"
            "- If the context is getting long, the same tool is being retried without progress, or tool failures are accumulating, call `compact_context` before trying more tools.\n"
            "- If you folded very recently and the next step is clear, prefer continuing rather than folding again.\n"
        )

    def _refresh_runtime_system_prompt(self) -> None:
        if self._custom_system_prompt is not None:
            return
        self._base_system_prompt = build_system_prompt()
        if self.permission_mode == "plan":
            self._system_prompt = self._base_system_prompt + self._build_plan_mode_prompt()
        else:
            self._system_prompt = self._base_system_prompt
        self._system_prompt += self._build_fold_guidance_section()
        if self.use_openai and self._openai_messages:
            self._openai_messages[0]["content"] = self._system_prompt

    def _record_tool_outcome(self, tool_name: str, success: bool) -> None:
        if tool_name == self._last_tool_name:
            self._same_tool_repeat_count += 1
        else:
            self._same_tool_repeat_count = 1
        self._last_tool_name = tool_name
        if success:
            self._tool_error_streak = 0
        else:
            self._tool_error_streak += 1

    def _record_fold_event(self) -> None:
        self._fold_last_time = time.time()
        self._fold_count += 1
        self._tool_error_streak = 0
        self._same_tool_repeat_count = 0
        self._last_tool_name = ""

    def _looks_like_tool_failure(self, tool_name: str, raw: str, result: str) -> bool:
        text = f"{raw}\n{result}".lower()
        if any(marker in text for marker in ("error", "denied", "timed out", "timeout")):
            return True
        if tool_name == "compact_context" and "no context compaction" in text:
            return True
        return False

    def _augment_user_message_with_skill_context(self, user_message: str) -> tuple[str, dict[str, Any] | None]:
        try:
            from .skills import format_retrieved_skill_context

            context, top_ref = format_retrieved_skill_context(user_message, limit=3)
        except Exception:
            return user_message, None
        if top_ref and isinstance(top_ref.get("all_hits"), list):
            self._last_retrieved_skill_hits = list(top_ref.get("all_hits") or [])
        if not context.strip():
            return user_message, top_ref
        return f"{user_message}\n\n{context}", top_ref

    def _strip_runtime_injections(self, text: str) -> str:
        return re.sub(r"\n*<retrieved_skills>.*?</retrieved_skills>\s*", "", str(text or ""), flags=re.DOTALL).strip()

    def _message_text(self, msg: dict[str, Any]) -> str:
        content = msg.get("content")
        if isinstance(content, str):
            return self._strip_runtime_injections(content)
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(str(block.get("text") or ""))
                    elif "content" in block and block.get("type") not in {"tool_result", "tool_use"}:
                        parts.append(str(block.get("content") or ""))
            return self._strip_runtime_injections("\n".join(parts))
        return ""

    def _recent_dialog_messages(self, *, max_messages: int = 8) -> list[dict[str, str]]:
        raw_messages = self._openai_messages if self.use_openai else self._anthropic_messages
        out: list[dict[str, str]] = []
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            text = self._message_text(msg)
            if text:
                out.append({"role": role, "content": text})
        return out[-max(2, int(max_messages)) :]

    async def _confirm_online_skill_write(self, summary: str) -> bool:
        if self.permission_mode in {"bypassPermissions", "acceptEdits"}:
            return True
        if self.permission_mode in {"plan", "dontAsk"}:
            return False
        if self.confirm_fn is None:
            return False
        print_confirmation(summary)
        try:
            return bool(await self.confirm_fn(summary))
        except Exception:
            return False

    async def _confirm_background_online_skill_write(self, summary: str) -> bool:
        return self.permission_mode in {"bypassPermissions", "acceptEdits"}

    def _online_evolution_enabled(self) -> bool:
        raw = os.environ.get("BEAR_AUTO_SKILL_EVOLUTION", "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _schedule_background_skill_task(self, coro) -> None:
        if self.permission_mode == "plan":
            try:
                coro.close()
            except Exception:
                pass
            return
        task = asyncio.create_task(coro)
        self._background_skill_tasks.add(task)

        def _done(done_task: asyncio.Task) -> None:
            self._background_skill_tasks.discard(done_task)
            try:
                done_task.result()
            except (Exception, asyncio.CancelledError):
                pass
            self._auto_save()

        task.add_done_callback(_done)

    async def drain_background_skill_tasks(self) -> None:
        tasks = [task for task in self._background_skill_tasks if not task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _pop_pending_skill_extraction_window(self, next_user_feedback: str) -> dict[str, Any] | None:
        pending = self._pending_skill_extraction_window
        self._pending_skill_extraction_window = None
        if not pending:
            return None
        messages = list(pending.get("messages") or [])
        feedback = _safe_utf8_text(next_user_feedback).strip()
        if feedback:
            messages.append({"role": "user", "content": feedback})
        pending["messages"] = messages[-10:]
        pending["next_user_feedback"] = feedback
        return pending

    def _set_pending_skill_extraction_window(
        self,
        *,
        original_user_message: str,
        assistant_text: str,
        retrieved_reference: dict[str, Any] | None,
    ) -> None:
        if not original_user_message.strip() or not assistant_text.strip():
            return
        self._pending_skill_extraction_window = {
            "messages": self._recent_dialog_messages(max_messages=8),
            "latest_user": original_user_message,
            "latest_assistant": assistant_text,
            "retrieved_reference": self._compact_retrieved_reference(retrieved_reference),
            "session_id": self.session_id,
        }

    def _compact_retrieved_reference(self, ref: dict[str, Any] | None) -> dict[str, Any] | None:
        if not ref:
            return None
        return {k: v for k, v in ref.items() if k != "all_hits"}

    async def _run_online_skill_evolution(self, window: dict[str, Any], *, interactive_confirm: bool = False) -> None:
        if not self._online_evolution_enabled() or self.permission_mode == "plan":
            return
        messages = list(window.get("messages") or [])
        if not messages:
            return

        side_query = self._build_side_query(max_tokens=2200, kind="skill_evolution")
        if side_query is None:
            return

        try:
            from .online_skill_evolution import online_ingest
        except Exception:
            return

        result = await online_ingest(
            messages=messages,
            side_query=side_query,
            retrieved_reference=window.get("retrieved_reference") or None,
            hint=str(window.get("hint") or ""),
            confirm_write=self._confirm_online_skill_write if interactive_confirm else self._confirm_background_online_skill_write,
            target=os.environ.get("BEAR_AUTO_SKILL_TARGET", "project"),
        )
        if result.get("ok"):
            if result.get("action") in {"add", "merge"}:
                print_info(f"Skill candidate saved (not active): {result.get('skill')} | {result.get('candidate_id')} | validate before publishing.")
        elif result.get("action") not in {"add_denied", "merge_denied"}:
            print_error(f"Online skill evolution failed: {result.get('error') or result}")

    async def _run_skill_usage_tracking(self, original_user_message: str, assistant_text: str) -> None:
        if not self._online_evolution_enabled() or self.permission_mode == "plan":
            return
        hits = list(self._last_retrieved_skill_hits or [])
        if not hits or not assistant_text.strip():
            return
        side_query = self._build_side_query(max_tokens=700, kind="skill_usage")
        try:
            from .online_skill_evolution import judge_retrieved_skill_usage
            from .skills import record_usage_judgments

            judgments = await judge_retrieved_skill_usage(
                hits=hits,
                user_message=original_user_message,
                assistant_text=assistant_text,
                side_query=side_query,
            )
            result = record_usage_judgments(judgments)
            if result.get("pruned"):
                self._refresh_runtime_system_prompt()
        except Exception:
            return

    async def extract_now(self, hint: str = "") -> dict[str, Any]:
        pending = self._pending_skill_extraction_window
        if not pending:
            return {"ok": False, "error": "no pending online skill extraction window"}
        window = dict(pending)
        window["hint"] = hint
        await self._run_online_skill_evolution(window, interactive_confirm=True)
        self._pending_skill_extraction_window = None
        return {"ok": True}


    def clear_history(self)->None:
        self._anthropic_messages = []
        self._openai_messages = []
        self._pending_skill_extraction_window = None
        self._last_retrieved_skill_reference = None
        self._last_retrieved_skill_hits = []
        self._fold_last_time = 0.0
        self._fold_count = 0
        self._tool_error_streak = 0
        self._same_tool_repeat_count = 0
        self._last_tool_name = ""
        self._folded_session_memories = []
        self._already_surfaced_memories.clear()
        self._session_memory_bytes = 0
        self._confirmed_paths.clear()
        self._read_file_state.clear()
        self.current_turns = 0
        if self.use_openai:
            self._openai_messages.append({"role": "system", "content":self._system_prompt})
        self.last_input_token_count = 0
        print_info("Conversation cleared; session usage and budgets retained.")
        self._auto_save()

    def show_cost(self):
        summary = self.usage_ledger.summary()
        print_info(json.dumps({"session": self.session_id, **summary, "last_run": self.last_run,
                              "limits": {**vars(self.run_limits), "max_cost_usd": self.max_cost_usd},
                              "note": "USD estimate from configured rates; unknown calls are NOT free. Request seconds may include background work."},
                             ensure_ascii=False, indent=2))

    def _get_current_cost_usd(self) -> float:
        return self.usage_ledger.summary()["known_cost_usd"]

    def _check_budget(self) -> dict:
        try:
            self.usage_ledger.check()
        except RunStopped as exc:
            return {"exceeded": True, "reason": str(exc)}
        if self.max_turns is not None and self.current_turns >= self.max_turns:
            return {"exceeded": True, "reason": f"Turn limit reached ({self.current_turns} >= {self.max_turns})"}
        return {"exceeded": False}

    async def aclose(self):
        if self.is_processing:
            self.abort()
        for task in self._background_skill_tasks | self._transient_tasks:
            if not task.done():
                task.cancel()
        if self._current_task:
            await asyncio.gather(self._current_task, return_exceptions=True)
        await asyncio.gather(*self._transient_tasks, return_exceptions=True)
        await self.drain_background_skill_tasks()
        await self._mcp_manager.disconnect_all()
        await (self._openai_client or self._anthropic_client).close()
        self._auto_save()

    #压缩会话
    async def compact(self)->None:
        compacted = await self._compact_conversation(trigger="manual")
        if not compacted:
            print_info("Nothing to compact yet.")


    #恢复会话信息
    def restore_session(self, data:dict, *, permission_mode_override: bool = False)->None:
        self._assert_project()
        data = validate_session(data, project=self.project_dir)
        meta, state = data["metadata"], data.get("runtime", {})
        protocol = "openai" if self.use_openai else "anthropic"
        if meta["protocol"] != protocol:
            raise SessionError(f"Session uses {meta['protocol']}; current API uses {protocol}. Select a compatible API before resuming.")
        key = "openaiMessages" if self.use_openai else "anthropicMessages"
        messages, repaired = repair_messages(_sanitize_for_utf8(data[key]), protocol)
        # Restore read-only planning by default, but never revive old elevated permissions.
        mode = self.permission_mode
        if not permission_mode_override and state.get("permissionMode") == "plan":
            mode = "plan"
        plan_path = None
        if mode == "plan":
            expected = Path.home() / ".bear" / "plans" / f"plan-{meta['id']}.md"
            saved_path = state.get("planFilePath")
            if saved_path and canonical_project(saved_path) != canonical_project(expected):
                raise SessionError("Saved plan path does not match this session; refusing to grant write access to it.")
            plan_path = str(expected)
        # All rejectable validation happens before mutating the live Agent.
        self.session_id = meta["id"]
        self.session_start_time = meta["startTime"]
        self.permission_mode = mode
        self._plan_file_path = plan_path
        self._pre_plan_mode = "default" if mode == "plan" else None
        fields = {
            "total_input_tokens": "totalInputTokens", "total_output_tokens": "totalOutputTokens",
            "current_turns": "currentTurns", "last_input_token_count": "lastInputTokenCount",
            "_fold_count": "foldCount", "_fold_last_time": "foldLastTime",
            "_tool_error_streak": "toolErrorStreak", "_same_tool_repeat_count": "sameToolRepeatCount",
            "_session_memory_bytes": "sessionMemoryBytes",
        }
        for attr, field in fields.items():
            setattr(self, attr, state.get(field, 0))
        if "runControl" in state:
            self.usage_ledger.restore(state["runControl"])
            self.last_run = self.usage_ledger.runs[-1] if self.usage_ledger.runs else None
        elif self.total_input_tokens or self.total_output_tokens:
            # Old snapshots lack per-model provenance; never reprice them as this model.
            self.usage_ledger.calls.append({"id": uuid.uuid4().hex, "model": meta.get("model", "unknown"),
                "protocol": protocol, "kind": "legacy_session", "status": "legacy_unknown",
                "usage": None, "cost_usd": None, "duration_s": 0})
        self._last_tool_name = state.get("lastToolName", "")
        self._folded_session_memories = _sanitize_for_utf8(data.get("foldedSessionMemories", []))
        self._pending_skill_extraction_window = state.get("pendingSkillExtractionWindow")
        self._already_surfaced_memories = set(state.get("alreadySurfacedMemories", []))
        self._confirmed_paths.clear()
        self._read_file_state.clear()
        self._aborted = False
        self._context_cleared = False
        self._system_prompt = self._base_system_prompt + (self._build_plan_mode_prompt() if mode == "plan" else "")
        self._anthropic_messages = messages if not self.use_openai else []
        # Rebuild system instructions from this launch, never reuse an old elevated prompt.
        self._openai_messages = ([{"role": "system", "content": self._system_prompt}] +
                                 [m for m in messages if m["role"] != "system"]) if self.use_openai else []
        self._refresh_runtime_system_prompt()
        print_info(f"Session restored: {self.session_id} | Project: {self.project_dir} | {self._get_message_count()} messages, {self.current_turns} tool rounds.")
        if repaired:
            print_info(f"{repaired} interrupted tool call(s) have UNKNOWN outcomes. No tools were replayed; inspect their effects before continuing.")
        if meta.get("model") != self.model:
            print_info(f"Model changed: {meta.get('model')} -> {self.model}; history retained within the same API protocol.")



#整理 Anthropic 的历史消息，修正部分角色错误，并丢弃不合法的工具调用消息。
    def _normalize_anthropic_messages(self, messages: list[dict]) -> list[dict]:
        role_normalized = []
        for msg in messages:
            copied = dict(msg)
            content = copied.get("content")
            if copied.get("role") == "user" and isinstance(content, list):
                if any(isinstance(block, dict) and block.get("type") == "tool_use" for block in content):
                    copied["role"] = "assistant"
            role_normalized.append(copied)

        normalized = []
        i = 0
        while i < len(role_normalized):
            msg = role_normalized[i]
            tool_use_ids = self._anthropic_tool_use_ids(msg)
            if not tool_use_ids:
                normalized.append(msg)
                i += 1
                continue

            next_msg = role_normalized[i + 1] if i + 1 < len(role_normalized) else None
            result_ids = self._anthropic_tool_result_ids(next_msg) if next_msg else set()
            if tool_use_ids.issubset(result_ids):
                normalized.append(msg)
                normalized.append(next_msg)
                i += 2
                continue

            i += 1
        return normalized

    @staticmethod
    def _anthropic_tool_use_ids(msg: dict | None) -> set[str]:
        if not msg or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            return set()
        return {
            block.get("id")
            for block in msg["content"]
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id")
        }

    @staticmethod
    def _anthropic_tool_result_ids(msg: dict | None) -> set[str]:
        if not msg or msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            return set()
        return {
            block.get("tool_use_id")
            for block in msg["content"]
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id")
        }

    def _get_message_count(self) -> int:
        return len(self._openai_messages) if self.use_openai else len(self._anthropic_messages)

    def _assert_project(self) -> None:
        if canonical_project() != self.project_dir:
            raise SessionError("Working directory changed during this session. Start BearCode with --project for the intended directory.")

    def _auto_save(self, *, required: bool = False) -> None:
        if self.is_sub_agent:
            return
        try:
            self._assert_project()
            save_session(self.session_id, {
                "metadata": {
                    "id": self.session_id,
                    "model": self.model,
                    "cwd": self.project_dir,
                    "protocol": "openai" if self.use_openai else "anthropic",
                    "startTime": self.session_start_time,
                    "messageCount": self._get_message_count(),
                },
                "anthropicMessages": _sanitize_for_utf8(self._anthropic_messages) if not self.use_openai else None,
                "openaiMessages": _sanitize_for_utf8(self._openai_messages) if self.use_openai else None,
                "foldedSessionMemories": _sanitize_for_utf8(self._folded_session_memories),
                "runtime": {
                    "runControl": self.usage_ledger.snapshot(),
                    "totalInputTokens": self.total_input_tokens,
                    "totalOutputTokens": self.total_output_tokens,
                    "currentTurns": self.current_turns,
                    "lastInputTokenCount": self.last_input_token_count,
                    "foldCount": self._fold_count,
                    "foldLastTime": self._fold_last_time,
                    "toolErrorStreak": self._tool_error_streak,
                    "sameToolRepeatCount": self._same_tool_repeat_count,
                    "lastToolName": self._last_tool_name,
                    "permissionMode": self.permission_mode,
                    "prePlanMode": self._pre_plan_mode,
                    "planFilePath": self._plan_file_path,
                    "pendingSkillExtractionWindow": self._pending_skill_extraction_window,
                    "alreadySurfacedMemories": sorted(self._already_surfaced_memories),
                    "sessionMemoryBytes": self._session_memory_bytes,
                },
            })
        except Exception as exc:
            print_error(f"Session checkpoint failed ({type(exc).__name__}). Previous checkpoint retained; recent progress may not be saved.")
            if required:
                raise SessionError("Cannot save checkpoint before execution; stopping to preserve recoverability.") from exc

    #自动压缩
    async def _check_and_compact(self)->None:
        if self.last_input_token_count > self.effective_window * AUTO_COMPACT_THRESHOLD:
            print_info("Context window filling up, compacting conversation...")
            await self._compact_conversation(trigger="auto")

    async def _compact_conversation(self, *, trigger: str = "manual")->bool:
        if self.use_openai:
            compacted = await self._compact_openai(trigger=trigger)
        else:
            compacted = await self._compact_anthropic(trigger=trigger)
        if compacted:
            self._auto_save()
            print_info("Conversation compacted.")
        return compacted

    async def _compact_anthropic(self, *, trigger: str)->bool:
        if len (self._anthropic_messages)<4:
            return False

        transcript = build_anthropic_transcript(_sanitize_for_utf8(self._anthropic_messages))
        if not transcript.strip():
            return False
        memory = await self._generate_folded_session_memory(transcript)
        self._record_folded_session_memory(trigger, memory)
        self._record_fold_event()
        self._anthropic_messages = [{"role": "user", "content": format_folded_memory(memory)}]
        self.last_input_token_count = 0
        self._refresh_runtime_system_prompt()
        return True

    async def _compact_openai(self, *, trigger: str)->bool:
        if len (self._openai_messages)<4:
            return False
        system_msg = self._openai_messages[0]
        transcript = build_openai_transcript(_sanitize_for_utf8(self._openai_messages))
        if not transcript.strip():
            return False
        memory = await self._generate_folded_session_memory(transcript)
        self._record_folded_session_memory(trigger, memory)
        self._record_fold_event()
        self._openai_messages=[
            system_msg,
            {"role": "user", "content": format_folded_memory(memory)},
        ]
        self.last_input_token_count=0
        self._refresh_runtime_system_prompt()
        return True

    async def _generate_folded_session_memory(self, transcript: str) -> dict[str, Any]:
        side_query = self._build_side_query(max_tokens=6000, kind="compaction")
        if side_query is None:
            return fallback_folded_memory(transcript)
        try:
            raw = await side_query(FOLD_SESSION_MEMORY_SYSTEM, build_folding_user_prompt(transcript))
            return parse_folded_memory(raw)
        except Exception:
            return fallback_folded_memory(transcript)

    def _record_folded_session_memory(self, trigger: str, memory: dict[str, Any]) -> None:
        record = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "trigger": trigger,
            "session_id": self.session_id,
            **memory,
        }
        self._folded_session_memories.append(record)
        try:
            save_folded_session_memory(self.session_id, _sanitize_for_utf8(record))
        except Exception:
            pass

    #多层级压缩流水线
    def _run_compression_pipeline(self)->None:
        if self.use_openai:
            self._budget_tool_results_openai()
            self._snip_stale_results_openai()
            self._microcompact_openai()
        else:
            self._budget_tool_results_anthropic()
            self._snip_stale_results_anthropic()
            self._microcompact_anthropic()

    #第一层级压缩，预算压缩
    def _budget_tool_results_anthropic(self)->None:
        #计算利用率：utilization = 已用Token / 有效窗口大小。
        utilization = self.last_input_token_count / self.effective_window if self.effective_window else 0
        #如果利用率低于 50%，说明空间还很充裕，直接返回，不做任何处理。
        if utilization < 0.5:
            return
        #动态预算（Budget）：危急状态（>70%）：如果利用率很高，允许单个工具结果保留 15,000 个字符。
        # 警戒状态（50%-70%）：如果利用率中等，只允许保留 30000 个字符。
        budget = 15000 if utilization > 0.7 else 30000

        for msg in self._anthropic_messages:

            #只处理 role 为 "user" 的消息。在工具调用流程中，工具的执行结果通常是以“用户”的身份反馈给模型的。

            if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
                continue
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), str) and len(block["content"]) > budget:
                    #计算保留长度 (keep)：keep = (budget - 80) // 2 这里预留了约 80 个字符的空间给中间的提示语，剩下的长度平分给开头和结尾。
                    keep = (budget - 80) // 2
                    #重组新内容 = 开头部分 + 提示语 + 结尾部分
                    block["content"] = block["content"][:keep] + f"\n\n[... budgeted: {len(block['content']) - keep * 2} chars truncated ...]\n\n" + block["content"][-keep:]

    def _budget_tool_results_openai(self)->None:
        #计算利用率：utilization = 已用Token / 有效窗口大小。
        utilization = self.last_input_token_count / self.effective_window if self.effective_window else 0
        #如果利用率低于 50%，说明空间还很充裕，直接返回，不做任何处理。
        if utilization < 0.5:
            return
        #动态预算（Budget）：危急状态（>70%）：如果利用率很高，允许单个工具结果保留 15,000 个字符。
        # 警戒状态（50%-70%）：如果利用率中等，只允许保留 30000 个字符。
        budget = 15000 if utilization > 0.7 else 30000

        for msg in self._openai_messages:
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > budget:
                keep = (budget - 80) // 2
                msg["content"] = msg["content"][:keep] + f"\n\n[... budgeted: {len(msg['content']) - keep * 2} chars truncated ...]\n\n" + msg["content"][-keep:]


    #第二级策略：修剪过期的工具执行结果
    def _snip_stale_results_anthropic(self) -> None:
        utilization = self.last_input_token_count / self.effective_window if self.effective_window else 0
        if utilization < SNIP_THRESHOLD:
            return
        results = []
        for mindex,  msg in enumerate(self._anthropic_messages):
            if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
                continue

            for bindex, block in enumerate(msg["content"]):
                if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), str) and block["content"] != SNIP_PLACEHOLDER:
                    tool_use_id = block.get("tool_use_id")
                    # 对每个 tool_result，通过 tool_use_id 反查它来自哪个工具
                    tool_info = self._find_tool_use_by_id(tool_use_id)
                    if tool_info and tool_info["name"] in SNIPPABLE_TOOLS:
                        results.append({"mindex": mindex, "bindex": bindex, "name": tool_info["name"], "file_path": tool_info.get("input", {}).get("file_path")})

        if len(results) <= KEEP_RECENT_RESULTS:
            return

        to_snip =  set()
        seen_files: dict[str, list[int]] = {}

        for i, r in enumerate(results):
            if r["name"] == "read_file" and r.get("file_path"):
                seen_files.setdefault(r["file_path"], []).append(i)
        #如果一个文件被读取了多次，只保留最后一次读取的结果，把前面几次读取的内容全部标记为“修剪”（Snip）。
        for indices in seen_files.values():
            if len (indices) >1 :
                for j in indices[:-1]:
                    to_snip.add (j)

        snip_before = len(results) - KEEP_RECENT_RESULTS
        for i in range (snip_before):
            to_snip.add(i)

        for idx in to_snip:
            r = results[idx]
            self._anthropic_messages[r["mindex"]]["content"][r["bindex"]]["content"] = SNIP_PLACEHOLDER

    def _snip_stale_results_openai(self) -> None:
        utilization = self.last_input_token_count / self.effective_window if self.effective_window else 0
        if utilization < SNIP_THRESHOLD:
            return
        tool_msgs = []
        for i, msg in enumerate(self._openai_messages):
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and msg["content"] != SNIP_PLACEHOLDER:
                tool_msgs.append(i)
        if len(tool_msgs) <= KEEP_RECENT_RESULTS:
            return
        snip_count = len(tool_msgs) - KEEP_RECENT_RESULTS
        for i in range(snip_count):
            self._openai_messages[tool_msgs[i]]["content"] = SNIP_PLACEHOLDER

    #微压缩

    #基于“时间”的上下文瘦身策略，
    #如果已经很久没说话了，说明之前的工具执行结果你已经看完了，那就把它们清理掉，腾出空间

    def _microcompact_anthropic(self) -> None:
        if not self.last_api_call_time or (time.time() - self.last_api_call_time) < MICROCOMPACT_IDLE_S:
            return

        all_results = []
        for mindex, msg in enumerate(self._anthropic_messages):
            if msg.get("role")!="user" or not isinstance(msg.get("content"), list):
                continue
            for bindex, block in enumerate(msg["content"]):
                if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), str) and block["content"] not in (SNIP_PLACEHOLDER, "[Old result cleared]"):
                    all_results.append((mindex, bindex))

        clear_count = len(all_results) - KEEP_RECENT_RESULTS
        for i in range(max(0, clear_count)):
            mi, bi = all_results[i]
            self._anthropic_messages[mi]["content"][bi]["content"] = "[Old result cleared]"

    def _microcompact_openai(self) -> None:
        if not self.last_api_call_time or (time.time() - self.last_api_call_time) < MICROCOMPACT_IDLE_S:
            return
        tool_msgs = []
        for i, msg in enumerate(self._openai_messages):
            if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and msg["content"] not in (SNIP_PLACEHOLDER, "[Old result cleared]"):
                tool_msgs.append(i)
        clear_count = len(tool_msgs) - KEEP_RECENT_RESULTS
        for i in range(max(0, clear_count)):
            self._openai_messages[tool_msgs[i]]["content"] = "[Old result cleared]"

    def _find_tool_use_by_id(self, tool_use_id: int) -> dict | None:
        for msg in self._anthropic_messages:
            if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
                continue

            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") == tool_use_id:
                    return {"name": block["name"], "input": block.get("input", {})}

    #大结果持久化
    #如果工具返回的结果太大（超过 30KB），不要硬塞进上下文里，而是把它存成一个临时文件。
    # 然后在对话里只留一个‘文件路径’和‘内容预览’。如果模型后面还需要看完整内容，它可以再次调用工具去读取这个文件

    def _persist_large_result(self, tool_name: str, result: str) -> str:
        THRESHOLD = 30 * 1024  # 30 KB
        #转换成字节
        if (len (result.encode())) <= THRESHOLD:
            return result

        d = Path.home() / ".bear-code" / "tool-results"
        d.mkdir(parents=True, exist_ok=True)
        filename = f"{int(time.time() * 1000)}-{tool_name}.txt"
        filepath = d / filename
        filepath.write_text(result, encoding="utf-8")

        lines = result.split("\n")
        preview = "\n".join(lines[:200])
        size_kb = len(result.encode()) / 1024

        return (
            f"[Result too large ({size_kb:.1f} KB, {len(lines)} lines). "
            f"Full output saved to {filepath}. "
            f"You can use read_file to see the full result.]\n\n"
            f"Preview (first 200 lines):\n{preview}"
        )

    #执行工具入口

    @property
    def tools(self) -> list[ToolDef]:
        """A snapshot of this Agent's grants; mutation cannot widen permissions."""
        return self._tool_registry.definitions

    def _check_tool_call(self, name: str, inp: Any) -> dict:
        error = self._tool_registry.check_call(name, inp)
        if error:
            return {"action": "deny", "message": error}
        return check_permission(name, inp, self.permission_mode, self._plan_file_path)

    async def _execute_tool_call(self, name: str, inp: dict) -> str:
        self._assert_project()
        if self._aborted or self.usage_ledger.stopped:
            raise RunStopped("Task stopped before tool dispatch")
        try:
            async with asyncio.timeout(self.run_limits.tool_timeout):
                return await self._dispatch_tool_call(name, inp)
        except TimeoutError:
            raise RunStopped(f"Tool {name} timed out; outcome may be UNKNOWN, inspect effects before retrying", status="timeout") from None

    async def _dispatch_tool_call(self, name: str, inp: dict) -> str:
        self._assert_project()
        # Earlier tools in a batch can change Plan Mode. Recheck at dispatch.
        # This also protects direct calls which do not pass through a model loop.
        permission = self._check_tool_call(name, inp)
        if permission["action"] == "deny":
            return f"Action denied: {permission.get('message', '')}"
        if permission["action"] == "confirm":
            message = permission.get("message") or f"Execute tool: {name}"
            if message not in self._confirmed_paths:
                if not await self._confirm_dangerous(message):
                    return "Action denied: User denied this action."
                self._confirmed_paths.add(message)
        if self._aborted or self.usage_ledger.stopped:
            raise RunStopped("Task stopped after confirmation")
        if name == "tool_search":
            matches = self._tool_registry.search_and_activate(inp["query"])
            return json.dumps(matches, ensure_ascii=False, indent=2) if matches else "No matching deferred tools found."
        if name == "compact_context":
            return await self._execute_compact_context_tool(inp)
        if name in ("enter_plan_mode", "exit_plan_mode"):
            return await self._execute_plan_mode_tool(name)
        if name == "agent":
            return await self._execute_agent_tool(inp)
        if name == "skill":
            return await self._execute_skill_tool(inp)
            # Route MCP tool calls to the MCP manager
        if self._mcp_manager.is_mcp_tool(name):
            return await self._mcp_manager.call_tool(name, inp)
        result = await execute_tool(name, inp, self._read_file_state)
        if name in {"skill_create", "skill_evolve"}:
            try:
                parsed = json.loads(result)
                if isinstance(parsed, dict) and parsed.get("ok"):
                    self._refresh_runtime_system_prompt()
            except Exception:
                pass
        return result

    async def _execute_compact_context_tool(self, inp: dict) -> str:
        reason = str(inp.get("reason") or "").strip()
        compacted = await self._compact_conversation(trigger="tool")
        if not compacted:
            self._record_tool_outcome("compact_context", False)
            return "No context compaction was performed because there is not enough conversation history yet."
        self._record_tool_outcome("compact_context", True)
        self._context_cleared = True
        suffix = f"\nReason: {reason}" if reason else ""
        return (
            "Context compacted into structured session memory. "
            "Continue from the folded memory now present in the conversation context."
            f"{suffix}"
        )


    async def _execute_skill_tool(self, inp: dict) -> str:
        from .skills import execute_skill
        result = execute_skill(inp.get("skill_name", ""), inp.get("args", ""))

        if not result:
            return f"Unknown skill: {inp.get('skill_name', '')}"

        #fork 表示这个 skill 不直接把 prompt 塞回当前对话，而是要启动一个子 Agent 单独完成任务。
        if result["context"] == "fork":
            budget = self._check_budget()
            if budget["exceeded"]:
                return f"Skill fork skipped: {budget['reason']}"
            allowed_tools = result.get("allowed_tools")
            excluded = {"enter_plan_mode", "exit_plan_mode"}
            if allowed_tools is None:
                excluded.add("agent")
            tools = self._tool_registry.inherited_definitions(allowed_tools, exclude=excluded)
            print_sub_agent_start("skill-fork", inp.get("skill_name", ""))
            sub_agent = Agent(
                model=self.model,
                api_base=self._api_base,
                anthropic_base_url=self._anthropic_base_url,
                api_key=self._api_key,
                custom_system_prompt=result["prompt"],
                custom_tools=tools,
                is_sub_agent=True,
                confirm_fn=self.confirm_fn,
                permission_mode=self.permission_mode,
                run_limits=self.run_limits,
                usage_ledger=self.usage_ledger,
                max_turns=(max(0, self.max_turns - self.current_turns)
                           if self.max_turns is not None else None),
            )
            try:
                sub_result = await sub_agent.run_once(inp.get("args") or "Execute this skill task.")
                self.total_input_tokens += sub_result["tokens"]["input"]
                self.total_output_tokens += sub_result["tokens"]["output"]
                print_sub_agent_end("skill-fork", inp.get("skill_name", ""))
                return sub_result["text"] or "(Skill produced no output)"
            except RunStopped:
                raise
            except Exception as e:
                print_sub_agent_end("skill-fork", inp.get("skill_name", ""))
                return f"Skill fork error: {e}"
            finally:
                closing = sub_agent.aclose()
                if inspect.isawaitable(closing):
                    await closing

        return f'[Skill "{inp.get("skill_name", "")}" activated]\n\n{result["prompt"]}'

    async def _execute_plan_mode_tool(self, name):
        if name == "enter_plan_mode":
            if self.permission_mode == "plan":
                return "Already in plan mode."
            self._pre_plan_mode = self.permission_mode
            self.permission_mode = "plan"
            self._plan_file_path =  self._generate_plan_file_path()
            self._system_prompt = self._base_system_prompt + self._build_plan_mode_prompt()
            if self.use_openai and self._openai_messages:
                self._openai_messages[0]["content"] = self._system_prompt
            print_info("Entered plan mode (read-only). Plan file: " + self._plan_file_path)
            return f"Entered plan mode. You are now in read-only mode.\n\nYour plan file: {self._plan_file_path}\nWrite your plan to this file. This is the only file you can edit.\n\nWhen your plan is complete, call exit_plan_mode."
        if name == "exit_plan_mode":
            if self.permission_mode != "plan":
                return "Not in plan mode."
            plan_content = "(No plan file found)"
            if self._plan_file_path and Path(self._plan_file_path).exists():
                try:
                    plan_content = Path(self._plan_file_path).read_text(encoding="utf-8")
                except Exception as exc:
                    plan_content = f"(Unable to read plan file: {exc})\n\nPlan file: {self._plan_file_path}"
            # 交互式审批流程（如果有审批函数）
            if self._plan_approval_fn:
                result = await self._plan_approval_fn(plan_content)
                choice = result.get("choice", "manual-execute")

                if choice =="keep-planning":
                    feedback = result.get("feedback") or "Please revise the plan."
                    return (
                        f"User rejected the plan and wants to keep planning.\n\n"
                        f"User feedback: {feedback}\n\n"
                        f"Please revise your plan based on this feedback. When done, call exit_plan_mode again."
                    )

                if choice == "plan-only":
                    self._aborted = True
                    return (
                        f"Plan completed. One-shot plan mode does not execute changes.\n\n"
                        f"Plan file: {self._plan_file_path}\n\n"
                        f"## Plan:\n{plan_content}"
                    )

                if choice == "clear-and-execute":
                    target_mode = "acceptEdits"
                elif choice == "execute":
                    target_mode = "acceptEdits"
                else:  # manual-execute
                    target_mode = self._pre_plan_mode or "default"

                #离开计划模式
                self.permission_mode = target_mode
                self._pre_plan_mode = None
                saved_plan_path = self._plan_file_path
                self._plan_file_path = None
                self._system_prompt = self._base_system_prompt
                self._refresh_runtime_system_prompt()
                if self.use_openai and self._openai_messages:
                    self._openai_messages[0]["content"] = self._system_prompt

                if choice == "clear-and-execute":
                    self._clear_history_keep_system()
                    self._context_cleared = True
                    print_info(f"Plan approved. Context cleared, executing in {target_mode} mode.")
                    return (
                        f"User approved the plan. Context was cleared. Permission mode: {target_mode}\n\n"
                        f"Plan file: {saved_plan_path}\n\n"
                        f"## Approved Plan:\n{plan_content}\n\n"
                        f"Proceed with implementation."
                    )
                print_info(f"Plan approved. Executing in {target_mode} mode.")
                return (
                    f"User approved the plan. Permission mode: {target_mode}\n\n"
                    f"## Approved Plan:\n{plan_content}\n\n"
                    f"Proceed with implementation."
                )
            # 没有审批函数时的回退（例如子代理）
            self.permission_mode = self._pre_plan_mode or "default"
            self._pre_plan_mode = None
            self._plan_file_path = None
            self._system_prompt = self._base_system_prompt
            self._refresh_runtime_system_prompt()
            if self.use_openai and self._openai_messages:
                self._openai_messages[0]["content"] = self._system_prompt

            print_info("Exited plan mode. Restored to " + self.permission_mode + " mode.")
            return f"Exited plan mode. Permission mode restored to: {self.permission_mode}\n\n## Your Plan:\n{plan_content}"

        return f"Unknown plan mode tool: {name}"

    def _clear_history_keep_system(self) -> None:
        """清空历史信息，但是保留系统prompt."""
        self._anthropic_messages = []
        self._openai_messages = []
        if self.use_openai:
            self._openai_messages.append({"role": "system", "content": self._system_prompt})
        self.last_input_token_count = 0
        self._fold_last_time = 0.0
        self._fold_count = 0
        self._tool_error_streak = 0
        self._same_tool_repeat_count = 0
        self._last_tool_name = ""

    async def _execute_agent_tool(self, inp:dict) -> str:
        budget = self._check_budget()
        if budget["exceeded"]:
            return f"Sub-agent skipped: {budget['reason']}"
        agent_type = inp.get("type", "general")
        description = inp.get("description", "sub-agent task")
        prompt = inp.get("prompt", "")
        print_sub_agent_start(agent_type, description)

        config = get_sub_agent_config(agent_type)

        sub_agent = Agent(
            model=self.model,
            api_base=self._api_base,
            anthropic_base_url=self._anthropic_base_url,
            api_key=self._api_key,
            custom_system_prompt=config["system_prompt"],
            custom_tools=self._tool_registry.inherited_definitions(
                (t["name"] for t in config["tools"]), exclude={"enter_plan_mode", "exit_plan_mode"}
            ),
            is_sub_agent=True,
            confirm_fn=self.confirm_fn,
            permission_mode=self.permission_mode,
            run_limits=self.run_limits,
            usage_ledger=self.usage_ledger,
            max_turns=(max(0, self.max_turns - self.current_turns)
                       if self.max_turns is not None else None),
        )
        try:
            result = await sub_agent.run_once(prompt)
            self.total_input_tokens += result["tokens"]["input"]
            self.total_output_tokens += result["tokens"]["output"]
            print_sub_agent_end(agent_type, description)
            return result["text"] or "(Sub-agent produced no output)"
        except RunStopped:
            raise
        except Exception as e:
            print_sub_agent_end(agent_type, description)
            return f"Sub-agent error: {e}"
        finally:
            closing = sub_agent.aclose()
            if inspect.isawaitable(closing):
                await closing

#--------------Anthropic 后端---------------
    async def  _chat_anthropic(self, user_message: str) -> None:
        self._anthropic_messages, _ = repair_messages(_sanitize_for_utf8(self._anthropic_messages), "anthropic")
        user_message = _safe_utf8_text(user_message)
        # 先把本轮用户输入放入 Anthropic 消息历史，后续每轮模型调用都会带上这段上下文。
        self._anthropic_messages.append({"role": "user", "content": user_message})
        self._auto_save(required=True)

        # 异步内存预取：主 agent 才需要查 memory，sub agent 不额外注入记忆。
        # 这里只启动后台任务，不阻塞当前模型调用流程。
        memory_prefetch:MemoryPrefetch | None = None
        if not self.is_sub_agent:
            sq = self._build_side_query()
            if sq:
                memory_prefetch = start_memory_prefetch(
                    user_message, sq,
                    self._already_surfaced_memories, self._session_memory_bytes,
                )
                self._transient_tasks.add(memory_prefetch.task)
        while True:
            # 外部请求中止时，结束整个 agent loop。
            if self._aborted:
                break
            budget = self._check_budget()
            if budget["exceeded"]:
                raise RunStopped(budget["reason"])

            # 每轮调用模型前尝试压缩上下文，避免消息历史过长。
            self._run_compression_pipeline()

            # 如果记忆预取任务已经完成，就把取回来的 memory 内容追加到最后一条用户消息里。
            # consumed 用来保证同一批 memory 只注入一次。
            if memory_prefetch and memory_prefetch.settled and not memory_prefetch.consumed:
                memory_prefetch.consumed = True
                try:
                    memories = memory_prefetch.task.result()
                    if memories:
                        injection_text = format_memories_for_injection(memories)
                        injection_text = _safe_utf8_text(injection_text)
                        last = self._anthropic_messages[-1] if self._anthropic_messages else None
                        if last and last.get("role") == "user":
                            content = last.get("content", "")
                            if isinstance(content, str):
                                # 字符串不可变，需要重新赋值回 message。
                                last["content"] = content + "\n\n" + injection_text
                            elif isinstance(content, list):
                                # list 是可变对象，append 会直接修改 last["content"] 指向的列表。
                                content.append({"type": "text", "text": injection_text})
                        else:
                            # 如果最后一条不是 user message，就单独追加一条用户消息承载 memory。
                            self._anthropic_messages.append({"role": "user", "content": injection_text})

                        for m in memories:
                            # 记录本 session 已经注入过的 memory，后续检索时可避免重复 surfaced。
                            self._already_surfaced_memories.add(m.path)
                            self._session_memory_bytes += m.size
                except:
                    # memory 注入失败不应该中断主对话流程。
                    pass

            if not self.is_sub_agent:
                start_spinner()


            # 等完整响应成功后才执行工具。流式请求可能重试，提前执行会让同一工具产生重复副作用。
            response = await self._call_anthropic_stream()
            if not self.is_sub_agent:
                stop_spinner()

            # 记录本次模型调用的耗时点和 token 消耗，用于成本展示与预算控制。
            self.last_api_call_time = time.time()
            self.total_input_tokens += response.usage.input_tokens
            self.total_output_tokens += response.usage.output_tokens
            self.last_input_token_count = response.usage.input_tokens

            # Anthropic 的响应内容里可能混有 text block 和 tool_use block，这里只挑出工具调用。
            tool_uses = [b for b in response.content if b.type == "tool_use"]

            # 把模型返回的所有 content block 写入消息历史，后续 tool_result 要与这些 tool_use 对应。
            self._anthropic_messages.append({
                "role": "assistant",
                "content": [self._block_to_dict(b) for b in response.content],
            })
            self._auto_save(required=bool(tool_uses))

            # 没有工具调用，说明模型已经给出最终回复，本轮对话结束。
            if not tool_uses:
                self.last_finish_reason = getattr(response, "stop_reason", None)
                if not self.is_sub_agent:
                    self.show_cost()
                break

            # 有工具调用时，进入下一轮工具执行。这里同时检查 turn/budget 限制。
            budget = self._check_budget()
            if budget["exceeded"]:
                print_info(f"Budget exceeded: {budget['reason']}")
                self._anthropic_messages.append({
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": tu.id,
                            "content": f"Tool execution skipped: {budget['reason']}",
                        }
                        for tu in tool_uses
                    ],
                })
                raise RunStopped(budget["reason"])


            # 收集本轮所有工具结果，之后作为 tool_result 消息回传给模型。
            self.current_turns += 1
            self._auto_save(required=True)
            tool_results: list[dict] = []
            context_break = False
            # Attach the live result list now so completed calls survive a later interruption.
            self._anthropic_messages.append({"role": "user", "content": tool_results})

            for tu in tool_uses:
                # context_break 表示某个工具执行期间清理了上下文，需要停止继续处理本轮剩余工具。
                if context_break or self._aborted:
                    break

                # 将工具入参转为普通 dict，便于权限检查、打印和实际执行。
                inp = dict(tu.input) if hasattr(tu.input, "items") else tu.input

                # 工具只在完整响应及权限检查后执行。
                perm = self._check_tool_call(tu.name, inp)
                if perm["action"] == "deny":
                    # 权限拒绝时，也要返回一个 tool_result，让模型知道该工具调用失败的原因。
                    print_info(f"Denied: {perm.get('message', '')}")
                    self._record_tool_outcome(tu.name, False)
                    tool_results.append({"type": "tool_result", "tool_use_id": tu.id,
                                         "content": f"Action denied: {perm.get('message', '')}"})
                    self._auto_save(required=True)
                    continue

                print_tool_call(tu.name, inp)
                if perm["action"] == "confirm" and perm.get("message") and perm["message"] not in self._confirmed_paths:
                    # 高风险操作需要用户确认；同一个 message 确认过后会缓存，避免重复询问。
                    confirmed = await self._confirm_dangerous(perm["message"])
                    if not confirmed:
                        self._record_tool_outcome(tu.name, False)
                        tool_results.append(
                            {"type": "tool_result", "tool_use_id": tu.id, "content": "User denied this action."})
                        self._auto_save(required=True)
                        continue
                    self._confirmed_paths.add(perm["message"])

                # 权限通过后执行工具，并把大输出持久化为可回传的摘要或引用。
                try:
                    raw = await self._execute_tool_call(tu.name, inp)
                except RunStopped:
                    raise
                except Exception as e:
                    raw = f"Error executing tool: {e}"
                raw = _safe_utf8_text(raw)
                res = self._persist_large_result(tu.name, raw)
                print_tool_result(tu.name, res)
                self._record_tool_outcome(tu.name, not self._looks_like_tool_failure(tu.name, raw, res))

                if self._context_cleared:
                    # 工具执行过程中如果清理了上下文，就把结果作为新的用户消息写入，
                    # 并停止继续处理本轮剩余工具，避免旧上下文和新上下文混在一起。
                    self._context_cleared = False
                    self._anthropic_messages.append({"role": "user", "content": res})
                    self._auto_save(required=True)
                    context_break = True
                    break

                # Anthropic 要求 tool_result 使用 tool_use_id 对应到前面的 tool_use block。
                tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": res})
                self._auto_save(required=True)

            if not context_break:
                self._anthropic_messages, _ = repair_messages(self._anthropic_messages, "anthropic")

            self._context_cleared = False

            # 工具结果可能很长，每轮工具执行后检查是否需要压缩上下文。
            self._refresh_runtime_system_prompt()
            await self._check_and_compact()

    @staticmethod
    def _block_to_dict(block) -> dict:
        if block.type == "text":
            return {"type": "text", "text": _safe_utf8_text(block.text)}
        if block.type == "tool_use":
            raw_input = dict(block.input) if hasattr(block.input, 'items') else block.input
            return {"type": "tool_use", "id": _safe_utf8_text(block.id), "name": _safe_utf8_text(block.name), "input": _sanitize_for_utf8(raw_input)}
        # Fallback
        return {"type": _safe_utf8_text(block.type)}

    def _stream_options(self):
        """Build request options from the current tool grants on every turn."""
        tools = self._tool_registry.active_definitions()
        return {"tools": _sanitize_for_utf8(_to_openai_tools(tools) if self.use_openai else tools)}

    async def _call_anthropic_stream(self, on_tool_block_complete=None):

        async def _do():
            async with self._model_span("subagent" if self.is_sub_agent else "main") as span:
                max_output =  _get_max_output_tokens(self.model)

                create_params: dict[str, Any] = {
                    "model": self.model,
                    "max_tokens": max_output if self._thinking_mode != "disabled" else 16384,
                    "system": _safe_utf8_text(self._system_prompt),
                    **self._stream_options(),
                    "messages": _sanitize_for_utf8(self._anthropic_messages),
                }
                #如果开启了思考模式，就给 Anthropic 请求加上 thinking 参数。
                if self._thinking_mode  in ("adaptive", "enabled"):
                    create_params["thinking"]={"type": "enabled", "budget_tokens": max_output - 1}

                first_text = True

                tool_blocks_by_index: dict[int, dict] = {}

                async with self._anthropic_client.messages.stream(**create_params)as stream:
                    async for event in stream:
                        if not hasattr(event, 'type'):
                            continue
                        # 当事件是工具调用开始：
                        if event.type == "content_block_start":
                            cb = getattr(event, 'content_block', None)
                            #如果 block 类型是 tool_use，就记录这个工具调用：
                            if cb and getattr(cb, 'type', None) == "tool_use":
                                #因为工具参数 JSON 是流式分片返回的，所以先准备一个空字符串 input_json。
                                tool_blocks_by_index[event.index]= {
                                    "id": cb.id, "name": cb.name, "input_json": "",
                                }
                        #当事件是内容增量，分三种情况。
                        elif event.type == "content_block_delta":
                            delta = event.delta
                            # 第一种，普通文本：模型输出正文时，
                            # 调用 _emit_text()。如果是普通交互，就打印；
                            # 如果是 run_once()，就写入 _output_buffer。
                            if hasattr(delta, "text"):
                                if first_text:
                                    stop_spinner()
                                    self._emit_text("\n")
                                    first_text = False
                                self._emit_text(delta.text)
                            #第二种，thinking 内容：
                            #如果模型返回思考内容，也输出出来，并在开头加：[thinking]
                            elif hasattr(delta, 'thinking'):
                                if first_text:
                                    stop_spinner()
                                    self._emit_text("\n  [thinking] ")
                                    first_text = False
                                self._emit_text(delta.thinking)
                            #第三种，工具参数 JSON 片段：工具调用的参数不是一次性返回，
                            # 而是一段一段返回，所以这里不断拼接到 input_json。
                            elif hasattr(delta, 'partial_json'):
                                tb = tool_blocks_by_index.get(event.index)
                                if tb:
                                    tb["input_json"] += _safe_utf8_text(delta.partial_json)
                        #当一个 content block 结束：
                        #如果结束的是之前记录的工具调用，就把拼好的 JSON 解析出来：
                        elif event.type == "content_block_stop":
                            tb = tool_blocks_by_index.pop(event.index, None)
                            if tb and on_tool_block_complete:
                                import json as _json
                                try:
                                    parsed = _json.loads(tb["input_json"] or "{}")
                                except Exception:
                                    parsed = {}
                                #然后调用回调：
                                #这个回调的作用通常是：工具调用一完整，
                                # 就可以提前开始执行工具，不必等整条 assistant 消息全部结束。
                                on_tool_block_complete({
                                    "type": "tool_use", "id": _safe_utf8_text(tb["id"]),
                                    "name": _safe_utf8_text(tb["name"]), "input": _sanitize_for_utf8(parsed),
                                })
                    final_message = await stream.get_final_message()

                #过滤思考的message（因为 thinking 内容一般不应该进入历史消息，否则后续上下文会变大，也可能不符合 API 消息格式要求。）
                span["usage"] = getattr(final_message, "usage", None)
                final_message.content = [b for b in final_message.content if b.type != "thinking"]
                return final_message
        return await _with_retry(_do)

    #openAI后端

    async def _chat_openai(self, user_message:str) -> None:
        self._openai_messages, _ = repair_messages(self._openai_messages, "openai")
        user_message = _safe_utf8_text(user_message)
        self._openai_messages.append({"role": "user", "content": user_message})
        self._auto_save(required=True)

        #预取句柄 MemoryPrefetch
        memory_prefetch: MemoryPrefetch | None = None
        if not self.is_sub_agent:
            sq = self._build_side_query()
            if sq:
                memory_prefetch = start_memory_prefetch(
                    user_message, sq,
                    self._already_surfaced_memories, self._session_memory_bytes,
                )
                self._transient_tasks.add(memory_prefetch.task)

        while True:
            if self._aborted:
                break
            budget = self._check_budget()
            if budget["exceeded"]:
                raise RunStopped(budget["reason"])

            self._run_compression_pipeline()

            if memory_prefetch and memory_prefetch.settled and not memory_prefetch.consumed:
                memory_prefetch.consumed = True
                try:
                    memories = memory_prefetch.task.result()
                    if memories:
                        injection_text = format_memories_for_injection(memories)
                        injection_text = _safe_utf8_text(injection_text)
                        last = self._openai_messages[-1] if self._openai_messages else None

                        if last and last.get("role") == "user":
                            last["content"] = (last.get("content") or "") + "\n\n" + injection_text
                        else:
                            self._openai_messages.append({"role": "user", "content": injection_text})

                        for m in memories:
                            self._already_surfaced_memories.add(m.path)
                            self._session_memory_bytes += len(m.content.encode())
                except Exception:
                    pass

            if not self.is_sub_agent:
                start_spinner()

            response = await self._call_openai_stream()

            if not self.is_sub_agent:
                stop_spinner()

            self.last_api_call_time = time.time()

            if response.get("usage"):
                self.total_input_tokens += response["usage"]["prompt_tokens"]
                self.total_output_tokens += response["usage"]["completion_tokens"]
                self.last_input_token_count = response["usage"]["prompt_tokens"]

            choice = response.get("choices", [{}])[0] if response.get("choices") else {}
            message = choice.get("message", {})

            self._openai_messages.append(message)

            tool_calls = message.get("tool_calls")
            self._auto_save(required=bool(tool_calls))

            if not tool_calls:
                self.last_finish_reason = choice.get("finish_reason")
                if not self.is_sub_agent:
                    self.show_cost()
                break

            budget = self._check_budget()
            if budget["exceeded"]:
                print_info(f"Budget exceeded: {budget['reason']}")
                self._append_openai_skipped_tool_results(tool_calls, f"Tool execution skipped: {budget['reason']}")
                raise RunStopped(budget["reason"])

            self.current_turns += 1
            self._auto_save(required=True)
            oai_checked: list[dict] = []
            for tc in tool_calls:
                if tc.get("type") != "function":
                    continue
                if self._aborted:
                    oai_checked.append({
                        "tc": tc,
                        "fn": tc.get("function", {}).get("name", ""),
                        "inp": {},
                        "allowed": False,
                        "result": "Tool execution skipped: request aborted.",
                    })
                    continue

                fn_name = tc["function"]["name"]
                try:
                    inp = json.loads(tc["function"]["arguments"])
                except (ValueError, TypeError):
                    inp = None

                perm = self._check_tool_call(fn_name, inp)

                if perm["action"] == "deny":
                    print_info(f"Denied: {perm.get('message', '')}")
                    self._record_tool_outcome(fn_name, False)
                    oai_checked.append({"tc": tc, "fn": fn_name, "inp": inp, "allowed": False,
                                        "result": f"Action denied: {perm.get('message', '')}"})
                    continue
                print_tool_call(fn_name, inp)
                if perm["action"] == "confirm" and perm.get("message") and perm["message"] not in self._confirmed_paths:
                    confirmed = await self._confirm_dangerous(perm["message"])
                    if not confirmed:
                        self._record_tool_outcome(fn_name, False)
                        oai_checked.append({"tc": tc, "fn": fn_name, "inp": inp, "allowed": False,
                                            "result": "User denied this action."})
                        continue
                    self._confirmed_paths.add(perm["message"])
                oai_checked.append({"tc": tc, "fn": fn_name, "inp": inp, "allowed": True})

            oai_batches: list[dict] = []
            for ct in oai_checked:
                safe = ct["allowed"] and ct["fn"] in CONCURRENCY_SAFE_TOOLS
                if safe and oai_batches and oai_batches[-1]["concurrent"]:
                    oai_batches[-1]["items"].append(ct)
                else:
                    oai_batches.append({"concurrent": safe, "items": [ct]})

            oai_context_break = False
            try:
                for batch in oai_batches:
                    if oai_context_break or self._aborted:
                        break

                    if batch["concurrent"]:
                        async def _run_oai_safe(ct_item: dict) -> tuple[dict, str]:
                            try:
                                raw = await self._execute_tool_call(ct_item["fn"], ct_item["inp"])
                            except asyncio.CancelledError:
                                raise
                            except RunStopped:
                                raise
                            except Exception as e:
                                raw = f"Error executing tool: {e}"
                            raw = _safe_utf8_text(raw)
                            res = self._persist_large_result(ct_item["fn"], raw)
                            print_tool_result(ct_item["fn"], res)
                            return ct_item, res

                        results = await gather_owned([_run_oai_safe(ct) for ct in batch["items"]])
                        for ct_item, res in results:
                            self._record_tool_outcome(
                                ct_item["fn"],
                                not self._looks_like_tool_failure(ct_item["fn"], "", res),
                            )
                            self._openai_messages.append(
                                {"role": "tool", "tool_call_id": ct_item["tc"]["id"], "content": res})
                        self._auto_save(required=True)
                    else:
                        for ct in batch["items"]:
                            if not ct["allowed"]:
                                self._openai_messages.append(
                                    {"role": "tool", "tool_call_id": ct["tc"]["id"], "content": ct["result"]})
                                self._auto_save(required=True)
                                continue

                            try:
                                raw = await self._execute_tool_call(ct["fn"], ct["inp"])
                            except asyncio.CancelledError:
                                raise
                            except RunStopped:
                                raise
                            except Exception as e:
                                raw = f"Error executing tool: {e}"
                            raw = _safe_utf8_text(raw)
                            res = self._persist_large_result(ct["fn"], raw)
                            print_tool_result(ct["fn"], res)
                            self._record_tool_outcome(
                                ct["fn"],
                                not self._looks_like_tool_failure(ct["fn"], raw, res),
                            )

                            if self._context_cleared:
                                self._context_cleared = False
                                self._openai_messages.append({"role": "user", "content": res})
                                self._auto_save(required=True)
                                oai_context_break = True
                                break

                            self._openai_messages.append(
                                {"role": "tool", "tool_call_id": ct["tc"]["id"], "content": res})
                            self._auto_save(required=True)
            except (asyncio.CancelledError, RunStopped):
                self._append_openai_skipped_tool_results(tool_calls, UNKNOWN_TOOL_RESULT)
                raise

            if self._aborted:
                self._append_openai_skipped_tool_results(tool_calls, "Tool execution skipped: request aborted.")
            elif oai_context_break:
                self._append_openai_skipped_tool_results(
                    tool_calls,
                    "Tool execution skipped because the conversation context was reset.",
                )

            self._context_cleared = False
            self._refresh_runtime_system_prompt()
            await self._check_and_compact()

    def _append_openai_skipped_tool_results(self, tool_calls: list[dict], reason: str) -> None:
        """Ensure every OpenAI tool_call gets a matching tool message."""
        retained_ids = {
            call.get("id") for msg in self._openai_messages if msg.get("role") == "assistant"
            for call in (msg.get("tool_calls") or [])
        }
        existing_ids = {
            msg.get("tool_call_id")
            for msg in self._openai_messages
            if msg.get("role") == "tool"
        }
        for tc in tool_calls:
            if tc.get("type") != "function":
                continue
            tool_call_id = tc.get("id")
            if tool_call_id and tool_call_id in retained_ids and tool_call_id not in existing_ids:
                self._openai_messages.append(
                    {"role": "tool", "tool_call_id": tool_call_id, "content": reason}
                )
                existing_ids.add(tool_call_id)

    async def _call_openai_stream(self) -> dict:
        async def _do():
            async with self._model_span("subagent" if self.is_sub_agent else "main") as span:
                stream = await self._openai_client.chat.completions.create(
                    model=self.model,
                    **self._stream_options(),
                    messages=_sanitize_for_utf8(self._openai_messages),
                    stream=True,
                    stream_options={"include_usage": True},
                )

                content = ""
                first_text = True
                tool_calls: dict[int, dict] = {}
                finish_reason = ""
                usage = None

                try:
                    async for chunk in stream:
                        if chunk.usage:
                            span["usage"] = chunk.usage
                            usage = {
                                "prompt_tokens": chunk.usage.prompt_tokens,
                                "completion_tokens": chunk.usage.completion_tokens,
                            }

                        if not chunk.choices:
                            continue
                        delta = chunk.choices[0].delta

                        if delta and delta.content:
                            if first_text:
                                stop_spinner()
                                self._emit_text("\n")
                                first_text = False
                            self._emit_text(delta.content)
                            content += _safe_utf8_text(delta.content)

                        if delta and delta.tool_calls:
                            for tc in delta.tool_calls:
                                existing = tool_calls.get(tc.index)
                                if existing:
                                    if tc.function and tc.function.arguments:
                                        existing["arguments"] += _safe_utf8_text(tc.function.arguments)
                                else:
                                    tool_calls[tc.index] = {
                                        "id": _safe_utf8_text(tc.id or ""),
                                        "name": _safe_utf8_text((tc.function.name if tc.function else "") or ""),
                                        "arguments": _safe_utf8_text((tc.function.arguments if tc.function else "") or ""),
                                    }

                        if chunk.choices[0].finish_reason:
                            finish_reason = chunk.choices[0].finish_reason

                finally:
                    close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
                    if close:
                        await close()

                assembled = None
                if tool_calls:
                    assembled = [
                        {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                        for _, tc in sorted(tool_calls.items())
                    ]

                return {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": content or None,
                            "tool_calls": assembled,
                        },
                        "finish_reason": finish_reason or None,
                    }],
                    "usage": usage,
                }

        return await _with_retry(_do)

    async def _confirm_dangerous(self, command: str) -> bool:
        print_confirmation(command)
        if self.confirm_fn:
            return await self.confirm_fn(command)
        # Keep cancellation responsive during fallback confirmation.
        try:
            answer = await console_input("  Allow? (y/n): ")
            return answer.lower().startswith("y")
        except EOFError:
            return False
