"""跨进程锁：显式补录与后台处理不能同时覆盖同一条记录。"""
import fcntl
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def file_lock(key: str, blocking=True):
    root = Path(os.getenv("LISTEN_LOCK_DIR") or str(Path.home() / ".listen_watch/locks")).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    path = root / (hashlib.sha256(key.encode()).hexdigest() + ".lock")
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)
