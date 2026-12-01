"""Small engine-side helper for recording bounded run lifecycle steps."""
import asyncio
from contextlib import asynccontextmanager
from time import monotonic


@asynccontextmanager
async def trace_step(trace, name: str, message: str, **details):
    started = monotonic()
    if trace is not None:
        await trace.emit(name, "started", message, **details)
    try:
        yield
    except asyncio.CancelledError:
        if trace is not None:
            await trace.emit(name, "failed", message, error_type="CancelledError", **details)
        raise
    except Exception as exc:
        if trace is not None:
            await trace.emit(
                name, "failed", message, error_type=type(exc).__name__,
                duration_ms=int((monotonic() - started) * 1000), **details,
            )
        raise
    else:
        if trace is not None:
            await trace.emit(
                name, "succeeded", message,
                duration_ms=int((monotonic() - started) * 1000), **details,
            )
