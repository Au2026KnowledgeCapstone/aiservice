"""One unusable field action must not discard the steps before it.

A checkout requirement is partly answerable without submitting anything — "does
this ask for account details?" is visible on the checkout page. Failing the
whole plan because the model wrote one `fill` for a whole address form threw
that away too, and the run reported zero actions and no evidence.
"""
import pytest

from engines.mvp.errors import EngineError
from engines.mvp.goals import GoalPlan, GoalStep
from engines.mvp.planner import validate_atomic_fields


def _step(action="click", purpose="navigate", description="Accessories link", intent="go", value=None, change="url"):
    return GoalStep(
        action=action, purpose=purpose, intent=intent,
        target_description=description, expected_change=change, value=value,
    )


def _plan(steps):
    return GoalPlan(
        objective="o", preconditions=[], expected_behavior="e", verification_criteria=["v"],
        priority="high", testability="automatable", steps=steps, may_mutate=True, coverage_notes=[],
    )


def _address_fill():
    """What the model actually produced against the live storefront."""
    return _step(
        action="fill", purpose="enter_text", change="content",
        description="Shipping address fields on checkout page",
        intent="Enter shipping information needed for checkout",
        value="John Doe, 123 Main St, Anytown, USA 12345",
    )


def test_the_valid_prefix_survives_and_the_gap_is_recorded():
    plan = validate_atomic_fields(
        _plan([_step(), _step(), _step(), _address_fill(), _step(purpose="submit", description="Place order", change="content")]),
        {},
    )
    assert [step.action for step in plan.steps] == ["click", "click", "click"]
    assert len(plan.coverage_notes) == 1
    assert "Steps from 4 onward" in plan.coverage_notes[0]


def test_a_plan_whose_first_field_action_is_unusable_still_fails():
    """Nothing executable is left, so there is no partial result to report."""
    with pytest.raises(EngineError, match="No browser interaction was started"):
        validate_atomic_fields(_plan([_address_fill()]), {})


def test_a_one_field_per_step_plan_is_untouched():
    plan = validate_atomic_fields(
        _plan([_step(), _step(action="fill", purpose="enter_text", description="Email address",
                            intent="enter email", value="a@b.c", change="content")]),
        {},
    )
    assert len(plan.steps) == 2
    assert plan.coverage_notes == []


def test_a_placeholder_value_also_truncates():
    placeholder = _step(
        action="fill", purpose="enter_text", change="content",
        description="Street", intent="enter street", value="appropriate value for each input",
    )
    plan = validate_atomic_fields(_plan([_step(), placeholder]), {})
    assert len(plan.steps) == 1
    assert "placeholder" in plan.coverage_notes[0]
