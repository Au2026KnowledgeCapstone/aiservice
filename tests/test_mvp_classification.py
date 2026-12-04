"""Classification must tell a broken engine apart from a gap in the environment.

A user reading a result needs to know whether BlindSpot failed or whether their
application/configuration could not answer the question. Collapsing both onto
`execution_error` told them the engine had broken when it had not.
"""
import ast
from pathlib import Path

import pytest

from engines.base import CriterionSnapshot, RequirementSnapshot
from engines.mvp.execution import Execution
from engines.mvp.outcome import _CLASSIFICATION, to_requirement_outcome

ENGINE_DIR = Path(__file__).resolve().parents[1] / "engines" / "mvp"

REQUIREMENT = RequirementSnapshot(
    id="req-1", title="Checkout without Account", description="A shopper can check out without an account.",
    criteria=[CriterionSnapshot(id="crit-1", text="Checkout requires no account details.")],
)


def _classification_for(internal):
    execution = Execution(outcome="INCONCLUSIVE", classification=internal, observed_behavior="x")
    return to_requirement_outcome(REQUIREMENT, execution).classification


def test_unidentified_control_is_a_locator_failure():
    """Run #5's case: the plan named a control the empty cart did not offer."""
    assert _classification_for("element_not_identified") == "locator_failure"


@pytest.mark.parametrize("internal", ["partial_coverage", "missing_coverage", "possible_missing_test_data"])
def test_coverage_gaps_are_not_engine_errors(internal):
    """Run #4's case: an admin-only requirement aimed at a storefront."""
    assert _classification_for(internal) == "environment_failure"


@pytest.mark.parametrize("internal", ["assessment_failure", "ai_execution_failure", "execution_failure"])
def test_genuine_engine_faults_stay_execution_errors(internal):
    assert _classification_for(internal) == "execution_error"


def test_the_dataclass_default_is_mapped_explicitly():
    """`Execution.classification` defaults to a value that must not fall through.

    It was absent from the table, so every stage without its own branch in
    goal_executor landed on the `.get` fallback and reported as an engine error.
    """
    assert Execution().classification in _CLASSIFICATION


def test_every_classification_the_engine_assigns_is_mapped():
    """The `.get` fallback must never be what decides a user-visible value."""
    assigned = set()
    for path in ENGINE_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            for target in targets:
                named_classification = (
                    (isinstance(target, ast.Attribute) and target.attr == "classification")
                    or (isinstance(target, ast.Name) and target.id == "classification")
                )
                if named_classification and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    assigned.add(node.value.value)
            # `Execution(classification="...")` and `outcome, classification = ...`
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "classification" and isinstance(keyword.value, ast.Constant):
                        assigned.add(keyword.value.value)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
                for target in node.targets:
                    if isinstance(target, ast.Tuple) and any(
                        isinstance(element, ast.Name) and element.id == "classification" for element in target.elts
                    ):
                        assigned.update(
                            item.value for item in node.value.elts
                            if isinstance(item, ast.Constant) and isinstance(item.value, str)
                        )
    unmapped = {name for name in assigned if name not in _CLASSIFICATION}
    # Outcome strings share the tuple-unpack shape; only flag real classifications.
    unmapped -= {"PASS", "FAIL", "INCONCLUSIVE", "NOT_TESTED"}
    assert not unmapped, f"unmapped classifications fall back to execution_error: {sorted(unmapped)}"


def test_a_rejected_plan_is_our_fault_not_the_environments():
    """generate_plan's own validation rejecting a plan never touches the app.

    Reporting that as `environment_failure` sent users to inspect an
    application that behaved perfectly.
    """
    assert _classification_for("invalid_plan") == "execution_error"
