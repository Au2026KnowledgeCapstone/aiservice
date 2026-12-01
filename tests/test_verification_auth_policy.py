import asyncio
from types import SimpleNamespace

import pytest
from app.operations.errors import OperationError
from app.operations.verification import authorize_request
from tests.test_intake import config

TARGET = ("https", "app.example", 443)


def request(url, method="POST", resource="fetch", navigation=False):
    return SimpleNamespace(url=url, method=method, resource_type=resource,
                           is_navigation_request=lambda: navigation)


@pytest.fixture
async def public_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


@pytest.mark.parametrize("method,resource", [
    ("GET", "fetch"), ("POST", "fetch"), ("PUT", "fetch"),
    ("DELETE", "fetch"), ("OPTIONS", "fetch"), ("GET", "script"),
    ("GET", "image"),
])
async def test_public_cross_origin_subrequests_are_allowed(public_dns, method, resource):
    assert await authorize_request(request("https://api.example.com/v1/login", method, resource), config(), TARGET)


@pytest.mark.parametrize("url", ["https://external.example/page", "http://external.example/page"])
async def test_cross_origin_top_level_navigation_is_blocked(public_dns, url):
    with pytest.raises(OperationError):
        await authorize_request(request(url, method="GET", resource="document", navigation=True), config(), TARGET)


async def test_target_origin_requests_and_navigation_are_allowed(public_dns):
    assert not await authorize_request(request("https://app.example/login"), config(), TARGET)
    assert not await authorize_request(request("https://app.example/home", "GET", "document", True), config(), TARGET)


async def test_external_requests_still_reject_private_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, "", ("127.0.0.1", 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(OperationError):
        await authorize_request(request("https://api.example.com/v1/login"), config(), TARGET)


async def test_metadata_destinations_are_always_blocked():
    with pytest.raises(OperationError):
        await authorize_request(request("http://169.254.169.254/latest/meta-data"), config(), TARGET)
