"""A control with no accessible name cannot be a named destination.

`selectable` lets an unnamed `<a href>` through for navigation — right for an
ordinary link, but icon-only header controls (search, cart, account) are
unnamed links too. Against a live storefront the model picked the search toggle
for a planned "Checkout" click three runs running, opening a full-screen search
panel each time. Abstaining names the real defect — the page's navigation
controls have no accessible names — instead of acting on the wrong control.
"""
import pytest

from engines.mvp.action_contracts import selectable
from engines.mvp.planner import choose_element
from engines.mvp.goals import GoalStep


def _navigate(destination_label="Checkout"):
    return GoalStep(
        action="click", purpose="navigate", expected_change="url",
        intent="Begin the checkout process", target_description="Checkout button in the cart",
        destination_label=destination_label,
    )


def _observation(*controls):
    return {"observation_id": "o1", "controls": list(controls), "content_regions": []}


def _link(element_id, name, href="/x"):
    return {"element_id": element_id, "role": "link", "name": name, "href": href, "actionable": True}


def test_an_unnamed_link_is_still_selectable_in_principle():
    """Documents the gap this guard closes — the role gate alone allows it."""
    assert selectable(_navigate(), {"role": "link", "name": "", "href": "/x"}) is True


async def test_abstains_when_no_navigation_control_has_a_name():
    choice = await choose_element(None, _navigate(), _observation(_link("e1", "")))
    assert choice.element_id is None
    assert choice._selection_method == "unnamed_controls"
    assert "accessible name" in choice.explanation


async def test_a_named_control_is_not_blocked_by_the_guard():
    """The guard must only remove unnamed candidates, never abstain outright
    when a named one exists. Provider is None, so reaching the model raises —
    that AttributeError is the proof the shortlist survived rather than
    short-circuiting into an abstain."""
    observation = _observation(_link("e1", "Checkout", "/checkout"))
    with pytest.raises(AttributeError):
        await choose_element(None, _navigate(), observation)


async def test_unnamed_candidates_are_dropped_when_a_named_one_exists():
    """The unnamed header icons must not reach the model's shortlist at all."""
    seen = {}

    class Recorder:
        async def structured(self, *, operation, system, user, schema, images=()):
            import json
            seen.update(json.loads(user))
            raise RuntimeError("stop here")

    observation = _observation(_link("e1", "Checkout", "/checkout"), _link("e2", ""))
    with pytest.raises(RuntimeError, match="stop here"):
        await choose_element(Recorder(), _navigate(), observation)
    offered = [item["element_id"] for item in seen["current_page"]["controls"]]
    assert offered == ["e1"], offered


@pytest.mark.parametrize("destination", [None, ""])
async def test_a_step_naming_no_destination_is_not_restricted(destination):
    """Without a declared destination there is nothing to match a name against,
    so the guard must not narrow the shortlist. Reaching the AI call (and the
    None-provider AttributeError) is the signal that it did not abstain."""
    with pytest.raises(AttributeError):
        await choose_element(None, _navigate(destination), _observation(_link("e1", "")))
