"""Exercise the packaged UI with the real local API in an empty workspace. No worker."""
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from http.server import ThreadingHTTPServer

UI = Path(__file__).resolve().parents[1]
ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else UI.parent
sys.path.insert(0, str(ROOT))


def smoke(tmp):
    browser_env = os.environ.copy()
    os.chdir(tmp)
    os.environ.update(HOME=tmp, USERPROFILE=tmp)
    from agentforge.app import Handler, store
    path = Path(".bear/skills/python-change-review/SKILL.md")
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: python-change-review\ndescription: Demo\ncontext: inline\n---\nCheck changed lines.\n", encoding="utf-8")
    store.init()
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(["node", "tests/smoke.mjs", str(server.server_port)], cwd=UI, env=browser_env,
                           input=store.member("tester", "publisher"), text=True, check=True, timeout=90)
            with store.db() as conn:
                rows = conn.execute("select kind,status from jobs order by rowid").fetchall()
            assert list(map(tuple, rows)) == [("review", "cancelled"), ("eval", "cancelled")]
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    here = Path.cwd()
    with tempfile.TemporaryDirectory() as directory:
        try:
            smoke(directory)
        finally:
            os.chdir(here)
