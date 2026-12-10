from contextlib import contextmanager
import os
@contextmanager
def server_lock(path):
    with path.open("a+b") as f:
        if not path.stat().st_size:f.write(b"0");f.flush()
        f.seek(0)
        try:
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as e:raise SystemExit("当前项目已有 AgentForge 服务") from e
        try:yield
        finally:
            if os.name=="nt":
                f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(f.fileno(),fcntl.LOCK_UN)
