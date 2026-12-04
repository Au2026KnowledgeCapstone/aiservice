import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.core.auth import require_service_token
from app.core.config import settings
from app.core.telemetry import configure_logging, configure_telemetry, RequestTelemetryMiddleware
from app.callbacks.worker import DeliveryWorker
from app.jobs.runner import JobRunner
from app.jobs.live_view import LiveViewHub
from app.jobs.store import JobConflict, job_status
from app.schemas.jobs import JobEnvelope
from engines.registry import build_engine
from app.provider import MeteredProvider
from app.ai_transport import OpenAITransport
from app.operations.service import Operations
from app.operations.schemas import ExtractionRequest, ExtractionResponse, VerificationRequest, VerificationResponse
from app.operations.discovery import DiscoveryAccepted, DiscoveryRequest, DiscoveryStatus
from app.operations.errors import OperationError


def create_app(config=None, sessions=None, engine_factory=build_engine, callback_client=None, start_delivery=True, provider_factory=None, operations_factory=Operations) -> FastAPI:
    # Before anything can log: uvicorn's access logger would otherwise write
    # every raw path *and query string* to stdout. uvicorn configures logging
    # in Config.__init__, before it imports this module, so disabling it here
    # is not undone. The Dockerfile also passes --no-access-log.
    configure_logging()

    @asynccontextmanager
    async def lifespan(application):
        resolved = config or settings()
        application.state.config = resolved
        configure_telemetry(resolved)
        db_engine = None
        factory = sessions
        if factory is None:
            db_engine = create_engine(resolved.database_url, pool_pre_ping=True)
            factory = sessionmaker(bind=db_engine, expire_on_commit=False)
        application.state.operations = operations_factory(resolved, factory)
        await application.state.operations.startup()
        resolved_provider_factory = provider_factory
        if resolved_provider_factory is None:
            transport = OpenAITransport(resolved) if resolved.ai_api_key else None
            resolved_provider_factory = lambda provider_sessions, job_id: MeteredProvider(
                provider_sessions, job_id, transport,
            )
        application.state.live_views = LiveViewHub()
        application.state.runner = JobRunner(resolved, factory, engine_factory, resolved_provider_factory, application.state.live_views)
        application.state.operations.semaphore = application.state.runner.semaphore
        application.state.delivery = DeliveryWorker(resolved, factory, callback_client)
        if start_delivery:
            await application.state.delivery.start()
        try:
            yield
        finally:
            await application.state.operations.shutdown()
            await application.state.runner.shutdown()
            await application.state.delivery.shutdown()
            if db_engine is not None:
                await asyncio.to_thread(db_engine.dispose)

    application = FastAPI(title="BlindSpot AI Service", version="0.1.0", lifespan=lifespan)
    application.add_middleware(RequestTelemetryMiddleware)
    if config is not None:
        application.dependency_overrides[settings] = lambda: config

    @application.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's default missing-field errors echo the entire input envelope.
        # Return useful field errors without reflecting credentials or job tokens.
        return JSONResponse(status_code=422, content={"detail": [
            {key: error[key] for key in ("type", "loc", "msg")}
            for error in exc.errors()
        ]})

    @application.exception_handler(OperationError)
    async def operation_error(request, exc):
        if request.url.path == "/v1/imports" and exc.status == 502:
            # Extraction errors contain only server-authored descriptions or Pydantic
            # field locations/types. Never log the provider body or document text.
            logging.getLogger("aiservice.extraction").warning(
                "Import extraction failed: %s", exc.message,
                extra={"status_code": exc.status, "error_type": "OperationError"})
        return JSONResponse(status_code=exc.status, content={"detail": exc.message})

    @application.post("/v1/imports", response_model=ExtractionResponse, dependencies=[Depends(require_service_token)])
    async def extract_documents(body: ExtractionRequest, request: Request):
        return await request.app.state.operations.run("import", body)

    @application.post("/v1/environments/verify", response_model=VerificationResponse, dependencies=[Depends(require_service_token)])
    async def verify_login(body: VerificationRequest, request: Request):
        return await request.app.state.operations.run("verify", body)

    @application.post("/v1/discoveries", status_code=status.HTTP_202_ACCEPTED, response_model=DiscoveryAccepted, dependencies=[Depends(require_service_token)])
    async def discover_application(body: DiscoveryRequest, request: Request):
        return await request.app.state.operations.start_discovery(body)

    @application.get("/v1/discoveries/{discovery_id}", response_model=DiscoveryStatus, dependencies=[Depends(require_service_token)])
    async def discovery_status(discovery_id: str, request: Request):
        return await request.app.state.operations.discovery_status(discovery_id)

    @application.post("/v1/discoveries/{discovery_id}/cancel", response_model=DiscoveryStatus, dependencies=[Depends(require_service_token)])
    async def cancel_discovery(discovery_id: str, request: Request):
        return await request.app.state.operations.cancel_discovery(discovery_id)

    @application.get("/health")
    @application.get("/heath", include_in_schema=False)
    async def health(resolved=Depends(settings)) -> dict[str, str]:
        return {"status": "ok", "engine": resolved.engine}

    @application.post(
        "/v1/jobs", status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_service_token)],
    )
    async def submit_job(envelope: JobEnvelope, request: Request) -> dict:
        runner = request.app.state.runner
        if runner.stopping:
            raise HTTPException(503, "Service is shutting down.")
        # Resolve defaults before persistence so retries compare effective engines.
        envelope = envelope.model_copy(update={"engine": envelope.engine or runner.config.engine})
        try:
            created = await runner.admit(envelope)
        except JobConflict:
            raise HTTPException(409, "Job ID already exists with a different envelope.") from None
        except SQLAlchemyError:
            raise HTTPException(503, "Job storage is unavailable.") from None
        current = await asyncio.to_thread(job_status, runner.sessions, envelope.job_id)
        return {"job_id": envelope.job_id, "run_id": envelope.run_id,
                "duplicate": not created, "status": current}

    @application.post("/v1/jobs/{job_id}/cancel", dependencies=[Depends(require_service_token)])
    async def cancel_job(job_id: str, request: Request) -> dict:
        runner = request.app.state.runner
        status = await runner.cancel(job_id)
        if status is None:
            raise HTTPException(404, "Job not found.")
        return {"job_id": job_id, "status": status}

    @application.websocket("/v1/live/{run_id}")
    async def live_view(websocket: WebSocket, run_id: str):
        from secrets import compare_digest

        supplied = websocket.headers.get("authorization", "")
        service_token = websocket.app.state.config.service_token
        expected = "Bearer " + service_token
        if not service_token or not compare_digest(supplied, expected):
            await websocket.close(code=4401, reason="Unauthorized")
            return
        await websocket.accept()
        hub = websocket.app.state.live_views
        try:
            async for message in hub.stream(run_id):
                await websocket.send_json(message)
                if message == {"type": "state", "state": "finished"}:
                    break
        except Exception:
            pass
        finally:
            await websocket.close()

    return application


app = create_app()
