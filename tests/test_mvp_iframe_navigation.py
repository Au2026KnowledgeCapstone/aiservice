"""An embedded frame is not the page navigating away.

`NetworkPolicy` is documented as confining *top-level* navigation to the target,
but the interception layers tested `is_navigation_request()` alone — which is
also true for a sub-frame's document load. Every cross-origin iframe was
therefore rejected, and a blocked Document counts as critical, so the run died.
That is what made a checkout requirement untestable: Stripe renders its payment
form in an iframe, so "No payment methods available" was our own doing.

The security property this must not weaken: a *top-level* navigation off the
target origin is still blocked (covered end-to-end by
tests/test_mvp_redirect_policy.py).
"""
import pytest

from engines.mvp.browser import _is_top_level_navigation


class _Frame:
    def __init__(self, parent=None):
        self.parent_frame = parent


class _Request:
    def __init__(self, navigation, frame):
        self._navigation = navigation
        self.frame = frame

    def is_navigation_request(self):
        return self._navigation


MAIN = _Frame(parent=None)
CHILD = _Frame(parent=MAIN)


def test_top_level_navigation_is_still_navigation():
    """The case the policy exists to catch — must keep returning True."""
    assert _is_top_level_navigation(_Request(True, MAIN)) is True


def test_an_iframe_document_is_not_top_level_navigation():
    """The Stripe case: a sub-frame document load must not be treated as the
    page leaving the target origin."""
    assert _is_top_level_navigation(_Request(True, CHILD)) is False


@pytest.mark.parametrize("frame", [MAIN, CHILD])
def test_a_subresource_is_never_navigation(frame):
    """Scripts, XHR and images were already allowed cross-origin; unchanged."""
    assert _is_top_level_navigation(_Request(False, frame)) is False


def test_a_request_with_no_frame_is_treated_as_top_level():
    """Fail closed: without frame information, apply the stricter rule."""
    assert _is_top_level_navigation(_Request(True, None)) is True
