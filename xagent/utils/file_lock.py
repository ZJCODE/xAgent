"""Cross-process file locks and cancellation-safe writes for memory stores."""

import asyncio
import errno
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import IO

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX platforms
    msvcrt = None


def acquire_file_lock(path: Path, cancelled: threading.Event | None = None) -> IO[str] | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = path.open("a+", encoding="utf-8")
    try:
        while cancelled is None or not cancelled.is_set():
            try:
                _lock_file(lock_file, nonblocking=cancelled is not None)
                return lock_file
            except BlockingIOError:
                if cancelled is None:
                    raise
                cancelled.wait(0.05)
        lock_file.close()
        return None
    except Exception:
        lock_file.close()
        raise


def _lock_file(lock_file: IO[str], nonblocking: bool = False) -> None:
    if fcntl is not None:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(lock_file.fileno(), flags)
        return
    if msvcrt is not None:
        lock_file.seek(0)
        if not lock_file.read(1):
            lock_file.write("\0")
            lock_file.flush()
        lock_file.seek(0)
        mode = msvcrt.LK_NBLCK if nonblocking else msvcrt.LK_LOCK
        try:
            msvcrt.locking(lock_file.fileno(), mode, 1)
        except PermissionError as exc:
            if nonblocking and exc.errno == errno.EACCES:
                raise BlockingIOError from exc
            raise
        return
    raise RuntimeError("No supported file locking implementation is available")


def release_file_lock(lock_file: IO[str]) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        lock_file.close()


async def drain_task(task: asyncio.Task):
    """Wait through repeated cancellation until the worker has stopped."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def finish_write(operation, *, logger: logging.Logger | None = None):
    """Keep the caller's lock until its disk operation has finished."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await drain_task(task)
        except Exception:
            if logger is None:
                raise
            logger.exception("Disk operation failed during shutdown")
        raise


@asynccontextmanager
async def hold_file_lock(acquire, release=release_file_lock):
    """Cancel pending acquisition and release a handle won during cancellation."""
    cancelled = threading.Event()
    acquisition = asyncio.create_task(asyncio.to_thread(acquire, cancelled))
    lock_handle = None
    try:
        try:
            lock_handle = await asyncio.shield(acquisition)
        except asyncio.CancelledError:
            cancelled.set()
            lock_handle = await drain_task(acquisition)
            raise
        yield
    finally:
        if lock_handle is not None:
            await finish_write(asyncio.to_thread(release, lock_handle), logger=logging.getLogger(__name__))
