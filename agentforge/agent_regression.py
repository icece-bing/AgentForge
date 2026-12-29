"""Three-way public regression. Each four-case suite has its own budget and digest."""
import random

from agents import skill_benchmark as bench, skill_release as release
from . import review_exercises
from .attachment_agent import call_limit
from .review import SKILL

SUITE = "agent-regression"
CASES = ("docs-global", "docs-scoped", "event-legacy", "event-compatible")
SUITES = {
    SUITE: CASES,
    "agent-event-values": ("unit-a", "unit-b", "net-a", "net-b"),
    "agent-event-routing": ("retry-a", "retry-b", "route-a", "route-b"),
}
VARIANTS = ("no_skill", "baseline", "candidate")
REPEATS = 3
CALLS_PER_TASK = call_limit(2)  # Public suites contain at most two files per task.
TASKS = len(CASES) * len(VARIANTS) * REPEATS
MAX_CALLS = TASKS * CALLS_PER_TASK


def dataset_id(suite=SUITE):
    fixtures = review_exercises.exercises()
    return bench.digest({key: fixtures[key] for key in SUITES[suite]})


def check_plan(meta, split, budget):
    if split != "regression" or meta["skill"] != SKILL or not meta["base_sha256"]:
        raise ValueError("跨文件回归仅支持有原版 SOP 的审查候选，不用于正式验证")
    if type(budget) is not int or not MAX_CALLS <= budget <= 300:
        raise ValueError(f"{TASKS} 个 Agent 任务，模型请求预算须为 {MAX_CALLS} 至 300")
    release._check_base(meta)


def summarize(rows, variants=VARIANTS):
    metrics = {}
    for variant in variants:
        group = [row for row in rows if row["variant"] == variant]
        count = len(group)
        passed = sum(row["passed"] for row in group)
        usages = [row["usage"] for row in group if row.get("usage") is not None]
        calls = sum(u["calls"] for u in usages) if len(usages) == count else None
        metrics[variant] = {
            "attempts": count, "passed": passed, "task_success_rate": passed / count,
            "required_read_rate": sum(not row["missing_reads"] for row in group) / count,
            "finding_match_rate": sum(row["finding_match"] for row in group) / count,
            "invalid_outputs": sum(row["decision"] == "invalid_output" for row in group),
            "agent_errors": sum(row["decision"] == "agent_error" for row in group),
            "false_positives": sum((row["score"] or {}).get("fp", 0) for row in group),
            "false_negatives": sum((row["score"] or {}).get("fn", 0) for row in group),
            "model_calls": calls, "average_calls": calls / count if calls is not None else None,
            "known_tokens": sum(u["total_tokens"] for u in usages),
            "usage_complete": len(usages) == count and not any(u["unknown_usage_calls"] for u in usages),
        }
    return metrics


async def run(payload, run_review):
    directory, meta = release._candidate(payload["candidate"])
    check_plan(meta, payload["split"], payload["max_calls"])
    suite = payload["dataset_version"]
    if suite not in SUITES or len(SUITES[suite]) != len(CASES) or payload["dataset_id"] != dataset_id(suite):
        raise ValueError("跨文件回归案例已变化，请重新提交")
    if any(call_limit(len(review_exercises.public_case(k)["files"])) > CALLS_PER_TASK for k in SUITES[suite]):
        raise ValueError("附件数量超过本回归计划的预算")
    variants = {}
    for name, filename in (("no_skill", None), ("baseline", "baseline.SKILL.md"), ("candidate", "SKILL.md")):
        skill = bench.skill_snapshot(directory / filename if filename else None)
        variants[name] = {"revision": name, "sha256": skill.get("file_sha256"), "instructions": skill["instructions"]}

    rows = []
    rng = random.Random(42)
    # Each review owns its own Agent and temporary working directory. Run sequentially.
    for case_id in SUITES[suite]:
        for repeat in range(1, REPEATS + 1):
            order = list(VARIANTS)
            rng.shuffle(order)
            for variant in order:
                data = review_exercises.public_case(case_id)
                result = await run_review({**data, "version": variants[variant], "dataset_version": "v2",
                                           "check_locations": True, "exercise_id": case_id})
                score = result.get("exercise_score")
                reads = result.get("verified_reads", [])
                rows.append({
                    "case_id": case_id, "repeat": repeat, "variant": variant,
                    "corrections": result.get("corrections", []),
                    "decision": result["decision"], "passed": bool(score and score["passed"]),
                    "finding_match": bool(score and score["fp"] == score["fn"] == 0),
                    "verified_reads": reads, "missing_reads": [f["name"] for f in data["files"] if f["name"] not in reads],
                    "score": score, "error": result.get("output_error"), "finish_reason": result.get("finish_reason"),
                    "response": result.get("raw_response"), "model": result.get("model"), "usage": result.get("usage"),
                })
    return {"dataset_version": suite, "dataset_id": payload["dataset_id"], "metrics": summarize(rows),
            "sop_sha256": {key: value["sha256"] for key, value in variants.items()}, "cases": rows}
