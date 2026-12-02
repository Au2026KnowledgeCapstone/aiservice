"""Durable idempotency for synchronous operations; never reissue unknown model calls."""
import asyncio
import hashlib
import json
from datetime import timedelta
from sqlalchemy.exc import IntegrityError
from app.jobs.models import now
from app.operations.models import Operation, OperationUsage
from app.operations.discovery_models import DiscoveryJob
from app.operations.errors import OperationError
from app.operations.documents import normalize
from app.operations.extraction import Extractor
from app.operations.verification import BrowserVerifier
from app.operations.discovery import (
    ApplicationDiscoverer, DiscoveryAccepted, DiscoveryRequest, DiscoveryStatus,
)


class Operations:
    def __init__(self, config, sessions, extractor=None, verifier=None):
        self.config, self.sessions = config, sessions
        self.extractor = extractor or Extractor(config)
        self.verifier = verifier or BrowserVerifier(config)
        self.discoverer = ApplicationDiscoverer(config)
        self.semaphore = asyncio.Semaphore(config.max_concurrent_jobs)
        self.discovery_tasks = {}

    def _discovery_fingerprint(self, body):
        payload = body.model_dump(mode="json", exclude={"credentials"})
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def _create_discovery(self, body, fingerprint):
        with self.sessions() as db:
            try:
                db.add(Operation(request_id=body.request_id, kind="discover", fingerprint=fingerprint, status="processing"))
                db.add(DiscoveryJob(
                    discovery_id=body.request_id, fingerprint=fingerprint,
                    environment_id=body.environment_id, revision=body.revision,
                    status="queued", progress={"actions_completed": 0, "states_discovered": 0, "queue_remaining": 0, "steps": []},
                    usage={"input_tokens": 0, "output_tokens": 0, "amount_usd": "0", "model": self.config.ai_model if self.config.ai_api_key else None},
                ))
                db.commit()
                return True
            except IntegrityError:
                db.rollback()
                prior = db.get(Operation, body.request_id)
                job = db.get(DiscoveryJob, body.request_id)
                if prior is None or job is None:
                    raise
                if prior.kind != "discover" or prior.fingerprint != fingerprint or job.fingerprint != fingerprint:
                    raise OperationError("Discovery ID was reused with changed input.", 409) from None
                return False

    def _discovery_snapshot(self, discovery_id):
        with self.sessions() as db:
            job = db.get(DiscoveryJob, discovery_id)
            if job is None:
                raise OperationError("Discovery not found.", 404)
            return DiscoveryStatus(
                discovery_id=job.discovery_id, environment_id=job.environment_id,
                revision=job.revision, status=job.status, progress=job.progress,
                usage=job.usage, result=job.result, error=job.error,
            )

    def _discovery_running(self, discovery_id):
        with self.sessions.begin() as db:
            job = db.get(DiscoveryJob, discovery_id)
            if job is not None and job.status == "queued":
                job.status = "running"
                job.started_at = now()
                job.progress = {**job.progress, "current_step": "Waiting for an available browser worker"}
                job.updated_at = now()
                return True
            return False

    def _discovery_progress(self, discovery_id, event):
        with self.sessions.begin() as db:
            job = db.get(DiscoveryJob, discovery_id)
            if job is None or job.status != "running":
                return False
            values = dict(job.progress)
            step = event.get("step")
            steps = [*values.get("steps", []), {"event": event.get("event"), **(step or {})}]
            values.update({key: event[key] for key in ("actions_completed", "states_discovered", "queue_remaining") if key in event})
            values["steps"] = steps[-200:]
            if step:
                values["current_step"] = step.get("label") or step.get("url") or step.get("state")
            job.progress = values
            job.updated_at = now()
            usage = event.get("usage")
            if usage:
                job.usage = {**job.usage, **usage, "amount_usd": str(usage.get("amount_usd", 0))}
            return True

    def _finish_discovery(self, discovery_id, status, *, result=None, error=None):
        with self.sessions.begin() as db:
            job = db.get(DiscoveryJob, discovery_id)
            if job is None or job.status in {"finished", "failed", "cancelled", "interrupted"}:
                return
            job.status, job.result, job.error = status, result, error
            job.finished_at = now()
            job.updated_at = now()
            operation = db.get(Operation, discovery_id)
            if operation is not None:
                operation.status = "finished" if status == "finished" else "failed"
                operation.result = {"discovery_id": discovery_id, "status": status}
                operation.error = error

    def _recover_discoveries(self):
        stale_before = now() - timedelta(minutes=5)
        with self.sessions.begin() as db:
            jobs = db.query(DiscoveryJob).filter(
                DiscoveryJob.status.in_(("queued", "running")),
                DiscoveryJob.updated_at < stale_before,
            ).all()
            for job in jobs:
                job.status, job.error, job.finished_at = "interrupted", "DiscoveryInterrupted", now()
                job.updated_at = now()
                operation = db.get(Operation, job.discovery_id)
                if operation is not None:
                    operation.status, operation.error = "failed", "DiscoveryInterrupted"

    def _touch_discovery(self, discovery_id):
        with self.sessions.begin() as db:
            job = db.get(DiscoveryJob, discovery_id)
            if job is not None and job.status == "running":
                job.updated_at = now()

    async def startup(self):
        await asyncio.to_thread(self._recover_discoveries)

    async def start_discovery(self, body: DiscoveryRequest):
        self.discoverer.configured()
        fingerprint = self._discovery_fingerprint(body)
        try:
            created = await asyncio.to_thread(self._create_discovery, body, fingerprint)
        except OperationError:
            raise
        except Exception:
            raise OperationError("Discovery storage is unavailable.", 503) from None
        if created:
            task = asyncio.create_task(self._run_discovery(body), name=f"discovery:{body.request_id}")
            self.discovery_tasks[body.request_id] = task
            task.add_done_callback(lambda completed, key=body.request_id: self.discovery_tasks.pop(key, None))
        snapshot = await asyncio.to_thread(self._discovery_snapshot, body.request_id)
        return DiscoveryAccepted(discovery_id=body.request_id, status=snapshot.status)

    async def discovery_status(self, discovery_id):
        return await asyncio.to_thread(self._discovery_snapshot, discovery_id)

    async def cancel_discovery(self, discovery_id):
        task = self.discovery_tasks.get(discovery_id)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(self._finish_discovery, discovery_id, "cancelled", error="DiscoveryCancelled")
        return await self.discovery_status(discovery_id)

    async def _run_discovery(self, body):
        identifier = body.request_id
        heartbeat = None
        try:
            started = await asyncio.to_thread(self._discovery_running, identifier)
            if not started:
                return

            async def maintain_lease():
                while True:
                    await asyncio.sleep(20)
                    await asyncio.to_thread(self._touch_discovery, identifier)

            heartbeat = asyncio.create_task(maintain_lease(), name=f"discovery-heartbeat:{identifier}")
            async with self.semaphore:
                transport = self.discoverer._transport()
                usage = {"input_tokens": 0, "output_tokens": 0, "amount_usd": 0, "model": getattr(transport, "model", None)}

                async def progress(event):
                    event["usage"] = dict(usage)
                    active = await asyncio.to_thread(self._discovery_progress, identifier, event)
                    if not active:
                        raise asyncio.CancelledError

                result = await self.discoverer.discover(body, on_progress=progress, usage=usage)
                await asyncio.to_thread(self._finish_discovery, identifier, "finished", result=result)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.to_thread(self._finish_discovery, identifier, "cancelled", error="DiscoveryCancelled"))
            raise
        except Exception as error:
            await asyncio.to_thread(self._finish_discovery, identifier, "failed", error=type(error).__name__)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

    async def shutdown(self):
        tasks = tuple(self.discovery_tasks.items())
        for _, task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)
            await asyncio.gather(*(
                asyncio.to_thread(self._finish_discovery, identifier, "cancelled", error="DiscoveryCancelled")
                for identifier, _ in tasks
            ), return_exceptions=True)

    def claim(self, kind, body):
        fingerprint = hashlib.sha256(json.dumps(body.model_dump(mode="json", exclude={"credentials"}), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.sessions() as db:
            try:
                db.add(Operation(request_id=body.request_id, kind=kind, fingerprint=fingerprint, status='processing'))
                db.commit()
                return None
            except IntegrityError:
                db.rollback()
                prior = db.get(Operation, body.request_id)
                if prior is None:
                    raise
                if prior.fingerprint != fingerprint or prior.kind != kind:
                    raise OperationError("Request ID was reused with changed input.", 409)
                if prior.status == 'finished':
                    return prior.result
                # An interrupted provider call may already be billed. Never auto-resend.
                raise OperationError("Request is processing or requires operator review after failure.", 503)

    def usage(self, request_id, status, tokens=None):
        with self.sessions.begin() as db:
            row = db.get(OperationUsage, request_id)
            if row is None:
                row = OperationUsage(request_id=request_id, status='reserved', revision=1)
                db.add(row)
            if status != 'reserved':
                row.status, row.revision = status, 2
                if tokens:
                    row.input_tokens, row.output_tokens = tokens.get('input_tokens'), tokens.get('output_tokens')
            # No provider pricing is configured; amount remains explicitly unknown.

    def finish(self, identifier, result=None, error=None):
        with self.sessions.begin() as db:
            row = db.get(Operation, identifier)
            row.status = 'finished' if result is not None else 'failed'
            row.result = result
            row.error = type(error).__name__ if error else None

    async def run(self, kind, body):
        component = self.extractor if kind == 'import' else self.discoverer if kind == 'discover' else self.verifier
        component.configured()
        # Parse before reserving an operation/model call so invalid files are retryable.
        parsed = await asyncio.to_thread(normalize, body.documents) if kind == 'import' else None
        cached = await asyncio.to_thread(self.claim, kind, body)
        if cached is not None:
            return cached
        try:
            async with self.semaphore:
                if kind == 'import':
                    await asyncio.to_thread(self.usage, body.request_id, 'reserved')
                    result, tokens = await self.extractor.extract(body, *parsed)
                    await asyncio.to_thread(self.usage, body.request_id, 'succeeded', tokens)
                elif kind == 'discover':
                    result = await self.discoverer.discover(body)
                else:
                    result = await self.verifier.verify(body)
                serialized = result.model_dump(mode='json') if hasattr(result, 'model_dump') else result
                await asyncio.to_thread(self.finish, body.request_id, serialized)
                return serialized
        except BaseException as error:
            if kind == 'import':
                await asyncio.shield(asyncio.to_thread(self.usage, body.request_id, 'unknown'))
            await asyncio.shield(asyncio.to_thread(self.finish, body.request_id, None, error))
            if isinstance(error, (OperationError, asyncio.CancelledError)):
                raise
            raise OperationError("Operation execution failed.", 503) from None
