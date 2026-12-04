"""Provider-agnostic login: signal scoring, plus a synthetic end-to-end sign-in."""
import os
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from engines.mvp.login import MAX_LOGIN_PAGE_ATTEMPTS, LoginSignals, attempt_login, classify


@asynccontextmanager
async def _step(_name):
    yield


def step(_trace=None):
    return _step


def test_two_independent_signals_prove_a_sign_in():
    """The ordinary case: the form goes away and the application navigates."""
    assert classify(LoginSignals(form_gone=True, url_changed=True, post_ok=True)) == (
        "verified", "state_change_observed",
    )


def test_session_cookie_with_the_form_gone_is_enough():
    assert classify(LoginSignals(form_gone=True, new_auth_cookie=True))[0] == "verified"


def test_a_firebase_shaped_login_still_verifies():
    """The old hardcoded check's case must remain covered by the generic one."""
    signals = LoginSignals(form_gone=True, new_storage=True, post_ok=True)
    assert classify(signals)[0] == "verified"


def test_form_disappearing_alone_is_not_proof():
    """One signal can be a re-render; refusing to guess is the point."""
    assert classify(LoginSignals(form_gone=True)) == ("inconclusive", "no_state_change_observed")


def test_navigation_alone_is_not_proof():
    assert classify(LoginSignals(url_changed=True, post_ok=True)) == (
        "inconclusive", "no_state_change_observed",
    )


def test_failed_post_with_the_form_still_present_is_rejected():
    assert classify(LoginSignals(post_error=True, url_changed=True)) == (
        "rejected", "credentials_rejected",
    )


def test_rejected_form_post_rendering_an_error_page_is_not_a_sign_in():
    """A classic form POST that 401s navigates to an error page.

    That drops the form and changes the URL exactly as a success would, so the
    DOM signals must not be allowed to outvote the failing submit.
    """
    signals = LoginSignals(form_gone=True, url_changed=True, post_error=True)
    assert classify(signals) == ("rejected", "credentials_rejected")


def test_a_session_cookie_outranks_a_failing_background_post():
    """A rejected login does not get to set a session cookie."""
    signals = LoginSignals(form_gone=True, new_auth_cookie=True, post_error=True)
    assert classify(signals)[0] == "verified"


def test_a_succeeding_submit_alongside_a_failing_one_still_scores():
    """A 404 on some unrelated request must not veto a real sign-in."""
    signals = LoginSignals(form_gone=True, url_changed=True, post_ok=True, post_error=True)
    assert classify(signals)[0] == "verified"


def test_no_signals_at_all_is_inconclusive():
    assert classify(LoginSignals())[0] == "inconclusive"


async def test_missing_credentials_are_skipped_not_attempted():
    status, reason, signals = await attempt_login(None, {}, step=step())
    assert (status, reason, signals) == ("skipped", "no_credentials", None)


async def test_partial_credentials_are_reported_separately():
    status, reason, _ = await attempt_login(None, {"username": "demo"}, step=step())
    assert (status, reason) == ("incomplete", "incomplete_credentials")


async def test_login_page_search_is_bounded():
    """Hunting for a form costs a page load per guess, inside the caller's budget."""
    attempts = []

    class Page:
        url = "http://app.test/"
        locator = None

        async def evaluate(self, script):
            return [] if "querySelectorAll('a[href]')" in script else None

    async def navigate(url):
        attempts.append(url)

    status, reason, _ = await attempt_login(
        Page(), {"username": "demo", "password": "synthetic"}, step=step(), navigate=navigate,
    )
    assert (status, reason) == ("not_found", "login_form_not_found")
    assert len(attempts) == MAX_LOGIN_PAGE_ATTEMPTS, attempts


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server, worker


@pytest.mark.skipif(os.getenv("RUN_BROWSER_CAPABILITY_TEST") != "1", reason="Opt-in real browser test")
@pytest.mark.parametrize("accept,expected", [(True, "verified"), (False, "rejected")])
async def test_signs_in_to_an_evershop_shaped_app(accept, expected):
    """No login URL, no selectors, no success condition configured.

    The landing page has no form at all and the username field is
    `input[type=text] name=email` — the shape the old hardcoded
    `input[type="email"], input[name="username"]` selector could not match.
    """
    login_html = (
        b'<form method="post" action="/account/login">'
        b'<input id="field-email" type="text" name="email" placeholder="Email">'
        b'<input id="field-password" type="password" name="password">'
        b'<button type="submit">Sign in</button></form>'
    )

    class App(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = b'<a href="/account/login">Log in</a>'
            if self.path.startswith("/account/login"):
                body = login_html
            elif self.headers.get("Cookie", "").find("sessionid=") >= 0:
                body = b"<div>Signed in</div>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if not accept:
                self.send_response(401)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<p>Invalid login</p>" + login_html)
                return
            self.send_response(302)
            self.send_header("Set-Cookie", "sessionid=synthetic; HttpOnly; Path=/")
            self.send_header("Location", "/")
            self.end_headers()

    server, worker = _serve(App)
    from playwright.async_api import async_playwright

    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-proxy-server"])
            try:
                page = await (await browser.new_context()).new_page()
                page.set_default_timeout(5000)
                await page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")

                async def navigate(url):
                    await page.goto(url, wait_until="domcontentloaded")

                status, _, signals = await attempt_login(
                    page, {"username": "demo@example.test", "password": "synthetic"},
                    step=step(), navigate=navigate,
                )
                assert status == expected, signals
            finally:
                await browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
