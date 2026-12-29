import asyncio,json,os,sys
from pathlib import Path
from jsonschema import ValidationError
from agents import skill_benchmark as bench, skill_release as rel
from . import store, review_v2, review_locations, review_exercises, agent_regression, review_judge
from .attachment_agent import AttachmentAgent, verified_reads, call_limit, preflight, MAX_FILES
from .review import SKILL,prompt,normalize,dataset,quality,text_scope

def snapshot(mode="text", *, registry=None):
    if mode not in ("text", "attachments"):
        raise ValueError("Unknown review mode")
    registry = rel._state() if registry is None else registry
    state = registry["skills"].get(SKILL)
    if mode == "attachments" and state is not None:
        # No tool-mode release gate exists. Preserve the original pre-publication
        # baseline across every text publish/rollback, including older registries.
        history = state.get("history", [])
        revision = history[0]["from"] if history and history[0]["operation"] == "publish" else None
        selected = rel._revision(revision, SKILL) if revision else None
        if selected and selected.get("candidate_id"):
            raise rel.ReleaseError("A text candidate cannot serve attachment reviews")
    else:
        selected = rel._current(SKILL, registry)
        revision = state["active"] if state else None
    result = {"revision": revision or ("legacy" if selected else "no_skill"),
              "sha256": selected["sha256"] if selected else None,
              "instructions": selected["parsed"].body if selected else ""}
    if selected and selected.get("candidate_id"):
        result["scope"] = selected.get("scope")
    return result


def check_review_scope(payload, settings=None):
    """Recheck the queued revision, without switching to a later live version."""
    version = payload["version"]
    rev = version["revision"]
    mode = "attachments" if payload.get("files") else "text"
    if payload.get("execution_mode", mode) != mode:
        raise ReviewOutputError("review_mode_mismatch", {"revision": rev})
    if rev in ("legacy", "no_skill") and "scope" not in version:
        return
    if "execution_mode" not in payload and len(rev) != 32 and "scope" not in version:
        return  # Pre-migration snapshots without a managed revision.
    saved = rel._revision(rev, SKILL)
    if saved["sha256"] != version["sha256"] or saved["parsed"].body != version["instructions"]:
        raise ReviewOutputError("review_snapshot_mismatch", {"revision": rev})
    if saved["candidate_id"]:
        scope = saved["scope"]
        if (mode != "text" or not scope or scope != version.get("scope")
                or scope["review_contract"] != review_version(payload) or scope != text_scope(settings)):
            raise ReviewOutputError("review_scope_mismatch", {"revision": rev})


def make_agent(*, agent_cls=None, **options):
    from agents.main import _load_env_file,_resolve_api_config
    from agents.agent import Agent
    _load_env_file()
    base,key,oa=_resolve_api_config(None)
    if not key: raise ValueError("未配置模型 API Key，请检查启动目录配置")
    return (agent_cls or Agent)(model=os.getenv("MODEL") or "deepseek-chat",api_key=key,api_base=base if oa else None,
        anthropic_base_url=None if oa else base,is_sub_agent=True,
        **({"custom_tools":[],"custom_system_prompt":bench.BASE_SYSTEM}|options))
class ReviewOutputError(ValueError):
    def __init__(self, kind, details):
        super().__init__(kind)
        self.details = {**details, "decision": "invalid_output", "output_error": kind}


def review_version(payload):
    # Before dataset_version was explicit, annotated reviews already used v2.
    return payload.get("dataset_version", "v2" if payload.get("check_locations") else "v1")


def live_prompt(p):
    builder = prompt if review_version(p) == "v1" else review_v2.prompt
    return builder(p["diff"], p["context"])


def parse_review(details, version):
    """A parseable fragment alone does not prove the provider finished."""
    if not bench.completed_review(details["finish_reason"]):
        raise ReviewOutputError("incomplete_output", details)
    raw = details["raw_response"]
    if not raw.strip():
        raise ReviewOutputError("empty_output", details)
    try:
        report, form = (normalize(raw), "json") if version == "v1" else review_v2.parse(raw)
    except (ValueError, ValidationError) as exc:
        raise ReviewOutputError("invalid_review_json", details) from exc
    return {**details, "review": report, "output_format": form}


def assess_delivery(payload, result):
    """Every submitted attachment is required. Keep uncertain findings as drafts."""
    findings = result["review"]["findings"]
    patch = review_locations.parse(payload["diff"])
    locations = review_locations.inspect_locations(patch, findings)
    required = {item["name"] for item in payload.get("files", [])}
    missing = sorted(required - set(result.get("verified_reads", [])))
    if missing:
        decision = "needs_context"
    elif patch is None or any(loc["status"] != "visible_new_line" for loc in locations):
        decision = "needs_review"
    else:
        decision = "findings_ready" if findings else "no_finding_in_scope"
    return {"decision": decision, "missing_reads": missing, "locations": locations}


async def execute(job):
    payload = job["payload"]
    if job["kind"] == "judge":
        return await review_judge.run(payload, make_agent)
    if job["kind"] == "eval" and payload.get("dataset_version") in agent_regression.SUITES:
        return await agent_regression.run(payload, _regression_review)
    result = await _execute(job)
    return finish_review(payload, result) if job["kind"] == "review" else result


async def _regression_review(payload):
    # Failed attempts stay in the denominator. Do not store SDK exception bodies.
    try:
        result = await review_with_tools(payload, capture_failure=True)
    except ReviewOutputError as exc:
        return exc.details
    if result.get("decision") == "agent_error":
        return result
    return finish_review(payload, result)


def finish_review(payload, result):
    if result.get("decision") == "needs_context":
        return result  # Budget stopped before any final answer. Never invent a clean review.
    result.update(assess_delivery(payload, result))
    if payload.get("exercise_id"):
        score = review_exercises.score(payload["exercise_id"], result["raw_response"])
        score["missing_reads"] = result["missing_reads"]
        score["passed"] = score["passed"] and result["decision"] in ("findings_ready", "no_finding_in_scope")
        result["exercise_score"] = score
    return result


async def _execute(job):
    if job["kind"]=="review" and job["payload"].get("files"):
        check_review_scope(job["payload"])
        return await review_with_tools(job["payload"])
    agent=make_agent()
    try:
        p=job["payload"]
        version = review_version(p)
        cfg=bench.settings_for(agent,2048) if version=="v1" else review_v2.output_settings(agent,p.get("output_profile","auto"))
        generate=bench.make_generator(agent)
        if job["kind"]=="review":
            check_review_scope(p, cfg)
            v = p["version"]
            system = bench.system_prompt(v["instructions"])
            result = await generate(system, [{"role": "user", "content": live_prompt(p)}], cfg)
            return parse_review({
                "raw_response": result.text, "finish_reason": result.finish_reason,
                "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                "settings": cfg, "model": cfg["model"], "revision": v["revision"], "sha256": v["sha256"],
            }, version)
        directory,meta=rel._candidate(p["candidate"])
        rel._check_base(meta)
        variants={"candidate":bench.skill_snapshot(directory/"SKILL.md"),"no_skill":bench.skill_snapshot(None)}
        if meta["base_sha256"]: variants["baseline"]=bench.skill_snapshot(directory/"baseline.SKILL.md")
        body=dataset(version)
        if p.get("dataset_id") and bench.digest(body)!=p["dataset_id"]:
            raise ValueError("Dataset changed after submission")
        report=await bench.run_benchmark({"dataset":body,"dataset_id":bench.digest(body)},variants,generate,
            settings=cfg,output=store.root()/"bench",split=p["split"],repeats=3,max_calls=p["max_calls"])
        rows=[json.loads(x) for x in (Path(report["run_dir"])/"outputs.jsonl").read_text(encoding="utf-8").splitlines()]
        return {"run_id":report["run_id"],"dataset_version":version,"settings":cfg,"test_reused":report["test_reused"],"metrics":report["metrics"],"comparisons":report["comparisons"],
                "review_metrics":quality(rows,body["cases"]),"cases":[{"case_id":r["case_id"],"repeat":r["repeat"],"variant":r["variant"],"passed":r["grade"]["task_success"],"status":r["status"],"error":r["error"],"finish_reason":r["finish_reason"],"response":r["response"]} for r in rows]}
    finally:
        await (agent._openai_client or agent._anthropic_client).close()

def perform(key):
    try:
        result=asyncio.run(execute(store.get(key)))
        with store.db() as c:c.execute("UPDATE jobs SET status=CASE WHEN cancel=1 THEN 'cancelled' ELSE 'done' END,result=? WHERE id=?",
            (json.dumps(result,ensure_ascii=False),key))
    except Exception as e:
        from jsonschema import ValidationError
        # Do not persist provider payloads, API keys, raw headers or SDK exception bodies.
        if isinstance(e,ReviewOutputError):
            with store.db() as c:c.execute("UPDATE jobs SET status='failed',error=?,result=? WHERE id=?",
                (str(e),json.dumps(e.details,ensure_ascii=False),key))
            return
        detail="输出不符合审查格式" if isinstance(e,(ValidationError,json.JSONDecodeError)) else type(e).__name__
        with store.db() as c:c.execute("UPDATE jobs SET status='failed',error=? WHERE id=?",(detail,key))
def attachments(files):
    if not isinstance(files,list) or len(files)>MAX_FILES:raise ValueError("最多 5 个 Python 文件")
    import re
    result={}
    for item in files:
        name=item["name"]; body=item["text"]
        if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,70}\.py",name,re.I):
            raise ValueError("附件需使用简单的 .py 文件名")
        if name.split(".")[0].upper() in {"CON","PRN","AUX","NUL",*[p+str(i) for i in range(1,10) for p in ("COM","LPT")]}:raise ValueError("保留文件名")
        if name.lower() in {k.lower() for k in result} or not isinstance(body,str) or len(body.encode())>24576:raise ValueError("重复或过大附件")
        result[name]=body
    return result

def attachment_plan(p):
    contents = attachments(p["files"])
    tool = {"name": "read_file", "description": "读取指定审查附件", "input_schema": {"type": "object",
            "properties": {"file_path": {"type": "string", "enum": list(contents)}},
            "required": ["file_path"], "additionalProperties": False}}
    system = bench.BASE_SYSTEM + "\n" + p["version"]["instructions"]
    user = live_prompt(p) + "\n提交结论前必须用 read_file 逐一读取以下全部附件：" + json.dumps(list(contents))
    if len(contents) > 1:
        user += "\n可在同一轮发起多个独立的 read_file 调用，每个文件一次。"
    preflight(system, user, tool, contents)
    return contents, tool, system, user


async def review_with_tools(p, *, capture_failure=False):
    import tempfile
    from agents.run_control import RunLimits
    from agents.main import _load_env_file
    _load_env_file()
    contents, tool, system, user = attachment_plan(p)
    prev = Path.cwd()
    version=p["version"]
    with tempfile.TemporaryDirectory() as tmp:  #with的作用是用完就毁掉
        try:
            os.chdir(tmp)
            for name,body in contents.items():Path(name).write_text(body,encoding="utf-8",newline="")
            agent = make_agent(agent_cls=AttachmentAgent, contents=contents, contract=review_version(p),
                               custom_tools=[tool], custom_system_prompt=system,
                               run_limits=RunLimits(max_calls=call_limit(len(contents)), task_timeout=120,
                                                    request_timeout=60, tool_timeout=15))
            try:
                try:
                    await agent.run_once(user)
                    status = (agent.last_run or {}).get("status")
                    if status in ("context_limit", "budget_stopped"):
                        return {"decision": "needs_context", "missing_reads": agent.missing_files(),
                                "verified_reads": verified_reads(agent, contents), "corrections": agent.corrections,
                                "usage": agent.usage_ledger.summary(), "model": agent.model,
                                "revision": version["revision"], "sha256": version["sha256"],
                                "output_error": "context_limit" if status == "context_limit" else "read_budget_exhausted"}
                    if status != "completed":
                        raise ValueError("Agent 未完成审查")
                except Exception as exc:
                    if not capture_failure:
                        raise
                    return {"decision": "agent_error", "model": agent.model,
                            "output_error": (agent.last_run or {}).get("status") or type(exc).__name__,
                            "verified_reads": verified_reads(agent, contents), "usage": agent.usage_ledger.summary()}
                if agent.use_openai:
                    reads=[m["function"]["arguments"] for msg in agent._openai_messages for m in (msg.get("tool_calls") or [])]
                else:
                    reads=[b.get("input") for msg in agent._anthropic_messages for b in (msg["content"] if isinstance(msg["content"],list) else []) if b.get("type")=="tool_use"]
                usage=agent.usage_ledger.summary()  #把最终结果打包成一个大字典交出去
                return parse_review({
                    "raw_response": agent.final_text(), "finish_reason": agent.last_finish_reason,
                    "corrections": agent.corrections,
                    "revision": version["revision"], "sha256": version["sha256"], "model": agent.model,
                    "verified_reads": verified_reads(agent, contents), "usage": usage,
                    "tool_requests": reads, "mode": "read_only_attachments",
                    "max_calls": agent.run_limits.max_calls, "estimated_input": agent.estimated_input,
                }, review_version(p))
            finally:await (agent._openai_client or agent._anthropic_client).close()
        finally:os.chdir(prev)

if __name__=="__main__":
    if "--owned" in sys.argv:
        import threading
        def parent_watch():
            sys.stdin.buffer.read(1);os._exit(2)
        threading.Thread(target=parent_watch,daemon=True).start()
    perform(sys.argv[1])
