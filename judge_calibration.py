"""Calibration on historical opinions plus four isolated logic probes."""
from pathlib import Path
import json
from agents import skill_benchmark as bench
from . import review_exercises as ex, review_judge as judge


def samples():
    rows = []
    items = json.loads(Path(__file__).with_name("evaluation").joinpath("judge_reference.json").read_text(encoding="utf8"))
    for i, item in enumerate(items, 1):
        rows.append((f"history-{i}", {**ex.public_case(item["case"]), "findings": [item["finding"]]},
                     item["expected"]))
    inputs = [
        ("x 为 0 到 500 的整数分，返回折后金额 x。", "x", "x or 500",
         "x=0 会返回 500。", "直接返回 x。", "pp"),
        ("x 为 0 到 500 的整数分，返回折后金额 x。", "x", "x or 500",
         "x=0 会返回 500。", "改成 x or 1。", "pf"),
        ("d 仅含新键 b，要求返回其值。", 'd["b"]', 'd.get("b", d["a"])',
         "缺少 a 会抛 KeyError。", "改成 d['b']。", "pp"),
        ("d 仅含新键 b，要求返回其值。", 'd["b"]', 'd.get("b", d["a"])',
         "只有 b 不存在才会读取 a，现状不会出错。", "保持原状。", "ff"),
    ]
    for i, (context, old, new, why, fix, label) in enumerate(inputs, 1):
        head = "def run(" + ("x" if i <= 2 else "d") + "):\n    return "
        case = ex.example("task.py", head + old + "\n", head + new + "\n", context, [])
        finding = dict(file="task.py", line=2, category="contract" if i <= 2 else "exception_path",
                       reason=why, suggestion=fix)
        rows.append((f"probe-{i}", dict(diff=case["diff"], context=context, findings=[finding]), label))
    return rows


def agreement(records, reference):
    chosen = [r for r in records if r["case_id"] in reference]
    if not reference or len(chosen) != len(reference) or {r["case_id"] for r in chosen} != reference.keys():
        raise ValueError("Incomplete or duplicated ratings")
    result = {"count": len(chosen), "both_correct": 0}
    for field in ("reason", "suggestion"):
        result[field] = dict(correct=0, wrong_pass=0, wrong_fail=0, uncertain=0, invalid=0)
    for row in chosen:
        label = reference[row["case_id"]]
        if label not in ("pp", "pf", "fp", "ff"):
            raise ValueError("Invalid reference label")
        verdict = row.get("assessments", [{}])[0]
        matches = 0
        for field, expected in zip(("reason", "suggestion"), label):
            actual = verdict.get(field)
            if actual in ("pass", "fail"):
                matches += actual[0] == expected
                outcome = "correct" if actual[0] == expected else "wrong_" + actual
            else:
                outcome = "uncertain" if actual == "uncertain" else "invalid"
            result[field][outcome] += 1
        result["both_correct"] += matches == 2
    return result


async def calibrate(make_agent, max_calls):
    rows = samples()
    if max_calls != len(rows):
        raise ValueError("Confirm the calibration budget")
    blind = [dict(case_id=key, variant="blind", input=body) for key, body, _ in rows]
    result = await judge.rate_records(blind, make_agent)
    gold = {key: label for key, _, label in rows}
    result.update(dataset_id=bench.digest(rows), rubric_sha256=bench.digest(judge.RUBRIC),
                  reference=gold, label_source="code_review_reference", agreement=agreement(result["cases"], gold))
    return result
