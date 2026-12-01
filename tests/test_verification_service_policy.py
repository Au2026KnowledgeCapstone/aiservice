import asyncio
from types import SimpleNamespace
import pytest
from pydantic import ValidationError
from app.core.config import Settings
from app.operations.errors import OperationError
from app.operations.verification import authorize_request
from tests.test_intake import config

TARGET = ('https', 'app.example', 443)
SERVICE = 'https://tbt-companion-backend.onrender.com'


def request(url, method='GET', resource='fetch', navigation=False):
    return SimpleNamespace(url=url, method=method, resource_type=resource, is_navigation_request=lambda: navigation)


@pytest.fixture
async def public_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, '', ('8.8.8.8', 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', resolve)


@pytest.mark.parametrize('method', ['GET', 'HEAD', 'OPTIONS'])
async def test_service_origin_allows_read_requests(public_dns, method):
    assert await authorize_request(request(SERVICE+'/api/data?filter=synthetic',method),config(verification_service_origins=SERVICE),TARGET)


@pytest.mark.parametrize('method,resource,nav', [('POST','fetch',False),('PUT','fetch',False),('DELETE','fetch',False),('GET','document',True),('GET','script',False)])
async def test_service_origin_does_not_allow_writes_or_navigation(public_dns, method, resource, nav):
    with pytest.raises(OperationError):
        await authorize_request(request(SERVICE+'/api/data',method,resource,nav),config(verification_service_origins=SERVICE),TARGET)


async def test_service_origin_is_exact_and_default_denied(public_dns):
    with pytest.raises(OperationError):
        await authorize_request(request(SERVICE+'/api/data','GET'),config(),TARGET)
    with pytest.raises(OperationError):
        await authorize_request(request(SERVICE+'.evil.example/api/data','GET'),config(verification_service_origins=SERVICE),TARGET)


@pytest.mark.parametrize('origin',['http://backend.example','https://*.example','https://user:password@backend.example','https://backend.example/path','https://backend.example?key=secret'])
def test_invalid_service_origin_is_rejected(origin):
    with pytest.raises(ValidationError):
        Settings(database_url='postgresql://test',verification_service_origins=origin)
