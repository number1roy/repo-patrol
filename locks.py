"""Bounded waiting for short maintenance operations on macOS."""

from contextlib import contextmanager
import fcntl
import time
import os


class Busy(TimeoutError):
    pass


@contextmanager
def acquire(path, seconds=30):
    deadline = time.monotonic() + seconds
    with path.open("a+") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    handle.seek(0)
                    raise Busy(
                        f"{path.name} 等待超时，持有者 {handle.read(100) or '未知'}"
                    ) from None
                time.sleep(min(0.2, left))
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
