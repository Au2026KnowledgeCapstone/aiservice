# AI service telemetry

Sentry project: `blindspot-aiservice` in the `blindspot-capstone` organization.
Use this service's DSN, not the frontend or BE DSN. No administrative token is
required at runtime. Keep deployment values in the team's secret manager.

## Configuration

`SENTRY_DSN` enables monitoring; blank disables initialization. Set
`SENTRY_ENVIRONMENT` to `production` only in production, and `SENTRY_RELEASE`
to the deployed commit SHA. `SENTRY_TRACES_SAMPLE_RATE` defaults to `0.1`
(10% of new traces); incoming sampling decisions can be inherited. Values
outside 0–1 fail configuration validation, but a blank value means "use the
default" — as it does for every adjacent `SENTRY_*` key — rather than failing
startup. Errors are captured separately from performance sampling. Only the
*Sentry* completion log is limited to sampled requests; the stdout record is
written for every request (see Request logging).

`SENTRY_TRACE_PROPAGATION_TARGETS` is a JSON array of anchored regular
expressions. It defaults to `[]`: no outbound propagation to arbitrary browser
targets or model providers. A bare or comma-separated regex is also accepted,
and entries that do not compile are dropped: the SDK matches these with an
unguarded `re.search` on every outbound request, so a bad pattern would be a
500 per callback delivery, and no optional telemetry value may fail the
service. For a trusted BE callback origin, for example:

```dotenv
SENTRY_TRACE_PROPAGATION_TARGETS=["^https://backend[.]example[.]com/"]
```

Configure BE's propagation targets to include the AI service origin as well.
This links incoming `sentry-trace`/`baggage` from BE to the AI request. The
service accepts a UUID `X-Request-ID` and replaces invalid values with a new
UUID, which is returned on ordinary HTTP responses. No CORS relaxation is
needed for server-to-server traffic. Existing bearer authentication stays in place.

## Request logging

Logging is configured by `configure_logging()` (called from `create_app`) and
does not depend on a DSN. One JSON record per request goes to stdout —
`request_id`, sanitized `route`, method, status and duration — plus `trace_id`
and `span_id` *only when the trace was actually sampled*: an unsampled request
gets a no-op span whose ids are minted locally and never reach Sentry, so
logging them would point at traces that do not exist. The request id is bound
to a context variable, so job and callback-worker records emitted through plain
`logging` carry it too and can be correlated with the request.

uvicorn's own access logger is disabled (and the Dockerfile passes
`--no-access-log`): it formats the full path *and query string* of every
request, which is exactly the material the Sentry scrubbers exist to withhold.
Record messages pass through a redaction pass for bearer tokens, JWTs,
query strings and credential-shaped `key=value` pairs.

## Coverage and privacy

Explicit FastAPI, Starlette, HTTPX and SQLAlchemy integrations capture request,
outgoing HTTP and local database timings. Job execution has a separate
`ai.job` span; caught job failures are explicitly reported without changing
their persisted status or retry behavior. This does not instrument BE internals
or a model provider's internal processing.

The noisy/PII-prone default integrations (logging, modules, argv, stdlib,
threading) are off, but `atexit`, `excepthook` and `dedupe` are kept on purpose:
job failures are captured from background asyncio tasks and the span/log
batchers buffer for ~5s, so without the atexit hook a SIGTERM (Cloud Run
scale-down mid-job, deploy) drops exactly those queued events, and without
excepthook a fatal uncaught exception — including one during startup — is never
reported.

Only a fixed `Request completed` message is exported as a Sentry log, with
request ID, safe route, method, status and duration. Arbitrary application
logs are not forwarded. Span attributes are allowlisted. Exception messages,
request bodies/headers/cookies, query strings, SQL, local variables, source
context, user data and breadcrumbs are removed. Stack function/file/line
metadata is retained. Prompts, completions, screenshots, document contents,
model keys, browser credentials and callback tokens must never be added as
telemetry attributes. No automatic AI-provider, replay or profiling
integrations are enabled.

Two layers enforce this: `data_collection` stops the SDK gathering the data in
the first place, and the `before_send*` scrubbers allowlist what may leave.
Both matter, and the first one is easy to get wrong — a bare `False` is *not* an
opt-out for `cookies`/`http_headers`/`url_query_params` (the SDK resolves them
with `d.get(key) or {}`, so `False` falls back to its default denylist mode and
keeps collecting), and `include_local_variables`/`include_source_context` are
ignored once `data_collection` is set. That matters most on the dominant error
path: a job failure is captured with the job envelope live in the frame locals,
so `stack_frame_variables`/`frame_context_lines`/`database_query_data` are
turned off inside `data_collection`.

Paths are reduced by `safe_path`, which is shape-based rather than a word
allowlist: route-template placeholders and short lowercase slugs survive, so
sibling endpoints stay distinct transactions, while UUIDs, numerics, long
opaque tokens and anything else is masked to `{id}` and everything after a
`callback`/`downloads` segment becomes `[redacted]`. The trade-off is that a
*concrete* short lowercase path segment is not masked; job ids are UUIDs, so
no live route carries such a value.

## Verification and rollout

Install `.[test]` and run `pytest tests/test_telemetry.py tests/test_auth.py
tests/test_config.py`. The telemetry test uses an in-memory transport and mocked
HTTP calls: it verifies trace continuation, allowlisted propagation, redaction,
structured log/span export and health/auth behavior without a real provider call.
It also pins the resolved `data_collection` options, the shutdown-flush
integrations, the always-on stdout completion record and the configuration
values that must not be able to break startup.

Deploy the reviewed code with the service's DSN and release metadata, then
check a health request and a controlled stub job in a staging environment.
Confirm the Sentry project/environment/release, trace linkage from BE, and
job failure event. Never add a public debug-error route to production. A local
synthetic verification is not proof that the deployed environment is configured.
To disable exports, clear `SENTRY_DSN` and restart the process.

SDK: `sentry-sdk>=2.75,<3`, tested with 2.75.0, matching the BE integration.
Official setup reference: https://docs.sentry.io/platforms/python/integrations/fastapi/
