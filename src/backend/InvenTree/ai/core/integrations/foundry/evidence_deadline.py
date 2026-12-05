"""Bound the caller independently of a slow Django worker or transport cancellation."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor


async def by_deadline(factory, until):
    """Wait at most the remaining monotonic budget; late results have no consumer."""
    loop = asyncio.get_running_loop()
    if loop.time() >= until:
        raise TimeoutError
    task = loop.create_task(factory())
    try:
        done, _ = await asyncio.wait((task,), timeout=max(0.0, until - loop.time()))
        if not done or loop.time() >= until:
            raise TimeoutError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())


_decoders = ThreadPoolExecutor(max_workers=4, thread_name_prefix="diagnostic-decode")
_slots = threading.BoundedSemaphore(4)


async def decode_offloop(fn, *args):
    # No executor backlog retaining bodies; a cancelled waiter does not release
    # a CPU slot until the actual bounded parse has finished. No request context
    # (or credential/session object) is copied into the decoder thread.
    if not _slots.acquire(blocking=False):
        raise ValueError("Diagnostic evidence unavailable")
    try:
        future = _decoders.submit(fn, *args)
    except BaseException:
        _slots.release()
        raise
    future.add_done_callback(lambda _: _slots.release())
    return await asyncio.wrap_future(future)
