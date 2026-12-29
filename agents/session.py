
"""Project-scoped, versioned session snapshots. Never execute tools on load."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import warnings

SESSION_DIR = Path.home() / ".bear-code" / "sessions"
SCHEMA_VERSION = 2
UNKNOWN_TOOL_RESULT = (
    "Session interrupted: no durable result was recorded for this tool call. "
    "Its execution status is UNKNOWN; it may already have changed files or external state. "
    "It was NOT replayed on resume. Inspect current state before deciding any next action."
)


class SessionError(ValueError):
    """A snapshot cannot safely be used in the current runtime."""


def canonical_project(project: str | Path | None = None) -> str:
    return os.path.normcase(str(Path(project or Path.cwd()).expanduser().resolve()))


def _valid_id(session_id: str) -> None:
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", session_id):
        raise SessionError("Invalid session ID; use an ID from --list-sessions.")


def _store_dir(project: str | Path | None = None) -> Path:
    key = hashlib.sha256(canonical_project(project).encode("utf-8")).hexdigest()[:24]
    return SESSION_DIR / "projects" / key


def get_project_session_dir() -> Path:
    directory = Path.cwd() / ".bear" / "sessions"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _atomic_json(path: Path, data: dict) -> None:
    # Serialize first; invalid data cannot truncate the previous good snapshot.
    text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.stem}-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def validate_session(data: dict, *, project: str | Path | None = None,
                     session_id: str | None = None) -> dict:
    if not isinstance(data, dict):
        raise SessionError("Session snapshot must be an object.")
    version = data.get("schemaVersion", 1)
    if type(version) is not int or version not in (1, SCHEMA_VERSION):
        raise SessionError(f"Unsupported session schema version: {version!r}.")
    meta = data.get("metadata")
    if not isinstance(meta, dict):
        raise SessionError("Session metadata is missing.")
    _valid_id(meta.get("id"))
    if session_id is not None and meta["id"] != session_id:
        raise SessionError("Session filename and metadata ID do not match.")
    cwd = meta.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise SessionError("Session has no reliable project path; automatic recovery is unsafe.")
    if canonical_project(cwd) != canonical_project(project):
        raise SessionError("Session belongs to another project. Select the correct --project directory.")
    if not isinstance(meta.get("startTime"), str):
        raise SessionError("Session start time is missing.")
    active = [protocol for protocol, key in (("openai", "openaiMessages"), ("anthropic", "anthropicMessages"))
              if isinstance(data.get(key), list)]
    if len(active) != 1:
        raise SessionError("Session must contain history for exactly one model protocol.")
    protocol = meta.get("protocol", active[0])
    if protocol != active[0]:
        raise SessionError("Session protocol does not match its message history.")
    repair_messages(data["openaiMessages" if protocol == "openai" else "anthropicMessages"], protocol)
    folded = data.get("foldedSessionMemories", [])
    if not isinstance(folded, list) or any(not isinstance(x, dict) for x in folded):
        raise SessionError("Invalid folded session memory.")
    state = data.get("runtime", {})
    if not isinstance(state, dict):
        raise SessionError("Invalid runtime state.")
    for key in ("totalInputTokens", "totalOutputTokens", "currentTurns", "lastInputTokenCount",
                "foldCount", "toolErrorStreak", "sameToolRepeatCount", "sessionMemoryBytes"):
        value = state.get(key, 0)
        if type(value) is not int or value < 0:
            raise SessionError(f"Invalid runtime counter: {key}.")
    value = state.get("foldLastTime", 0)
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise SessionError("Invalid fold timestamp.")
    for key in ("lastToolName", "permissionMode"):
        if key in state and not isinstance(state[key], str):
            raise SessionError(f"Invalid runtime field: {key}.")
    for key in ("planFilePath", "prePlanMode"):
        if state.get(key) is not None and not isinstance(state[key], str):
            raise SessionError(f"Invalid runtime field: {key}.")
    pending = state.get("pendingSkillExtractionWindow")
    if pending is not None and not isinstance(pending, dict):
        raise SessionError("Invalid pending skill extraction state.")
    surfaced = state.get("alreadySurfacedMemories", [])
    if not isinstance(surfaced, list) or any(not isinstance(x, str) for x in surfaced):
        raise SessionError("Invalid surfaced memory state.")
    if "runControl" in state:
        from .run_control import UsageLedger
        try:
            UsageLedger.validate(state["runControl"])
        except ValueError as exc:
            raise SessionError(str(exc)) from exc
    result = deepcopy(data)
    result["metadata"]["protocol"] = protocol
    return result


def repair_messages(messages: list[dict], protocol: str) -> tuple[list[dict], int]:
    """Fill missing results with UNKNOWN, never retry a side effect."""
    output, pending, repaired = [], {}, 0

    def flush():
        nonlocal repaired
        if not pending:
            return
        if protocol == "openai":
            output.extend({"role": "tool", "tool_call_id": key, "content": UNKNOWN_TOOL_RESULT} for key in pending)
        else:
            blocks = [{"type": "tool_result", "tool_use_id": key, "content": UNKNOWN_TOOL_RESULT, "is_error": True}
                      for key in pending]
            if output and output[-1].get("role") == "user" and isinstance(output[-1].get("content"), list) and any(
                b.get("type") == "tool_result" for b in output[-1]["content"]
            ):
                output[-1]["content"].extend(blocks)
            else:
                output.append({"role": "user", "content": blocks})
        repaired += len(pending)
        pending.clear()

    for raw in messages:
        if not isinstance(raw, dict) or raw.get("role") not in ("system", "user", "assistant", "tool"):
            raise SessionError("Invalid message in session history.")
        msg = deepcopy(raw)
        if protocol == "openai":
            if msg["role"] == "tool":
                key = msg.get("tool_call_id")
                if not isinstance(key, str) or key not in pending:
                    raise SessionError("Orphan or duplicate tool result in session history.")
                pending.pop(key)
                output.append(msg)
                continue
            flush()
            calls = msg.get("tool_calls") or []
            if not isinstance(calls, list) or (calls and msg["role"] != "assistant"):
                raise SessionError("Invalid tool calls in session history.")
            for call in calls:
                key = call.get("id") if isinstance(call, dict) else None
                if not isinstance(key, str) or not key or key in pending:
                    raise SessionError("Invalid or duplicate tool call ID.")
                pending[key] = True
        else:
            content = msg.get("content")
            if msg["role"] not in ("user", "assistant") or not isinstance(content, (str, list)):
                raise SessionError("Invalid Anthropic message.")
            blocks = content if isinstance(content, list) else []
            if any(not isinstance(b, dict) for b in blocks):
                raise SessionError("Invalid Anthropic content block.")
            uses = [b for b in blocks if b.get("type") == "tool_use"]
            results = [b for b in blocks if b.get("type") == "tool_result"]
            if msg["role"] == "user" and content == [] and pending:
                flush()
                continue
            if uses and not results:
                msg["role"] = "assistant"
            if results:
                if msg["role"] != "user" or uses:
                    raise SessionError("Invalid Anthropic tool results.")
                for block in results:
                    key = block.get("tool_use_id")
                    if not isinstance(key, str) or key not in pending:
                        raise SessionError("Orphan or duplicate tool result in session history.")
                    pending.pop(key)
                output.append(msg)
                flush()
                continue
            flush()
            for block in uses:
                key = block.get("id")
                if not isinstance(key, str) or not key or key in pending:
                    raise SessionError("Invalid or duplicate tool call ID.")
                pending[key] = True
        output.append(msg)
    flush()
    return output, repaired


def save_session(session_id: str, data: dict[str, Any]) -> dict:
    snapshot = validate_session(data, session_id=session_id)
    snapshot["schemaVersion"] = SCHEMA_VERSION
    snapshot["metadata"]["cwd"] = canonical_project()
    snapshot["metadata"]["updatedTime"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    _atomic_json(_store_dir() / f"{session_id}.json", snapshot)
    return snapshot


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SessionError(f"Cannot read session {path.name}: {type(exc).__name__}.") from exc


def load_session(session_id: str) -> dict[str, Any] | None:
    _valid_id(session_id)
    for path in (_store_dir() / f"{session_id}.json", SESSION_DIR / f"{session_id}.json"):
        if path.exists():
            return validate_session(_read(path), session_id=session_id)
    return None


def list_sessions() -> list[dict[str, Any]]:
    results = {}
    paths = list(_store_dir().glob("*.json"))
    new_ids = {path.stem for path in paths}
    paths += [path for path in SESSION_DIR.glob("*.json") if path.stem not in new_ids]
    for path in paths:
        try:
            data = _read(path)
            cwd = data.get("metadata", {}).get("cwd") if isinstance(data, dict) else None
            if isinstance(cwd, str) and canonical_project(cwd) != canonical_project():
                continue
            data = validate_session(data, session_id=path.stem)
            results[path.stem] = data["metadata"]
        except (SessionError, OSError, TypeError, AttributeError) as exc:
            warnings.warn(f"Skipping unavailable session {path.name}: {exc}", RuntimeWarning)

    def updated(meta):
        try:
            value = datetime.fromisoformat(meta.get("updatedTime") or meta["startTime"])
            return value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp()
        except (ValueError, TypeError):
            return 0
    return sorted(results.values(), key=lambda meta: (updated(meta), meta["id"]), reverse=True)


def get_latest_session_id() -> str | None:
    sessions = list_sessions()
    return sessions[0]["id"] if sessions else None


def save_folded_session_memory(session_id: str, record: dict[str, Any]) -> None:
    _valid_id(session_id)
    directory = get_project_session_dir()
    line = json.dumps(record, ensure_ascii=False, allow_nan=False)
    with (directory / f"{session_id}.folded-memory.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    _atomic_json(directory / f"{session_id}.folded-memory.latest.json", record)
