"""Session lifecycle: launch, login, per-requirement contexts, observation, close.

Pattern copied from app/operations/verification.py for request interception
and WebSocket denial (this codebase's house style for driving a browser).
Also carries the reference's `runtime.py` BrowserSession responsibilities
(observe/resolve_element/wait_ready/capture_is_consistent) — kept in this one
module rather than split into a same-named file, since they're the same live
session object Step 1 already introduced.

No pinned-IP egress proxy here (reference's proxy.py): verification.py, the
pattern this handoff says to copy for driving the browser, does not use one,
and A4 stays consistent with that already-reviewed pattern rather than
building a second, inconsistent mechanism for DNS-pinning/TOCTOU protection.

Request interception is still two-layered, though, because `context.route`
alone measurably is not enough: Playwright's `route()` only sees the first
request of a redirect chain — confirmed directly, not assumed from the
reference's comment about it — so a disallowed-origin redirect would sail
through unchecked with route() alone. The CDP `Fetch` domain (`_attach_cdp_policy`
below) sees every hop and is what actually makes "a mid-run redirect to a
disallowed origin is aborted" true. This is unrelated to the egress-proxy
question above: it needs no raw-socket relay, just a second interception
point in the same page.
"""
import asyncio
from urllib.parse import urlsplit

from engines.base import Credentials, Target
from engines.mvp.checkpoints import destination_content_ready, page_state
from engines.mvp.contracts import EngineConfiguration
from engines.mvp.discovery import discover
from engines.mvp.errors import EngineError, PolicyDenied
from engines.mvp.login import STEP_MESSAGES as LOGIN_STEP_MESSAGES, attempt_login
from engines.mvp.policy import NetworkPolicy, origin
from engines.mvp.redaction import Redactor
from engines.mvp.tracing import trace_step

PREPARE_TIMEOUT_SECONDS = 30
PAGE_DEFAULT_TIMEOUT_MS = 8000
READY_TIMEOUT_MS = 10000

READY_JS = """() => new Promise(resolve => {
  let quiet=Date.now();
  const observer=new MutationObserver(()=>{quiet=Date.now()});
  observer.observe(document.documentElement,{subtree:true,childList:true,characterData:true,attributes:true});
  const started=Date.now();
  const timer=setInterval(()=>{
    const busy=[...document.querySelectorAll('[aria-busy="true"], [role="progressbar"]:not([aria-valuenow])')].some(el=>el.getClientRects().length>0);
    const stable=document.readyState!=='loading' && !!document.body && !busy && Date.now()-quiet>=300;
    if(stable || Date.now()-started>=5000){clearInterval(timer);observer.disconnect();resolve(stable)}
  },100);
})"""


def _is_top_level_navigation(request) -> bool:
    """Top-level navigation only — an embedded frame is not the page moving.

    `is_navigation_request()` is also true for a sub-frame's document load, so
    testing it alone rejected every cross-origin iframe. The policy allows
    public subresources, and an iframe is one: it cannot carry the page off the
    target application, which is what this rule exists to prevent. Rejecting
    them blocked Stripe's payment form, which is exactly how a checkout
    requirement became untestable.
    """
    if not request.is_navigation_request():
        return False
    frame = getattr(request, "frame", None)
    return frame is None or frame.parent_frame is None


async def _route_handler(policy: NetworkPolicy, route, trace=None):
    request = route.request
    top_level = _is_top_level_navigation(request)
    try:
        await policy.check(request.url, request.method, top_level)
        await route.continue_()
    except PolicyDenied as exc:
        policy.denied(request.url, str(exc), critical=top_level)
        if trace is not None:
            await trace.emit(
                "browser.network.blocked", "failed", "Browser request blocked by network policy.",
                host=urlsplit(request.url).hostname or "", error_type=type(exc).__name__,
            )
        await route.abort()


async def _attach_cdp_policy(context, page, policy: NetworkPolicy, trace=None) -> None:
    """Catches every redirect hop; route() above only sees the first request."""
    cdp = await context.new_cdp_session(page)
    # The CDP layer sees every redirect hop, so it needs the same top-level
    # distinction as the route handler above: a Document request from an
    # embedded frame is not the page navigating away.
    main_frame_id = None
    try:
        await cdp.send("Page.enable")
        main_frame_id = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
    except Exception:
        pass

    async def paused(event):
        request = event["request"]
        top_level = event.get("resourceType") == "Document" and (
            main_frame_id is None or event.get("frameId") == main_frame_id
        )
        try:
            await policy.check(request["url"], request["method"], top_level)
            await cdp.send("Fetch.continueRequest", {"requestId": event["requestId"]})
        except PolicyDenied as exc:
            policy.denied(request["url"], str(exc), critical=event.get("resourceType") in {"Document", "XHR", "Fetch", "Script"})
            if trace is not None:
                await trace.emit(
                    "browser.network.blocked", "failed", "Browser request blocked by network policy.",
                    host=urlsplit(request["url"]).hostname or "", error_type=type(exc).__name__,
                )
            await cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})

    cdp.on("Fetch.requestPaused", lambda event: asyncio.ensure_future(paused(event)))
    await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})


def _login_step(trace):
    """Adapt the shared login module's canonical step names onto the run trace."""
    def step(name):
        return trace_step(trace, name, LOGIN_STEP_MESSAGES.get(name, name))
    return step


async def _login(page, credentials: Credentials, policy: NetworkPolicy, trace=None) -> bool:
    """Returns True if a login was attempted and verified; False if no credentials were supplied.

    The success condition is a browser state change, not a known auth provider —
    see engines/mvp/login.py. Nothing about the application has to be configured.
    """
    async def navigate(url):
        await policy.check(url, "GET", True)
        await page.goto(url, wait_until="domcontentloaded")

    async with trace_step(trace, "auth.login", "Authenticate with the configured test account."):
        status, reason, signals = await attempt_login(
            page, credentials.values, step=_login_step(trace), navigate=navigate,
        )
        if status == "skipped":
            if trace is not None:
                await trace.emit("auth.skipped", "info", "No test login credentials were configured.")
            return False
        if status == "incomplete":
            raise EngineError("Partial credentials were supplied; both a username and a password are required.")
        if status == "not_found":
            raise EngineError("No sign-in form could be found on the application.")
        if trace is not None:
            await trace.emit(
                "auth.signals", "info", "Observed sign-in state change.",
                reason=reason, **signals.as_details(),
            )
        if status == "rejected":
            raise EngineError("The test account sign-in was rejected by the application.")
        if status != "verified":
            raise EngineError("The sign-in could not be confirmed from the resulting page state.")
    return True


class MvpSession:
    """Holds the live browser for one run. Credentials never touch this object."""

    def __init__(self, playwright, browser, policy: NetworkPolicy, redactor: Redactor, target: Target, state=None):
        self.playwright = playwright
        self.browser = browser
        self.policy = policy
        self.redactor = redactor
        self.trace = target.trace
        self.requirement_index = 1
        self.target_url = target.url
        self.application_map = target.application_map
        self.environment_id = target.environment_id
        self.environment_revision = target.environment_revision
        self.viewport = {"width": target.viewport_width, "height": target.viewport_height}
        self.configuration = EngineConfiguration()
        self.state = state
        self.elements = {}
        self.observation_sequence = 0
        self.discovery_hint = ""
        self.recording_started_at = None
        self.auth_evidence = {"method": "credentials" if state else "none", "login_completed": bool(state), "isolated_session_verified": False}
        self.live_views = target.live_views
        self.run_id = target.run_id

    async def open_context(self, anonymous: bool = False):
        """A fresh context per requirement, carrying login forward via storage_state.

        `anonymous` withholds that login for one requirement. A requirement
        about what a visitor can do without an account cannot be evidenced from
        a signed-in session, and the run-level sign-in would otherwise apply to
        every requirement indiscriminately.
        """
        kwargs = {"service_workers": "block", "accept_downloads": False, "viewport": self.viewport}
        if self.state and not anonymous:
            kwargs["storage_state"] = self.state
        context = await self.browser.new_context(**kwargs)
        context.set_default_timeout(PAGE_DEFAULT_TIMEOUT_MS)

        async def route_handler(route):
            await _route_handler(self.policy, route, self.trace)

        await context.route("**/*", route_handler)
        await context.route_web_socket("**/*", lambda ws: ws.close())
        page = await context.new_page()
        if self.live_views is not None:
            try:
                await self.live_views.attach(self.run_id, page)
            except Exception:
                pass  # A viewer failure must never fail the product validation run.
        page.on("dialog", lambda dialog: asyncio.ensure_future(dialog.dismiss()))
        await _attach_cdp_policy(context, page, self.policy, self.trace)
        return context, page

    async def open_landing(self, page) -> None:
        async with trace_step(self.trace, "browser.open_target", "Open the configured application page."):
            await self.policy.check(self.target_url, "GET", True)
            response = await page.goto(self.target_url, wait_until="domcontentloaded")
        if response and response.status >= 400:
            raise EngineError("Target returned an HTTP error. Check the application URL and base path.")
        await self.wait_ready(page)
        if self.state is not None:
            self.auth_evidence["isolated_session_verified"] = True

    async def wait_ready(self, page) -> None:
        await page.wait_for_load_state("domcontentloaded", timeout=READY_TIMEOUT_MS)
        # Fixed trusted script: DOM must be quiet and visible busy indicators absent.
        ready = await page.evaluate(READY_JS)
        if not ready:
            raise EngineError("Page did not become ready: loading indicators or continuing DOM updates prevented a stable checkpoint.")

    async def observe(self, page) -> dict:
        if origin(page.url) != self.policy.target_origin:
            raise PolicyDenied("Observation outside target origin blocked")
        self.observation_sequence += 1
        observation_id = f"o{self.observation_sequence}"
        self.elements = {}
        snapshot = await page.locator("body").aria_snapshot(timeout=4000)
        controls, self.elements, discovery = await discover(page, observation_id, self.redactor, self.discovery_hint)
        content_images = []
        images = page.locator("img")
        for index in range(min(await images.count(), 20)):
            element = images.nth(index)
            if not await element.is_visible():
                continue
            dimensions = await element.evaluate("el => ({loaded: el.complete && el.naturalWidth > 0, width: el.naturalWidth, height: el.naturalHeight})")
            content_images.append({"alt": self.redactor.text(await element.get_attribute("alt") or "", 300), **dimensions})
        state = await page_state(page)
        regions = [{"name": self.redactor.text(item["name"], 200), "text": self.redactor.text(item["text"], 300)} for item in state["regions"][:20]]
        return {
            "observation_id": observation_id,
            "url": self.redactor.text(origin(page.url) + urlsplit(page.url).path, 2000),
            "accessible_ui": self.redactor.text(snapshot, 12000),
            "controls": controls,
            "content_images": content_images,
            "discovery": discovery,
            "content_regions": regions,
            "interaction_context": {
                "popups": [{"role": popup["role"], "name": self.redactor.text(popup["name"], 200)} for popup in state["popups"]],
                # Role-agnostic: a viewport-covering fixed/absolute layer blocks
                # every later click whether or not it declares a dialog role.
                "overlays": [{"name": self.redactor.text(overlay["name"], 200)} for overlay in state.get("overlays", [])],
            },
            "page_state_hash": state["state_hash"],
            "visual_content_hash": state["visual_hash"],
            # "Has the page rendered and settled?" — not "is the page perfectly
            # still?". Perpetual motion is normal (banners, timers, marquees)
            # and is recorded per observation rather than treated as not-ready.
            "render_ready": state["fonts_ready"] and not state["busy"] and destination_content_ready(state),
            "unloaded_images": sum(1 for image in state["images"] if not image["loaded"]),
        }

    async def capture_is_consistent(self, page, observation) -> bool:
        """Is the page being acted on still the page that was reasoned about?

        Same URL and same controls, rendered, and not busy. This deliberately
        tolerates motion that does not move a control: a page with an
        auto-rotating banner or a live countdown changes its text and image
        srcs forever, and gating on that made every action on such a page
        impossible (zero actions taken, "the page did not finish loading").

        What is given up: a screenshot may differ from the observed state in
        pixels that belong to moving content, and may contain an image that is
        still loading. Both are now recorded on the observation
        (`ongoing_motion`, `unloaded_images`) so evidence is read with that in
        mind. What is still guaranteed: no action runs against a control that
        moved, changed name, or changed state under the observation, and no
        checkpoint is recorded for an unrendered or busy page. Whether an
        action actually had its intended effect is a separate, still-strict
        question answered by wait_for_transition.
        """
        state = await page_state(page)
        if state["visual_hash"] != observation.get("visual_content_hash"):
            observation["ongoing_motion"] = True
        # The screenshot was taken between observe() and this re-check, so keep
        # whichever side saw more still loading rather than letting a later
        # re-check of an older observation report a cleaner page than its own
        # evidence showed.
        observation["unloaded_images"] = max(
            observation.get("unloaded_images", 0),
            sum(1 for image in state["images"] if not image["loaded"]),
        )
        return (
            observation.get("render_ready", False)
            and state["state_hash"] == observation["page_state_hash"]
            and state["fonts_ready"]
            and not state["busy"]
        )

    async def await_consistent(self, page, observation, attempts: int = 3, delay: float = 0.2) -> bool:
        """capture_is_consistent with a small bounded resample.

        A single sample can land on a genuinely transient blip (a control
        mid-re-render). Callers that gate an action on consistency but have no
        retry of their own use this so one unlucky reading does not abort a
        step. Bounded on purpose: a page whose controls really will not settle
        must still fail.
        """
        for attempt in range(attempts):
            if await self.capture_is_consistent(page, observation):
                return True
            if attempt + 1 < attempts:
                await asyncio.sleep(delay)
        return False

    async def resolve_element(self, element_id):
        candidate = self.elements.get(element_id)
        if candidate is None:
            raise EngineError("Selected element ID is not in the current observation.")
        if await candidate.count() != 1 or not await candidate.is_visible():
            raise EngineError("Observed control changed or became ambiguous before interaction.")
        return candidate

    async def close(self) -> None:
        try:
            await asyncio.wait_for(self.browser.close(), 10)
        except Exception:
            pass
        finally:
            try:
                await asyncio.wait_for(self.playwright.stop(), 5)
            except Exception:
                pass


async def open_session(target: Target, credentials: Credentials) -> MvpSession:
    from playwright.async_api import async_playwright

    policy = NetworkPolicy(target.url)
    redactor = Redactor(credentials.values)
    async with asyncio.timeout(PREPARE_TIMEOUT_SECONDS):
        async with trace_step(target.trace, "browser.launch", "Start an isolated Chromium browser."):
            playwright = await async_playwright().start()
        try:
            async with trace_step(target.trace, "browser.create", "Create the headless Chromium process."):
                browser = await playwright.chromium.launch(headless=True, args=["--no-proxy-server"])
            try:
                state = None
                async with trace_step(target.trace, "browser.context", "Create an isolated browser context."):
                    context = await browser.new_context(
                        service_workers="block", accept_downloads=False,
                        viewport={"width": target.viewport_width, "height": target.viewport_height},
                    )
                context.set_default_timeout(PAGE_DEFAULT_TIMEOUT_MS)
                page = None
                try:

                    async def route_handler(route):
                        await _route_handler(policy, route, target.trace)

                    await context.route("**/*", route_handler)
                    await context.route_web_socket("**/*", lambda ws: ws.close())
                    page = await context.new_page()
                    if target.live_views is not None:
                        try:
                            await target.live_views.attach(target.run_id, page)
                        except Exception:
                            pass
                    await _attach_cdp_policy(context, page, policy, target.trace)
                    async with trace_step(target.trace, "browser.open_target", "Open the configured application page."):
                        await policy.check(target.url, "GET", True)
                        await page.goto(target.url, wait_until="domcontentloaded")
                    logged_in = await _login(page, credentials, policy, target.trace)
                    if logged_in:
                        state = await context.storage_state()
                finally:
                    if target.live_views is not None and page is not None:
                        await target.live_views.detach(target.run_id, page)
                    await context.close()
            except BaseException:
                await browser.close()
                raise
        except BaseException:
            await playwright.stop()
            raise
    return MvpSession(playwright, browser, policy, redactor, target, state=state)
