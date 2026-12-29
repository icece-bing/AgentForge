"""Project-local Skill candidates, evidence gates and atomic release pointers.

Local integrity checks are not signatures or an OS sandbox. Dedicated Skill
tools only stage candidates; publication is an operator CLI operation.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from .frontmatter import parse_frontmatter
from .session import _atomic_json, canonical_project
from .tool_policy import parse_allowed_tools


class ReleaseError(ValueError):
    pass


def release_root() -> Path:
    return Path.cwd() / ".bear" / "skill-evolution" / "releases"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _sha(raw: bytes):
    return hashlib.sha256(raw).hexdigest()


def _id(value: str):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ReleaseError("Invalid candidate/revision ID")
    return value


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"Invalid release metadata: {path.name}") from exc


def _state():
    path = release_root() / "registry.json"
    if not path.exists():
        return {"schema_version": 1, "project": canonical_project(), "skills": {}}
    state = _read(path)
    if state.get("schema_version") != 1 or state.get("project") != canonical_project() or not isinstance(state.get("skills"), dict):
        raise ReleaseError("Release registry version/project mismatch")
    return state


@contextmanager
def _locked():
    root = release_root()
    root.mkdir(parents=True, exist_ok=True)
    # OS lock is released when a process exits, even after a crash. The persistent
    # lock file is not interpreted as evidence of a live process.
    with (root / ".lock").open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ReleaseError("Another Skill release operation is running; retry after it finishes") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _content(path: Path) -> dict:
    raw = path.read_bytes()
    parsed = parse_frontmatter(raw.decode("utf-8-sig"))
    return {"raw": raw, "sha256": _sha(raw), "parsed": parsed, "file": path,
            "resource_dir": str(path.parent)}


def _revision(revision_id: str, name: str) -> dict:
    directory = release_root() / "revisions" / _id(revision_id)
    meta = _read(directory / "revision.json")
    content = _content(directory / "SKILL.md")
    if meta.get("skill") != name or meta.get("sha256") != content["sha256"]:
        raise ReleaseError("Published Skill snapshot was modified; refusing to load it")
    content["resource_dir"] = meta["resource_dir"]
    content["candidate_id"] = meta.get("candidate_id")
    content["scope"] = meta.get("scope")
    return content


def _current(name: str, state: dict | None = None) -> dict | None:
    state = state if state is not None else _state()
    if name in state["skills"]:
        revision = state["skills"][name]["active"]
        return _revision(revision, name) if revision else None
    # Match legacy discovery precedence. Managed releases override only in this project.
    from .skill_evolution import _find_skill_file_by_name
    for root in (Path.home() / ".bear" / "skills", Path.cwd() / ".bear" / "skills"):
        path = _find_skill_file_by_name(root, name)
        if path:
            return _content(path)
    return None


def active_file(name: str) -> tuple[bool, Path | None]:
    state = _state()
    if name not in state["skills"]:
        return False, None
    current = _current(name, state)
    return True, current["file"] if current else None


def active_overrides() -> tuple[str, dict]:
    state = _state()
    overrides = {}
    for name, item in state["skills"].items():
        current = _current(name, state)
        overrides[name] = ({"file": current["file"], "resource_dir": current["resource_dir"]} if current else None)
    return _sha(json.dumps(state, sort_keys=True).encode()), overrides


def _candidate(candidate_id: str) -> tuple[Path, dict]:
    directory = release_root() / "candidates" / _id(candidate_id)
    meta = _read(directory / "candidate.json")
    current = _content(directory / "SKILL.md")
    if meta.get("project") != canonical_project() or meta.get("candidate_id") != candidate_id or current["sha256"] != meta.get("sha256"):
        raise ReleaseError("Candidate changed after staging or belongs to another project; stage a new candidate")
    if meta.get("base_sha256"):
        if _sha((directory / "baseline.SKILL.md").read_bytes()) != meta["base_sha256"]:
            raise ReleaseError("Candidate's frozen baseline was modified")
    return directory, meta


def _validate_skill(raw: bytes, name: str | None = None):
    parsed = parse_frontmatter(raw.decode("utf-8-sig"))
    meta = parsed.meta
    if not meta.get("name", "").strip() or not meta.get("description", "").strip() or not parsed.body.strip():
        raise ReleaseError("Skill requires name, description and nonempty instructions")
    if name and meta["name"] != name:
        raise ReleaseError("Skill identity changed")
    if meta.get("context", "inline") not in {"inline", "fork"}:
        raise ReleaseError("Invalid Skill context")
    parse_allowed_tools(meta.get("allowed-tools"))
    return parsed


def stage_content(raw: bytes, *, actor="manual", evidence="", require_new=False, expected_base: str | None = None) -> dict:
    parsed = _validate_skill(raw)
    name = parsed.meta["name"]
    with _locked():
        current = _current(name)
        base_sha = current["sha256"] if current else None
        if require_new and current:
            raise ReleaseError("Skill already exists; create an evolution candidate instead")
        if expected_base is not None and base_sha != expected_base:
            raise ReleaseError("Active Skill changed while preparing the candidate")
        if base_sha == _sha(raw):
            raise ReleaseError("Candidate is identical to the active Skill")
        candidate_id = uuid.uuid4().hex
        directory = release_root() / "candidates" / candidate_id
        directory.mkdir(parents=True, exist_ok=False)
        (directory / "SKILL.md").write_bytes(raw)
        if current:
            (directory / "baseline.SKILL.md").write_bytes(current["raw"])
        meta = {"candidate_id": candidate_id, "project": canonical_project(), "skill": name,
                "sha256": _sha(raw), "base_sha256": base_sha, "created_at": _now(), "actor": actor,
                "evidence": evidence, "resource_dir": current["resource_dir"] if current else str(directory),
                "version": parsed.meta.get("version", "0.1.0")}
        _atomic_json(directory / "candidate.json", meta)
    return {"ok": True, "status": "pending_validation", "activated": False, **meta,
            "file": str(directory / "SKILL.md"), "baseline_file": str(directory / "baseline.SKILL.md") if current else None}


EVIDENCE_FILES = ("dataset.json", "variants.json", "manifest.json", "outputs.jsonl", "report.json")


def _verify_evidence(directory: Path, candidate_dir: Path, candidate: dict) -> dict:
    from . import skill_benchmark as bench
    frozen = bench.load_dataset(directory / "dataset.json")
    manifest, report, variants = (_read(directory / name) for name in ("manifest.json", "report.json", "variants.json"))
    if manifest.get("status") != "complete" or report.get("status") != "complete":
        raise ReleaseError("Evaluation is incomplete")
    if manifest.get("project") != canonical_project() or manifest.get("runner_version") != 1:
        raise ReleaseError("Evaluation lacks current project/runner provenance; rerun the benchmark")
    for key in ("run_id", "dataset_id", "split", "repeats", "order_seed", "planned_calls", "settings", "base_system", "base_system_sha256"):
        if manifest.get(key) != report.get(key):
            raise ReleaseError("Report and run manifest disagree")
    if manifest.get("holdout_id", manifest.get("dataset_id")) != bench.exposure_key(frozen) or manifest.get("holdout_id") != report.get("holdout_id"):
        raise ReleaseError("Holdout suite identity mismatch")
    if manifest.get("dataset_id") != frozen["dataset_id"] or manifest.get("split") != "test" or report.get("test_reused") is not False:
        raise ReleaseError("Publication requires a fresh held-out test run")
    if manifest.get("base_system") != bench.BASE_SYSTEM or manifest.get("base_system_sha256") != bench.digest(bench.BASE_SYSTEM):
        raise ReleaseError("Benchmark system instructions changed")
    settings = manifest.get("settings", {})
    if settings.get("execution_mode") or settings.get("tools_enabled") is not False or settings.get("temperature") != 0:
        raise ReleaseError("Use the standard text benchmark adapter, not a test fixture or custom execution mode")
    if not isinstance(settings.get("model"), str) or not settings["model"]:
        raise ReleaseError("Evaluation model is missing")
    if any(k["kind"]=="review_findings_v2" for c in frozen["dataset"]["cases"] for k in c["checks"]):
        from agentforge.review_v2 import validate_output_settings
        validate_output_settings(settings)
    expected_variants = {"no_skill", "candidate"} | ({"baseline"} if candidate["base_sha256"] else set())
    if set(variants) != expected_variants:
        raise ReleaseError("Evaluation must compare no Skill and, for updates, the frozen active baseline")
    for name, filename in (("candidate", "SKILL.md"), ("baseline", "baseline.SKILL.md")):
        if name not in expected_variants:
            continue
        expected = bench.skill_snapshot(candidate_dir / filename)
        actual = variants[name]
        if any(actual.get(key) != expected[key] for key in ("instructions", "sha256", "file_sha256")):
            raise ReleaseError(f"Evaluation used a different {name} Skill file")
    if variants["no_skill"].get("instructions") != "" or variants["no_skill"].get("sha256") != bench.digest(""):
        raise ReleaseError("Invalid no-Skill control")
    exposures = [json.loads(line) for line in (directory / "holdout-exposure.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    if not exposures or exposures[0].get("run_id") != manifest["run_id"] or exposures[0].get("candidate_sha256") != variants["candidate"]["sha256"]:
        raise ReleaseError("Test exposure registry does not identify this run as the first exposure")
    # Current benchmark only validates injected inline instructions. Do not let a
    # good text score authorize new tool grants or untested fork behavior.
    parsed = _validate_skill((candidate_dir / "SKILL.md").read_bytes(), candidate["skill"])
    if parsed.meta.get("context", "inline") != "inline":
        raise ReleaseError("Fork Skill publication needs a tool-execution evaluator; current gate supports inline Skills")
    if candidate["base_sha256"]:
        base = parse_frontmatter((candidate_dir / "baseline.SKILL.md").read_text(encoding="utf-8-sig"))
        if base.meta.get("context", "inline") != "inline":
            raise ReleaseError("Changing fork execution mode is outside the text benchmark gate")
        if parse_allowed_tools(parsed.meta.get("allowed-tools")) != parse_allowed_tools(base.meta.get("allowed-tools")):
            raise ReleaseError("Tool grant changes require separate validation")
    elif parse_allowed_tools(parsed.meta.get("allowed-tools")) not in (None, []):
        raise ReleaseError("New tool grants are outside the text benchmark gate")
    cases = [c for c in frozen["dataset"]["cases"] if c["split"] == "test"]
    repeats = manifest.get("repeats")
    if type(repeats) is not int or not 3 <= repeats <= 20 or type(manifest.get("order_seed")) is not int:
        raise ReleaseError("Invalid evaluation repetition/configuration")
    expected_keys = {(c["id"], repeat, name) for c in cases for repeat in range(repeats) for name in variants}
    rows = [json.loads(line) for line in (directory / "outputs.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    actual_keys = [(r.get("case_id"), r.get("repeat"), r.get("variant")) for r in rows]
    if len(rows) != len(expected_keys) or set(actual_keys) != expected_keys or manifest["planned_calls"] != len(rows):
        raise ReleaseError("Evaluation rows are missing, duplicated or unexpected")
    case_map = {c["id"]: c for c in cases}
    for row in rows:
        case = case_map[row["case_id"]]
        if (row.get("status") != "ok" or row.get("error") or row.get("group") != case["group"]
                or not isinstance(row.get("response"), str) or not row["response"].strip()
                or row.get("finish_reason") in {"length", "max_tokens", "tool_calls", "tool_use"}):
            raise ReleaseError("Evaluation contains failed or invalid generations")
        if bench.grade(row["response"], case["checks"]) != row.get("grade"):
            raise ReleaseError("Stored grades disagree with independently recomputed checks")
    checked = bench.summarize(rows, cases, variants, split="test", repeats=repeats, test_reused=False, seed=manifest["order_seed"])
    if any(checked[key] != report.get(key) for key in ("metrics", "comparisons")):
        raise ReleaseError("Report metrics differ from recomputed results")
    if not checked["comparisons"] or any(v["verdict"] != "improved_on_this_benchmark" or v["hard_regressions"] for v in checked["comparisons"].values()):
        raise ReleaseError("Candidate did not pass the held-out improvement gate against every required control")
    result = {"run_id": manifest["run_id"], "dataset_id": frozen["dataset_id"], "settings": settings,
              "comparisons": checked["comparisons"]}
    if candidate["skill"] == "python-change-review":
        from agentforge.review import text_scope
        result["scope"] = text_scope(settings)
        if result["scope"]["dataset_id"] != frozen["dataset_id"]:
            raise ReleaseError("Review evidence does not match the current text contract")
    return result


def _check_base(candidate, state=None):
    current = _current(candidate["skill"], state)
    if (current["sha256"] if current else None) != candidate["base_sha256"]:
        raise ReleaseError("Active baseline changed; stage and evaluate a new candidate")
    return current


def validate_candidate(candidate_id: str, run_dir: Path) -> dict:
    with _locked():
        directory, candidate = _candidate(candidate_id)
        try:
            _check_base(candidate)
            # Copy a complete evidence snapshot first, then validate that copy.
            evidence_id = uuid.uuid4().hex
            evidence = directory / "evidence" / evidence_id
            evidence.mkdir(parents=True)
            for name in EVIDENCE_FILES:
                (evidence / name).write_bytes((run_dir / name).read_bytes())
            manifest = _read(evidence / "manifest.json")
            dataset_id = manifest.get("dataset_id", "")
            if not re.fullmatch(r"[a-f0-9]{64}", dataset_id):
                raise ReleaseError("Invalid evaluation dataset ID")
            exposure_id = manifest.get("holdout_id", dataset_id)
            if not isinstance(exposure_id, str) or not re.fullmatch(r"[a-f0-9]{64}", exposure_id):
                raise ReleaseError("Invalid holdout identity")
            ledger = run_dir.parent.parent / "holdouts" / f"{exposure_id}.jsonl"
            (evidence / "holdout-exposure.jsonl").write_bytes(ledger.read_bytes())
            checked = _verify_evidence(evidence, directory, candidate)
            receipt = {"status": "validated", "candidate_id": candidate_id, "sha256": candidate["sha256"],
                       "validated_at": _now(), "evidence_id": evidence_id, **checked,
                       "artifact_hashes": {name: _sha((evidence / name).read_bytes()) for name in (*EVIDENCE_FILES, "holdout-exposure.jsonl")}}
        except (ValueError, OSError, KeyError, TypeError) as exc:
            receipt = {"status": "rejected", "candidate_id": candidate_id, "validated_at": _now(), "reason": str(exc)}
        _atomic_json(directory / "validation.json", receipt)
        return {"ok": receipt["status"] == "validated", **receipt}


def _save_revision(raw: bytes, name: str, resource_dir: str, *, candidate_id=None, scope=None) -> str:
    revision_id = uuid.uuid4().hex
    directory = release_root() / "revisions" / revision_id
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_bytes(raw)
    _atomic_json(directory / "revision.json", {"skill": name, "sha256": _sha(raw), "resource_dir": resource_dir,
                                                "candidate_id": candidate_id, "scope": scope, "created_at": _now()})
    return revision_id


def publish_candidate(candidate_id: str) -> dict:
    with _locked():
        directory, candidate = _candidate(candidate_id)
        receipt = _read(directory / "validation.json")
        if (receipt.get("status") != "validated" or receipt.get("sha256") != candidate["sha256"]
                or receipt.get("candidate_id") != candidate_id):
            raise ReleaseError("Candidate needs a successful validation receipt before publication")
        evidence = directory / "evidence" / _id(receipt["evidence_id"])
        for name in (*EVIDENCE_FILES, "holdout-exposure.jsonl"):
            if _sha((evidence / name).read_bytes()) != receipt.get("artifact_hashes", {}).get(name):
                raise ReleaseError("Validated evidence changed; publication refused")
        checked = _verify_evidence(evidence, directory, candidate)
        if "scope" in checked and any(receipt.get(k) != checked[k] for k in ("scope", "settings", "run_id", "dataset_id")):
            raise ReleaseError("Review execution scope differs from the validated evidence; revalidate")
        state = _state()
        current = _check_base(candidate, state)
        name = candidate["skill"]
        entry = state["skills"].get(name, {"active": None, "history": []})
        before = entry["active"]
        if name not in state["skills"] and current:
            before = _save_revision(current["raw"], name, current["resource_dir"])
        revision = _save_revision((directory / "SKILL.md").read_bytes(), name, candidate["resource_dir"],
                                  candidate_id=candidate_id, scope=checked.get("scope"))
        event = {"operation": "publish", "time": _now(), "from": before, "to": revision,
                 "candidate_id": candidate_id, "run_id": checked["run_id"], "dataset_id": checked["dataset_id"]}
        if "scope" in checked:
            event["scope"] = checked["scope"]
        entry["history"].append(event)
        entry["active"] = revision
        state["skills"][name] = entry
        # The only activation commit point; a failure leaves the old selection intact.
        _atomic_json(release_root() / "registry.json", state)
        return {"ok": True, "skill": name, "revision_id": revision, "status": "published", "previous_revision": before}


def rollback_skill(name: str, *, to_revision: str | None = None) -> dict:
    with _locked():
        state = _state()
        entry = state["skills"].get(name)
        if not entry or not entry["history"]:
            raise ReleaseError("No managed release history for this Skill")
        current_id = entry["active"]
        target = to_revision if to_revision is not None else entry["history"][-1]["from"]
        known = {e[key] for e in entry["history"] for key in ("from", "to")}
        if target not in known or target == current_id:
            raise ReleaseError("Rollback target is not a different recorded version of this Skill")
        if target is not None:
            _revision(_id(target), name)
        entry["active"] = target
        entry["history"].append({"operation": "rollback", "time": _now(), "from": current_id, "to": target})
        _atomic_json(release_root() / "registry.json", state)
        return {"ok": True, "skill": name, "status": "rolled_back" if target else "deactivated", "revision_id": target}


def list_candidates() -> list[dict]:
    state = _state()
    published = {e.get("candidate_id") for item in state["skills"].values() for e in item["history"] if e["operation"] == "publish"}
    active = {e.get("candidate_id") for item in state["skills"].values() for e in item["history"]
              if e["operation"] == "publish" and e["to"] == item["active"]}
    output = []
    for path in sorted((release_root() / "candidates").glob("*/candidate.json")):
        directory, candidate = _candidate(path.parent.name)
        validation = _read(directory / "validation.json") if (directory / "validation.json").exists() else {}
        output.append({"candidate_id": candidate["candidate_id"], "skill": candidate["skill"],
                       "active": candidate["candidate_id"] in active,
                       "status": "published" if candidate["candidate_id"] in published else validation.get("status", "pending_validation"),
                       "file": str(directory / "SKILL.md"), "baseline_file": str(directory / "baseline.SKILL.md") if candidate["base_sha256"] else None})
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description="Project Skill candidates, validated publication and rollback (no model calls).")
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage")
    stage.add_argument("file", type=Path)
    commands.add_parser("list")
    validate = commands.add_parser("validate")
    validate.add_argument("candidate_id")
    validate.add_argument("--run", required=True, type=Path)
    publish = commands.add_parser("publish")
    publish.add_argument("candidate_id")
    history = commands.add_parser("history")
    history.add_argument("skill")
    rollback = commands.add_parser("rollback")
    rollback.add_argument("skill")
    rollback.add_argument("--to", dest="revision")
    args = parser.parse_args(argv)
    try:
        if args.command == "stage": result = stage_content(args.file.read_bytes())
        elif args.command == "list": result = list_candidates()
        elif args.command == "validate": result = validate_candidate(args.candidate_id, args.run.resolve())
        elif args.command == "publish": result = publish_candidate(args.candidate_id)
        elif args.command == "history": result = _state()["skills"].get(args.skill, {"active": None, "history": []})
        else: result = rollback_skill(args.skill, to_revision=args.revision)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if isinstance(result, dict) and result.get("ok") is False:
            raise SystemExit(1)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, f"Skill release stopped: {exc}\n")


if __name__ == "__main__":
    main()
