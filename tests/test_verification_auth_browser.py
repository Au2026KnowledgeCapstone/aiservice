"""Synthetic cross-origin login, with no calls to external providers."""
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4
import pytest
from app.operations.schemas import VerificationRequest
from app.operations.verification import BrowserVerifier
from tests.test_intake import config


@pytest.mark.skipif(os.getenv('RUN_BROWSER_CAPABILITY_TEST') != '1', reason='Opt-in real browser test')
@pytest.mark.parametrize('allow,redirect,status',[(False,False,'rejected'),(True,False,'verified'),(True,True,'rejected')])
async def test_external_auth_login_is_explicit_and_redirects_are_denied(allow,redirect,status):
    class Auth(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            self.send_response(302 if redirect else 200)
            if redirect:self.send_header('Location','http://169.254.169.254/forbidden')
            self.send_header('Content-Type','application/json')
            self.send_header('Access-Control-Allow-Origin','*')
            self.end_headers();self.wfile.write(b'{"ok":true}')
    auth=ThreadingHTTPServer(('127.0.0.1',0),Auth)
    auth_url=f'http://127.0.0.1:{auth.server_port}/login'
    class App(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            self.send_response(200);self.send_header('Content-Type','text/html');self.end_headers()
            html='''<form><input type="email"><input type="password"><button type="submit">Login</button></form><script>document.querySelector('form').onsubmit=async(e)=>{e.preventDefault();try{const r=await fetch('%s',{method:'POST',body:'synthetic-login'});if(r.ok)document.body.innerHTML='<div id="signed-in">Welcome</div>'}catch(e){}}</script>'''%auth_url
            self.wfile.write(html.encode())
    app=ThreadingHTTPServer(('127.0.0.1',0),App)
    workers=[threading.Thread(target=server.serve_forever,daemon=True) for server in [auth,app]]
    for worker in workers:worker.start()
    try:
        cfg=config(verification_enabled=True,verification_allowed_private_hosts='127.0.0.1',verification_timeout_seconds=3,verification_auth_post_urls=auth_url if allow else '')
        req=VerificationRequest(request_id=str(uuid4()),environment_id=str(uuid4()),revision=1,target_url=f'http://127.0.0.1:{app.server_port}',credentials={'username':'demo@example.test','password':'synthetic','success_selector':'#signed-in'})
        result=await BrowserVerifier(cfg).verify(req)
        assert result.status==status,result
    finally:
        for server in [auth,app]:server.shutdown();server.server_close()
        for worker in workers:worker.join()
