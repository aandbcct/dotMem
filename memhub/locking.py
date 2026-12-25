"""跨进程的独占文件锁。"""
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import portalocker


@contextmanager
def exclusive_file(path: Path, *, wait: bool = True) -> Iterator[None]:
    with path.open("a") as handle:
        flags = portalocker.LOCK_EX
        if not wait:
            flags |= portalocker.LOCK_NB
        while True:
            try:
                portalocker.lock(handle, flags)
                break
            except portalocker.exceptions.AlreadyLocked:
                # Windows 的阻塞锁一次等待有限，只在明确竞争时继续等。
                if not wait:
                    raise
        try:
            yield
        finally:
            portalocker.unlock(handle)
