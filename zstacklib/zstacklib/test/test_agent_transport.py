import json
import os
import ssl
import subprocess
import threading
from contextlib import contextmanager, ExitStack
from http.client import HTTPException, RemoteDisconnected
from pathlib import Path

import pytest
from cheroot.wsgi import Server
from cheroot.ssl.builtin import BuiltinSSLAdapter

from zstacklib.utils import agent_transport
from zstacklib.utils.agent_transport import (
    AgentTransport, AgentAuthenticationError, AgentConfigurationError,
)


def openssl(*args):
    return subprocess.check_output(["openssl"] + list(args),
                                   stderr=subprocess.PIPE).decode()


@pytest.fixture
def certificates(tmp_path, monkeypatch, request):
    monkeypatch.setattr(agent_transport, 'PKI_DIR', str(tmp_path))
    (tmp_path / 'services').mkdir()
    openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days",
        "2", "-keyout", str(tmp_path / "ca.key"), "-out",
        str(tmp_path / "ca.crt"), "-subj", "/CN=test-ca"
    )
    common_name = "/CN=" + "1" * 32 if getattr(request, "param", True) else ""
    for role in ("mn", "host"):
        key = tmp_path / (role + ".key")
        csr = tmp_path / (role + ".csr")
        extensions = tmp_path / (role + ".ext")
        extensions.write_text("basicConstraints=critical,CA:FALSE\n"
                              "extendedKeyUsage=serverAuth,clientAuth\n"
                              "subjectAltName=DNS:localhost,IP:127.0.0.1\n")
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(csr),
                "-subj", common_name + "/OU=" + role)
        openssl(
            "x509", "-req", "-in",
            str(csr), "-CA", str(tmp_path / "ca.crt"), "-CAkey",
            str(tmp_path / "ca.key"), "-CAcreateserial", "-days", "1", "-out",
            str(tmp_path / (role + ".crt")), "-extfile", str(extensions)
        )
        key.chmod(0o600)
        (tmp_path / "services" / (role + ".json")).write_text(
            json.dumps({"pki_dir": str(tmp_path)})
        )
    return tmp_path


@contextmanager
def server(
    transport, called, capture=None, port=0, status="200 OK", headers=()
):
    def app(environ, start_response):
        try:
            transport.authorize(environ)
        except ssl.SSLError:
            start_response("403 Forbidden", [])
            return [b"forbidden"]
        called.append(environ["PATH_INFO"])
        if capture is not None:
            capture(environ)
        start_response(
            status, [("Content-Type", "application/json")] + list(headers)
        )
        return [b'{"success": true}']

    listener = Server(("127.0.0.1", port), app)
    adapter = BuiltinSSLAdapter(
        str(transport.certificate), str(transport.private_key)
    )
    adapter.context = transport.server_context()
    listener.ssl_adapter = adapter
    listener.prepare()
    thread = threading.Thread(target=listener.serve, daemon=True)
    thread.start()
    try:
        yield "https://127.0.0.1:" + str(listener.bind_addr[1])
    finally:
        listener.stop()
        thread.join(timeout=5)


def test_profiles_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_transport, 'PKI_DIR', str(tmp_path))
    with pytest.raises(FileNotFoundError):
        AgentTransport()
    (tmp_path / 'services').mkdir()
    (tmp_path / 'services/host.json').write_text('{}')
    with pytest.raises(FileNotFoundError):
        AgentTransport()


def test_local_certificate_requires_the_configured_role(certificates):
    for suffix in ('crt', 'key'):
        (certificates / ('mn.' + suffix)).replace(
            certificates / ('host.' + suffix)
        )
    with pytest.raises(ValueError, match='wrong Agent role'):
        AgentTransport()


def test_authorize_uses_the_verified_certificate_subject(certificates):
    host = AgentTransport()
    peer = (certificates / 'mn.crt').read_text()
    host.authorize({'SSL_CLIENT_VERIFY': 'SUCCESS', 'SSL_CLIENT_CERT': peer})
    with pytest.raises(AgentAuthenticationError):
        host.authorize({'SSL_CLIENT_VERIFY': 'NONE', 'SSL_CLIENT_CERT': peer})
    with pytest.raises(AgentAuthenticationError):
        host.authorize({'SSL_CLIENT_VERIFY': 'SUCCESS'})


@pytest.mark.parametrize(
    "certificates", [True, False], indirect=True, ids=["with-cn", "without-cn"]
)
def test_mutual_tls_and_wrong_role(certificates):
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    called = []
    versions = []
    with server(
        host, called,
        capture=lambda environ: versions.append(environ["SSL_PROTOCOL"])
    ) as url:
        assert '"success": true' in mn.post(url + "/command", "{}", {})
        with pytest.raises((ssl.SSLError, ValueError)):
            host.post(url + "/wrong-role", "{}", {})
        context = ssl.create_default_context(
            cafile=str(certificates / "ca.crt")
        )
        import http.client
        client = http.client.HTTPSConnection(
            "127.0.0.1", int(url.rsplit(":", 1)[1]), context=context
        )
        with pytest.raises((ssl.SSLError, OSError)):
            client.request("POST", "/no-certificate", "{}")
            client.getresponse()
        client.close()
    with server(mn, called) as url:
        assert '"success": true' in host.post(url + "/callback", "{}")
    assert called == ["/command", "/callback"]
    assert versions == ["TLSv1.3" if ssl.HAS_TLSv1_3 else "TLSv1.2"]


def test_concurrent_callbacks_reuse_context_but_keep_short_connections(
    certificates, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    contexts = []
    original = AgentTransport.client_context

    def prepare(transport):
        context = original(transport)
        contexts.append(context)
        return context

    monkeypatch.setattr(AgentTransport, 'client_context', prepare)
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    called, connections, headers = [], [], []

    def capture(environ):
        connections.append(environ['REMOTE_PORT'])
        headers.append(environ.get('HTTP_CONNECTION'))

    with server(mn, called, capture=capture) as url:
        with ThreadPoolExecutor(max_workers=8) as workers:
            responses = list(
                workers.map(
                    lambda i: host.post(url + '/callback/' + str(i), '{}'),
                    range(64)
                )
            )
    assert all('"success": true' in response for response in responses)
    assert len(called) == 64
    assert len(contexts) == 2
    assert host._client_context is contexts[0]
    assert len(set(connections)) == 64
    assert headers == ['close'] * 64


@pytest.mark.parametrize("constraints,usages", [
    ("CA:TRUE", "serverAuth,clientAuth"),
    ("CA:FALSE", "clientAuth"),
])
def test_server_rejects_ca_leaf_or_missing_server_usage(
    certificates, constraints, usages
):
    import http.client
    host = AgentTransport()
    extensions = certificates / "mn.ext"
    extensions.write_text(
        "basicConstraints=critical,%s\nextendedKeyUsage=%s\n" %
        (constraints, usages)
    )
    openssl(
        "x509", "-req", "-in", str(certificates / "mn.csr"), "-CA",
        str(certificates / "ca.crt"), "-CAkey", str(certificates / "ca.key"),
        "-CAcreateserial", "-days", "1", "-extfile", str(extensions), "-out",
        str(certificates / "mn.crt")
    )
    context = ssl.create_default_context(cafile=str(certificates / "ca.crt"))
    context.load_cert_chain(
        str(certificates / "mn.crt"), str(certificates / "mn.key")
    )
    called = []
    with server(host, called) as url:
        client = http.client.HTTPSConnection(
            "127.0.0.1", int(url.rsplit(":", 1)[1]), context=context
        )
        try:
            client.request("POST", "/invalid-usage", "{}")
            assert client.getresponse().status == 403
        finally:
            client.close()
    assert called == []


def test_callback_rejects_missing_client_usage_before_body(certificates):
    host = AgentTransport()
    extensions = certificates / "mn.ext"
    extensions.write_text(
        "basicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
    )
    openssl(
        "x509", "-req", "-in", str(certificates / "mn.csr"), "-CA",
        str(certificates / "ca.crt"), "-CAkey", str(certificates / "ca.key"),
        "-CAcreateserial", "-days", "1", "-extfile", str(extensions), "-out",
        str(certificates / "mn.crt")
    )
    mn = AgentTransport(agent_transport.MN_ROLE)
    called = []
    with server(mn, called) as url:
        with pytest.raises(AgentAuthenticationError):
            host.post(url + "/callback", "{}")
    assert called == []


def test_callback_checks_role_before_sending(certificates):
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    called = []
    with server(mn, called) as url:
        assert '"success": true' in host.post(
            url + "/callback", "{}", {"taskuuid": "task"}
        )
    with server(host, called) as url:
        with pytest.raises(ssl.SSLError):
            host.post(url + "/wrong-mn", "{}", {"taskuuid": "task"})
    assert called == ["/callback"]
    with pytest.raises(ValueError):
        host.post("http://127.0.0.1/callback", "{}", {})


@pytest.mark.parametrize(
    "status", [
        "200 OK", "400 Bad Request", "401 Unauthorized", "403 Forbidden",
        "404 Not Found", "500 Internal Server Error",
        "503 Service Unavailable", "307 Temporary Redirect"
    ]
)
def test_callback_http_status_does_not_retry(
    certificates, monkeypatch, status
):
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(certificates)
    from zstacklib.utils import http
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    monkeypatch.setattr(http, "_agent_transport", host)
    original_wait = http.linux.wait_callback_success
    monkeypatch.setattr(
        http.linux, "wait_callback_success", lambda callback, **kwargs:
        original_wait(callback, timeout=0.3, interval=0.01, **kwargs)
    )
    called, headers = [], []
    with server(mn, called, status=status, headers=headers) as url:
        headers.append(
            ("Location", url.replace("https:", "http:") + "/redirected")
        )
        if status.startswith("200"):
            assert '"success": true' in http.json_post(
                url + "/callback", "{}", management=True
            )
        else:
            with pytest.raises((
                AgentAuthenticationError, AgentConfigurationError,
                HTTPException
            ), match="management request returned HTTP " + status.split()[0]):
                http.json_post(url + "/callback", "{}", management=True)
    assert called == ["/callback"]


def test_callback_retries_when_mn_listener_starts_after_first_connection(
    certificates, monkeypatch
):
    import socket
    from urllib3.exceptions import MaxRetryError
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(certificates)
    from zstacklib.utils import http
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    monkeypatch.setattr(http, "_agent_transport", host)
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    called, failures, received = [], [], []
    original_post = host.post
    with ExitStack() as stack:
        def post(*args, **kwargs):
            try:
                return original_post(*args, **kwargs)
            except MaxRetryError:
                failures.append("refused")
                stack.enter_context(
                    server(
                        mn, called, lambda env: received.append((
                            env["HTTP_TASKUUID"],
                            env["wsgi.input"].read(int(env["CONTENT_LENGTH"]))
                        )), port
                    )
                )
                raise
        monkeypatch.setattr(host, "post", post)
        assert "true" in http.json_post(
            "https://127.0.0.1:%s/callback" % port, '{"result":"成功"}',
            {"taskuuid": "late-mn"}, management=True
        )
    assert failures == ["refused"]
    assert called == ["/callback"]
    assert received == [("late-mn", '{"result":"成功"}'.encode("utf-8"))]


@pytest.mark.parametrize(
    "failure", [
        AgentAuthenticationError("wrong MN role"),
        AgentConfigurationError("invalid management URL"),
        ssl.SSLCertVerificationError("untrusted CA")
    ]
)
def test_callback_authentication_errors_do_not_enter_network_retry(
    failure, monkeypatch, tmp_path
):
    from types import SimpleNamespace
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    attempts = []

    def post(*args, **kwargs):
        attempts.append(1)
        raise failure
    monkeypatch.setattr(http, "_agent_transport", SimpleNamespace(post=post))
    original_wait = http.linux.wait_callback_success
    monkeypatch.setattr(
        http.linux, "wait_callback_success", lambda callback, **kwargs:
        original_wait(callback, timeout=0.1, interval=0.01, **kwargs)
    )
    with pytest.raises(type(failure)) as caught:
        http.json_post("https://mn/callback", "{}", management=True)
    assert caught.value is failure
    assert attempts == [1]


def test_callback_fail_soon_does_not_add_outer_retries(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    attempts = []

    def post(*args, **kwargs):
        attempts.append(1)
        raise ConnectionRefusedError("MN unavailable")
    monkeypatch.setattr(http, "_agent_transport", SimpleNamespace(post=post))
    with pytest.raises(ConnectionRefusedError):
        http.json_post(
            "https://mn/callback", "{}", fail_soon=True, management=True
        )
    assert attempts == [1]


def test_server_rejects_host_client_even_with_a_trusted_chain(certificates):
    import http.client
    host = AgentTransport()
    called = []
    with server(host, called) as url:
        client = http.client.HTTPSConnection(
            '127.0.0.1', int(url.rsplit(':', 1)[1]),
            context=host.client_context()
        )
        client.request('POST', '/host-cannot-command-host', '{}')
        assert client.getresponse().status == 403
        client.close()
    assert called == []


def test_address_is_not_bound_but_untrusted_certificate_is_rejected(
    certificates, monkeypatch
):
    import socket
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    called = []
    original = socket.getaddrinfo
    monkeypatch.setattr(
        socket, 'getaddrinfo', lambda name, *args, **kwargs: original(
            '127.0.0.1' if name == 'wrong.example' else name, *args, **kwargs
        )
    )
    with server(host, called) as url:
        assert 'true' in mn.post(
            url.replace('127.0.0.1', 'wrong.example'), '{}'
        )
        context = ssl.create_default_context()
        context.load_cert_chain(
            str(certificates / 'mn.crt'), str(certificates / 'mn.key')
        )
        import http.client
        client = http.client.HTTPSConnection(
            '127.0.0.1', int(url.rsplit(':', 1)[1]), context=context
        )
        with pytest.raises(ssl.SSLError):
            client.request('POST', '/untrusted-server', '{}')
        client.close()
    assert called == ["/"]


def test_standalone_report_uses_host_identity_and_never_falls_back(
    certificates
):
    mn = AgentTransport(agent_transport.MN_ROLE)
    received, headers = [], []

    def capture(environ):
        headers.append((environ['CONTENT_TYPE'], environ['HTTP_COMMANDPATH']))

    with server(mn, received, capture=capture) as url:
        assert 'true' in agent_transport.send_report(
            url + '/sendcommand', '{}', '/kvm/reporthoststop'
        )
        with pytest.raises(ValueError):
            agent_transport.send_report(
                url.replace('https:', 'http:') + '/sendcommand', '{}',
                '/kvm/reporthoststop'
            )
    wrong_role = AgentTransport()
    with server(wrong_role, received) as url:
        with pytest.raises(ssl.SSLError):
            agent_transport.send_report(
                url + '/sendcommand', '{}', '/kvm/reporthoststop'
            )
    assert received == ['/sendcommand']
    assert headers == [('application/json', '/kvm/reporthoststop')]


def test_standalone_report_rejects_plaintext(certificates):
    tmp_path = certificates
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    (tmp_path / 'services/host.json').unlink()
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((
                self.headers['commandpath'],
                self.rfile.read(int(self.headers['Content-Length']))
            ))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass
    listener = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=listener.serve_forever, daemon=True)
    thread.start()
    try:
        url = 'http://127.0.0.1:%s/sendcommand' % listener.server_port
        with pytest.raises(FileNotFoundError):
            agent_transport.send_report(url, '{}', '/kvm/reporthoststop')
        assert not received
        (tmp_path / 'services/host.json').write_text('{}')
        with pytest.raises(AgentConfigurationError):
            agent_transport.send_report(url, '{}', '/kvm/reporthoststop')
        assert not received
    finally:
        listener.shutdown()
        listener.server_close()
        thread.join(timeout=5)


def test_cherrypy_real_listener_rejects_plaintext_anonymous_and_wrong_role(
    certificates, tmp_path
):
    from http.client import HTTPSConnection, HTTPConnection, HTTPException
    from unittest.mock import patch
    import cherrypy
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    listener = http.HttpServer(port=0, mtls=True)
    called = []
    listener.register_sync_uri(
        '/command',
        lambda request: called.append(request['body']) or '{"success":true}'
    )
    listener.register_async_uri(
        '/async', lambda request: called.append('async') or '{}'
    )
    listener._build()
    cherrypy.engine.start()
    try:
        port = cherrypy.server.httpserver.bind_addr[1]
        url = 'https://127.0.0.1:' + str(port)
        mn = AgentTransport(agent_transport.MN_ROLE)
        assert 'true' in mn.post(url + '/command', '{"text":"你好"}')
        host = AgentTransport()
        client = HTTPSConnection(
            '127.0.0.1', port, context=host.client_context()
        )
        client.request('POST', '/command', '{}')
        assert client.getresponse().status == 403
        client.close()
        with pytest.raises(AgentConfigurationError):
            mn.post(
                url + '/async', '{}', {
                    'taskuuid': 'task',
                    'callbackurl': 'http://127.0.0.1/unsafe'
                }
            )
        plaintext = HTTPConnection('127.0.0.1', port)
        try:
            plaintext.request('POST', '/command', '{}')
            assert plaintext.getresponse().status >= 400
        except (OSError, HTTPException):
            pass
        finally:
            plaintext.close()
        context = ssl.create_default_context(
            cafile=str(certificates / 'ca.crt')
        )
        anonymous = HTTPSConnection('127.0.0.1', port, context=context)
        with pytest.raises((OSError, HTTPException)):
            anonymous.request('POST', '/command', '{}')
            anonymous.getresponse()
        anonymous.close()
        assert len(called) == 1

        handler = listener.async_uri_handlers['/async'].controller
        done = threading.Event()
        replies = []

        def capture(environ):
            replies.append((environ['PATH_INFO'], environ['HTTP_TASKUUID']))
            done.set()

        with server(mn, [], capture=capture) as target, patch.object(
            handler, '_get_callback_uri', wraps=handler._get_callback_uri
        ) as resolve:
            mn.post(url + '/async', '{}', {
                'taskuuid': 'task', 'callbackurl': target + '/callback'
            })
            assert done.wait(5)
            resolve.assert_called_once()
        assert replies == [('/callback', 'task')]
    finally:
        cherrypy.engine.exit()
        cherrypy.tree.apps.clear()
        http._agent_transport = None


def test_shared_port_keeps_http_requests_on_data_routes(
    certificates, monkeypatch, tmp_path
):
    from http.client import HTTPConnection, HTTPSConnection
    import cherrypy
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    listener = http.HttpServer(port=0, mtls=True)
    monkeypatch.setattr(cherrypy.server, 'httpserver', None)
    called = []
    upload = '/ceph/backupstorage/image/upload'
    export = '/ceph/export/pool/image'

    def export_image(request, response, pool, image, token):
        return ('%s/%s/%s' % (pool, image, token)).encode()

    listener.register_sync_uri(
        '/control', lambda request: called.append('control') or '{}'
    )
    listener.register_raw_uri(
        upload, lambda request: called.append('upload') or 'uploaded',
        allow_http=True
    )
    listener.register_raw_uri('/internal', lambda request: 'internal')
    listener.register_raw_stream_uri(
        '/ceph/export/:pool/:image', export_image, allow_http=True
    )
    listener._build()
    cherrypy.engine.start()
    try:
        port = cherrypy.server.httpserver.bind_addr[1]
        mn = AgentTransport(agent_transport.MN_ROLE)
        url = 'https://127.0.0.1:%s' % port
        assert mn.post(url + '/control', '{}') == '{}'
        assert mn.post(url + upload, '{}') == 'uploaded'
        client = HTTPConnection('127.0.0.1', port, timeout=5)
        client.connect()
        connection = client.sock
        for method, path, status, body in [
            ('POST', upload, 200, b'uploaded'),
            ('POST', '/control', 404, None),
            ('GET', export + '?token=t', 200, b'pool/image/t'),
            ('GET', '/internal', 404, None),
            ('POST', upload + '/', 200, b'uploaded'),
            ('POST', '/control/', 404, None),
            ('GET', export + '/?token=t', 200, b'pool/image/t'),
            ('GET', export + '/extra?token=t', 404, None),
        ]:
            client.request(method, path, b'{}' if method == 'POST' else b'')
            response = client.getresponse()
            data = response.read()
            assert response.status == status
            if body is not None:
                assert data == body
            assert client.sock is connection
        client.close()
        assert called == ['control', 'upload', 'upload', 'upload']

        from concurrent.futures import ThreadPoolExecutor

        def request(index):
            if index % 2:
                return mn.post(url + '/control', '{}')
            data = HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                data.request('GET', export + '?token=t')
                response = data.getresponse()
                assert response.status == 200
                return response.read().decode()
            finally:
                data.close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(request, range(32)))
            assert results == ['pool/image/t', '{}'] * 16

        anonymous = HTTPSConnection(
            '127.0.0.1', port, context=ssl.create_default_context(
                cafile=str(certificates / 'ca.crt')
            )
        )
        try:
            with pytest.raises((ssl.SSLError, OSError)):
                anonymous.request('POST', '/control', '{}')
                anonymous.getresponse()
        finally:
            anonymous.close()
        host = AgentTransport()
        wrong_role = HTTPSConnection(
            '127.0.0.1', port, context=host.client_context()
        )
        try:
            for path in ('/control', upload, export + '?token=t'):
                wrong_role.request('POST', path, '{}')
                response = wrong_role.getresponse()
                response.read()
                assert response.status == 403
        finally:
            wrong_role.close()
        assert called.count('control') == 17
        assert called.count('upload') == 3
    finally:
        listener.stop()
        cherrypy.tree.apps.clear()
        http._agent_transport = None


def test_generic_http_does_not_inherit_agent_keys(
    certificates, monkeypatch, tmp_path
):
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    monkeypatch.setattr(http, '_agent_transport', AgentTransport())
    options = []

    class Pool:
        def __init__(self, **kwargs):
            options.append(kwargs)

        def urlopen(self, *args, **kwargs):
            class Response:
                data = b'ok'

                def close(self):
                    pass
            return Response()

        def clear(self):
            pass
    monkeypatch.setattr(http.urllib3, 'PoolManager', Pool)
    assert http.json_post('http://data.example/image', fail_soon=True) == 'ok'
    assert len(options) == 1 and 'cert_file' not in options[0]
    with pytest.raises(ValueError):
        http.json_post(
            'http://mn.example/callback', '{}', {'commandpath': '/progress'},
            fail_soon=True
        )
    assert len(options) == 1


@pytest.mark.parametrize('with_profile', [False, True])
def test_appliancevm_echo_and_init_callback_keep_http(
    monkeypatch, certificates, with_profile
):
    from http.client import HTTPConnection
    import cherrypy
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(certificates)
    if not with_profile:
        (certificates / 'services/host.json').unlink()
    monkeypatch.syspath_prepend(str(Path(__file__).parents[3] / 'appliancevm'))
    from appliancevm import appliancevm
    from zstacklib.utils import http
    agent = appliancevm.ApplianceVm()
    listener = agent.http_server
    assert not listener.mtls
    monkeypatch.setattr(listener, 'port', 0)
    monkeypatch.setattr(http, '_agent_transport', None)
    monkeypatch.setattr(cherrypy.server, 'httpserver', None)
    for name in (
        'ssl_certificate', 'ssl_private_key', 'ssl_certificate_chain',
        'ssl_context'
    ):
        monkeypatch.setattr(cherrypy.server, name, None)
    monkeypatch.setattr(appliancevm.shell, 'call', lambda command: '')
    listener.register_sync_uri(agent.ECHO_PATH, agent.echo)
    listener.register_async_uri(agent.INIT_PATH, agent.init)
    received, done = [], threading.Event()

    def callback(environ, start_response):
        received.append((environ['HTTP_TASKUUID'], json.loads(
            environ['wsgi.input'].read(int(environ['CONTENT_LENGTH'])))))
        start_response('200 OK', [])
        done.set()
        return [b'']

    receiver = Server(('127.0.0.1', 0), callback)
    receiver.prepare()
    thread = threading.Thread(target=receiver.serve, daemon=True)
    thread.start()
    listener._build()
    try:
        cherrypy.engine.start()
        client = HTTPConnection(
            '127.0.0.1', cherrypy.server.httpserver.bind_addr[1], timeout=5
        )
        try:
            client.request('POST', agent.ECHO_PATH, '{}')
            response = client.getresponse()
            response.read()
            assert response.status == 200
            client.request(
                'POST', agent.INIT_PATH, '{}', headers={
                    'taskuuid': 'appliance-init',
                    'callbackurl': (
                        'http://127.0.0.1:%s/callback' % receiver.bind_addr[1]
                    ),
                }
            )
            response = client.getresponse()
            response.read()
            assert response.status == 200
            assert done.wait(5), 'Appliance VM did not send its HTTP callback'
            assert received == [
                ('appliance-init', {
                    'success': True,
                    'error': ''
                })
            ]
            assert http._agent_transport is None
        finally:
            client.close()
    finally:
        listener.stop()
        cherrypy.tree.apps.clear()
        receiver.stop()
        thread.join(timeout=5)


def test_expired_server_certificate_is_rejected_before_request(certificates):
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    from datetime import datetime, timedelta
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    existing = x509.load_pem_x509_certificate(
        (certificates / 'host.crt').read_bytes()
    )
    builder = (
        x509.CertificateBuilder()
        .subject_name(existing.subject)
        .issuer_name(existing.issuer)
        .public_key(existing.public_key())
        .serial_number(21)
        .not_valid_before(datetime.utcnow() - timedelta(days=2))
        .not_valid_after(datetime.utcnow() - timedelta(days=1))
    )
    for extension in existing.extensions:
        builder = builder.add_extension(extension.value, extension.critical)
    authority = serialization.load_pem_private_key(
        (certificates / 'ca.key').read_bytes(), password=None
    )
    expired = builder.sign(authority, hashes.SHA256())
    (certificates / 'host.crt').write_bytes(
        expired.public_bytes(serialization.Encoding.PEM)
    )
    called = []
    with server(host, called) as url:
        with pytest.raises(ssl.SSLError):
            mn.post(url + '/expired', '{}')
    assert called == []
    with pytest.raises(subprocess.CalledProcessError):
        AgentTransport()


def test_untrusted_client_certificate_never_reaches_agent(certificates):
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    openssl(
        'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
        '-keyout', str(certificates / 'foreign.key'), '-out',
        str(certificates / 'foreign.crt'), '-subj', '/CN=foreign-ca'
    )
    openssl(
        'x509', '-req', '-in', str(certificates / 'mn.csr'), '-CA',
        str(certificates / 'foreign.crt'), '-CAkey',
        str(certificates / 'foreign.key'), '-set_serial', '22', '-days', '1',
        '-out', str(certificates / 'mn.crt'), '-extfile',
        str(certificates / 'mn.ext')
    )
    # Callbacks reuse the TLS context, so load the test identity here.
    mn._client_context = mn.client_context()
    called = []
    with server(host, called) as url:
        with pytest.raises((ssl.SSLError, OSError)):
            mn.post(url + '/foreign-client', '{}')
    assert called == []


@pytest.mark.parametrize(
    'failure', [
        ssl.SSLEOFError('closed during handshake'),
        ConnectionResetError('connection reset'),
        RemoteDisconnected('closed before response')
    ]
)
def test_transient_connection_failures_use_original_retry(
    failure, monkeypatch, tmp_path
):
    from types import SimpleNamespace
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    attempts = []

    def post(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise failure
        return '{}'

    monkeypatch.setattr(http, '_agent_transport', SimpleNamespace(post=post))
    original_wait = http.linux.wait_callback_success
    monkeypatch.setattr(
        http.linux, 'wait_callback_success', lambda callback, **kwargs:
        original_wait(callback, timeout=0.1, interval=0.01, **kwargs)
    )
    assert http.json_post('https://mn/callback', '{}', management=True) == '{}'
    assert len(attempts) == 2


@pytest.mark.parametrize('refused', [1, 15])
def test_fail_soon_keeps_tcp_connection_retries_before_sending(
    certificates, monkeypatch, tmp_path, refused
):
    from urllib3.util import connection
    from zstacklib.utils import log
    log.LogConfig.LOG_FOLER = str(tmp_path)
    from zstacklib.utils import http
    host = AgentTransport()
    mn = AgentTransport(agent_transport.MN_ROLE)
    monkeypatch.setattr(http, '_agent_transport', host)
    original = connection.create_connection
    attempts = []

    def connect(*args, **kwargs):
        attempts.append(1)
        if len(attempts) <= refused:
            raise ConnectionRefusedError('MN starting')
        return original(*args, **kwargs)
    monkeypatch.setattr(connection, 'create_connection', connect)
    received = []
    with server(mn, received) as url:
        assert 'true' in http.json_post(
            url + '/callback', '{}', fail_soon=True, management=True
        )
    assert len(attempts) == refused + 1
    assert received == ['/callback']


def test_connection_retries_stop_at_the_original_limit(
    certificates, monkeypatch
):
    from urllib3.exceptions import MaxRetryError
    from urllib3.util.retry import Retry
    from urllib3.util import connection
    attempts = []

    def connect(*args, **kwargs):
        attempts.append(1)
        raise ConnectionRefusedError('MN unavailable')
    monkeypatch.setattr(connection, 'create_connection', connect)
    host = AgentTransport()
    with pytest.raises(MaxRetryError):
        host.post('https://127.0.0.1:9443/callback', '{}', retries=Retry(15))
    assert len(attempts) == 16


def test_standalone_sender_does_not_add_connection_retries(
    certificates, monkeypatch
):
    from urllib3.exceptions import NewConnectionError
    from urllib3.util import connection
    attempts = []

    def connect(*args, **kwargs):
        attempts.append(1)
        raise ConnectionRefusedError('MN unavailable')
    monkeypatch.setattr(connection, 'create_connection', connect)
    host = AgentTransport()
    with pytest.raises(NewConnectionError):
        host.post('https://127.0.0.1:9443/callback', '{}')
    assert attempts == [1]
