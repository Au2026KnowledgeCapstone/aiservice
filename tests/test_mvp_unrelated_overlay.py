"""A content change is not proof the planned action happened.

Observed on a storefront: a planned "add the item to the cart" click selected
the header search toggle instead. A full-screen search panel opened, which
satisfied the content-changed postcondition, so the step was recorded as
completed while the cart stayed empty — and the panel then intercepted every
later click, so the run died several steps downstream on an opaque timeout.

Overlays themselves are normal (a cart drawer, a confirm dialog), so the test
that matters is whether the layer that appeared relates to what the step said
it was doing.
"""
import pytest

from engines.mvp.action_contracts import unrelated_overlay, wrong_destination
from engines.mvp.goals import GoalStep

ADD_TO_CART = GoalStep(
    action="click", purpose="activate", expected_change="content",
    intent="Add the selected item to the shopping cart",
    target_description="button for adding the item to the shopping cart",
    destination_label="Add to Cart",
)


def _observation(*overlay_names):
    return {"interaction_context": {"overlays": [{"name": name} for name in overlay_names]}}


def test_an_unrelated_search_panel_is_rejected():
    """The exact production failure."""
    assert unrelated_overlay(ADD_TO_CART, _observation("Search"), _observation()) is True


def test_a_cart_drawer_is_accepted():
    """Opening the cart is what an add-to-cart click is supposed to do."""
    assert unrelated_overlay(ADD_TO_CART, _observation("Your Cart"), _observation()) is False


def test_no_overlay_is_not_a_fault():
    assert unrelated_overlay(ADD_TO_CART, _observation(), _observation()) is False


def test_an_overlay_already_open_is_not_newly_opened():
    """Only a layer that appeared across this action is evidence about it."""
    assert unrelated_overlay(ADD_TO_CART, _observation("Search"), _observation("Search")) is False


def test_a_step_describing_a_dialog_accepts_that_dialog():
    step = GoalStep(
        action="click", purpose="activate", expected_change="content",
        intent="Open the shipping options dialog", target_description="Shipping options button",
    )
    assert unrelated_overlay(step, _observation("Shipping options"), _observation()) is False


@pytest.mark.parametrize("name", ["", "   "])
def test_an_unnamed_overlay_is_not_judged(name):
    """An anonymous layer carries no evidence either way; do not fail on it."""
    step = GoalStep(
        action="click", purpose="activate", expected_change="content",
        intent="Add the item", target_description="Add to cart button",
    )
    assert unrelated_overlay(step, _observation(name), _observation()) is True


def test_a_step_with_no_describable_words_is_not_judged():
    """Without words to compare against, abstain rather than guess."""
    step = GoalStep(action="click", purpose="activate", expected_change="content", intent="Go", target_description="the")
    assert unrelated_overlay(step, _observation("Search"), _observation()) is False


# --- destination verification -------------------------------------------------
# Same failure shape as the overlay above: a wrong control satisfied a weak
# postcondition. A planned "Checkout" click returned to the product listing,
# and the next step reported that checkout asked for no account details while
# reading a category page. A wrong pass is worse than a failure.

def _navigate(destination_label):
    return GoalStep(
        action="click", purpose="navigate", expected_change="url",
        intent="go to the next stage", target_description="link",
        destination_label=destination_label,
    )


def _landing(url, *region_names):
    return {"url": url, "content_regions": [{"name": name} for name in region_names]}


def test_checkout_landing_on_the_product_listing_is_rejected():
    """The exact production failure."""
    assert wrong_destination(_navigate("Checkout"), _landing("https://s/accessories", "Accessories", "Filters")) is True


@pytest.mark.parametrize("label,url,region", [
    ("Checkout", "https://s/checkout", "Shipping Address"),
    ("Cart", "https://s/cart", "Your Cart"),
    ("Accessories", "https://s/accessories", "Accessories"),
])
def test_arriving_where_the_step_said_is_accepted(label, url, region):
    assert wrong_destination(_navigate(label), _landing(url, region)) is False


def test_a_region_naming_the_destination_is_enough():
    """The URL need not spell it out if the page does."""
    assert wrong_destination(_navigate("Checkout"), _landing("https://s/x", "Checkout Summary")) is False


@pytest.mark.parametrize("label", ["Home", "Back", "Continue", "Next"])
def test_labels_that_only_say_go_are_not_judged(label):
    """"Back" names no destination, so nothing can contradict it."""
    assert wrong_destination(_navigate(label), _landing("https://s/accessories", "Accessories")) is False


def test_no_declared_destination_is_not_judged():
    assert wrong_destination(_navigate(None), _landing("https://s/accessories", "Accessories")) is False


def test_a_landing_page_with_no_identity_is_not_judged():
    """Abstain rather than fail a page that tells us nothing about itself."""
    assert wrong_destination(_navigate("Checkout"), _landing("https://s/")) is False
