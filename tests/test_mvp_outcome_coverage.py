"""A criterion asserting a completed outcome needs a step that performs it.

The planner cannot be made deterministic — `temperature=0` plus a fixed seed
narrows the spread, but OpenAI does not promise reproducibility, and replanning
one identical observation still produced six-, seven- and eight-step plans. The
six-step one had no submission step at all: it would have browsed to checkout,
read the page, and left the assessment to decide whether the order "completed".

Deterministic *rejection* is the answer available. Whatever the planner returns,
a plan that cannot evidence the requirement fails here — loudly and identically
every time — instead of producing a differently-wrong run.
"""
import pytest

from engines.mvp.errors import EngineError
from engines.mvp.goals import GoalPlan, GoalStep
from engines.mvp.planner import validate_outcome_coverage

COMPLETES_ORDER = [
    "The checkout process does not require any account details.",
    "The shopper can still complete the order successfully.",
]
READ_ONLY = ["The product page shows the price.", "The log is immutable and cannot be altered."]


def _step(purpose="navigate"):
    return GoalStep(action="click", purpose=purpose, intent="x",
                    target_description="y", expected_change="url")


def _plan(steps, coverage_notes=(), preconditions=(), testability="automatable"):
    return GoalPlan(
        objective="o", preconditions=list(preconditions), expected_behavior="e",
        verification_criteria=["v"], priority="high", testability=testability,
        steps=steps, may_mutate=True, coverage_notes=list(coverage_notes),
    )


def test_a_plan_that_silently_omits_the_outcome_is_rejected():
    """The observed failure: browse to checkout, read it, claim the order shipped."""
    with pytest.raises(EngineError, match="no step that performs the outcome"):
        validate_outcome_coverage(_plan([_step(), _step()]), {"acceptance_criteria": COMPLETES_ORDER})


def test_a_plan_that_performs_the_outcome_is_accepted():
    validate_outcome_coverage(_plan([_step(), _step("submit")]), {"acceptance_criteria": COMPLETES_ORDER})


@pytest.mark.parametrize("kwargs", [
    {"coverage_notes": ["No payment method is available in this environment."]},
    {"preconditions": ["A configured payment method is required."]},
    {"testability": "manual"},
])
def test_a_declared_gap_is_not_a_failure(kwargs):
    """Honest partial coverage is what the instruction asks for; only the silent
    omission is rejected."""
    validate_outcome_coverage(_plan([_step()], **kwargs), {"acceptance_criteria": COMPLETES_ORDER})


def test_read_only_criteria_need_no_submission():
    """Most requirements are not about completing a transaction — this must not
    start demanding a submit step from every plan."""
    validate_outcome_coverage(_plan([_step(), _step()]), {"acceptance_criteria": READ_ONLY})


def test_a_requirement_with_no_criteria_is_not_judged():
    validate_outcome_coverage(_plan([_step()]), {"acceptance_criteria": []})


@pytest.mark.parametrize("criterion", [
    "All significant actions related to an order are recorded.",
    "The checkout process does not require any account details.",
])
def test_criteria_that_describe_rather_than_transact_are_exempt(criterion):
    """Narrow on purpose: 'an order is logged' is evidenced by reading, and
    over-reaching here would reject good plans for ordinary requirements."""
    validate_outcome_coverage(_plan([_step()]), {"acceptance_criteria": [criterion]})
