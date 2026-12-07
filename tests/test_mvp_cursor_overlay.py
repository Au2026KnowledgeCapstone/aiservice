"""The measurement behind the live-view cursor: normalized at the source,
redacted before it leaves, and never able to fail the run it decorates.

No browser and no network. Ordering against a real click is asserted in
tests/test_mvp_goal_executor.py, which needs a real page to click.
"""
from engines.mvp.goal_executor import _publish_cursor, _rest_cursor
from engines.mvp.goals import GoalStep
from engines.mvp.redaction import Redactor


class FakeHub:
    def __init__(self):
        self.cursors = []
        self.rested = []

    def set_cursor(self, run_id, cursor):
        self.cursors.append((run_id, cursor))

    def rest_cursor(self, run_id):
        self.rested.append(run_id)


class FakeTarget:
    def __init__(self, box, scroll_error=None):
        self.box = box
        self.scroll_error = scroll_error
        self.scrolled = False

    async def scroll_into_view_if_needed(self, timeout=None):
        self.scrolled = True
        if self.scroll_error:
            raise self.scroll_error

    async def bounding_box(self):
        return self.box


class FakeSession:
    def __init__(self, hub, credentials=None, viewport=None):
        self.live_views = hub
        self.run_id = "run-1"
        self.viewport = viewport or {"width": 1280, "height": 800}
        self.redactor = Redactor(credentials or {})


def step(target_description="Submit order button", intent="place the order"):
    return GoalStep(action="click", purpose="activate", intent=intent,
                    target_description=target_description, expected_change="content")


async def test_the_cursor_is_the_normalized_centre_of_the_control():
    hub = FakeHub()
    session = FakeSession(hub)
    target = FakeTarget({"x": 512.0, "y": 240.0, "width": 64.0, "height": 16.0})

    await _publish_cursor(session, target, step(), "aiming")
    run_id, cursor = hub.cursors[-1]
    assert run_id == "run-1"
    # Fractions, not pixels: the screencast is scaled to fit 1440x1000 and the
    # canvas is CSS-scaled again, so only fractions survive both.
    assert (cursor["x"], cursor["y"]) == (544 / 1280, 248 / 800)
    assert cursor["phase"] == "aiming"
    assert cursor["action"] == "click"


async def test_the_control_is_scrolled_into_view_before_it_is_measured():
    hub = FakeHub()
    target = FakeTarget({"x": 10.0, "y": 20.0, "width": 10.0, "height": 10.0})

    await _publish_cursor(FakeSession(hub), target, step(), "aiming")
    # click() does this itself; measuring without it returns the pre-scroll box.
    assert target.scrolled is True


async def test_an_unmeasurable_control_publishes_no_cursor():
    hub = FakeHub()
    # bounding_box() returns None for a hidden or zero-size element. No cursor
    # is the correct answer there, not a guessed one.
    await _publish_cursor(FakeSession(hub), FakeTarget(None), step(), "aiming")
    assert hub.cursors == []


async def test_a_measurement_failure_publishes_no_cursor_and_does_not_raise():
    hub = FakeHub()
    target = FakeTarget({"x": 1.0, "y": 1.0, "width": 1.0, "height": 1.0}, scroll_error=RuntimeError("detached"))

    await _publish_cursor(FakeSession(hub), target, step(), "aiming")
    assert hub.cursors == []


async def test_the_cursor_label_is_redacted():
    hub = FakeHub()
    session = FakeSession(hub, credentials={"password": "hunter2-correct-horse"})
    target = FakeTarget({"x": 0.0, "y": 0.0, "width": 2.0, "height": 2.0})
    described = step(target_description="Confirm for shopper@example.com with hunter2-correct-horse")

    await _publish_cursor(session, target, described, "aiming")
    label = hub.cursors[-1][1]["label"]
    # target_description is not redacted anywhere upstream, unlike event["intent"].
    assert "hunter2-correct-horse" not in label
    assert "shopper@example.com" not in label
    assert "[redacted]" in label and "[email]" in label


async def test_the_label_falls_back_to_the_intent_when_no_control_was_described():
    hub = FakeHub()
    target = FakeTarget({"x": 0.0, "y": 0.0, "width": 2.0, "height": 2.0})

    await _publish_cursor(FakeSession(hub), target, step(target_description=None), "acting")
    assert hub.cursors[-1][1]["label"] == "place the order"


async def test_a_run_without_a_live_view_hub_publishes_nothing():
    session = FakeSession(None)
    target = FakeTarget({"x": 0.0, "y": 0.0, "width": 2.0, "height": 2.0})

    # Nothing to assert but that neither call raises: most runs have no viewer.
    await _publish_cursor(session, target, step(), "aiming")
    _rest_cursor(session)


async def test_ending_a_step_rests_the_pointer_instead_of_removing_it():
    """A pointer that vanishes between steps reads as a broken view. The
    position stays the last one measured; only the phase changes."""
    hub = FakeHub()
    _rest_cursor(FakeSession(hub))
    assert hub.rested == ["run-1"]
    # Crucially, resting must not publish an absence.
    assert hub.cursors == []
