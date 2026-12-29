import asyncio,json,os,tempfile,threading,unittest,urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from agentforge import app,store,review,jobs
from agents import skill_benchmark as bench,skill_release as rel

class FakeAPI(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        events=self.server.events;events.append(data)
        text='{"findings":[]}'
        self.send_response(200)
        if data.get("stream"):
            self.send_header("Content-Type","text/event-stream");self.end_headers()
            if not any(m["role"]=="tool" for m in data["messages"]):
                delta={"role":"assistant","tool_calls":[{"index":0,"id":"call1","type":"function","function":{"name":"read_file","arguments":'{"file_path":"snippet.py"}'}}]};end="tool_calls"
            else:delta={"role":"assistant","content":text};end="stop"
            x={"id":"r","object":"chat.completion.chunk","created":1,"model":"fixture","choices":[{"index":0,"delta":delta,"finish_reason":end}]}
            self.wfile.write(("data: "+json.dumps(x)+"\n\ndata: [DONE]\n\n").encode())
        else:
            self.send_header("Content-Type","application/json");self.end_headers()
            self.wfile.write(json.dumps({"id":"r","model":"fixture","object":"chat.completion","created":1,"usage":{"prompt_tokens":9,"completion_tokens":2},"choices":[{"index":0,"message":{"role":"assistant","content":text},"finish_reason":"stop"}]}).encode())

class Platform(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.prev=Path.cwd();os.chdir(self.tmp.name);store.init()
        self.actor={"name":"alice","role":"editor"};self.pub={"name":"p","role":"publisher"}
    def tearDown(self):
        os.chdir(self.prev);self.tmp.cleanup()
    def test_roles_and_candidate_boundary(self):
        key=store.member("p","publisher");self.assertEqual(store.authenticate(key),self.pub)
        self.assertIsNone(store.authenticate("guess"))
        with self.assertRaises(PermissionError):app.dispatch("/api/stage",{},dict(name="v",role="viewer"))
        before=jobs.snapshot()
        c=app.dispatch("/api/stage",{"instructions":"spot null"},self.actor)["candidate"]
        self.assertEqual(jobs.snapshot(),before)
        with self.assertRaises(PermissionError):app.dispatch("/api/publish",{"candidate":c},self.actor)
        with self.assertRaises(rel.ReleaseError):app.dispatch("/api/publish",{"candidate":c},self.pub)
        with self.assertRaises(ValueError):app.dispatch("/api/eval",dict(candidate=c,split="test",max_calls=1),self.actor)
    def test_data_scores(self):
        cases=review.dataset()["cases"]
        self.assertEqual(len(cases),40)
        self.assertEqual(len({c["group"] for c in cases if c["split"]=="test"}),14)
        for c in cases:
            expected=c["checks"][0]["expected"];answer=json.dumps({"findings":[dict(file=f,line=l,category=k,reason="why",suggestion="fix") for f,l,k in expected]})
            self.assertTrue(bench.grade(answer,c["checks"])["task_success"])
            self.assertEqual(bench.grade('{"findings":[]}',c["checks"])["task_success"],not expected)
            self.assertFalse(bench.grade("{}",c["checks"])["task_success"])
    def test_project_and_actor(self):
        key=app.dispatch("/api/review",dict(diff="+something"),self.actor)["id"]
        with self.assertRaises(PermissionError):store.cancel(key,dict(name="other",role="editor"))
        self.assertEqual(store.cancel(key,self.actor),"cancelled")
        Path("other").mkdir();os.chdir("other");store.init()
        self.assertFalse(app.dispatch("/api/state",{},self.pub)["jobs"])
    def test_attachment_validation(self):
        for name in ["../secrets.py","CON.py","bad.txt","C:/a.py"]:
            with self.assertRaises(ValueError):jobs.attachments([dict(name=name,text="abc")])
    def test_fixture_release_roundtrip_in_disposable_project(self):
        # This deterministic generator ONLY exercises integration in a tempdir.
        # Its scores are not evidence of model performance.
        c=app.dispatch("/api/stage",{"instructions":"fixture rule"},self.actor)["candidate"]
        d,m=rel._candidate(c);ds=review.dataset()
        cases={x["messages"][0]["content"]:x for x in ds["cases"]}
        async def generate(system,messages,cfg):
            target=cases[messages[0]["content"]]["checks"][0]["expected"]
            raw=json.dumps({"findings":[dict(file=f,line=l,category=k,reason="fixture",suggestion="fixture") for f,l,k in target]})
            return bench.Generation(raw if "fixture rule" in system else '{"findings":[]}',finish_reason="stop")
        report=asyncio.run(bench.run_benchmark({"dataset":ds,"dataset_id":bench.digest(ds)},
            {"no_skill":bench.skill_snapshot(None),"candidate":bench.skill_snapshot(d/"SKILL.md")},
            generate,settings={"model":"offline-integration-fixture","temperature":0,"tools_enabled":False},
            output=store.root()/"bench",split="test"))
        key=store.enqueue("eval","alice",{"candidate":c,"split":"test"})
        with store.db() as db:db.execute("UPDATE jobs SET status='done',result=? WHERE id=?",(json.dumps({"run_id":report["run_id"]}),key))
        self.assertTrue(app.dispatch("/api/validate",{"candidate":c,"job":key},self.pub)["ok"])
        self.assertEqual(jobs.snapshot()["revision"],"no_skill")
        rev=app.dispatch("/api/publish",{"candidate":c},self.pub)["revision_id"]
        self.assertEqual(jobs.snapshot()["revision"],rev)
        self.assertEqual(app.dispatch("/api/rollback",{},self.pub)["status"],"deactivated")
    def test_real_worker_http_and_tool_loop(self):
        with ThreadingHTTPServer(("127.0.0.1",0),FakeAPI) as provider:
            provider.events=[];threading.Thread(target=provider.serve_forever,daemon=True).start()
            env={"API":"http://127.0.0.1:"+str(provider.server_port),"APIKEY":"fixture-local","MODEL":"fixture","PYTHONUTF8":"1","PYTHONPATH":os.pathsep.join([str(Path(app.__file__).resolve().parent.parent),str(Path(__import__("agents.agent",fromlist=["Agent"]).__file__).resolve().parent.parent)])}
            with patch.dict(os.environ,env):
                with ThreadingHTTPServer(("127.0.0.1",0),app.Handler) as srv:
                    threading.Thread(target=srv.serve_forever,daemon=True).start()
                    stop=threading.Event();worker=threading.Thread(target=app.worker,args=(stop,));worker.start()
                    try:
                        tok=store.member("e","editor")
                        def call(name,body):
                            req=urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/"+name,data=json.dumps(body).encode(),headers={"Authorization":"Bearer "+tok})
                            return json.loads(urllib.request.urlopen(req,timeout=8).read())
                        for files in ([],[dict(name="snippet.py",text="VALUE = 42")]):
                            key=call("review",dict(diff="+return 42",files=files))["id"]
                            import time
                            end=time.monotonic()+40
                            while time.monotonic()<end:
                                row=call("job",{"id":key})
                                if row["status"] not in ("queued","running"):break
                                time.sleep(.15)
                            self.assertEqual(row["status"],"done",row.get("error"))
                            self.assertEqual(row["result"]["review"],{"findings":[]})
                        self.assertTrue(any("VALUE = 42" in m.get("content","") for r in provider.events for m in r["messages"] if m["role"]=="tool"))
                        self.assertEqual(provider.events[-2]["tools"][0]["function"]["parameters"]["properties"]["file_path"]["enum"],["snippet.py"])
                        self.assertNotIn("tools", provider.events[-1])
                        self.assertEqual(provider.events[-1]["temperature"], 0)
                    finally:stop.set();worker.join(8);srv.shutdown()
            provider.shutdown()

