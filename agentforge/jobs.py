import asyncio,json,os,sys
from pathlib import Path
from jsonschema import ValidationError
from agents import skill_benchmark as bench, skill_release as rel
from agents.frontmatter import parse_frontmatter
from . import store, review_v2, review_locations, review_exercises
from .review import SKILL,prompt,normalize,dataset,quality

def snapshot():
    selected=rel._current(SKILL)
    state=rel._state()["skills"].get(SKILL,{})
    return {"revision":state.get("active") or ("legacy" if selected else "no_skill"),
            "sha256":selected["sha256"] if selected else None,
            "instructions":selected["parsed"].body if selected else ""}

def make_agent(**options):
    from agents.main import _load_env_file,_resolve_api_config
    from agents.agent import Agent
    _load_env_file()
    base,key,oa=_resolve_api_config(None)
    if not key: raise ValueError("未配置模型 API Key，请检查启动目录配置")
    return Agent(model=os.getenv("MODEL") or "deepseek-chat",api_key=key,api_base=base if oa else None,
        anthropic_base_url=None if oa else base,is_sub_agent=True,
        **({"custom_tools":[],"custom_system_prompt":bench.BASE_SYSTEM}|options))
class ReviewOutputError(ValueError):
    def __init__(self, kind, details):
        super().__init__(kind)
        self.details = {**details, "output_error":kind}


def live_prompt(p):
    if not p.get("check_locations"):
        builder = prompt if p.get("dataset_version","v1")=="v1" else review_v2.prompt
        return builder(p["diff"],p["context"])
    patch = review_locations.parse(p["diff"])
    annotated = patch.annotated if patch and len(patch.annotated)<=90000 else None
    guide = "先按题设确定允许输入，再代入边界值检查真实后果。附件存在时读取相关调用方或实现后再判断。"
    if annotated: guide += "补丁内的三列依次为旧行号、新行号、原始 diff 行。finding 使用新行号。"
    return review_v2.prompt(p["diff"],p["context"],annotated_diff=annotated)+"\n"+guide


async def execute(job):
    result = await _execute(job)
    payload = job["payload"]
    if job["kind"]=="review" and payload.get("check_locations"):
        patch = review_locations.parse(payload["diff"])
        result["locations"] = review_locations.inspect_locations(patch,result["review"]["findings"])
        if payload.get("exercise_id"):
            score = review_exercises.score(payload["exercise_id"],result["raw_response"])
            required = {item["name"] for item in payload.get("files",[])}
            score["missing_reads"] = sorted(required - set(result.get("verified_reads",[])))
            score["passed"] = score["passed"] and not score["missing_reads"]
            result["exercise_score"] = score
    return result


async def _execute(job):
    if job["kind"]=="review" and job["payload"].get("files"):
        return await review_with_tools(job["payload"])
    agent=make_agent()
    try:
        p=job["payload"]
        version=p.get("dataset_version", "v1")
        cfg=bench.settings_for(agent,2048) if version=="v1" else review_v2.output_settings(agent,p.get("output_profile","auto"))
        generate=bench.make_generator(agent)
        if job["kind"]=="review":
            v=p["version"]; system=bench.BASE_SYSTEM
            if v["instructions"]: system+="\n\n<skill-instructions>\n"+v["instructions"]+"\n</skill-instructions>"
            result=await generate(system,[{"role":"user","content":live_prompt(p)}],cfg)
            details={"raw_response":result.text,"finish_reason":result.finish_reason,"input_tokens":result.input_tokens,
                     "output_tokens":result.output_tokens,"settings":cfg,"revision":v["revision"],"sha256":v["sha256"]}
            if result.finish_reason in ("length","max_tokens","tool_calls","tool_use"):
                raise ReviewOutputError("incomplete_output", details)
            if not result.text.strip():raise ReviewOutputError("empty_output", details)
            try:
                report, form = (normalize(result.text), "json") if version=="v1" else review_v2.parse(result.text)
            except (ValueError, ValidationError):
                raise ReviewOutputError("invalid_review_json", details)
            return {"review":report,"raw_response":result.text,"output_format":form,"settings":cfg,"revision":v["revision"],"sha256":v["sha256"],"model":cfg["model"],
                    "input_tokens":result.input_tokens,"output_tokens":result.output_tokens}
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
    if not isinstance(files,list) or len(files)>5:raise ValueError("最多 5 个 Python 文件")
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
        lines=contents[name].replace("\r\n","\n").split("\n")
        expected="\n".join(f"{i:4d} | {line}" for i,line in enumerate(lines,1))
        if returned.get(key)==expected: verified.add(name)
    return sorted(verified)


async def review_with_tools(p):
    import tempfile
    from agents.run_control import RunLimits
    from agents.main import _load_env_file
    _load_env_file()
    contents=attachments(p["files"]);prev=Path.cwd()
    version=p["version"]
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.chdir(tmp)
            for name,body in contents.items():Path(name).write_text(body,encoding="utf-8")
            tool={"name":"read_file","description":"读取指定审查附件","input_schema":{"type":"object",
                "properties":{"file_path":{"type":"string","enum":list(contents)}},"required":["file_path"],"additionalProperties":False}}
            agent=make_agent(custom_tools=[tool],custom_system_prompt=bench.BASE_SYSTEM+"\n"+version["instructions"],
                run_limits=RunLimits(max_calls=6,task_timeout=120,request_timeout=60,tool_timeout=15))
            try:
                await agent.run_once(live_prompt(p)+"\n可按需调用 read_file 检查附件："+json.dumps(list(contents)))
                if not agent.last_run or agent.last_run["status"]!="completed":raise ValueError("Agent 未完成审查")
                if agent.use_openai:
                    raw=agent._openai_messages[-1].get("content") or ""
                    reads=[m["function"]["arguments"] for msg in agent._openai_messages for m in (msg.get("tool_calls") or [])]
                else:
                    raw="".join(b["text"] for b in agent._anthropic_messages[-1]["content"] if b.get("type")=="text")
                    reads=[b.get("input") for msg in agent._anthropic_messages for b in (msg["content"] if isinstance(msg["content"],list) else []) if b.get("type")=="tool_use"]
                usage=agent.usage_ledger.summary()
                return {"review":normalize(raw) if p.get("dataset_version","v1")=="v1" else review_v2.parse(raw)[0],"raw_response":raw,"revision":version["revision"],"sha256":version["sha256"],"model":agent.model,
                    "verified_reads":verified_reads(agent,contents),"usage":usage,"tool_requests":reads,"mode":"read_only_attachments"}
            finally:await (agent._openai_client or agent._anthropic_client).close()
        finally:os.chdir(prev)

if __name__=="__main__":
    if "--owned" in sys.argv:
        import threading
        def parent_watch():
            sys.stdin.buffer.read(1);os._exit(2)
        threading.Thread(target=parent_watch,daemon=True).start()
    perform(sys.argv[1])
