"""Local HTTP workbench. Each server serves exactly its startup project."""
import argparse,json,os,sys,threading,subprocess
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit
from agents import skill_release as rel, skill_benchmark as bench
from . import store, review_exercises, agent_regression, review_judge
from .jobs import snapshot,attachments,attachment_plan
from .review import SKILL,prompt,dataset

def dispatch(path,data,actor):
    user=actor["name"]
    if path=="/api/state":
        with store.db() as c:
            jobs=[dict(r) for r in c.execute("SELECT id,kind,actor,status,error,created FROM jobs ORDER BY rowid DESC LIMIT 100")]
            audit=[dict(r) for r in c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 50")]
        suites={}
        for ver in ("v1","v2"):
            body=dataset(ver); frozen={"dataset":body,"dataset_id":bench.digest(body)}
            ledger=store.root()/"bench"/"holdouts"/(bench.exposure_key(frozen)+".jsonl")
            suites[ver]={"dataset_id":frozen["dataset_id"],"counts":{split:sum(c["split"]==split for c in body["cases"]) for split in ("dev","test")},"test_exposed":ledger.exists() and ledger.stat().st_size>0}
        for suite in agent_regression.SUITES:
            suites[suite] = {"tasks": agent_regression.TASKS, "max_calls": agent_regression.MAX_CALLS}
        cases=dataset("v2")["cases"]
        registry = rel._state()
        return {"datasets":suites,"actor":actor,"project":Path.cwd().name,"active":snapshot(registry=registry),
          "active_attachments":snapshot("attachments", registry=registry),"jobs":jobs,"audit":audit,
          "history":registry["skills"].get(SKILL,{}).get("history",[]),
          "candidates":[{**{k:v for k,v in row.items() if k not in ("file","baseline_file")},"has_baseline":bool(row.get("baseline_file"))} for row in rel.list_candidates() if row["skill"]==SKILL],
          "counts":{split:sum(x["split"]==split for x in cases) for split in ("dev","test")}}
    if path=="/api/job": return store.get(data["id"])
    if path=="/api/version":
        d,m=rel._candidate(data["candidate"])
        if m["skill"]!=SKILL:raise ValueError("不是审查 SOP")
        return {"candidate":(d/"SKILL.md").read_text(encoding="utf-8-sig"),"baseline":(d/"baseline.SKILL.md").read_text(encoding="utf-8-sig") if m["base_sha256"] else ""}
    if path=="/api/example" and data.get("exercise_id"):
        return review_exercises.public_case(data["exercise_id"])
    if path=="/api/example":
        x=next(c for c in json.loads(Path(__file__).with_name("cases_v2.json").read_text(encoding="utf-8")) if c["split"]=="dev")
        return {k:x[k] for k in ("diff","context")}
    store.authorize(actor,"editor")
    if path in ("/api/judge-plan", "/api/judge"):
        plan, _ = review_judge.prepare(store.get(data["source"]))
        if path == "/api/judge-plan":
            return plan
        if (not plan["max_calls"] or type(data.get("max_calls")) is not int
                or any(data.get(key) != plan[key] for key in ("max_calls", "input_sha256", "rubric_sha256"))):
            raise ValueError("需要确认当前语义复核内容和调用预算")
        return {"id": store.enqueue("judge", user, plan), "planned_calls": plan["max_calls"]}
    if path=="/api/review":
        prompt(data["diff"],data.get("context",""))
        files=data.get("files",[]);attachments(files)
        exercise_id=data.get("exercise_id")
        if exercise_id:
            fixture=review_exercises.public_case(exercise_id)
            if fixture!={"diff":data["diff"],"context":data.get("context",""),"files":files}:
                exercise_id=None  # Edited practice inputs become ordinary reviews.
        mode = "attachments" if files else "text"
        payload = {"diff": data["diff"], "context": data.get("context", ""), "files": files,
                   "check_locations": True, "exercise_id": exercise_id, "execution_mode": mode,
                   "version": snapshot(mode), "dataset_version": "v2", "output_profile": "auto"}
        if files:
            attachment_plan(payload)
        return {"id": store.enqueue("review", user, payload)}
    if path=="/api/cancel":return {"status":store.cancel(data["id"],actor)}
    if path=="/api/stage":
        body=data["instructions"]
        if not isinstance(body,str) or not body.strip() or len(body)>16000:raise ValueError("规则正文长度应为 1–16000")
        source=data.get("source","")
        if source and store.get(source)["kind"]!="review":raise ValueError("来源必须是审查任务")
        result=rel.stage_content(("---\nname: "+SKILL+"\ndescription: Python 后端变更审查\ncontext: inline\n---\n"+body.strip()+"\n").encode(),actor=user,evidence=source)
        store.audit(user,"stage",result["candidate_id"])
        return {"candidate":result["candidate_id"],"status":result["status"]}
    if path in ("/api/eval","/api/validate","/api/publish"):
        cid=data["candidate"]
        d,m=rel._candidate(cid)
        if m["skill"]!=SKILL:raise ValueError("不是审查 SOP")
    if path=="/api/eval":
        split=data["split"]
        ver=data.get("dataset_version","v2")
        if ver in agent_regression.SUITES:
            agent_regression.check_plan(m, split, data.get("max_calls"))
            payload = {"candidate": cid, "split": split, "max_calls": data["max_calls"],
                       "dataset_version": ver, "dataset_id": agent_regression.dataset_id(ver)}
            return {"id": store.enqueue("eval", user, payload), "planned_tasks": agent_regression.TASKS,
                    "max_calls": agent_regression.MAX_CALLS}
        if split not in ("dev","test"):raise ValueError("无效数据集")
        body=dataset(ver)
        profile=data.get("output_profile","auto")
        if profile not in ("auto","portable-v2","deepseek-json-v2"):raise ValueError("无效输出方案")
        n=sum(c["split"]==split for c in body["cases"])*3*(3 if m["base_sha256"] else 2)
        if type(data.get("max_calls")) is not int or not n<=data["max_calls"]<=300:raise ValueError(f"预计 {n} 次模型请求，请明确设置本次请求预算（最多 300）")
        rel._check_base(m)
        return {"id":store.enqueue("eval",user,{"candidate":cid,"split":split,"max_calls":data["max_calls"],"dataset_version":ver,"dataset_id":bench.digest(body),"output_profile":profile}),"planned_calls":n}
    store.authorize(actor,"publisher")
    if path=="/api/validate":
        job=store.get(data["job"])
        if job["kind"]!="eval" or job["status"]!="done" or job["payload"]["candidate"]!=cid or job["payload"]["split"]!="test":
            raise ValueError("必须选择该候选已完成的 test 评测任务")
        r=rel.validate_candidate(cid,store.root()/"bench"/"runs"/job["result"]["run_id"])
        store.audit(user,"validate:"+r["status"],cid);return r
    if path=="/api/publish":
        r=rel.publish_candidate(cid);store.audit(user,"publish",r["revision_id"]);return r
    if path=="/api/rollback":
        r=rel.rollback_skill(SKILL,to_revision=data.get("revision") or None);store.audit(user,"rollback",r["revision_id"] or "inactive");return r
    raise ValueError("未知操作")

class Handler(BaseHTTPRequestHandler):
    def send(self,status,raw,kind="application/json; charset=utf-8"):
        if not isinstance(raw,bytes):raw=json.dumps(raw,ensure_ascii=False).encode()
        self.send_response(status);self.send_header("Content-Type",kind);self.send_header("Cache-Control","no-store")
        self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
    def do_GET(self):
        if self.path=="/":self.send(200,Path(__file__).with_name("workbench.html").read_bytes(),"text/html; charset=utf-8")
        else:self.send(404,{"error":"not found"})
    def do_POST(self):
        try:
            auth=self.headers.get("Authorization","")
            actor=store.authenticate(auth[7:]) if auth.startswith("Bearer ") else None
            if not actor:return self.send(401,{"error":"成员密钥无效"})
            size=int(self.headers.get("Content-Length","0"))
            if not 0<=size<=524288:return self.send(413,{"error":"请求过大"})
            data=json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(data,dict):raise ValueError("请求必须为对象")
            self.send(200,dispatch(urlsplit(self.path).path,data,actor))
        except PermissionError as e:self.send(403,{"error":str(e)})
        except (ValueError,KeyError,TypeError,OSError) as e:self.send(400,{"error":str(e)})
        except Exception:self.send(500,{"error":"内部错误"})
    def log_message(self,*args):pass

def worker(stop):
    with store.db() as c:c.execute("UPDATE jobs SET status='interrupted',error='服务中断；不自动重放' WHERE status='running'")
    while not stop.is_set():
        with store.db() as c:
            row=c.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row:c.execute("UPDATE jobs SET status='running' WHERE id=? AND status='queued'",(row[0],))
        if not row:
            stop.wait(.3);continue
        key=row[0]
        if store.get(key)["status"]!="running":continue
        try:
            with subprocess.Popen([sys.executable,"-X","utf8","-B","-m","agentforge.jobs",key,"--owned"],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) as proc:
                import time
                deadline=time.monotonic()+(3600 if store.get(key)["kind"] in ("eval", "judge") else 150)
                while proc.poll() is None:
                    if stop.is_set() or store.get(key)["cancel"] or time.monotonic()>deadline:
                        proc.kill();proc.wait()
                        with store.db() as c:c.execute("UPDATE jobs SET status=?,error='停止等待，已发出的请求可能产生费用' WHERE id=? AND status='running'",("interrupted" if stop.is_set() else "cancelled" if store.get(key)["cancel"] else "timeout",key))
                        break
                    stop.wait(.25)
        finally:
            with store.db() as c:c.execute("UPDATE jobs SET status='failed',error='worker 意外退出' WHERE id=? AND status='running'",(key,))

def main():
    parser=argparse.ArgumentParser()
    sub=parser.add_subparsers(dest="action",required=True)
    a=sub.add_parser("member");a.add_argument("name");a.add_argument("role",choices=["viewer","editor","publisher"])
    a=sub.add_parser("serve");a.add_argument("--port",type=int,default=8765)
    args=parser.parse_args();store.init()
    if args.action=="member":print(store.member(args.name,args.role));return
    from .lock import server_lock
    with server_lock(store.root()/"server.lock"), ThreadingHTTPServer(("127.0.0.1",args.port),Handler) as http:
        stop=threading.Event();t=threading.Thread(target=worker,args=(stop,));t.start()
        try:
            print(f"AgentForge http://127.0.0.1:{args.port}",flush=True);http.serve_forever()
        except KeyboardInterrupt:pass
        finally:stop.set();t.join()
if __name__=="__main__":main()
