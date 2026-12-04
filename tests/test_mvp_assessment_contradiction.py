"""A satisfied verdict must not cite a page saying the thing never happened.

Observed against a live storefront: "the shopper can still complete the order
successfully" came back `satisfied`, citing a page that read "You have not
placed any orders yet" and "Your cart is empty". The run reported `pass` on a
requirement nothing had met. A confident wrong pass is the worst result this
engine can produce — an inconclusive at least sends someone to look.
"""
import pytest

from engines.mvp.assessment import contradicted_by_evidence


def _page(accessible_ui="", *region_texts):
    return {"accessible_ui": accessible_ui, "content_regions": [{"text": text} for text in region_texts]}


MY_ACCOUNT = _page("My account Dashboard Orders", "Recent orders You have not placed any orders yet", "Your cart is empty")
ORDER_PLACED = _page("Order confirmation", "Thank you! Order #1001 placed successfully")

COMPLETES_ORDER = "The shopper can still complete the order successfully."


def test_the_false_pass_is_caught():
    """The exact production failure."""
    assert contradicted_by_evidence(COMPLETES_ORDER, [MY_ACCOUNT]) == "inconclusive"


def test_a_real_confirmation_still_satisfies():
    assert contradicted_by_evidence(COMPLETES_ORDER, [ORDER_PLACED]) is None


def test_a_criterion_about_absence_is_not_contradicted():
    """"Checkout requires no account details" is corroborated by an empty state."""
    criterion = "The checkout process does not require any account details."
    assert contradicted_by_evidence(criterion, [MY_ACCOUNT]) is None


@pytest.mark.parametrize("criterion", [
    "The cart can be emptied by the shopper.",
    "The shopper can remove an item from the cart.",
    "An order can be cancelled before dispatch.",
])
def test_criteria_whose_subject_is_removal_are_exempt(criterion):
    """Stems, so emptied/removes/cancelled all count as absence criteria."""
    assert contradicted_by_evidence(criterion, [MY_ACCOUNT]) is None


def test_an_empty_search_result_contradicts_a_results_criterion():
    assert contradicted_by_evidence("Search returns matching products.", [_page("", "No results found")]) == "inconclusive"


def test_no_cited_evidence_is_not_a_contradiction():
    """Nothing to disagree with; other guards already require evidence."""
    assert contradicted_by_evidence(COMPLETES_ORDER, []) is None


def test_one_contradicting_page_among_several_is_enough():
    assert contradicted_by_evidence(COMPLETES_ORDER, [ORDER_PLACED, MY_ACCOUNT]) == "inconclusive"


# --- a capability the flow needs, which the application says it lacks --------
CHECKOUT_BLOCKED = _page(
    "Checkout Contact Information Email Already have an account? Log in "
    "Shipping Address Shipping is not available at the moment. Please contact us to complete your order. "
    "Payment Information Pick a payment method No payment methods available Select a payment method"
)


def test_a_checkout_that_cannot_proceed_contradicts_order_completion():
    """The second false pass: the assessor called "the shopper can complete the
    order" satisfied while citing a page offering no payment or shipping."""
    assert contradicted_by_evidence(COMPLETES_ORDER, [CHECKOUT_BLOCKED]) == "violated"


def test_the_no_account_criterion_is_still_satisfiable_on_that_page():
    """Criterion 1 is genuinely met there — guest checkout was reached — so the
    guard must not drag it down with criterion 2."""
    criterion = "The checkout process does not require any account details."
    assert contradicted_by_evidence(criterion, [CHECKOUT_BLOCKED]) is None


def test_ordinary_availability_wording_is_not_a_contradiction():
    """"12 available" must not read as "no … available"."""
    assert contradicted_by_evidence("The product page shows stock.", [_page("In stock. 12 available")]) is None


def test_capability_absence_is_a_defect_not_an_unknown():
    """The under-reporting gap: a checkout offering no payment method is the
    defect the requirement exists to catch, not a gap in our evidence."""
    assert contradicted_by_evidence(COMPLETES_ORDER, [CHECKOUT_BLOCKED]) == "violated"


def test_missing_records_stay_inconclusive():
    """An empty order list can mean nobody seeded test data, so it withdraws
    the pass without asserting a fault."""
    assert contradicted_by_evidence(COMPLETES_ORDER, [MY_ACCOUNT]) == "inconclusive"
