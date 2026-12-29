"""Attachment-only turn policy. Keep tool permissions, accounting and timeouts in Agent."""
import json
from contextlib import asynccontextmanager
from agents.run_control import RunStopped
from agents.tools import MAX_RESULT_CHARS
from urllib.parse import urlsplit

from jsonschema import ValidationError
from agents.agent import Agent
from agents.skill_benchmark import completed_review
from . import review_v2
from .review import SCHEMA, normalize


MAX_FILES = 5
MAX_CALLS = 9
OUTPUT_RESERVE = 4096
CONTEXT_LIMIT = 65536
TASK_INPUT_LIMIT = 245760


def call_limit(count):
    # One sequential call per file, one answer, two read corrections and one JSON repair.
    if not 1 <= count <= MAX_FILES:
        raise ValueError("附件数量必须为 1–5")
    return min(MAX_CALLS, max(6, count + 4))


def numbered(text):
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(f"{i:4d} | {line}" for i, line in enumerate(lines, 1))


def estimate_input(value):
    # Portable, deliberately conservative estimate, not a billable tokenizer count.
    return 1024 + len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


def preflight(system, prompt, tool, contents):
    call_limit(len(contents))
    evidence = {name: numbered(text) for name, text in contents.items()}
    if any(len(text) > MAX_RESULT_CHARS for text in evidence.values()):
        raise ValueError("附件加行号后超过工具完整读取上限，请缩小文件")
    estimate = estimate_input([system, prompt, tool, SCHEMA, evidence]) + 256 * len(contents)
    if estimate + OUTPUT_RESERVE > CONTEXT_LIMIT:
        raise ValueError("完整附件与审查输入超出上下文预算，请缩小附件或 Diff")
    return estimate


def verified_reads(agent, contents):
    calls, returned = {}, {}
    if agent.use_openai:
        for msg in agent._openai_messages:
            for call in msg.get("tool_calls") or []:
                if call["function"]["name"]=="read_file":
                    try: args=json.loads(call["function"]["arguments"])
                    except ValueError: continue
                    if isinstance(args,dict): calls[call["id"]]=args.get("file_path")
            if msg["role"]=="tool": returned[msg["tool_call_id"]]=msg.get("content")
    else:
        for msg in agent._anthropic_messages:
            for block in msg["content"] if isinstance(msg["content"],list) else []:
                if block.get("type")=="tool_use" and block.get("name")=="read_file":
                    calls[block["id"]]=block.get("input",{}).get("file_path")
                elif block.get("type")=="tool_result":
                    returned[block["tool_use_id"]]=block.get("content")
    verified=set()
    for key,name in calls.items():
        if not isinstance(name,str) or name not in contents: continue
        if returned.get(key) == numbered(contents[name]):
            verified.add(name)
    return sorted(verified)


class AttachmentAgent(Agent):
    MAX_READ_CORRECTIONS = 2

    def __init__(self, *, contents, contract, **kwargs):
        super().__init__(**kwargs)
        self.contents = contents
        self.contract = contract
        self.corrections = []
        self.estimated_input = 0

    def _persist_large_result(self, tool_name, result):
        # The preflight has bounded every permitted file. A preview is not read evidence.
        if tool_name == "read_file":
            return result
        return super()._persist_large_result(tool_name, result)

    @asynccontextmanager
    async def _model_span(self, kind):
        messages = self._openai_messages if self.use_openai else [self._system_prompt, self._anthropic_messages]
        estimate = estimate_input([messages, self._stream_options()])
        if estimate + OUTPUT_RESERVE > CONTEXT_LIMIT or self.estimated_input + estimate > TASK_INPUT_LIMIT:
            raise RunStopped("attachment_context_limit", status="context_limit")
        async with super()._model_span(kind) as span:
            self.estimated_input += estimate
            yield span

    def missing_files(self):
        return sorted(self.contents.keys() - set(verified_reads(self, self.contents)))

    def _stream_options(self):
        # Never force a JSON answer while a tool call is still required.
        reading = bool(self.missing_files())
        options = super()._stream_options() if reading else {}
        options.update(temperature=0, max_tokens=OUTPUT_RESERVE)
        if self.use_openai:
            host = urlsplit(self._api_base).hostname
            if host == "api.deepseek.com":
                options["extra_body"] = {"thinking": {"type": "disabled"}}
                if not reading:
                    options["response_format"] = {"type": "json_object"}
            elif not reading and (host == "api.openai.com" or
                                  (host in ("127.0.0.1", "localhost", "::1") and self.model.startswith("qwen"))):
                options["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "review", "schema": SCHEMA, "strict": True}}
        return options

    def final_text(self):
        if self.use_openai:
            return self._openai_messages[-1].get("content") or ""
        return "".join(b["text"] for b in self._anthropic_messages[-1]["content"] if b["type"] == "text")

    async def _chat_body(self, user_message):
        # Continue the same run, with one deadline and one request ledger.
        while True:
            await super()._chat_body(user_message)
            if not completed_review(self.last_finish_reason) or self._check_budget()["exceeded"]:
                return
            missing = self.missing_files()
            if missing:
                if self.corrections.count("missing_reads") >= self.MAX_READ_CORRECTIONS:
                    return
                self.corrections.append("missing_reads")
                user_message = (
                    "审查未完成。请先调用 read_file 成功读取以下缺失附件，逐个调用，"
                    "仅传 file_path，文件名必须原样使用：" + json.dumps(missing)
                    + "。读取完成后重新审查，按原 Schema 返回 JSON 对象。")
                continue
            if "invalid_output" in self.corrections:
                return
            try:
                parser = normalize if self.contract == "v1" else review_v2.parse
                parser(self.final_text())
                return
            except (ValueError, ValidationError):
                self.corrections.append("invalid_output")
                user_message = (
                    "上一条结果未通过 JSON 校验。请按原输出 Schema 重新提交一个 JSON 对象。"
                    "顶层只能有 findings 字段，值为数组。不要额外包裹数组、工具调用或说明。")
