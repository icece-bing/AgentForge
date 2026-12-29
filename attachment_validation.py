"""Single-exposure attachment checks, separate from public exercises and text publication."""
import json
import random
from . import jobs, review_exercises, review_v2, store, agent_regression
from .attachment_agent import call_limit
from agents import skill_benchmark as bench, skill_release as release

SUITE = "attachment-confirmation-01"
VARIANTS = ("no_skill", "baseline", "previous", "candidate")


def fixtures():
    cases = {}
    def pair(prefix, old, new, context, versions, defect, common=None, category="contract"):
        for tag, dep in zip(("a", "b"), versions, strict=True):
            target = [(2, [category])] if tag == defect else []
            cases[prefix + "-" + tag] = review_exercises.example(
                "adapter.py", "def emit(x):\n    return " + old + "\n",
                "def emit(x):\n    return " + new + "\n",
                context + " emit 的输出原样传给 reader.run，仅附件描述的路径在线。", target,
                **(common or {}), **dep)

    pair("delay", '{"seconds": x}', '{"ticks": x * 50}',
         "x 是 0 到 120 的整数秒，每个 tick 为 20 毫秒。run 返回等值的整数毫秒。",
         [{"clock.py": "TICK_MS = 2\n"}, {"clock.py": "TICK_MS = 20\n"}], "a",
         {"reader.py": 'from clock import TICK_MS\ndef run(p):\n'
                       '    if "ticks" in p:\n        return p["ticks"] * TICK_MS\n'
                       '    return p["seconds"] * 1000\n'})

    pair("notify", '{"push": x, "old": x}', '{"push": x}',
         "x 为用户明确选择的布尔值，run 必须原样返回该开关状态。",
         [{"reader.py": 'def run(p):\n    return p.get("push", p.get("old", True))\n'},
          {"reader.py": 'def run(p):\n    return p.get("push") or p.get("old", True)\n'}], "b")

    pair("export", '{"format": x, "format_v1": x}', '{"format": x}',
         "x 仅为 csv 或 json，run 必须返回完全相同的字符串。无外层异常处理。",
         [{"config.py": 'COMPAT = {"xml"}\n'}, {"config.py": 'COMPAT = {"csv"}\n'}], "b",
         {"reader.py": 'from router import resolve\ndef run(p):\n    return resolve(p["format"])(p)\n',
          "router.py": 'from config import COMPAT\nfrom converters import v1, v2\n'
                       'def resolve(fmt):\n    return v1 if fmt in COMPAT else v2\n',
          "converters.py": 'from keys import PREVIOUS\ndef v1(p):\n    return p[PREVIOUS]\n'
                           'def v2(p):\n    return p["format"]\n',
          "keys.py": 'PREVIOUS = "format_v1"\n'}, category="exception_path")
    # The question is whether .visible already isolated this principal.
    pair("inbox", 'visible(x).by_recipient(x).ids()', 'visible(x).ids()',
         "adapter 模块已导入 inbox.visible。x 为当前登录成员编号。run 原样返回该成员收件箱全部消息编号，"
         "不得包含其他成员的消息。消息可能属于多个不同成员。by_recipient 按收件人过滤，ids 取全部匹配编号。",
         [{"inbox.py": 'from records import messages\ndef visible(uid):\n    return messages()\n'},
          {"inbox.py": 'from records import messages\ndef visible(uid):\n    return messages().by_recipient(uid)\n'}],
         "a", {"reader.py": "def run(ids):\n    return ids\n",
               "records.py": "def messages():\n    return all_inbox_messages()\n"
                             "# all_inbox_messages 返回所有成员的收件箱消息查询对象。\n"}, "ownership")
    return cases


def plan(previous, candidate):
    old_dir, old = release._candidate(previous)
    new_dir, new = release._candidate(candidate)
    if (old["skill"] != jobs.SKILL or new["skill"] != jobs.SKILL or not new["base_sha256"]
            or old["base_sha256"] != new["base_sha256"] or old["sha256"] == new["sha256"]):
        raise ValueError("验证需要同一生效基线下的两个不同候选")
    release._check_base(new)
    paths = (None, new_dir / "baseline.SKILL.md", old_dir / "SKILL.md", new_dir / "SKILL.md")
    versions = {}
    for name, path in zip(VARIANTS, paths, strict=True):
        skill = bench.skill_snapshot(path)
        versions[name] = dict(revision=name, instructions=skill["instructions"], sha256=skill.get("file_sha256"))
    rows = fixtures()
    budget = sum(call_limit(len(c["files"])) for c in rows.values()) * len(versions)
    if budget > 300:
        raise ValueError("超出单批预算")
    manifest = dict(suite=SUITE, previous=previous, candidate=candidate, dataset_id=bench.digest(rows),
                    sop_sha256={k: v["sha256"] for k, v in versions.items()},
                    tasks=len(rows)*len(versions), max_calls=budget, seed=42)
    return manifest, rows, versions


async def validate(manifest):
    expected, cases, versions = plan(manifest["previous"], manifest["candidate"])
    if manifest != expected:
        raise ValueError("验证配置已变更")
    root = store.root() / "evaluation-reports" / SUITE
    root.parent.mkdir(exist_ok=True, parents=True)
    # An exclusive claim precedes the first request. Failure or a new candidate cannot reset exposure.
    root.mkdir(exist_ok=False)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
    (root / "cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf8")
    rng = random.Random(manifest["seed"])
    rows = []
    keys = list(cases)
    rng.shuffle(keys)
    for key in keys:
        item = cases[key]
        body = {field: item[field] for field in ("diff", "context", "files")}
        refs = [dict(id=str(i), file=f, lines=[line], categories=cats)
                for i, (f, line, cats) in enumerate(item["expected"])]
        order = list(versions)
        rng.shuffle(order)
        for name in order:
            result = await jobs._regression_review(dict(body, version=versions[name], dataset_version="v2",
                                                         check_locations=True))
            score = review_v2.match(result["review"]["findings"], refs) if "review" in result else None
            match = bool(score and score["fp"] == score["fn"] == 0)
            passed = match and result["decision"] in ("findings_ready", "no_finding_in_scope")
            missing = [f["name"] for f in body["files"] if f["name"] not in result.get("verified_reads", [])]
            row = dict(result, case_id=key, variant=name, score=score, finding_match=match,
                       missing_reads=missing, passed=passed and not missing)
            with (root / "outputs.jsonl").open("a", encoding="utf8") as out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
            rows.append(row)
            if len(rows) == 1 and row["decision"] == "agent_error":
                raise RuntimeError("First validation request failed")
    report = dict(manifest, metrics=agent_regression.summarize(rows, VARIANTS), cases=rows,
                  release_eligible=False)
    (root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    return report
