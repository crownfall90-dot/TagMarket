"""Cross-process lock for accounts.json read/modify/write transactions."""
import functools
import os
import threading
from contextlib import contextmanager

_mutex = threading.RLock()
_local = threading.local()


@contextmanager
def locked(path):
    key = os.path.normcase(os.path.abspath(path))
    with _mutex:
        depths = getattr(_local, "depths", None)
        if depths is None:
            depths = {}
            _local.depths = depths
        if depths.get(key, 0):
            depths[key] += 1
            try:
                yield
            finally:
                depths[key] -= 1
            return
        os.makedirs(os.path.dirname(key), exist_ok=True)
        with open(path + ".lock", "a+b") as handle:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            depths[key] = 1
            try:
                yield
            finally:
                depths.pop(key, None)
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def transaction(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        import accounts
        with locked(accounts.PATH):
            return fn(*args, **kwargs)
    return wrapped
