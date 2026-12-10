"""Durable per-project workspace. Keys are high-entropy bearer credentials."""
import hashlib, secrets, sqlite3, json
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

def root():
    p=Path.cwd()/".bear"/"review-platform"
    p.mkdir(parents=True, exist_ok=True)
    return p

@contextmanager
def db():
    conn=sqlite3.connect(root()/"platform.sqlite3",timeout=10)
    conn.row_factory=sqlite3.Row
    try:
        with conn: yield conn
    finally: conn.close()

def init():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS members(name TEXT PRIMARY KEY, role TEXT NOT NULL, digest TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,kind TEXT,actor TEXT,payload TEXT,status TEXT,result TEXT,error TEXT,
        created TEXT DEFAULT CURRENT_TIMESTAMP, cancel INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,actor TEXT,action TEXT,target TEXT,created TEXT DEFAULT CURRENT_TIMESTAMP);
        """)
def member(name,role):
    if not name.strip() or role not in ("viewer","editor","publisher"): raise ValueError("无效成员或角色")
    token=secrets.token_urlsafe(32)
    with db() as c:
        c.execute("INSERT INTO members VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET role=excluded.role,digest=excluded.digest",
                  (name,role,hashlib.sha256(token.encode()).hexdigest()))
    return token
def authenticate(token):
    with db() as c:
        row=c.execute("SELECT name,role FROM members WHERE digest=?",(hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
    return dict(row) if row else None
def authorize(actor,role):
    if ["viewer","editor","publisher"].index(actor["role"])<["viewer","editor","publisher"].index(role):
        raise PermissionError("当前角色无权执行此操作")
def audit(actor,action,target):
    with db() as c:c.execute("INSERT INTO audit(actor,action,target) VALUES(?,?,?)",(actor,action,target))
def enqueue(kind,actor,payload):
    key=uuid4().hex
    with db() as c:
        c.execute("INSERT INTO jobs(id,kind,actor,payload,status) VALUES(?,?,?,?, 'queued')",(key,kind,actor,json.dumps(payload,ensure_ascii=False)))
    return key
def get(key):
    with db() as c: row=c.execute("SELECT * FROM jobs WHERE id=?",(key,)).fetchone()
    if not row: raise ValueError("找不到任务")
    obj=dict(row)
    for k in ("payload","result"): obj[k]=json.loads(obj[k]) if obj[k] else {}
    return obj
def cancel(key,actor):
    j=get(key)
    if actor["name"]!=j["actor"] and actor["role"]!="publisher": raise PermissionError("只能取消自己的任务")
    with db() as c:
        c.execute("UPDATE jobs SET cancel=1,status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END WHERE id=? AND status IN ('queued','running')",(key,))
    return get(key)["status"]
