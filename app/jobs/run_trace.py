"""Sanitized, durable per-run diagnostic events."""
import asyncio
import logging

from pydantic import BaseModel, ConfigDict, Field

from app.callbacks.store import execution_event

logger = logging.getLogger(__name__)


class RunTracePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: str = Field(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_.-]*$")
    status: str = Field(pattern=r"^(started|succeeded|failed|info)$")
    message: str = Field(min_length=1, max_length=300)
    duration_ms: int | None = Field(default=None, ge=0, le=3_600_000)
    requirement_index: int | None = Field(default=None, ge=1, le=10)
    action_index: int | None = Field(default=None, ge=1, le=15)
    action_type: str | None = Field(default=None, max_length=32)
    host: str | None = Field(default=None, max_length=253)
    endpoint: str | None = Field(default=None, max_length=120)
    http_status: int | None = Field(default=None, ge=100, le=599)
    error_type: str | None = Field(default=None, max_length=80)


class RunTrace:
    """Writes safe step records to the existing durable execution callback outbox."""

    def __init__(self, runner, job_id: str):
        self.runner = runner
        self.job_id = job_id
        self._count = 0
        self._seen_network: set[tuple[str, str, int | None]] = set()
        self._tasks: set[asyncio.Task] = set()

    async def emit(self, step: str, status: str, message: str, **details) -> None:
        network_key = (details.get("host", ""), details.get("endpoint", ""), details.get("http_status"))
        if step.startswith(("browser.network", "auth.firebase")):
            if network_key in self._seen_network:
                return
            self._seen_network.add(network_key)
        if self._count >= 300:
            return
        try:
            payload = RunTracePayload(
                step=step, status=status, message=message, **details
            ).model_dump(exclude_none=True)
        except Exception:
            logger.warning("Discarded malformed run trace event")
            return
        try:
            await self.runner.db_call(self._write, payload)
            self._count += 1
        except Exception:
            # Diagnostics must not prevent the test run from completing.
            logger.warning("Could not persist a run trace event")

    def schedule(self, step: str, status: str, message: str, **details) -> None:
        task = asyncio.create_task(self.emit(step, status, message, **details))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def flush(self) -> None:
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    def _write(self, payload: dict) -> None:
        with self.runner.sessions.begin() as db:
            execution_event(db, self.job_id, "run.log", payload)
