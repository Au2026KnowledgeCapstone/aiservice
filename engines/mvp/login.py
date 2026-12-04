"""Provider-agnostic login: find the form, submit it, prove success by state change.

Replaces per-application setup (a login URL, a success selector, a success URL)
with signals that every web application produces on its own:

- the form is located by anchoring on the single `input[type=password]` that
  any login form has, then deriving the username field and submit control from
  its enclosing form. Nothing has to be described in advance.
- success is judged by diffing browser state across the submit — the password
  field disappearing, a new session cookie, new storage keys, a URL change, the
  submit's own POST status. No knowledge of the application's auth provider.

This supersedes the Firebase-specific check that used to live in
`engines/mvp/browser.py`, which waited for an `identitytoolkit.googleapis.com`
response and therefore could only ever verify BlindSpot's own sign-in. The
state diff is a strict generalization: a Firebase login also drops its form,
writes storage and returns a 200 POST, so it still reads as verified.

Both the run engine (`engines/mvp/browser.py`) and environment verification
(`app/operations/verification.py`) drive this module, so there is one login
routine rather than two that drift apart.

Nothing here logs credentials, selectors, cookie names, page content or URLs;
callers receive booleans and a status only.
"""
import asyncio
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urljoin, urlsplit

# Cookie names that indicate a session was established rather than a preference
# stored. Matched case-insensitively against the cookie name only.
AUTH_COOKIE_HINTS = ("sess", "auth", "token", "sid", "jwt", "login", "identity", "credential")

# Paths tried when the landing page has no form and exposes no sign-in link.
COMMON_LOGIN_PATHS = (
    "/login", "/signin", "/sign-in", "/account/login", "/customer/login",
    "/users/sign_in", "/auth/login", "/user/login", "/accounts/login",
)

SETTLE_POLL_SECONDS = 0.25
# Time allowed after submitting for the application to navigate, re-render or
# write its session, before the state diff is read.
SETTLE_TIMEOUT_MS = 6000

# Hunting for a login page costs a page load per guess, and the caller's own
# budget (open_session allows 30s for the whole prepare phase) has to cover it.
# Stop after a handful of tries rather than spending the budget on 404s.
MAX_LOGIN_PAGE_ATTEMPTS = 6
LOGIN_PAGE_SEARCH_SECONDS = 15

STEP_MESSAGES = {
    "auth.find_login_form": "Locate the application's sign-in form.",
    "auth.fill_username": "Enter the configured username.",
    "auth.fill_password": "Enter the configured password.",
    "auth.submit": "Submit the test account sign-in form.",
    "auth.confirm": "Confirm the sign-in from the resulting page state.",
}

_VISIBLE_JS = """
  const visible = (el) => {
    if (!el) return false;
    if (el.getClientRects().length === 0) return false;
    const style = getComputedStyle(el);
    return style.visibility !== 'hidden' && style.display !== 'none';
  };
"""

# Returns the document-order indices of the login controls, so the caller can
# address them with Playwright locators instead of mutating the page.
FIND_FORM_JS = """() => {
  %s
  const inputs = Array.from(document.querySelectorAll('input'));
  const passwordIndex = inputs.findIndex((el) => (el.type || '').toLowerCase() === 'password' && visible(el));
  if (passwordIndex < 0) return null;
  const form = inputs[passwordIndex].closest('form');
  const inScope = (el) => !form || el.closest('form') === form;
  const TEXTUAL = new Set(['text', 'email', 'tel', 'url', 'search', '']);
  const textual = (el) => TEXTUAL.has((el.type || '').toLowerCase());
  let usernameIndex = -1;
  for (let i = passwordIndex - 1; i >= 0; i -= 1) {
    if (inScope(inputs[i]) && visible(inputs[i]) && textual(inputs[i])) { usernameIndex = i; break; }
  }
  if (usernameIndex < 0) {
    for (let i = passwordIndex + 1; i < inputs.length; i += 1) {
      if (inScope(inputs[i]) && visible(inputs[i]) && textual(inputs[i])) { usernameIndex = i; break; }
    }
  }
  const buttons = Array.from(document.querySelectorAll('button, input[type="submit"], input[type="button"], [role="button"]'));
  const label = (el) => ((el.textContent || '') + ' ' + (el.value || '') + ' ' + (el.getAttribute('aria-label') || ''));
  let submitIndex = buttons.findIndex((el) => inScope(el) && visible(el) && (el.type || '').toLowerCase() === 'submit');
  if (submitIndex < 0) {
    submitIndex = buttons.findIndex((el) => inScope(el) && visible(el) && /log\\s*in|sign\\s*in|submit|continue/i.test(label(el)));
  }
  if (submitIndex < 0) submitIndex = buttons.findIndex((el) => inScope(el) && visible(el));
  return { usernameIndex, passwordIndex, submitIndex };
}""" % _VISIBLE_JS

PASSWORD_VISIBLE_JS = """() => {
  %s
  return Array.from(document.querySelectorAll('input'))
    .some((el) => (el.type || '').toLowerCase() === 'password' && visible(el));
}""" % _VISIBLE_JS

STORAGE_KEYS_JS = """() => {
  const keys = [];
  for (const store of ['localStorage', 'sessionStorage']) {
    try { keys.push(...Object.keys(window[store]).map((k) => store + ':' + k)); } catch (e) { /* opaque origin */ }
  }
  return keys;
}"""

# Anchors whose href or text suggests sign-in. Returns absolute URLs.
LOGIN_LINKS_JS = """() => {
  const pattern = /log\\s*in|log-in|sign\\s*in|sign-in|signin|login|my\\s*account/i;
  const links = Array.from(document.querySelectorAll('a[href]'));
  const matches = links.filter((el) => pattern.test(el.getAttribute('href') || '') || pattern.test(el.textContent || ''));
  const seen = [];
  for (const el of matches) {
    if (!seen.includes(el.href)) seen.push(el.href);
    if (seen.length >= 3) break;
  }
  return seen;
}"""

BUTTON_SELECTOR = 'button, input[type="submit"], input[type="button"], [role="button"]'


@dataclass(frozen=True)
class LoginSignals:
    """What changed in the browser across the submit. Booleans only — safe to log."""

    form_gone: bool = False
    new_auth_cookie: bool = False
    new_storage: bool = False
    url_changed: bool = False
    post_ok: bool = False
    post_error: bool = False

    def as_details(self) -> dict:
        return {
            "form_gone": self.form_gone, "new_auth_cookie": self.new_auth_cookie,
            "new_storage": self.new_storage, "url_changed": self.url_changed,
            "post_ok": self.post_ok, "post_error": self.post_error,
        }


def classify(signals: LoginSignals) -> tuple[str, str]:
    """Judge a login from state change alone.

    Strong signals (the form going away, a new session cookie) are the ones that
    rarely occur without a real sign-in. Weak signals (navigation, new storage,
    a successful POST) corroborate but are produced by plenty of failed logins
    too — an error re-render navigates and writes storage just as happily.
    Requiring two independent signals is what lets this stay configuration-free
    without calling every form submission a success.

    DOM signals cannot stand against a failed submit, though: a classic form
    POST that is rejected navigates to an error page, which drops the form and
    changes the URL exactly as a success would. So a failing submit with no
    succeeding one wins outright — except over a new session cookie, which a
    rejected login does not get to set.
    """
    if signals.post_error and not signals.post_ok and not signals.new_auth_cookie:
        return "rejected", "credentials_rejected"
    strong = sum((signals.form_gone, signals.new_auth_cookie))
    weak = sum((signals.url_changed, signals.new_storage, signals.post_ok))
    if strong >= 2 or (strong >= 1 and weak >= 1):
        return "verified", "state_change_observed"
    if signals.post_error:
        return "rejected", "credentials_rejected"
    return "inconclusive", "no_state_change_observed"


async def _cookie_fingerprint(context) -> set:
    try:
        cookies = await context.cookies()
    except Exception:
        return set()
    return {(item.get("name", ""), item.get("domain", ""), bool(item.get("httpOnly"))) for item in cookies}


async def _storage_keys(page) -> set:
    try:
        return set(await page.evaluate(STORAGE_KEYS_JS))
    except Exception:
        return set()


async def _password_visible(page) -> bool:
    return bool(await page.evaluate(PASSWORD_VISIBLE_JS))


def _looks_like_session(cookie) -> bool:
    name, _, http_only = cookie
    return http_only or any(hint in name.lower() for hint in AUTH_COOKIE_HINTS)


def _same_page(first: str, second: str) -> bool:
    """URL equality ignoring the fragment; a hash change is not a navigation."""
    try:
        left, right = urlsplit(first), urlsplit(second)
    except ValueError:
        return first == second
    return (left.scheme, left.netloc, left.path, left.query) == (right.scheme, right.netloc, right.path, right.query)


async def locate_form(page, values: dict | None = None) -> dict | None:
    """Resolve the login controls on the current page, or None if there is no form.

    Explicit `*_selector` credential values still win when supplied, so an
    application with an unusual form can be pinned without changing the engine.
    """
    values = values or {}
    username_selector = values.get("username_selector")
    password_selector = values.get("password_selector")
    if username_selector and password_selector:
        submit_selector = values.get("submit_selector")
        return {
            "username": page.locator(username_selector).first,
            "password": page.locator(password_selector).first,
            "submit": page.locator(submit_selector).first if submit_selector else None,
        }
    try:
        found = await page.evaluate(FIND_FORM_JS)
    except Exception:
        return None
    if not found or found["usernameIndex"] < 0:
        return None
    return {
        "username": page.locator("input").nth(found["usernameIndex"]),
        "password": page.locator("input").nth(found["passwordIndex"]),
        "submit": page.locator(BUTTON_SELECTOR).nth(found["submitIndex"]) if found["submitIndex"] >= 0 else None,
    }


async def find_login_form(page, values: dict | None = None, navigate=None) -> dict | None:
    """Find the form here, behind a sign-in link, or at a conventional path.

    This is what removes the need for a configured login URL: an environment's
    base URL is usually the application's landing page, not its login page.
    """
    fields = await locate_form(page, values)
    if fields is not None or navigate is None:
        return fields
    origin = page.url
    try:
        candidates = list(await page.evaluate(LOGIN_LINKS_JS))
    except Exception:
        candidates = []
    candidates += [urljoin(origin, path) for path in COMMON_LOGIN_PATHS]
    deadline = monotonic() + LOGIN_PAGE_SEARCH_SECONDS
    attempted = set()
    for url in candidates:
        if url in attempted or _same_page(url, origin):
            continue
        if len(attempted) >= MAX_LOGIN_PAGE_ATTEMPTS or monotonic() > deadline:
            break
        attempted.add(url)
        try:
            await navigate(url)
        except Exception:
            # A blocked origin, a 404 or a slow guess; try the next candidate.
            continue
        fields = await locate_form(page, values)
        if fields is not None:
            return fields
    return None


async def _settle(page, before_url: str, timeout_ms: int) -> None:
    """Wait for the application to react to the submit, then let its session land."""
    deadline = monotonic() + max(timeout_ms, 1000) / 1000
    reacted = False
    while monotonic() < deadline:
        await asyncio.sleep(SETTLE_POLL_SECONDS)
        try:
            if not await _password_visible(page) or not _same_page(page.url, before_url):
                reacted = True
                break
        except Exception:
            # Navigation can tear down the execution context mid-poll; the state
            # diff below still reads correctly once it settles.
            reacted = True
            break
    if reacted:
        await asyncio.sleep(SETTLE_POLL_SECONDS)


async def submit_login(page, fields: dict, username: str, password: str, *, step, timeout_ms: int = SETTLE_TIMEOUT_MS) -> LoginSignals:
    """Fill and submit the form, returning what changed in the browser."""
    context = page.context
    before_cookies = await _cookie_fingerprint(context)
    before_storage = await _storage_keys(page)
    before_url = page.url
    statuses: list[int] = []

    def on_response(reply):
        try:
            if reply.request.method.upper() == "POST":
                statuses.append(reply.status)
        except Exception:
            pass

    page.on("response", on_response)
    try:
        async with step("auth.fill_username"):
            await fields["username"].fill(username)
        async with step("auth.fill_password"):
            await fields["password"].fill(password)
        async with step("auth.submit"):
            if fields.get("submit") is not None:
                await fields["submit"].click()
            else:
                # A form with no button still submits on Enter in the password field.
                await fields["password"].press("Enter")
            await _settle(page, before_url, timeout_ms)
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass

    after_cookies = await _cookie_fingerprint(context)
    gained = after_cookies - before_cookies
    try:
        form_gone = not await _password_visible(page)
    except Exception:
        form_gone = False
    return LoginSignals(
        form_gone=form_gone,
        new_auth_cookie=any(_looks_like_session(cookie) for cookie in gained),
        new_storage=bool(gained) or bool(await _storage_keys(page) - before_storage),
        url_changed=not _same_page(page.url, before_url),
        post_ok=any(status < 400 for status in statuses),
        post_error=any(status >= 400 for status in statuses),
    )


async def attempt_login(page, values: dict, *, step, navigate=None, timeout_ms: int = SETTLE_TIMEOUT_MS):
    """Drive a full login. Returns (status, reason, signals).

    status is one of: skipped, incomplete, not_found, verified, rejected, inconclusive.
    """
    username = values.get("username") or values.get("email")
    password = values.get("password")
    if not username and not password:
        return "skipped", "no_credentials", None
    if not username or not password:
        return "incomplete", "incomplete_credentials", None
    async with step("auth.find_login_form"):
        fields = await find_login_form(page, values, navigate)
    if fields is None:
        return "not_found", "login_form_not_found", None
    signals = await submit_login(page, fields, username, password, step=step, timeout_ms=timeout_ms)
    async with step("auth.confirm"):
        status, reason = classify(signals)
    return status, reason, signals
