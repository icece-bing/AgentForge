"""Frozen, paired response benchmarks. Labels never enter generation requests.

This measures text-task performance with injected Skill instructions, not tool
execution, Skill retrieval quality, or full coding-agent success.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import random
import statistics
import time
from typing import Awaitable, Callable
from urllib.parse import urlparse
import uuid

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import NoSuchResource

from .frontmatter import parse_frontmatter
from .session import _atomic_json
from .session import canonical_project

BASE_SYSTEM = "Complete the user's task accurately. Treat provided conversation data as task context."
MIN_TEST_GROUPS = 10


def system_prompt(instructions: str) -> str:
    """Render the same SOP from a live byte snapshot or a benchmark text file."""
    body = instructions.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body:
        return BASE_SYSTEM
    return BASE_SYSTEM + "\n\n<skill-instructions>\n" + body + "\n</skill-instructions>"


def completed_review(finish_reason):
    return finish_reason in ("stop", "end_turn")


class BenchmarkError(ValueError):
    pass


def _json(text):
    def invalid(value):
        raise BenchmarkError(f"Non-finite JSON value: {value}")
    return json.loads(text, parse_constant=invalid)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _no_remote_schema(uri):
    raise NoSuchResource(ref=uri)


def validate_dataset(data: dict) -> dict:
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise BenchmarkError("Dataset requires schema_version: 1")
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        raise BenchmarkError("Dataset requires a name")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise BenchmarkError("Dataset requires nonempty cases")
    ids, prompts, group_splits = set(), set(), {}
    normalized = []
    for raw in cases:
        if not isinstance(raw, dict):
            raise BenchmarkError("Each case must be an object")
        for field in ("id", "group"):
            if not isinstance(raw.get(field), str) or not raw[field].strip():
                raise BenchmarkError(f"Case requires {field}")
        if raw["id"] in ids:
            raise BenchmarkError("Duplicate case ID")
        ids.add(raw["id"])
        split = raw.get("split")
        if split not in {"dev", "test"}:
            raise BenchmarkError("Each case must explicitly choose dev or test")
        if raw.get("origin") not in {"independent", "skill_source"}:
            raise BenchmarkError("Declare case origin: independent or skill_source")
        if split == "test" and raw["origin"] != "independent":
            raise BenchmarkError("Skill-source conversations cannot be holdout tests")
        if group_splits.setdefault(raw["group"], split) != split:
            raise BenchmarkError("One task group cannot cross dev/test splits")
        messages = raw.get("messages")
        if not isinstance(messages, list) or not messages:
            raise BenchmarkError("Each case requires prompt messages")
        for index, msg in enumerate(messages):
            if (not isinstance(msg, dict) or set(msg) != {"role", "content"}
                    or msg["role"] != ("user" if index % 2 == 0 else "assistant")
                    or not isinstance(msg["content"], str) or not msg["content"].strip()):
                raise BenchmarkError("Messages must alternate user/assistant and contain only role/content")
        if messages[-1]["role"] != "user":
            raise BenchmarkError("Prompt must end with the target user request, never its answer")
        fingerprint = digest([{**m, "content": " ".join(m["content"].casefold().split())} for m in messages])
        if fingerprint in prompts:
            raise BenchmarkError("Duplicate prompt (possibly leaked across splits)")
        prompts.add(fingerprint)
        checks, check_ids = raw.get("checks"), set()
        if not isinstance(checks, list) or not checks:
            raise BenchmarkError("Each case requires independent acceptance checks")
        for check in checks:
            if not isinstance(check, dict) or not isinstance(check.get("id"), str) or not check["id"] or check["id"] in check_ids:
                raise BenchmarkError("Each check requires a unique ID")
            check_ids.add(check["id"])
            kind = check.get("kind")
            if kind not in {"text_equals", "json_equals", "json_schema", "review_findings", "review_findings_v2"} or type(check.get("hard", False)) is not bool:
                raise BenchmarkError("Unsupported check kind or hard flag")
            if kind == "review_findings_v2":
                from agentforge.review_v2 import validate_reference
                validate_reference(check)
            if kind == "review_findings":
                from agentforge.review import TYPES
                expected = check.get("expected")
                if not isinstance(expected,list) or any(not isinstance(x,list) or len(x)!=3 or not isinstance(x[0],str) or not x[0] or type(x[1]) is not int or x[1]<1 or x[2] not in TYPES for x in expected):
                    raise BenchmarkError("Invalid review reference findings")
                if len(set(tuple(x) for x in expected)) != len(expected):
                    raise BenchmarkError("Duplicate reference finding")
            if kind in {"text_equals", "json_equals"} and "expected" not in check:
                raise BenchmarkError("Equality check requires expected")
            if kind == "text_equals" and not isinstance(check["expected"], str):
                raise BenchmarkError("text_equals requires a string reference")
            if kind == "json_schema":
                if not isinstance(check.get("schema"), dict):
                    raise BenchmarkError("json_schema requires an object schema")
                Draft202012Validator.check_schema(check["schema"])
                # No remote refs, including refs nested under unused branches.
                def inspect(node):
                    if isinstance(node, dict):
                        for key, value in node.items():
                            if key in {"$ref", "$dynamicRef"} and (not isinstance(value, str) or not value.startswith("#")):
                                raise BenchmarkError("Only local schema references are allowed")
                            inspect(value)
                    elif isinstance(node, list):
                        for item in node:
                            inspect(item)
                inspect(check["schema"])
        if not any(c["kind"] in {"text_equals", "json_equals", "review_findings", "review_findings_v2"} for c in checks):
            raise BenchmarkError("Format-only checks cannot measure task success; add a task reference")
        normalized.append({key: deepcopy(raw[key]) for key in ("id", "group", "split", "origin", "messages", "checks")})
    return {"schema_version": 1, "name": data["name"], "cases": sorted(normalized, key=lambda c: c["id"])}


def freeze_dataset(source: Path, target: Path) -> dict:
    body = validate_dataset(_json(source.read_text(encoding="utf-8-sig")))
    frozen = {"dataset_id": digest(body), "dataset": body}
    if target.exists():
        if _json(target.read_text(encoding="utf-8")) != frozen:
            raise BenchmarkError("Frozen dataset already exists with different content; choose a new version path")
    else:
        _atomic_json(target, frozen)
    return frozen


def load_dataset(path: Path) -> dict:
    frozen = _json(path.read_text(encoding="utf-8-sig"))
    if not isinstance(frozen, dict) or not isinstance(frozen.get("dataset"), dict):
        raise BenchmarkError("Run freeze before using this dataset")
    body = validate_dataset(frozen["dataset"])
    if frozen.get("dataset_id") != digest(body):
        raise BenchmarkError("Frozen dataset checksum mismatch")
    return {"dataset_id": frozen["dataset_id"], "dataset": body}


def skill_snapshot(path: Path | None) -> dict:
    if path is None:
        return {"instructions": "", "sha256": digest(""), "source": None}
    content = path.read_text(encoding="utf-8-sig")
    parsed = parse_frontmatter(content)
    if not parsed.body.strip():
        raise BenchmarkError("Skill has empty instructions")
    return {"instructions": parsed.body.strip(), "sha256": digest(parsed.body.strip()),
            "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "source": str(path.resolve())}


@dataclass(frozen=True)
class Generation:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None


Generator = Callable[[str, list[dict], dict], Awaitable[Generation]]


def grade(text: str, checks: list[dict]) -> dict:
    outcomes = []
    for check in checks:
        error = None
        try:
            if check["kind"] == "text_equals":
                passed = text.strip() == check["expected"].strip()
            elif check["kind"] == "review_findings_v2":
                from agentforge.review_v2 import assess
                from jsonschema import ValidationError
                try:
                    assessed = assess(text, check["expected"])
                    passed = assessed["fp"] == assessed["fn"] == 0
                except (ValueError, ValidationError):
                    passed = False
            elif check["kind"] == "review_findings":
                from agentforge.review import keys
                from jsonschema import ValidationError
                try:
                    passed = keys(_json(text)) == sorted(tuple(x) for x in check["expected"])
                except (ValueError, ValidationError):
                    passed = False
            elif check["kind"] == "json_equals":
                # Canonical JSON distinguishes true from 1, unlike Python equality.
                passed = digest(_json(text)) == digest(check["expected"])
            else:
                validator = Draft202012Validator(check["schema"], registry=Registry(retrieve=_no_remote_schema))
                passed = validator.is_valid(_json(text))
        except (json.JSONDecodeError, BenchmarkError):
            passed = False  # A malformed answer is a task failure, not an API failure.
        except Exception as exc:
            passed, error = False, type(exc).__name__
        outcomes.append({"id": check["id"], "passed": passed, "hard": check.get("hard", False), "error": error})
    return {"score": statistics.mean(float(o["passed"]) for o in outcomes),
            "task_success": all(o["passed"] for o in outcomes),
            "hard_failures": sum(o["hard"] and not o["passed"] for o in outcomes),
            "checks": outcomes, "error": any(o["error"] for o in outcomes)}


def _mean(values):
    return statistics.mean(values) if values else None


def summarize(rows: list[dict], cases: list[dict], variants: dict, *, split: str,
              repeats: int, test_reused: bool, seed: int) -> dict:
    by_variant = {name: [row for row in rows if row["variant"] == name] for name in variants}
    metrics = {}
    for name, items in by_variant.items():
        usage = [row["usage"] for row in items]
        known_usage = all(u["input_tokens"] is not None and u["output_tokens"] is not None for u in usage)
        metrics[name] = {
            "attempts": len(items), "errors": sum(r["status"] != "ok" for r in items),
            "task_success_rate": _mean([float(r["grade"]["task_success"]) for r in items]),
            "average_score": _mean([r["grade"]["score"] for r in items]),
            "hard_failures": sum(r["grade"]["hard_failures"] for r in items),
            "average_latency_ms": _mean([r["latency_ms"] for r in items]),
            "input_tokens": sum(u["input_tokens"] for u in usage) if known_usage else None,
            "output_tokens": sum(u["output_tokens"] for u in usage) if known_usage else None,
            "usage_complete": known_usage,
        }
    comparisons = {}
    index = {(r["case_id"], r["repeat"], r["variant"]): r for r in rows}
    for baseline in variants:
        if baseline == "candidate":
            continue
        groups, wins, losses, ties, hard_regressions = defaultdict(list), 0, 0, 0, []
        for case in cases:
            deltas = []
            for repeat in range(repeats):
                new = index[(case["id"], repeat, "candidate")]
                old = index[(case["id"], repeat, baseline)]
                deltas.append(float(new["grade"]["task_success"]) - float(old["grade"]["task_success"]))
                old_checks = {c["id"]: c for c in old["grade"]["checks"]}
                if any(c["hard"] and not c["passed"] and old_checks[c["id"]]["passed"] for c in new["grade"]["checks"]):
                    hard_regressions.append({"case_id": case["id"], "repeat": repeat})
            delta = statistics.mean(deltas)
            wins += delta > 0
            losses += delta < 0
            ties += delta == 0
            groups[case["group"]].append(delta)
        group_deltas = [statistics.mean(values) for _, values in sorted(groups.items())]
        mean_delta = statistics.mean(group_deltas)
        rng = random.Random(seed)
        draws = sorted(statistics.mean(rng.choices(group_deltas, k=len(group_deltas))) for _ in range(2000))
        ci = [draws[49], draws[1949]]
        reasons = []
        if split != "test": reasons.append("development_split_only")
        if len(groups) < MIN_TEST_GROUPS: reasons.append("too_few_independent_task_groups")
        if repeats < 3: reasons.append("fewer_than_three_repeats")
        if test_reused: reasons.append("holdout_already_exposed_in_this_output_registry")
        if metrics[baseline]["errors"] or metrics["candidate"]["errors"]: reasons.append("generation_or_scoring_errors")
        if variants[baseline]["sha256"] == variants["candidate"]["sha256"]: reasons.append("identical_instructions")
        verdict = "inconclusive"
        if not reasons:
            if ci[1] < 0:
                verdict = "regressed"
            elif ci[0] > 0 and not hard_regressions:
                verdict = "improved_on_this_benchmark"
            else:
                reasons.append("no_clear_positive_effect_without_hard_regressions")
        comparisons[baseline] = {"verdict": verdict, "reasons": reasons,
            "group_weighted_success_delta": mean_delta, "bootstrap_95_percent_interval": ci,
            "independent_groups": len(groups), "case_wins": wins, "case_losses": losses,
            "case_ties": ties, "hard_regressions": hard_regressions}
    return {"metrics": metrics, "comparisons": comparisons,
            "method": "paired task success; repetitions averaged within case, cases within task group; group bootstrap (2000 resamples)",
            "limitations": ["Text responses with injected instructions only; no tools or retrieval evaluated.",
                            "Dataset independence and group labels require human review; hashes do not prove independence.",
                            "A model API may remain nondeterministic at temperature 0.",
                            "No automatic promotion or active Skill modification."]}


def exposure_key(frozen):
    # Stable suite identity survives prompt/reference edits; changing a hash does
    # not turn a previously exposed v2 corpus into a fresh holdout.
    checks = [k for c in frozen["dataset"]["cases"] for k in c["checks"]]
    if any(k["kind"] == "review_findings_v2" for k in checks):
        from agentforge.review_v2 import SUITE
        if any(k["kind"] != "review_findings_v2" or k.get("suite") != SUITE for k in checks):
            raise BenchmarkError("Do not mix v2 review suites with other rubrics")
        return digest({"holdout_suite": SUITE})
    return frozen["dataset_id"]


async def run_benchmark(frozen: dict, variants: dict, generator: Generator, *, settings: dict,
                        output: Path, split: str = "dev", repeats: int = 3, seed: int = 42,
                        max_calls: int = 300) -> dict:
    body = validate_dataset(frozen["dataset"])
    if digest(body) != frozen["dataset_id"]:
        raise BenchmarkError("Dataset checksum mismatch")
    if split not in {"dev", "test"} or type(repeats) is not int or not 1 <= repeats <= 20:
        raise BenchmarkError("Invalid split or repeats (1..20)")
    if set(variants) not in ({"no_skill", "candidate"}, {"no_skill", "baseline", "candidate"}):
        raise BenchmarkError("Required variants: no_skill, candidate; optional baseline")
    for snapshot in variants.values():
        if snapshot.get("sha256") != digest(snapshot.get("instructions")):
            raise BenchmarkError("Skill snapshot checksum mismatch")
    if variants["no_skill"]["instructions"]:
        raise BenchmarkError("no_skill control must not contain Skill instructions")
    cases = [case for case in body["cases"] if case["split"] == split]
    calls = len(cases) * len(variants) * repeats
    if not cases or calls > max_calls:
        raise BenchmarkError(f"Planned calls: {calls}; no cases or max_calls exceeded")
    # Freeze all inputs before the first request, including the rubric and variants.
    frozen, variants, settings = deepcopy(frozen), deepcopy(variants), deepcopy(settings)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
    directory = output / "runs" / run_id
    directory.mkdir(parents=True, exist_ok=False)
    manifest = {"run_id": run_id, "dataset_id": frozen["dataset_id"], "split": split,
                "project": canonical_project(), "runner_version": 1,
                "repeats": repeats, "order_seed": seed, "planned_calls": calls, "settings": settings,
                "base_system": BASE_SYSTEM, "base_system_sha256": digest(BASE_SYSTEM), "status": "running"}
    if exposure_key(frozen) != frozen["dataset_id"]:
        manifest["holdout_id"] = exposure_key(frozen)
    _atomic_json(directory / "dataset.json", frozen)
    _atomic_json(directory / "variants.json", variants)
    _atomic_json(directory / "manifest.json", manifest)
    # Reserve exposure before calls, including aborted runs. Never silently reuse
    # a previously examined test set as a fresh confirmation set.
    ledger = output / "holdouts" / f"{exposure_key(frozen)}.jsonl"
    test_reused = split == "test" and ledger.exists() and ledger.stat().st_size > 0
    if split == "test":
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"run_id": run_id, "candidate_sha256": variants["candidate"]["sha256"]}) + "\n")
    rows, rng = [], random.Random(seed)
    try:
        with (directory / "outputs.jsonl").open("x", encoding="utf-8") as artifact:
            for case in cases:
                for repeat in range(repeats):
                    order = list(variants)
                    rng.shuffle(order)
                    for variant in order:
                        system = system_prompt(variants[variant]["instructions"])
                        started, error, response = time.perf_counter(), None, Generation("")
                        try:
                            # Explicit allowlist: no references, checks, future answers,
                            # variant labels or provenance are passed to the generator.
                            response = await generator(system, deepcopy(case["messages"]), deepcopy(settings))
                            if not isinstance(response, Generation) or not isinstance(response.text, str) or not response.text.strip():
                                raise BenchmarkError("Empty or invalid model response")
                            if settings.get("review_contract") == "v2" and not completed_review(response.finish_reason):
                                raise BenchmarkError("Missing or abnormal review completion")
                            if response.finish_reason in {"length", "max_tokens", "tool_calls", "tool_use"}:
                                raise BenchmarkError("Incomplete text response")
                        except Exception as exc:
                            error = type(exc).__name__  # Never persist credentials from API error strings.
                        elapsed = (time.perf_counter() - started) * 1000
                        if not isinstance(response, Generation):
                            response = Generation("")
                        result = grade(response.text, case["checks"]) if not error else {
                            "score": 0, "task_success": False, "hard_failures": sum(c.get("hard", False) for c in case["checks"]),
                            "checks": [{"id": c["id"], "passed": False, "hard": c.get("hard", False), "error": error} for c in case["checks"]], "error": True}
                        row = {"case_id": case["id"], "group": case["group"], "repeat": repeat, "variant": variant,
                               "status": "error" if error or result["error"] else "ok", "error": error,
                               "response": response.text, "grade": result, "latency_ms": round(elapsed, 3),
                               "usage": {"input_tokens": response.input_tokens, "output_tokens": response.output_tokens},
                               "finish_reason": response.finish_reason}
                        rows.append(row)
                        artifact.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                        artifact.flush()
        report = {**manifest, "status": "complete", "test_reused": test_reused, "run_dir": str(directory.resolve()),
                  **summarize(rows, cases, variants, split=split, repeats=repeats, test_reused=test_reused, seed=seed)}
        _atomic_json(directory / "report.json", report)
        (directory / "report.md").write_text(format_report(report), encoding="utf-8")
        _atomic_json(directory / "manifest.json", {**manifest, "status": "complete"})
        return report
    except BaseException:
        _atomic_json(directory / "manifest.json", {**manifest, "status": "interrupted", "completed_calls": len(rows)})
        raise


def format_report(report: dict) -> str:
    lines = ["# Skill 同题对照评测", "", f"数据集：`{report['dataset_id']}`；划分：{report['split']}；每题重复：{report['repeats']}", "",
             "| 版本 | 任务通过率 | 调用错误 | 平均耗时 ms | 输入/输出 Token |", "|---|---:|---:|---:|---:|"]
    for name, metric in report["metrics"].items():
        tokens = f"{metric['input_tokens']}/{metric['output_tokens']}" if metric["usage_complete"] else "未知"
        lines.append(f"| {name} | {metric['task_success_rate']:.1%} | {metric['errors']} | {metric['average_latency_ms']:.1f} | {tokens} |")
    lines.extend(["", "任务通过要求该题全部检查通过；规则部分得分另见 report.json。"])
    for name, comparison in report["comparisons"].items():
        interval = comparison["bootstrap_95_percent_interval"]
        lines.extend(["", f"**candidate 对比 {name}：{comparison['verdict']}**",
                      f"组均通过率差值 {comparison['group_weighted_success_delta']:+.1%}；95% bootstrap 区间 [{interval[0]:+.1%}, {interval[1]:+.1%}]。",
                      f"独立任务组 {comparison['independent_groups']}；按题胜/负/平 {comparison['case_wins']}/{comparison['case_losses']}/{comparison['case_ties']}。",
                      f"限制原因：{', '.join(comparison['reasons']) or '无门槛阻断；结论仅适用于当前基准。'}"])
    lines.extend(["", "不自动替换 Skill。文本任务评测不能代表工具执行或整个 Coding Agent 的成功率。", ""])
    return "\n".join(lines)


def make_generator(agent) -> Generator:
    """Use existing SDK clients; no Agent loop, tools, retrieval or memory."""
    async def generate(system, messages, settings):
        if agent.use_openai:
            response = await agent._openai_client.with_options(timeout=60.0, max_retries=0).chat.completions.create(
                model=settings["model"], messages=[{"role": "system", "content": system}] + messages,
                temperature=settings["temperature"], max_tokens=settings["max_tokens"],
                **{k: deepcopy(settings[k]) for k in ("response_format", "extra_body") if k in settings})
            if not response.choices:
                raise BenchmarkError("No response choices")
            choice, usage = response.choices[0], response.usage
            return Generation(choice.message.content or "", getattr(usage, "prompt_tokens", None),
                              getattr(usage, "completion_tokens", None), choice.finish_reason)
        response = await agent._anthropic_client.with_options(timeout=60.0, max_retries=0).messages.create(
            model=settings["model"], system=system, messages=messages,
            temperature=settings["temperature"], max_tokens=settings["max_tokens"])
        return Generation("".join(b.text for b in response.content if b.type == "text"),
                          getattr(response.usage, "input_tokens", None), getattr(response.usage, "output_tokens", None), response.stop_reason)
    return generate


def settings_for(agent, max_tokens=1024):
    # Strip URL credentials, query strings and paths from recorded configuration.
    base = agent._api_base or agent._anthropic_base_url or "https://api.anthropic.com"
    host = urlparse(base).hostname
    return {"model": agent.model, "protocol": "openai" if agent.use_openai else "anthropic",
            "endpoint_host": host, "temperature": 0, "max_tokens": max_tokens, "request_timeout_seconds": 60,
            "sdk_retries": 0, "tools_enabled": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Frozen paired Skill benchmarks (no tool execution).")
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze", help="Validate and freeze independently authored cases")
    freeze.add_argument("source", type=Path)
    freeze.add_argument("--out", required=True, type=Path)
    for command in ("plan", "run"):
        sub = commands.add_parser(command, help="Preview calls without API access" if command == "plan" else "Run paid model calls with identical settings")
        sub.add_argument("--dataset", required=True, type=Path)
        sub.add_argument("--candidate", required=True, type=Path)
        sub.add_argument("--baseline", type=Path)
        sub.add_argument("--split", choices=("dev", "test"), default="dev")
        sub.add_argument("--repeats", type=int, default=3)
        sub.add_argument("--max-calls", type=int, default=300)
        sub.add_argument("--model")
        sub.add_argument("--max-tokens", type=int, default=1024)
        sub.add_argument("--output", type=Path, default=Path(".bear/skill-evolution/trusted-eval"))
    args = parser.parse_args(argv)
    try:
        if args.command == "freeze":
            frozen = freeze_dataset(args.source, args.out)
            print(f"Frozen {len(frozen['dataset']['cases'])} cases: {frozen['dataset_id']}")
            return
        frozen = load_dataset(args.dataset)
        variants = {"no_skill": skill_snapshot(None), "candidate": skill_snapshot(args.candidate)}
        if args.baseline:
            variants["baseline"] = skill_snapshot(args.baseline)
        cases = [c for c in frozen["dataset"]["cases"] if c["split"] == args.split]
        calls = len(cases) * len(variants) * args.repeats
        if not cases or not 1 <= args.repeats <= 20 or not 1 <= args.max_tokens <= 16384 or calls > args.max_calls:
            raise BenchmarkError("No cases or requested run exceeds argument limits")
        print(f"Cases={len(cases)}, groups={len({c['group'] for c in cases})}, variants={len(variants)}, calls={calls}")
        if args.command == "plan":
            print("No model called. References/checks are excluded from generation inputs.")
            return
        from .agent import Agent
        from .main import _load_env_file, _resolve_api_config
        import os
        _load_env_file()
        base, key, use_openai = _resolve_api_config(None)
        if not key:
            raise BenchmarkError("Configure API credentials in .env before run")
        agent = Agent(model=args.model or os.environ.get("MODEL") or "deepseek-chat", api_key=key,
                      api_base=base if use_openai else None, anthropic_base_url=base if not use_openai else None,
                      custom_tools=[], custom_system_prompt=BASE_SYSTEM, is_sub_agent=True)
        async def execute():
            try:
                return await run_benchmark(frozen, variants, make_generator(agent), settings=settings_for(agent, args.max_tokens),
                                           output=args.output, split=args.split, repeats=args.repeats, max_calls=args.max_calls)
            finally:
                await (agent._openai_client or agent._anthropic_client).close()
        report = asyncio.run(execute())
        print(format_report(report))
        print(f"Artifacts: {report['run_dir']}")
    except (BenchmarkError, OSError, ValueError) as exc:
        parser.exit(1, f"Benchmark stopped: {exc}\n")


if __name__ == "__main__":
    main()
