"""Opt-in tracing. Export operational metadata, never authentication payloads."""
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
import sys
from time import perf_counter
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import sentry_sdk
from sentry_sdk import logger as sentry_logger
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.dedupe import DedupeIntegration
from sentry_sdk.integrations.excepthook import ExcepthookIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.integrations.httpx import HttpxIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.traces import get_current_span

# Route templates arrive as "/v1/jobs/{job_id}/cancel"; concrete URLs as
# "/v1/jobs/<uuid>/cancel". Placeholders carry no data and must survive
# untouched, or distinct endpoints collapse into one transaction name.
_PLACEHOLDER = re.compile(r"^\{[^/]*\}$")
_UUID = re.compile(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_HEX = re.compile(r"(?i)^[0-9a-f]{24,}$")
# Lowercase words joined by - or . — the shape of every static path segment we
# serve ("jobs", "environments", "openapi.json", "oauth2-redirect"). Anything
# else is treated as a value, not a route name.
_SLUG = re.compile(r"^[a-z0-9]+(?:[-.][a-z0-9]+)*$")
_MAX_SEGMENT = 32
# Concrete segments after these are one-time credentials: BE callback
# transaction ids and signed download tokens.
_CREDENTIAL_PARENTS = frozenset({"callback", "downloads"})


def _safe_segment(part: str) -> str:
    if not part or _PLACEHOLDER.match(part):
        return part
    if part.isdigit() or _UUID.match(part) or _HEX.match(part):
        return "{id}"
    if len(part) <= _MAX_SEGMENT and _SLUG.match(part):
        return part
    return "{id}"


def safe_path(value) -> str:
    """Reduce a URL or route template to a low-cardinality, credential-free path.

    Shape-based, not a word allowlist: a fixed list of known route words
    rewrites every *unknown* static segment to "{id}", so sibling endpoints
    (/v1/jobs/{job_id}/results vs /events) collapse into one transaction name
    the first time a route is added without touching this module.

    Non-string input returns "/" — this runs inside `before_send`, and an
    exception raised there makes the SDK drop the event silently.
    """
    path = urlsplit(value if isinstance(value, str) else "/").path or "/"
    parts, redact = [], False
    for part in path.split("/"):
        placeholder = not part or bool(_PLACEHOLDER.match(part))
        parts.append("[redacted]" if redact and not placeholder else _safe_segment(part))
        redact = redact or part in _CREDENTIAL_PARENTS
    return "/".join(parts)


def scrub_span(span: dict) -> dict:
    # SQL and HTTP descriptions/data may contain passwords, emails or queries.
    span["description"] = span.get("op", "operation")
    data = span.get("data", {})
    span["data"] = {key: data[key] for key in ("http.request.method", "http.response.status_code") if key in data}
    return span


def _scrub_frames(container: dict) -> None:
    for frame in container.get("stacktrace", {}).get("frames", []):
        for key in list(frame):
            if key not in {"filename", "function", "module", "lineno", "colno", "in_app"}:
                frame.pop(key, None)


def scrub_event(event: dict, hint=None) -> dict:
    event["server_name"] = "blindspot-aiservice"
    for key in ("user", "extra", "breadcrumbs", "logentry", "modules"):
        event.pop(key, None)
    event["tags"] = {key: value for key, value in (event.get("tags") or {}).items() if key in {"request_id", "service"}}
    # Only rewrite a request context that actually exists. Fabricating one
    # labels every background job failure — the dominant error path here — as
    # an HTTP request to "/".
    if event.get("request"):
        request = event["request"]
        event["request"] = {"method": request.get("method"), "url": safe_path(request.get("url"))}
    trace = {key: value for key, value in (event.get("contexts") or {}).get("trace", {}).items() if key in {"trace_id", "span_id", "parent_span_id", "op", "status"}}
    if trace:
        event["contexts"] = {"trace": trace}
    else:
        event.pop("contexts", None)
    if "message" in event:
        event["message"] = "Application error (details withheld; inspect stack and request ID)."
    for exception in event.get("exception", {}).get("values", []):
        exception["value"] = "[redacted]"
        _scrub_frames(exception)
    # Thread stacktraces carry the same frame payloads as exception ones.
    for thread in event.get("threads", {}).get("values", []):
        _scrub_frames(thread)
    if "transaction" in event:
        event["transaction"] = safe_path(event["transaction"])
    for span in event.get("spans", []):
        scrub_span(span)
    return event


def scrub_log(log: dict, hint=None) -> dict | None:
    # Only our fixed completion message enters Sentry Logs; SDK/third-party
    # logging and arbitrary application messages cannot export payloads.
    if log.get("body") != "Request completed":
        return None
    attrs = log.get("attributes", {})
    allowed = {"request_id", "trace_id", "span_id", "method", "route", "status_code", "duration_ms", "sentry.trace.parent_span_id"}
    log["attributes"] = {key: value for key, value in attrs.items() if key in allowed}
    return log


def scrub_streamed_span(span: dict, hint=None) -> dict:
    attrs = span.get("attributes", {})
    allowed = {"sentry.op", "sentry.origin", "sentry.kind", "http.request.method", "http.response.status_code", "request_id"}
    span["attributes"] = {key: value for key, value in attrs.items() if key in allowed}
    # Names may contain raw URLs or SQL. Retain a sanitized route for servers.
    span["name"] = safe_path(span.get("name", "/")) if span.get("is_segment") else "operation"
    return span


def configure_telemetry(settings) -> bool:
    if not settings.sentry_dsn:
        return False
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        release=settings.sentry_release,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        trace_lifecycle="stream",
        # A bare False is NOT an opt-out for the key/value categories: the SDK
        # resolves `cookies`/`http_headers`/`url_query_params` with
        # `d.get(key) or {}`, so False falls back to the default denylist mode
        # and keeps collecting everything whose name is not obviously secret.
        # Only {"mode": "off"} disables them. `include_local_variables` and
        # `include_source_context` are likewise ignored once `data_collection`
        # is set, so the frame opt-outs have to be repeated here — job failures
        # are captured with the job envelope (credentials, target URL, prompts)
        # live in the frame locals.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "url_query_params": {"mode": "off"},
            "http_bodies": [],
            "stack_frame_variables": False,
            "frame_context_lines": 0,
            "database_query_data": False,
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "queues": False,
        },
        max_request_body_size="never",
        include_local_variables=False,
        # Opt out of the noisy/PII-prone default integrations (logging, modules,
        # argv, stdlib, threading) but keep the three that are load-bearing:
        # atexit flushes the span/log batchers (~5s window) and the transport
        # queue, without which a SIGTERM mid-job (Cloud Run scale-down, deploy)
        # drops exactly the queued job-failure events this module exists to
        # capture; excepthook reports a fatal uncaught exception, including one
        # raised during startup; dedupe stops one exception being reported by
        # two integrations.
        default_integrations=False,
        integrations=[
            StarletteIntegration(),
            FastApiIntegration(),
            HttpxIntegration(),
            SqlalchemyIntegration(),
            AtexitIntegration(),
            ExcepthookIntegration(),
            DedupeIntegration(),
        ],
        # Don't propagate correlation headers to arbitrary application URLs.
        trace_propagation_targets=settings.sentry_trace_propagation_targets,
        before_send=scrub_event,
        before_send_span=scrub_streamed_span,
        # Span streaming emits no transaction events, so this is a guard for the
        # day `trace_lifecycle` changes: without it transactions (and the span
        # descriptions they embed) would bypass scrubbing entirely, and
        # `scrub_span` would be dead code.
        before_send_transaction=scrub_event,
        enable_logs=True,
        before_send_log=scrub_log,
    )
    return True


_context: ContextVar[dict] = ContextVar("request_log_context", default={})
LOG_FIELDS = {"request_id", "trace_id", "span_id", "method", "route", "status_code", "duration_ms", "error_type"}
request_logger = logging.getLogger("aiservice.request")


def bind_context(**values) -> object:
    return _context.set({**_context.get(), **{key: value for key, value in values.items() if key in LOG_FIELDS}})


def current_context() -> dict:
    return dict(_context.get())


def clean_text(value) -> str:
    """Last-resort redaction for stdout: these records are always emitted, so a
    credential that reached a log call must not reach Cloud Logging."""
    text = str(value)
    # Query strings can carry callback tokens and model keys.
    text = re.sub(r"(https?://[^\s?'\"]+)\?[^\s'\"]*", r"\1?[redacted]", text)
    text = re.sub(r"(?i)\bBearer\s+[^\s,;'\"}]+", "Bearer [redacted]", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[token]", text)
    text = re.sub(
        r'''(?ix)(["']?(?:password|authorization|cookie|set-cookie|api[_-]?key|access[_-]?token|refresh[_-]?token|secret|token|credentials)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}]+)''',
        r"\1[redacted]",
        text,
    )
    return text[:4000]


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:
            message = "Unformattable log record."
        data = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "service": "blindspot-aiservice",
            "logger": record.name,
            "message": clean_text(message),
        }
        extra = {**current_context(), **{key: record.__dict__[key] for key in LOG_FIELDS if key in record.__dict__}}
        for key, value in extra.items():
            if value is not None:
                data[key] = clean_text(value) if isinstance(value, str) else value
        if record.exc_info and record.exc_info[0]:
            data["error_type"] = record.exc_info[0].__name__
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def configure_logging() -> None:
    """Scrubbed structured stdout logging, and no raw uvicorn access log.

    uvicorn's access logger formats the full path *and query string* of every
    request, so leaving it on exports the callback tokens and model keys this
    module takes care to keep out of Sentry. Our own completion record
    replaces it with a sanitized route.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_blindspot", False):
            root.removeHandler(handler)
            handler.close()
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(JsonFormatter())
    stream._blindspot = True
    root.addHandler(stream)
    if root.level in (logging.NOTSET, logging.WARNING):
        root.setLevel(logging.INFO)
    # Access logs can include query strings; our own request record replaces them.
    logging.getLogger("uvicorn.access").disabled = True


class RequestTelemetryMiddleware:
    """Correlate requests without copying headers, request bodies or raw URLs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        raw = next((v.decode("latin1") for k, v in scope.get("headers", []) if k.lower() == b"x-request-id"), "")
        try:
            request_id = str(UUID(raw))
        except (ValueError, AttributeError):
            request_id = str(uuid4())
        start = perf_counter()
        status_code = 500

        async def correlated_send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                message = dict(message)
                message["headers"] = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"] + [(b"x-request-id", request_id.encode("ascii"))]
            await send(message)

        with sentry_sdk.isolation_scope() as isolation:
            isolation.set_tag("request_id", request_id)
            isolation.set_tag("service", "blindspot-aiservice")
            token = bind_context(request_id=request_id)
            try:
                try:
                    await self.app(scope, receive, correlated_send)
                finally:
                    self._complete(scope, status_code, start)
            finally:
                _context.reset(token)

    @staticmethod
    def _complete(scope, status_code, start) -> None:
        """One completion record per request. The request id comes from the
        logging context, which other loggers in this process also read."""
        span = get_current_span()
        # An unsampled request gets a no-op span whose trace/span ids are minted
        # lazily and never reach Sentry. At the default 0.1 sample rate that
        # would stamp ~90% of records with ids no trace search can resolve, so
        # only correlate when the trace is actually exported.
        sampled = bool(span is not None and span.sampled)
        if sampled:
            bind_context(trace_id=span.trace_id, span_id=span.span_id)
        route = getattr(scope.get("route"), "path", "/{unmatched}")
        metadata = {
            "route": safe_path(route), "method": scope.get("method"),
            "status_code": status_code,
            "duration_ms": round((perf_counter() - start) * 1000, 2),
        }
        # Sentry Logs are sampled and billed; stdout is the always-on record, so
        # it must not be gated on the sampling decision.
        if sampled:
            sentry_logger.info("Request completed", attributes={**current_context(), **metadata})
        request_logger.info("Request completed", extra=metadata)
