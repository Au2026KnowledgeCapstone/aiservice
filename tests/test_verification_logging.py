import json
import logging
from uuid import uuid4
import pytest
from app.operations.schemas import VerificationRequest
from app.operations.verification import BrowserVerifier
from app.operations.verification_logging import VerificationLog, blocked_reason
from app.operations.errors import OperationError
from tests.test_intake import config


def request():
    return VerificationRequest(request_id=str(uuid4()), environment_id=str(uuid4()), revision=1,
        target_url='https://app.example/login?secret=must-not-log',
        credentials={'username': 'private@example.test', 'password': 'must-not-log'})


def records(caplog):
    return [json.loads(record.message) for record in caplog.records if record.name == 'uvicorn.error.verification']


async def test_failed_step_logs_stage_without_exception_contents(caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error.verification')
    trace = VerificationLog(request())
    with pytest.raises(RuntimeError):
        async with trace.step('fill_password'):
            raise RuntimeError('must-not-log private@example.test')
    messages = records(caplog)
    assert [item['outcome'] for item in messages] == ['started', 'failed']
    assert messages[-1]['step'] == 'fill_password'
    assert messages[-1]['error_type'] == 'RuntimeError'
    assert messages[-1]['request_id'] == trace.fields['request_id']
    assert messages[-1]['step_ms'] >= 0
    assert 'must-not-log' not in caplog.text
    assert 'private@example.test' not in caplog.text


async def test_successful_step_and_final_result_are_visible(caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error.verification')
    trace = VerificationLog(request())
    async with trace.step('submit_login'):
        pass
    trace.emit('verification.finished', 'verified', reason='success_observed')
    assert [item['outcome'] for item in records(caplog)] == ['started', 'succeeded', 'verified']


def test_network_logs_only_hostname_and_bounds_duplicates(caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error.verification')
    trace = VerificationLog(request())
    for _ in range(100):
        trace.network('https://user:must-not-log@identitytoolkit.googleapis.com/v1/login?key=must-not-log',
                      'fetch', 'blocked', reason='cross_origin')
    assert len(records(caplog)) == 1
    assert records(caplog)[0]['host'] == 'identitytoolkit.googleapis.com'
    assert 'must-not-log' not in caplog.text
    for index in range(100):
        trace.network(f'https://host{index}.example/path', 'fetch', 'received', http_status=200)
    assert len(records(caplog)) == 40
    assert blocked_reason(OperationError('Cross-origin navigation is blocked.')) == 'cross_origin'
    assert blocked_reason(OperationError('must-not-log')) == 'invalid_target'


async def test_missing_configuration_has_explicit_failure_and_final_result(caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error.verification')
    result = await BrowserVerifier(config(verification_enabled=True)).verify(request())
    assert result.status == 'inconclusive'
    messages = records(caplog)
    assert any(item['step'] == 'validate_login_configuration' and item['outcome'] == 'failed' for item in messages)
    assert messages[-1]['event'] == 'verification.finished'
    assert messages[-1]['reason'] == 'success_condition_missing'
    assert 'private@example.test' not in caplog.text


def test_request_metadata_strips_secrets_and_unknown_paths():
    from types import SimpleNamespace
    from app.operations.verification_logging import request_metadata
    known = SimpleNamespace(method='POST', url='https://identitytoolkit.googleapis.com/v1/accounts:lookup?key=private')
    assert request_metadata(known) == {'method': 'POST', 'path': '/v1/accounts:lookup'}
    unknown = SimpleNamespace(method='POST', url='https://identitytoolkit.googleapis.com/private-person?token=secret')
    assert request_metadata(unknown)['path'] == '[redacted]'
