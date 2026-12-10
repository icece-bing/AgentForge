"""Request accounting and cancellable local subprocesses. No provider prices guessed."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import math
import os
import signal
import sys
import time
import uuid


class RunStopped(RuntimeError):
    def __init__(self, message, status="budget_stopped"):
        super().__init__(message)
        self.status = status


def positive(value, name, *, integer=False):
    if value is not None and (type(value) not in ((int,) if integer else (int, float))
                              or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be positive and finite")
    return value


@dataclass(frozen=True)
class RunLimits:
    request_timeout: float = 120
    tool_timeout: float = 60
    task_timeout: float = 600
    max_calls: int | None = None
    max_tokens: int | None = None

    def __post_init__(self):
        for key in ("request_timeout", "tool_timeout", "task_timeout", "max_calls", "max_tokens"):
            positive(getattr(self, key), key, integer=key in {"max_calls", "max_tokens"})
        if any(getattr(self, key) is None for key in ("request_timeout", "tool_timeout", "task_timeout")):
            raise ValueError("Timeouts must be configured")


@dataclass(frozen=True)
class TokenPrices:
    input: float | None = None
    output: float | None = None
    cache_read: float | None = None
    cache_write: float | None = None

    def __post_init__(self):
        for value in vars(self).values():
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                raise ValueError("Token prices must be nonnegative USD per million tokens")

    def cost(self, usage):
        if usage is None:
            return None
        total = 0.0
        for key, count in usage.items():
            price = getattr(self, key)
            if count and price is None:
                return None
            total += count * (price or 0) / 1_000_000
        return total


def normalize_usage(usage, protocol):
    def get(obj, name, default=None):
        return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)
    if usage is None:
        return None
    if protocol == "openai":
        inp, out = get(usage, "prompt_tokens"), get(usage, "completion_tokens")
        details = get(usage, "prompt_tokens_details")
        cached = get(usage, "prompt_cache_hit_tokens", get(details, "cached_tokens", 0)) or 0
        write = 0
    else:
        inp, out = get(usage, "input_tokens"), get(usage, "output_tokens")
        cached, write = get(usage, "cache_read_input_tokens", 0) or 0, get(usage, "cache_creation_input_tokens", 0) or 0
    if any(type(v) is not int or v < 0 for v in (inp, out, cached, write)):
        return None
    if protocol == "openai":
        if cached > inp:
            return None
        inp -= cached  # OpenAI prompt_tokens already includes cache hits.
    return {"input": inp, "output": out, "cache_read": cached, "cache_write": write}


class UsageLedger:
    def __init__(self, limits=None, prices=None, max_cost=None):
        self.limits = limits or RunLimits()
        self.prices = prices or TokenPrices()
        self.max_cost = positive(max_cost, "max_cost")
        if max_cost is not None and (self.prices.input is None or self.prices.output is None):
            raise ValueError("--max-cost requires configured --input-price and --output-price (USD/million)")
        self.calls = []
        self.runs = []
        self.stopped = False
        self.lock = asyncio.Lock()
        self.checkpoint = lambda: None

    def snapshot(self):
        return deepcopy({"version": 1, "calls": self.calls, "runs": self.runs})

    @staticmethod
    def validate(data):
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("calls"), list) or not isinstance(data.get("runs"), list):
            raise ValueError("Invalid run-control snapshot")
        ids = set()
        for row in data["calls"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] in ids:
                raise ValueError("Invalid request identity")
            ids.add(row["id"])
            for key in ("kind", "model", "protocol", "status"):
                if not isinstance(row.get(key), str):
                    raise ValueError("Invalid request metadata")
            usage = row.get("usage")
            if usage is not None and (not isinstance(usage, dict) or set(usage) != {"input", "output", "cache_read", "cache_write"}
                                      or any(type(v) is not int or v < 0 for v in usage.values())):
                raise ValueError("Invalid stored usage")
            for key in ("cost_usd", "duration_s"):
                value = row.get(key)
                if value is not None and (type(value) not in (float, int) or not math.isfinite(value) or value < 0):
                    raise ValueError("Invalid stored cost/duration")
        for row in data["runs"]:
            if not isinstance(row, dict) or not isinstance(row.get("status"), str) or type(row.get("duration_s")) not in (float, int) or not math.isfinite(row["duration_s"]) or row["duration_s"] < 0:
                raise ValueError("Invalid run record")
        return deepcopy(data)

    def restore(self, data):
        checked = self.validate(data)
        self.calls, self.runs = checked["calls"], checked["runs"]
        for row in self.calls:
            if row["status"] == "running":
                row.update(status="interrupted", usage=None, cost_usd=None)

    def summary(self):
        tokens = {key: 0 for key in ("input", "output", "cache_read", "cache_write")}
        for row in self.calls:
            for key, count in (row.get("usage") or {}).items():
                tokens[key] += count
        breakdown = {}
        for row in self.calls:
            key = f"{row['model']} / {row['kind']}"
            item = breakdown.setdefault(key, {"calls": 0, "known_tokens": 0, "known_cost_usd": 0,
                                              "unknown_usage_calls": 0, "unpriced_calls": 0})
            item["calls"] += 1
            item["known_tokens"] += sum((row.get("usage") or {}).values())
            item["known_cost_usd"] += row.get("cost_usd") or 0
            item["unknown_usage_calls"] += row.get("usage") is None
            item["unpriced_calls"] += row.get("cost_usd") is None
        return {"calls": len(self.calls), "tokens": tokens, "total_tokens": sum(tokens.values()), "breakdown": breakdown,
                "unknown_usage_calls": sum(row.get("usage") is None for row in self.calls),
                "unpriced_calls": sum(row.get("cost_usd") is None for row in self.calls),
                "known_cost_usd": sum(row.get("cost_usd") or 0 for row in self.calls),
                "request_seconds": sum(row.get("duration_s") or 0 for row in self.calls),
                "by_kind": {kind: sum(r["kind"] == kind for r in self.calls) for kind in sorted({r["kind"] for r in self.calls})}}

    def check(self):
        if self.stopped:
            raise RunStopped("Task stopped")
        summary = self.summary()
        if self.limits.max_calls is not None and any(r["kind"] == "legacy_session" for r in self.calls):
            raise RunStopped("Historical request count unknown; cannot enforce a session call limit")
        if self.limits.max_calls is not None and summary["calls"] >= self.limits.max_calls:
            raise RunStopped("Model request count limit reached")
        if self.limits.max_tokens is not None:
            if any(r["status"] != "running" and r.get("usage") is None for r in self.calls):
                raise RunStopped("Token usage unknown; cannot safely continue under token budget")
            if summary["total_tokens"] >= self.limits.max_tokens:
                raise RunStopped("Token threshold reached")
        if self.max_cost is not None:
            if any(r["status"] != "running" and r.get("cost_usd") is None for r in self.calls):
                raise RunStopped("Cost unknown; cannot safely continue under cost budget")
            if summary["known_cost_usd"] >= self.max_cost:
                raise RunStopped("Cost threshold reached")

    def begin(self, model, protocol, kind):
        self.check()
        row = {"id": uuid.uuid4().hex, "model": model, "protocol": protocol, "kind": kind,
               "status": "running", "usage": None, "cost_usd": None, "duration_s": None,
               "prices_usd_per_million": vars(self.prices).copy()}
        self.calls.append(row)
        return row

    def finish(self, row, usage, status, duration):
        normalized = normalize_usage(usage, row["protocol"])
        row.update(usage=normalized, status=status, duration_s=round(duration, 6), cost_usd=self.prices.cost(normalized))


async def _terminate_tree(process):
    if os.name == "nt":
        # PID comes only from the process created by this runtime, never model input.
        import subprocess
        killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        await killer.wait()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def gather_owned(coroutines):
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_shell(command, timeout=30):
    """Cancel/timeout kills the owned process tree; output buffering is bounded."""
    positive(timeout, "shell timeout")
    options = {}
    if os.name == "nt":
        import subprocess
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    spawn = asyncio.create_task(asyncio.create_subprocess_shell(command, stdout=asyncio.subprocess.PIPE,
                                                               stderr=asyncio.subprocess.PIPE, **options))
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        process = await spawn
        await _terminate_tree(process)
        raise

    async def drain(reader):
        saved = bytearray()
        truncated = False
        while chunk := await reader.read(8192):
            available = max(0, 100_000 - len(saved))
            saved.extend(chunk[:available])
            truncated |= len(chunk) > available
        return saved.decode(errors="replace") + ("\n[output truncated]" if truncated else "")

    out, err = asyncio.create_task(drain(process.stdout)), asyncio.create_task(drain(process.stderr))
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr, _ = await asyncio.gather(out, err, process.wait())
        if process.returncode:
            return f"Command failed (exit code {process.returncode})\n{stdout}\nStderr: {stderr}"
        return stdout or stderr or "(no output)"
    except (asyncio.CancelledError, TimeoutError):
        await _terminate_tree(process)
        raise
    finally:
        for task in (out, err):
            if not task.done():
                task.cancel()
        await asyncio.gather(out, err, return_exceptions=True)


async def console_input(prompt=""):
    """Keep the event loop alive at the Windows console, including confirmations."""
    if os.name == "nt" and sys.stdin.isatty():
        import msvcrt
        print(prompt, end="", flush=True)
        chars = []
        while True:
            if not msvcrt.kbhit():
                await asyncio.sleep(0.03)
                continue
            char = msvcrt.getwch()
            if char in ("\x00", "\xe0"):
                msvcrt.getwch()
            elif char == "\x03":
                signal.raise_signal(signal.SIGINT)
            elif char == "\x1a":
                raise EOFError
            elif char in ("\r", "\n"):
                print()
                return "".join(chars)
            elif char == "\b":
                if chars:
                    chars.pop()
                    print("\b \b", end="", flush=True)
            else:
                chars.append(char)
                print(char, end="", flush=True)
    if os.name != "nt":
        print(prompt, end="", flush=True)
        loop = asyncio.get_running_loop()
        result = loop.create_future()
        def ready():
            if not result.done():
                line = sys.stdin.readline()
                if line:
                    result.set_result(line.rstrip("\n"))
                else:
                    result.set_exception(EOFError())
        try:
            loop.add_reader(sys.stdin.fileno(), ready)
        except (NotImplementedError, PermissionError):
            return input()
        try:
            return await result
        finally:
            loop.remove_reader(sys.stdin.fileno())
    # Redirected Windows stdin (not the supported interactive console).
    return await asyncio.to_thread(input, prompt)
