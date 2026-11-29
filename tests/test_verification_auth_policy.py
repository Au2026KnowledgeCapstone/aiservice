import asyncio
from types import SimpleNamespace
import pytest
from pydantic import ValidationError
from app.core.config import Settings
from app.operations.errors import OperationError
from app.operations.verification import authorize_request
from tests.test_intake import config

TARGET = ('https', 'app.example', 443)
AUTH = 'https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword'


def request(url, method='POST', resource='fetch', navigation=False):
    return SimpleNamespace(url=url, method=method, resource_type=resource, is_navigation_request=lambda: navigation)


@pytest.fixture
async def public_dns(monkeypatch):
    async def resolve(*args, **kwargs):
        return [(2, 1, 6, '', ('8.8.8.8', 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', resolve)


async def test_approved_firebase_login_allows_query_key_but_not_other_paths(public_dns):
    cfg=config(verification_auth_post_urls=AUTH)
    assert await authorize_request(request(AUTH+'?key=synthetic-key'),cfg,TARGET)
    with pytest.raises(OperationError):
        await authorize_request(request('https://identitytoolkit.googleapis.com/v1/accounts:delete'),cfg,TARGET)


@pytest.mark.parametrize('url,method,resource,nav',[
    (AUTH,'GET','fetch',False), (AUTH,'POST','document',True),
    (AUTH,'POST','script',False),
    ('https://identitytoolkit.googleapis.com.evil.example/v1/accounts:signInWithPassword','POST','fetch',False),
    ('http://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword','POST','fetch',False),
    ('https://other.example/login','POST','fetch',False),
])
async def test_auth_allowlist_does_not_open_navigation_or_other_destinations(public_dns,url,method,resource,nav):
    with pytest.raises(OperationError):
        await authorize_request(request(url,method,resource,nav),config(verification_auth_post_urls=AUTH),TARGET)


async def test_default_deny_and_target_navigation_are_preserved(public_dns):
    with pytest.raises(OperationError):await authorize_request(request(AUTH),config(),TARGET)
    assert not await authorize_request(request('https://app.example/dashboard','GET','document',True),config(),TARGET)


async def test_allowlist_still_rejects_private_dns(monkeypatch):
    async def resolve(*args,**kwargs):return [(2,1,6,'',('127.0.0.1',443))]
    monkeypatch.setattr(asyncio.get_running_loop(),'getaddrinfo',resolve)
    with pytest.raises(OperationError):
        await authorize_request(request(AUTH),config(verification_auth_post_urls=AUTH),TARGET)


@pytest.mark.parametrize('value',[
    'https://*.googleapis.com/login', 'https://identitytoolkit.googleapis.com/',
    AUTH+'?key=secret', AUTH+'#fragment', 'https://user:password@auth.example/login',
    'http://auth.example/login', 'not-a-url',
])
def test_invalid_auth_endpoint_configuration_is_rejected(value):
    with pytest.raises(ValidationError):Settings(database_url='postgresql://test',verification_auth_post_urls=value)


SERVICE = 'https://tbt-companion-backend.onrender.com'


@pytest.mark.parametrize('method', ['GET', 'HEAD', 'OPTIONS'])
async def test_service_origin_allows_read_requests(public_dns, method):
    assert await authorize_request(request(SERVICE+'/api/data?filter=synthetic',method),config(verification_service_origins=SERVICE),TARGET)


@pytest.mark.parametrize('method,resource,nav', [('POST','fetch',False),('PUT','fetch',False),('DELETE','fetch',False),('GET','document',True),('GET','script',False)])
async def test_service_origin_does_not_allow_writes_or_navigation(public_dns, method, resource, nav):
    with pytest.raises(OperationError):
        await authorize_request(request(SERVICE+'/api/data',method,resource,nav),config(verification_service_origins=SERVICE),TARGET)


async def test_service_origin_is_exact_and_default_denied(public_dns):
    with pytest.raises(OperationError):await authorize_request(request(SERVICE+'/api/data','GET'),config(),TARGET)
    with pytest.raises(OperationError):
        await authorize_request(request(SERVICE+'.evil.example/api/data','GET'),config(verification_service_origins=SERVICE),TARGET)


@pytest.mark.parametrize('origin',['http://backend.example','https://*.example','https://user:password@backend.example','https://backend.example/path','https://backend.example?key=secret'])
def test_invalid_service_origin_is_rejected(origin):
    with pytest.raises(ValidationError):Settings(database_url='postgresql://test',verification_service_origins=origin)
