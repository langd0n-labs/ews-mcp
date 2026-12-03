"""Bound the synchronous Exchange work submitted by async callers."""

import asyncio
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from functools import partial
from threading import Thread
from time import monotonic

from .exceptions import ExchangeBusyError, ToolTimeoutError


tool_deadline: ContextVar[float | None] = ContextVar("tool_deadline", default=None)
_active_pool: ContextVar["ExchangeWorkers | None"] = ContextVar("active_exchange_pool", default=None)


def check_tool_deadline() -> None:
    """Stop before starting more work after the caller's deadline."""
    deadline = tool_deadline.get()
    if deadline is not None and monotonic() >= deadline:
        raise ToolTimeoutError()


class ExchangeWorkers:
    def __init__(self, size: int, queue_depth: int):
        self._slots = asyncio.Semaphore(size)
        self._queue_depth = queue_depth
        self._waiting = 0
        self._closed = False

    async def run(self, operation, *args, **kwargs):
        check_tool_deadline()
        call = partial(operation, *args, **kwargs)
        if _active_pool.get() is self:
            # A tool can delegate to another tool using its current worker.
            return call()

        if self._closed:
            raise RuntimeError("Exchange workers are shut down")
        if self._slots.locked():
            if self._waiting >= self._queue_depth:
                raise ExchangeBusyError()
            self._waiting += 1
            try:
                await self._slots.acquire()
            finally:
                self._waiting -= 1
        else:
            await self._slots.acquire()
        try:
            if self._closed:
                raise RuntimeError("Exchange workers are shut down")
            check_tool_deadline()
            context = copy_context()
            context.run(_active_pool.set, self)
            completion = Future()
            completion.set_running_or_notify_cancel()

            def execute():
                try:
                    result = context.run(call)
                except BaseException as error:
                    completion.set_exception(error)
                else:
                    completion.set_result(result)

            # Admission controls concurrency. Daemon threads let the process
            # exit even when an Exchange call never releases its slot.
            Thread(target=execute, name="exchange", daemon=True).start()
            worker = asyncio.wrap_future(completion)
        except BaseException:
            self._slots.release()
            raise

        def release_slot(completed):
            self._slots.release()
            # Retrieve late errors even when the client has stopped waiting.
            if not completed.cancelled():
                completed.exception()

        worker.add_done_callback(release_slot)
        # Keep the slot until the synchronous call actually returns, even
        # when the MCP request is cancelled or reaches its deadline.
        return await asyncio.shield(worker)

    async def run_tool(self, execute, **kwargs):
        if _active_pool.get() is self:
            check_tool_deadline()
            return await execute(**kwargs)

        def execute_on_worker():
            return asyncio.run(execute(**kwargs))

        return await self.run(execute_on_worker)

    async def shutdown(self):
        self._closed = True
