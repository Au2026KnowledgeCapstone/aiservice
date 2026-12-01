import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.operations.errors import OperationError
from app.operations.verification import authorize_request
from tests.test_intake import config


TARGET = ("https", "app.example", 443)
AUTH = "https://auth.example.com/v1/login"


def request(url, method="POST", resource="fetch", navigation=False):
    return SimpleNamespace(url=url, method=method, resource_type=resource,
                           is_navigation_request=lambda: navigation)


@pytest.fixture
async def public_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


async def test_configured_auth_response_endpoint_is_allowed(public_dns):
    cfg = config(verification_auth_post_urls=AUTH)
    assert await authorize_request(request(AUTH + "?key=synthetic"), cfg, TARGET)
    with pytest.raises(OperationError):
        await authorize_request(request("https://auth.example.com/v1/delete"), cfg, TARGET)


@pytest.mark.parametrize("url,method,resource,navigation", [
    (AUTH, "GET", "fetch", False),
    (AUTH, "POST", "document", True),
    (AUTH, "POST", "script", False),
    ("https://auth.example.com.evil.example/v1/login", "POST", "fetch", False),
    ("http://auth.example.com/v1/login", "POST", "fetch", False),
    ("https://other.example/v1/login", "POST", "fetch", False),
])
async def test_auth_configuration_does_not_allow_other_requests(public_dns, url, method, resource, navigation):
    with pytest.raises(OperationError):
        await authorize_request(request(url, method, resource, navigation),
                                config(verification_auth_post_urls=AUTH), TARGET)


async def test_auth_endpoint_is_denied_by_default_and_navigation_stays_on_target(public_dns):
    with pytest.raises(OperationError):
        await authorize_request(request(AUTH), config(), TARGET)
    assert not await authorize_request(request("https://app.example/dashboard", "GET", "document", True),
                                       config(), TARGET)


async def test_auth_endpoint_still_rejects_private_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, "", ("127.0.0.1", 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(OperationError):
        await authorize_request(request(AUTH), config(verification_auth_post_urls=AUTH), TARGET)


@pytest.mark.parametrize("value", [
    "https://*.example.com/login", "https://auth.example.com/", AUTH + "?secret=x",
    AUTH + "#fragment", "https://user:password@auth.example.com/login",
    "http://auth.example.com/login", "not-a-url",
])
def test_auth_endpoint_configuration_must_be_exact_and_secure(value):
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql://test", verification_auth_post_urls=value)
