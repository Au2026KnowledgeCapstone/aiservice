"""A requirement about visitors without an account must not run signed in.

The engine signs in once per run whenever the environment carries credentials,
and every requirement inherited that session. "A shopper can complete checkout
without creating an account" was therefore evaluated as a signed-in shopper —
which cannot evidence it either way. Run #4 against a live storefront returned
`pass` on exactly that premise.

Inferred from the requirement text rather than configured: the job envelope has
no per-requirement channel, and widening it is not this engine's call.
"""
import pytest

from engines.mvp.requirement import requires_anonymous_session


def _requirement(title="", description="", criteria=()):
    return {"title": title, "description": description, "acceptance_criteria": list(criteria), "source": ""}


@pytest.mark.parametrize("requirement", [
    _requirement("Checkout without Account", "A shopper can complete checkout without creating an account."),
    _requirement("Guest checkout", "A guest can place an order."),
    _requirement("Browse", "Anonymous visitors can browse the catalog."),
    _requirement("Cart", "", ["Items can be added without an account."]),
    _requirement("Signup prompt", "", ["No account is required to view prices."]),
    _requirement("Read-only", "Content is visible to users who are not signed in."),
])
def test_anonymous_subjects_are_detected(requirement):
    assert requires_anonymous_session(requirement) is True


@pytest.mark.parametrize("requirement", [
    _requirement("Order Activity Log", "Every status change is appended to an order activity log."),
    _requirement("Profile editing", "A signed-in user can edit their profile."),
    _requirement("Admin", "An administrator can refund an order."),
    _requirement("Cart persistence", "", ["A returning shopper still sees their cart."]),
])
def test_ordinary_requirements_keep_the_signed_in_session(requirement):
    """The common case must be untouched — withholding login everywhere would
    break every requirement that needs an authenticated user."""
    assert requires_anonymous_session(requirement) is False


def test_the_criteria_are_read_as_well_as_the_description():
    """The signal often lives only in an acceptance criterion."""
    requirement = _requirement("Checkout", "A shopper buys a product.",
                               ["The checkout process does not require any account details."])
    assert requires_anonymous_session(requirement) is True


def test_an_empty_requirement_is_not_anonymous():
    assert requires_anonymous_session(_requirement()) is False
