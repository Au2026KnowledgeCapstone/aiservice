"""Deterministic login proof; credentials live only in this request's memory."""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit
from app.operations.errors import OperationError
from app.operations.schemas import VerificationResponse
from app.operations.verification_logging import VerificationLog, blocked_reason, request_metadata


async def target(url, config, approved=None):
    try:
        parsed = urlsplit(url)
        origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
    except ValueError:
        raise OperationError("Blocked target URL.", 422) from None
    if url != url.strip() or any(ord(c) <= 32 for c in url) or parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise OperationError("Blocked target URL.", 422)
    if approved is not None and origin != approved:
        raise OperationError("Cross-origin navigation is blocked.", 422)
    hostname = parsed.hostname.lower().rstrip('.')
    if hostname in {'metadata.google.internal', '169.254.169.254'}:
        raise OperationError("Metadata endpoints are blocked.", 422)
    try:
        addresses = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(hostname, origin[2], type=socket.SOCK_STREAM), 5)
    except (OSError, TimeoutError):
        raise OperationError("Target DNS resolution failed.", 422) from None
    if any(ipaddress.ip_address(item[4][0]).is_link_local or item[4][0] in {'169.254.170.2', 'fd00:ec2::254'} for item in addresses):
        raise OperationError("Metadata/link-local target is blocked.", 422)
    allowed = {h.strip().lower() for h in config.verification_allowed_private_hosts.split(',') if h.strip()}
    if not addresses or (hostname not in allowed and any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses)):
        raise OperationError("Private or reserved network target is blocked.", 422)
    return origin


async def authorize_request(request, config, approved):
    """External authentication is opt-in; documents remain on the target origin."""
    parsed = urlsplit(request.url)
    request_origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
    if request_origin == approved or request.is_navigation_request():
        await target(request.url, config, approved)
        return False
    endpoint = parsed._replace(query='', fragment='').geturl()
    allowed = {item.strip() for item in config.verification_auth_post_urls.split(',') if item.strip()}
    services = {urlsplit(item.strip()) for item in config.verification_service_origins.split(',') if item.strip()}
    service_origins = {(item.scheme, item.hostname, item.port or 443) for item in services}
    auth_allowed = request.method in {'POST', 'OPTIONS'} and endpoint in allowed
    read_allowed = request.method in {'GET', 'HEAD', 'OPTIONS'} and request_origin in service_origins
    if request.resource_type not in {'xhr', 'fetch'} or not (auth_allowed or read_allowed):
        raise OperationError('Cross-origin navigation is blocked.', 422)
    # The auth allowlist does not bypass DNS/private-network checks.
    await target(request.url, config)
    return True


class BrowserVerifier:
    def __init__(self, config):
        self.config = config

    def configured(self):
        if not self.config.verification_enabled:
            raise OperationError("Browser verification is disabled.", 503)
        try:
            import playwright.async_api
        except ImportError:
            raise OperationError("Install the engine extra and Chromium to enable verification.", 503) from None

    async def verify(self, request):
        trace = VerificationLog(request)
        trace.emit('verification.started', 'started')
        async with trace.step('check_browser_configuration'):
            self.configured()
        values = request.credentials
        def response(status, reason):
            trace.emit('verification.finished', status, reason=reason)
            return VerificationResponse(request_id=request.request_id, environment_id=request.environment_id,
                revision=request.revision, status=status, reason=reason)
        username = values.get('username') or values.get('email')
        password = values.get('password')
        if not username or not password:
            trace.current_step = 'validate_login_configuration'
            trace.emit('verification.step', 'failed', reason='missing_required_fields')
            return response('inconclusive', 'success_condition_missing')
        try:
            async with trace.step('validate_target'):
                approved = await target(request.target_url, self.config)
        except OperationError as exc:
            trace.network(request.target_url, 'document', 'blocked', reason=blocked_reason(exc))
            return response('inconclusive', 'target_blocked')
        from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout
        try:
            async with asyncio.timeout(self.config.verification_timeout_seconds):
                async with async_playwright() as playwright:
                    options = {'headless': True, 'args': ['--no-proxy-server']}
                    if self.config.verification_browser_executable:
                        options['executable_path'] = self.config.verification_browser_executable
                    async with trace.step('launch_browser'):
                        browser = await playwright.chromium.launch(**options)
                    try:
                        async with trace.step('create_browser_context'):
                            context = await browser.new_context(service_workers='block', accept_downloads=False)
                        async def intercept(route):
                            try:
                                external_service = await authorize_request(route.request, self.config, approved)
                                if external_service:
                                    # Approved services must not redirect to unapproved destinations.
                                    reply = await route.fetch(max_redirects=0, timeout=10000)
                                    if 300 <= reply.status < 400:
                                        raise OperationError('Authentication redirects are blocked.', 422)
                                    trace.network(route.request.url, route.request.resource_type, 'received', http_status=reply.status, **request_metadata(route.request))
                                    await route.fulfill(response=reply)
                                else:
                                    await route.continue_()
                            except OperationError as exc:
                                trace.network(route.request.url, route.request.resource_type, 'blocked', reason=blocked_reason(exc), **request_metadata(route.request))
                                await route.abort()
                            except Exception as exc:
                                trace.network(route.request.url, route.request.resource_type, 'failed', error_type=type(exc).__name__, **request_metadata(route.request))
                                await route.abort()
                        await context.route('**/*', intercept)
                        async def deny_socket(websocket):
                            trace.network(websocket.url, 'websocket', 'blocked', reason='websocket_disabled')
                            await websocket.close()
                        await context.route_web_socket('**/*', deny_socket)
                        page = await context.new_page()
                        def response_event(reply):
                            if reply.request.resource_type in {'document', 'xhr', 'fetch'}:
                                trace.network(reply.url, reply.request.resource_type, 'failed' if reply.status >= 400 else 'received', http_status=reply.status, **request_metadata(reply.request))
                        page.on('response', response_event)
                        page.set_default_timeout(min(10000, self.config.verification_timeout_seconds * 1000))
                        async with trace.step('open_login_page'):
                            await page.goto(request.target_url, wait_until='domcontentloaded')
                        async with trace.step('fill_username'):
                            await page.locator(values.get('username_selector', 'input[type="email"], input[name="username"]')).first.fill(username)
                        async with trace.step('fill_password'):
                            await page.locator(values.get('password_selector', 'input[type="password"]')).first.fill(password)
                        auth_endpoints = {item.strip() for item in self.config.verification_auth_post_urls.split(',') if item.strip()}
                        def is_approved_auth_request(reply):
                            parsed = urlsplit(reply.url)
                            endpoint = parsed._replace(query='', fragment='').geturl()
                            return reply.request.method.upper() == 'POST' and endpoint in auth_endpoints
                        async with trace.step('submit_login'):
                            async with page.expect_response(
                                is_approved_auth_request,
                                timeout=min(10000, self.config.verification_timeout_seconds * 1000),
                            ) as auth_response_info:
                                await page.locator(values.get('submit_selector', 'button[type="submit"], input[type="submit"]')).first.click()
                        auth_response = await auth_response_info.value
                        async with trace.step('check_auth_response'):
                            if auth_response.status != 200:
                                trace.emit('verification.auth_result', 'rejected', http_status=auth_response.status)
                                return response('rejected', 'login_failed')
                            parsed_auth_url = urlsplit(auth_response.url)
                            if parsed_auth_url.hostname == 'identitytoolkit.googleapis.com' and parsed_auth_url.path.endswith('/accounts:signInWithPassword'):
                                auth_payload = await auth_response.json()
                                if not isinstance(auth_payload, dict) or not auth_payload.get('idToken') or not auth_payload.get('localId'):
                                    trace.emit('verification.auth_result', 'failed', reason='missing_auth_proof')
                                    return response('rejected', 'login_failed')
                            trace.emit('verification.auth_result', 'succeeded', http_status=200)
                        async with trace.step('validate_landing_origin'):
                            await target(page.url, self.config, approved)
                        return response('verified', 'success_observed')
                    finally:
                        await browser.close()
        except (PlaywrightTimeout, TimeoutError):
            return response('rejected', 'login_failed')
        except Exception as exc:
            trace.emit('verification.browser_error', 'failed', error_type=type(exc).__name__)
            # Browser errors can contain form values or URLs; never store/log them.
            return response('inconclusive', 'browser_error')
