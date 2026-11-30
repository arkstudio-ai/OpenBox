"""Interruptible iteration over a provider stream."""
import asyncio
import contextlib


async def iter_until_abort(stream, abort: asyncio.Event):
    """Yield stream events until exhaustion OR abort — whichever comes first.

    The old `async for … if abort.is_set(): break` pattern only noticed an
    abort after the NEXT chunk arrived, so a model silently composing a long
    tool call ignored the stop button for the whole silence. Racing each
    __anext__ against abort.wait() reacts immediately, and closing the
    generator tears down the provider's HTTP stream — opencode's AbortSignal
    semantics (its abort cancels the in-flight request, not just a flag).
    """
    if abort.is_set():
        await stream.aclose()
        return
    abort_task = asyncio.create_task(abort.wait())
    next_task = None
    try:
        while True:
            next_task = asyncio.create_task(anext(stream))
            done, _ = await asyncio.wait({next_task, abort_task}, return_when=asyncio.FIRST_COMPLETED)
            if next_task not in done:
                next_task.cancel()
                with contextlib.suppress(BaseException):
                    await next_task
                with contextlib.suppress(BaseException):
                    await stream.aclose()
                return
            try:
                event = next_task.result()
            except StopAsyncIteration:
                return
            yield event
            if abort.is_set():
                with contextlib.suppress(BaseException):
                    await stream.aclose()
                return
    finally:
        # The consumer can itself be cancelled (shutdown/preemption), not
        # only signalled through `abort`. Do not leave its provider anext
        # running when the owning turn has gone away.
        if next_task is not None:
            if not next_task.done():
                next_task.cancel()
            with contextlib.suppress(BaseException):
                await next_task
        abort_task.cancel()
        with contextlib.suppress(BaseException):
            await abort_task
        with contextlib.suppress(BaseException):
            await stream.aclose()
