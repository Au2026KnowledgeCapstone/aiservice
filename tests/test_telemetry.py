import inspect
import json
import logging
from uuid import UUID, uuid4
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import sentry_sdk
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.dedupe import DedupeIntegration
from sentry_sdk.integrations.excepthook import ExcepthookIntegration
from sentry_sdk.transport import Transport
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings, _settings_from_sources
from app.core.db import Base
from app.core.telemetry import configure_telemetry, current_context, safe_path, scrub_event, scrub_log
from app.main import create_app


def test_disabled_without_dsn(monkeypatch):
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: pytest.fail("unexpected init"))
    assert configure_telemetry(Settings(database_url="sqlite://")) is False


def test_configuration_validation():
    for rate in (-1, 2, float("nan")):
        with pytest.raises(ValidationError):
            Settings(database_url="sqlite://", sentry_traces_sample_rate=rate)
    config = _settings_from_sources({"DATABASE_URL": "sqlite://", "SENTRY_TRACE_PROPAGATION_TARGETS": '["^https://backend[.]test/"]'})
    assert config.sentry_trace_propagation_targets == ["^https://backend[.]test/"]


def test_optional_telemetry_config_cannot_break_startup():
    base = {"DATABASE_URL": "sqlite://"}
    # Blank means "use the default", as the adjacent SENTRY_* keys document.
    assert _settings_from_sources({**base, "SENTRY_TRACE_PROPAGATION_TARGETS": ""}).sentry_trace_propagation_targets == []
    assert _settings_from_sources({**base, "SENTRY_TRACES_SAMPLE_RATE": ""}).sentry_traces_sample_rate == 0.1
    assert _settings_from_sources({**base, "SENTRY_ENVIRONMENT": ""}).sentry_environment == "development"
    # A bare or comma-separated regex is accepted rather than failing boot.
    assert _settings_from_sources({**base, "SENTRY_TRACE_PROPAGATION_TARGETS": r"^https://be\.test/"}).sentry_trace_propagation_targets == [r"^https://be\.test/"]
    assert _settings_from_sources({**base, "SENTRY_TRACE_PROPAGATION_TARGETS": "^https://a/, ^https://b/"}).sentry_trace_propagation_targets == ["^https://a/", "^https://b/"]
    # match_regex_list() calls re.search() unguarded on every outbound request,
    # so a pattern that does not compile is dropped, not propagated.
    assert _settings_from_sources({**base, "SENTRY_TRACE_PROPAGATION_TARGETS": "*** bad regex ("}).sentry_trace_propagation_targets == []
    assert _settings_from_sources({**base, "SENTRY_TRACE_PROPAGATION_TARGETS": '["^ok/", "(unclosed"]'}).sentry_trace_propagation_targets == ["^ok/"]
    # Parsing must not be keyed on the field name inside the generic loop.
    assert "sentry_trace_propagation_targets" not in inspect.getsource(_settings_from_sources)


def test_sdk_does_not_collect_pii_in_the_first_place():
    """A bare `False` leaves the SDK's default denylist mode on, and
    `include_local_variables` is ignored once `data_collection` is set."""
    assert configure_telemetry(Settings(database_url="sqlite://", sentry_dsn="https://public@localhost/1")) is True
    try:
        client = sentry_sdk.get_client()
        collection = client.options["data_collection"]
        assert collection["user_info"] is False
        assert collection["cookies"]["mode"] == "off"
        assert collection["http_headers"]["request"]["mode"] == "off"
        assert collection["url_query_params"]["mode"] == "off"
        assert collection["http_bodies"] == []
        # Frame locals on a failed job hold the job envelope: credentials,
        # target URL and prompts.
        assert collection["stack_frame_variables"] is False
        assert collection["frame_context_lines"] == 0
        assert collection["database_query_data"] is False
        # Job failures are captured from background tasks and the span/log
        # batchers buffer ~5s: without atexit a SIGTERM drops them, and without
        # excepthook a fatal startup exception is never reported.
        assert client.get_integration(AtexitIntegration) is not None
        assert client.get_integration(ExcepthookIntegration) is not None
        assert client.get_integration(DedupeIntegration) is not None
        # scrub_span only ever runs on transaction events, so the hook that
        # delivers them has to be wired for it to be anything but dead code.
        assert client.options["before_send_transaction"] is scrub_event
    finally:
        sentry_sdk.get_client().close()


def test_privacy_filters():
    # Job ids are UUIDs (BE dispatches `str(uuid4())`), which is what the path
    # sanitizer is expected to mask.
    job_id = "11111111-2222-3333-4444-555555555555"
    event = scrub_event({"user": {"email": "sensitive"}, "extra": {"prompt": "sensitive"},
        "request": {"url": f"https://target.test/v1/jobs/{job_id}/cancel?token=sensitive", "data": "sensitive", "headers": {"authorization": "sensitive"}},
        "exception": {"values": [{"type": "RuntimeError", "value": "sensitive", "stacktrace": {"frames": [{"function": "run", "vars": {"password": "sensitive"}}]}}]},
        "threads": {"values": [{"stacktrace": {"frames": [{"function": "run", "vars": {"credentials": "sensitive"}, "pre_context": ["sensitive"]}]}}]},
        "spans": [{"op": "db", "description": "sensitive", "data": {"query": "sensitive"}}]})
    assert "sensitive" not in json.dumps(event)
    assert event["request"]["url"] == "/v1/jobs/{id}/cancel"
    assert scrub_log({"body": "sensitive"}) is None


def test_scrubber_does_not_label_job_failures_as_http_requests():
    # The dominant error path is a background job failure, which has no request
    # context. Fabricating one reports it as an HTTP request to "/".
    event = scrub_event({"exception": {"values": [{"type": "RuntimeError", "value": "sensitive"}]}})
    assert "request" not in event
    assert "contexts" not in event
    # safe_path must be None-safe: raising inside before_send makes the SDK drop
    # the whole event, so a missing URL would silently lose the report.
    assert scrub_event({"request": {"method": "POST"}})["request"] == {"method": "POST", "url": "/"}
    assert safe_path(None) == "/"


def test_route_names_stay_distinct_and_identifiers_stay_masked():
    app = create_app(Settings(database_url="sqlite://"), sessionmaker(bind=create_engine("sqlite://")), start_delivery=False)
    paths = {path for path in (getattr(route, "path", None) for route in app.routes) if path}
    collapsed = {}
    for path in paths:
        collapsed.setdefault(safe_path(path), set()).add(path)
    assert not {name: sources for name, sources in collapsed.items() if len(sources) > 1}
    # Sibling segments a word allowlist would have collapsed onto one another.
    assert safe_path("/v1/jobs/{job_id}/results") == "/v1/jobs/{job_id}/results"
    assert safe_path("/v1/jobs/{job_id}/events") == "/v1/jobs/{job_id}/events"
    assert safe_path("/v1/callbacks") == "/v1/callbacks"
    assert safe_path("/v1/usage") == "/v1/usage"
    # /heath is a real route alongside /health; neither may be rewritten.
    assert safe_path("/heath") == "/heath" and safe_path("/health") == "/health"
    assert safe_path("/openapi.json") == "/openapi.json"
    # Concrete identifiers, opaque tokens and credential segments stay masked.
    assert safe_path("/v1/jobs/11111111-2222-3333-4444-555555555555/cancel") == "/v1/jobs/{id}/cancel"
    assert safe_path("/v1/jobs/42/cancel") == "/v1/jobs/{id}/cancel"
    assert safe_path("/v1/jobs/deadbeefdeadbeefdeadbeefdead/cancel") == "/v1/jobs/{id}/cancel"
    assert safe_path("/users/user%40example.com") == "/users/{id}"
    assert safe_path("/downloads/gAAAAABnZ0_opaque_fernet_token") == "/downloads/[redacted]"
    assert safe_path("/v1/callback/one-time-transaction-id") == "/v1/callback/[redacted]"
    # Query strings never reach the output.
    assert safe_path("https://target.test/v1/imports?token=sensitive") == "/v1/imports"


@pytest.mark.asyncio
async def test_background_failure_is_captured_without_changing_job_status(monkeypatch):
    from app.jobs.runner import JobRunner
    runner = JobRunner(Settings(database_url="sqlite://", sentry_dsn="https://public@localhost/1"), None)
    runner.status = AsyncMock()
    failure = RuntimeError("private engine details")
    runner.execute = AsyncMock(side_effect=failure)
    captured = []
    monkeypatch.setattr(sentry_sdk, "capture_exception", lambda exc: captured.append(exc))
    await runner.run(SimpleNamespace(job_id="synthetic-job"))
    assert captured == [failure]
    assert runner.status.await_args.args == ("synthetic-job", "failed", "RuntimeError")


def test_stdout_logging_replaces_the_raw_uvicorn_access_log(capsys):
    engine = create_engine("sqlite://")
    create_app(Settings(database_url="sqlite://"), sessionmaker(bind=engine), start_delivery=False)
    try:
        # uvicorn's access log formats the full path *and* query string.
        assert logging.getLogger("uvicorn.access").disabled is True
        logging.getLogger("aiservice.test").info('GET /v1/jobs?token=sensitive HTTP/1.1 - Bearer sensitive')
        logging.getLogger("aiservice.test").info("HTTP Request: POST https://target.test/private?token=sensitive")
        out = capsys.readouterr().out
        assert "sensitive" not in out
        assert out.count("[redacted]") >= 3
    finally:
        engine.dispose()


def test_completion_record_is_always_written_and_correlates_other_loggers(monkeypatch, caplog, capsys):
    """Sentry Logs are sampled; at the default 0.1 rate gating the only
    completion record on `span.sampled` loses 90% of requests."""
    envelopes = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            envelopes.append(envelope)

    original_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: original_init(**kw, transport=MemoryTransport))
    config = Settings(database_url="sqlite://", engine="stub", sentry_dsn="https://public@localhost/1",
                      sentry_traces_sample_rate=0)
    # check_same_thread/StaticPool: startup's discovery-recovery query runs via
    # asyncio.to_thread, and a bare in-memory sqlite engine otherwise hands
    # that thread a brand-new, schema-less database.
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    app = create_app(config, sessionmaker(bind=engine), start_delivery=False)
    seen = {}

    @app.get("/v1/jobs/{job_id}/context-test")
    async def correlated(job_id: str):
        seen.update(current_context())
        # A background job failure logs through plain `logging`; it has to carry
        # the request id to be correlatable with the completion record.
        logging.getLogger("app.jobs.runner").error("Job task failed (RuntimeError)")
        return {}

    request_id = str(uuid4())
    try:
        with caplog.at_level(logging.INFO):
            with TestClient(app) as client:
                client.get(f"/v1/jobs/{uuid4()}/context-test", headers={"X-Request-ID": request_id})
        sentry_sdk.flush()
        assert seen == {"request_id": request_id}
        completions = [r for r in caplog.records if r.getMessage() == "Request completed"]
        # Always on stdout, even though nothing was sampled...
        assert [r.route for r in completions] == ["/v1/jobs/{job_id}/context-test"]
        assert [r.status_code for r in completions] == [200]
        records = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        written = [r for r in records if r["message"] == "Request completed"]
        assert [r["route"] for r in written] == ["/v1/jobs/{job_id}/context-test"]
        # ...and an unsampled no-op span mints trace ids lazily that never reach
        # Sentry, so they must not be logged or exported.
        assert all("trace_id" not in r and "span_id" not in r for r in records)
        # Job errors logged through plain `logging` carry the request id.
        assert [r["request_id"] for r in records if r["logger"] == "app.jobs.runner"] == [request_id]
        # Only the Sentry log is gated on the sampling decision.
        assert not [item for e in envelopes for item in e.items if item.headers.get("type") == "log"]
    finally:
        sentry_sdk.get_client().close()
        engine.dispose()


def test_real_service_continues_trace_and_scrubs_payloads(monkeypatch):
    envelopes = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            envelopes.append(envelope)

    original_init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: original_init(**kw, transport=MemoryTransport))
    config = Settings(database_url="sqlite://", engine="stub", sentry_dsn="https://public@localhost/1",
                      sentry_traces_sample_rate=1, sentry_trace_propagation_targets=[r"^https://backend\.test/"])
    # check_same_thread/StaticPool: startup's discovery-recovery query runs via
    # asyncio.to_thread, and a bare in-memory sqlite engine otherwise hands
    # that thread a brand-new, schema-less database.
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    app = create_app(config, sessionmaker(bind=engine), start_delivery=False)
    seen = {}

    @app.post("/v1/jobs/{job_id}/cancel-test")
    async def synthetic_failure(job_id: str):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: (seen.update({req.url.host: dict(req.headers)}), httpx.Response(200))[1])) as client:
            await client.post("https://backend.test/callback", json={"password": "sensitive"})
            await client.post("https://target.test/private?token=sensitive")
        raise RuntimeError("sensitive")

    trace_id = "a" * 32
    request_id = str(uuid4())
    # A real job id is a UUID (BE dispatches `str(uuid4())`); safe_path masks
    # identifier-shaped segments, and route words have to survive so distinct
    # endpoints stay distinct in Sentry.
    job_id = str(uuid4())
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post(f"/v1/jobs/{job_id}/cancel-test?token=sensitive", json={"prompt": "sensitive"}, headers={
                "sentry-trace": f"{trace_id}-{'b' * 16}-1", "X-Request-ID": request_id, "Authorization": "Bearer sensitive"})
            assert response.status_code == 500
            assert seen["backend.test"]["sentry-trace"].startswith(trace_id)
            assert "sentry-trace" not in seen["target.test"]
            response = client.get("/health", headers={"X-Request-ID": "sensitive"})
            UUID(response.headers["X-Request-ID"])
            assert response.status_code == 200
        sentry_sdk.flush()
        payloads = [item.payload.json for envelope in envelopes for item in envelope.items if item.payload.json]
        assert payloads
        assert "sensitive" not in json.dumps(payloads)
        assert job_id not in json.dumps(payloads)
        assert any(item.headers.get("type") == "span" for envelope in envelopes for item in envelope.items)
        assert any(item.headers.get("type") == "log" for envelope in envelopes for item in envelope.items)
        assert any(p.get("contexts", {}).get("trace", {}).get("trace_id") == trace_id for p in payloads)
        assert request_id in json.dumps(payloads)
    finally:
        sentry_sdk.get_client().close()
        engine.dispose()
