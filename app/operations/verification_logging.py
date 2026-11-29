"""Bounded login diagnostics: never log credentials, selectors, bodies, or full URLs."""
from contextlib import asynccontextmanager
import json
import logging
import time
from urllib.parse import urlsplit

logger = logging.getLogger('uvicorn.error.verification')


class VerificationLog:
    def __init__(self, request):
        self.fields = {'request_id': request.request_id, 'environment_id': request.environment_id,
                       'revision': request.revision}
        self.started = time.monotonic()
        self.current_step = 'initialize'
        self.network_events = set()

    def emit(self, event, outcome, **fields):
        data = {**self.fields, 'event': event, 'step': self.current_step,
                'outcome': outcome, 'elapsed_ms': round((time.monotonic() - self.started) * 1000), **fields}
        level = logging.WARNING if outcome in {'failed', 'blocked', 'rejected', 'inconclusive'} else logging.INFO
        logger.log(level, json.dumps(data, sort_keys=True))

    @asynccontextmanager
    async def step(self, name):
        self.current_step = name
        started = time.monotonic()
        self.emit('verification.step', 'started')
        try:
            yield
        except BaseException as exc:
            # str(exc), Playwright call logs and stack traces can contain form values.
            self.emit('verification.step', 'failed', error_type=type(exc).__name__,
                      step_ms=round((time.monotonic() - started) * 1000))
            raise
        else:
            self.emit('verification.step', 'succeeded', step_ms=round((time.monotonic() - started) * 1000))

    def network(self, url, resource_type, outcome, **fields):
        try:
            host = urlsplit(url).hostname or '[unknown]'
        except ValueError:
            host = '[invalid]'
        key = (host, resource_type, outcome, fields.get('http_status'), fields.get('reason'), fields.get('method'), fields.get('path'))
        if key in self.network_events or len(self.network_events) >= 40:
            return
        self.network_events.add(key)
        self.emit('verification.network', outcome, host=host, resource_type=resource_type, **fields)


def blocked_reason(error):
    reasons = {
        'Cross-origin navigation is blocked.': 'cross_origin',
        'Authentication redirects are blocked.': 'auth_redirect',
        'Metadata endpoints are blocked.': 'metadata_endpoint',
        'Metadata/link-local target is blocked.': 'metadata_endpoint',
        'Private or reserved network target is blocked.': 'private_network',
        'Target DNS resolution failed.': 'dns_failure',
    }
    return reasons.get(error.message, 'invalid_target')


def request_metadata(request):
    """Only fixed provider operation paths are safe to print; no arbitrary URL paths."""
    paths = {'/v1/accounts:signInWithPassword', '/v1/accounts:lookup',
             '/v1/accounts:signInWithIdp', '/v1/accounts:update', '/v1/token'}
    try:
        parsed = urlsplit(request.url)
        path = parsed.path if parsed.hostname in {'identitytoolkit.googleapis.com', 'securetoken.googleapis.com'} and parsed.path in paths else '[redacted]'
    except ValueError:
        path = '[redacted]'
    return {'method': request.method, 'path': path}
