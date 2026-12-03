import asyncio
from types import SimpleNamespace

import pytest
from app.operations.verification import authorize_request
from tests.test_intake import config

TARGET = ("https", "app.example", 443)


def request(url, method, resource="fetch"):
    return SimpleNamespace(url=url, method=method, resource_type=resource,
                           is_navigation_request=lambda: False)


@pytest.fixture
async def public_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def test_any_public_service_endpoint_is_allowed(public_dns, method):
    assert await authorize_request(request("https://service.example/api/data", method), config(), TARGET)
