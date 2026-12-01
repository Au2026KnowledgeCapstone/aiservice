"""Opt-in real Chromium against a local synthetic login form; no outside target."""
import os
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from uuid import uuid4
import pytest
from app.operations.verification import BrowserVerifier, target
from app.operations.schemas import VerificationRequest
from app.operations.errors import OperationError
from tests.test_intake import config


@pytest.fixture
def login_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(b'<div id="signed-in">Welcome</div>' if self.path == '/home' else
                b'<form action="/login" method="POST"><input type="email" name="email"><input type="password" name="password"><button type="submit">Login</button></form>')
        def do_POST(self):
            values = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
            ok = values.get('password') == ['correct']
            self.send_response(200 if ok else 401)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'ok': ok}).encode())
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()
    worker.join()
    server.server_close()


@pytest.mark.skipif(os.getenv('RUN_BROWSER_CAPABILITY_TEST') != '1', reason='Opt-in real browser test')
@pytest.mark.parametrize('password,status', [('correct', 'verified'), ('wrong', 'rejected')])
async def test_real_login_success_and_failure(login_server, password, status, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.verification")
    settings = config(verification_enabled=True, verification_allowed_private_hosts='127.0.0.1', verification_timeout_seconds=5,
        verification_auth_post_urls=login_server + '/login')
    request = VerificationRequest(request_id=str(uuid4()), environment_id=str(uuid4()), revision=1, target_url=login_server,
        credentials={'email': 'demo@example.test', 'password': password, 'success_selector': '#signed-in'})
    response = await BrowserVerifier(settings).verify(request)
    assert response.status == status, response
    events = [json.loads(row.message) for row in caplog.records if row.name == "uvicorn.error.verification"]
    for step in ["open_login_page", "fill_username", "fill_password", "submit_login"]:
        assert any(row["step"] == step and row["outcome"] == "succeeded" for row in events)
    assert events[-1]["outcome"] == status
    if status == "rejected":
        assert any(row["event"] == "verification.auth_result" and row["outcome"] == "rejected" for row in events)
    assert "demo@example.test" not in caplog.text
    assert password not in caplog.text


async def test_metadata_and_unapproved_private_targets_are_blocked():
    with pytest.raises(OperationError): await target('http://169.254.169.254', config())
    with pytest.raises(OperationError): await target('http://127.0.0.1', config())
