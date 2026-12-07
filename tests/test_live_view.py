"""LiveViewHub fanout: a viewer must never slow down or break a run.

No browser and no network. A fake CDP session stands in for Playwright so the
backpressure and lifecycle rules can be asserted directly.
"""
import asyncio

from app.jobs.live_view import RESTING_CURSOR, LiveViewHub


class FakeCdp:
    def __init__(self):
        self.sent = []
        self.handlers = {}
        self.detached = False

    def on(self, event, handler):
        self.handlers[event] = handler

    async def send(self, method, params=None):
        self.sent.append((method, params))

    async def detach(self):
        self.detached = True

    async def emit_frame(self, data="BASE64JPEG", session_id="s1"):
        self.handlers["Page.screencastFrame"]({"data": data, "sessionId": session_id})
        await asyncio.sleep(0)  # Let the handler's task run.


class FakeContext:
    def __init__(self, cdp):
        self.cdp = cdp

    async def new_cdp_session(self, page):
        return self.cdp


class FakePage:
    def __init__(self):
        self.cdp = FakeCdp()
        self.context = FakeContext(self.cdp)


def _drain(viewer):
    return [viewer.get_nowait() for _ in range(viewer.qsize())]


async def test_subscriber_learns_whether_a_browser_is_attached_yet():
    hub = LiveViewHub()
    waiting = hub.subscribe("run-1")
    assert waiting.get_nowait() == {"type": "state", "state": "waiting"}

    await hub.attach("run-1", FakePage())
    live = hub.subscribe("run-1")
    assert live.get_nowait() == {"type": "state", "state": "live"}


async def test_attach_starts_a_view_only_screencast_and_acks_each_frame():
    hub = LiveViewHub()
    page = FakePage()
    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", page)

    method, params = page.cdp.sent[0]
    assert method == "Page.startScreencast"
    assert params["format"] == "jpeg"
    assert params["everyNthFrame"] == 2

    await page.cdp.emit_frame(data="FRAME-1")
    messages = [viewer.get_nowait() for _ in range(viewer.qsize())]
    # Frame payload only; every frame also carries a cursor, which the cursor
    # tests above cover.
    assert {"type": "frame", "data": "FRAME-1"} in [
        {"type": message["type"], "data": message["data"]} for message in messages if message["type"] == "frame"
    ]
    # Without the ack, Chrome stops sending frames after the first one.
    assert ("Page.screencastFrameAck", {"sessionId": "s1"}) in page.cdp.sent


async def test_a_slow_viewer_drops_old_frames_instead_of_blocking():
    hub = LiveViewHub()
    viewer = hub.subscribe("run-1")
    viewer.get_nowait()  # Discard the initial state message.

    for index in range(6):
        hub._publish("run-1", {"type": "frame", "data": f"FRAME-{index}"})

    # The queue is bounded, so a viewer that never reads cannot grow memory
    # without limit or stall the run; it simply misses the frames in between.
    assert viewer.qsize() == 2
    assert [viewer.get_nowait()["data"] for _ in range(2)] == ["FRAME-4", "FRAME-5"]


async def test_detach_stops_the_screencast_and_reports_waiting():
    hub = LiveViewHub()
    page = FakePage()
    await hub.attach("run-1", page)
    viewer = hub.subscribe("run-1")
    viewer.get_nowait()

    await hub.detach("run-1", page)
    assert ("Page.stopScreencast", None) in page.cdp.sent
    assert page.cdp.detached is True
    assert viewer.get_nowait() == {"type": "state", "state": "waiting"}
    assert "run-1" not in hub.pages


async def test_detaching_a_page_that_is_no_longer_current_is_ignored():
    hub = LiveViewHub()
    first, second = FakePage(), FakePage()
    await hub.attach("run-1", first)
    await hub.attach("run-1", second)

    # attach() replaced the first page, so a late detach for it must not
    # tear down the screencast the run is currently using.
    await hub.detach("run-1", first)
    assert hub.pages["run-1"][0] is second
    assert second.cdp.detached is False


async def test_finish_detaches_and_tells_viewers_the_run_is_over():
    hub = LiveViewHub()
    page = FakePage()
    await hub.attach("run-1", page)
    viewer = hub.subscribe("run-1")

    await hub.finish("run-1")
    messages = [viewer.get_nowait() for _ in range(viewer.qsize())]
    assert messages[-1] == {"type": "state", "state": "finished"}
    assert page.cdp.detached is True


async def test_a_frame_carries_the_current_cursor():
    hub = LiveViewHub()
    page = FakePage()
    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", page)
    hub.set_cursor("run-1", {"x": 0.42, "y": 0.31, "phase": "aiming", "action": "click", "label": "Submit order"})

    await page.cdp.emit_frame(data="FRAME-1")
    frames = [message for message in _drain(viewer) if message["type"] == "frame"]
    assert frames[-1]["cursor"]["x"] == 0.42
    assert frames[-1]["cursor"]["phase"] == "aiming"


async def test_a_frame_before_any_measurement_carries_the_resting_pointer():
    hub = LiveViewHub()
    page = FakePage()
    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", page)

    await page.cdp.emit_frame(data="FRAME-1")
    frames = [message for message in _drain(viewer) if message["type"] == "frame"]
    # Attaching seeds the pointer so the overlay is never blank before the
    # first action. `idle` marks it as parked rather than aimed at anything.
    assert frames[-1]["cursor"] == RESTING_CURSOR
    assert frames[-1]["cursor"]["phase"] == "idle"


async def test_a_measured_cursor_replaces_the_seeded_one():
    hub = LiveViewHub()
    page = FakePage()
    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", page)
    hub.set_cursor("run-1", {"x": 0.6, "y": 0.2, "phase": "acting", "action": "click"})

    await page.cdp.emit_frame(data="FRAME-1")
    frames = [message for message in _drain(viewer) if message["type"] == "frame"]
    assert frames[-1]["cursor"]["x"] == 0.6
    assert frames[-1]["cursor"]["phase"] == "acting"


async def test_a_cleared_cursor_is_absent_rather_than_null():
    hub = LiveViewHub()
    page = FakePage()
    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", page)
    hub.set_cursor("run-1", {"x": 0.5, "y": 0.5, "phase": "acting", "action": "click"})
    hub.set_cursor("run-1", None)

    await page.cdp.emit_frame(data="FRAME-1")
    frames = [message for message in _drain(viewer) if message["type"] == "frame"]
    assert "cursor" not in frames[-1]


async def test_detach_forgets_the_measured_cursor():
    hub = LiveViewHub()
    first, second = FakePage(), FakePage()
    await hub.attach("run-1", first)
    hub.set_cursor("run-1", {"x": 0.42, "y": 0.31, "phase": "aiming", "action": "click"})
    await hub.detach("run-1", first)
    assert "run-1" not in hub.cursors

    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", second)
    await second.cdp.emit_frame(data="FRAME-1")
    frames = [message for message in _drain(viewer) if message["type"] == "frame"]
    # A position measured on the old page must not be reported against the new
    # one: the new page gets the resting pointer back, not 0.42/0.31.
    assert frames[-1]["cursor"] == RESTING_CURSOR


async def test_finish_forgets_the_cursor():
    hub = LiveViewHub()
    page = FakePage()
    await hub.attach("run-1", page)
    hub.set_cursor("run-1", {"x": 0.42, "y": 0.31, "phase": "aiming", "action": "click"})

    await hub.finish("run-1")
    assert "run-1" not in hub.cursors


async def test_set_cursor_without_a_run_id_is_ignored():
    hub = LiveViewHub()
    hub.set_cursor(None, {"x": 0.42, "y": 0.31, "phase": "aiming", "action": "click"})
    assert hub.cursors == {}


async def test_a_run_without_an_id_is_never_attached():
    hub = LiveViewHub()
    await hub.attach(None, FakePage())
    assert hub.pages == {}


async def test_unsubscribing_the_last_viewer_forgets_the_run():
    hub = LiveViewHub()
    viewer = hub.subscribe("run-1")
    assert "run-1" in hub.viewers

    hub.unsubscribe("run-1", viewer)
    assert "run-1" not in hub.viewers
    # Publishing to a run nobody is watching must not raise.
    hub._publish("run-1", {"type": "frame", "data": "ignored"})


async def test_resting_keeps_the_position_and_only_changes_phase():
    """A pointer that disappears between steps reads as a broken view, so the
    last measured position stays — resting is not an absence."""
    hub = LiveViewHub()
    page = FakePage()
    viewer = hub.subscribe("run-1")
    await hub.attach("run-1", page)
    hub.set_cursor("run-1", {"x": 0.42, "y": 0.31, "phase": "acting", "action": "click", "label": "Search"})
    hub.rest_cursor("run-1")

    await page.cdp.emit_frame(data="FRAME-1")
    frames = [m for m in _drain(viewer) if m["type"] == "frame"]
    assert frames[-1]["cursor"]["phase"] == "idle"
    assert frames[-1]["cursor"]["x"] == 0.42
    assert frames[-1]["cursor"]["label"] == "Search"


async def test_resting_a_run_with_no_cursor_does_nothing():
    hub = LiveViewHub()
    hub.rest_cursor("run-1")
    hub.rest_cursor(None)
    assert hub.cursors == {}
