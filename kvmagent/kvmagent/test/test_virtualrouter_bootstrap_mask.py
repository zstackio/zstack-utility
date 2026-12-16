import json
import os
import pprint
import shutil
import socket
import tempfile
import threading
import unittest

try:
    from unittest.mock import patch
except ImportError:
    from mock import patch

from zstacklib.utils import http
from zstacklib.utils import log
from kvmagent import kvmagent
from kvmagent.plugins import virtualrouter_plugin


class TestVirtualRouterBootstrapMask(unittest.TestCase):
    def setUp(self):
        self.secret = 'SYNTHETIC_VYOS_PASS_91049'
        self.tmpdir = tempfile.mkdtemp(prefix='zstac91049_')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _build_req(self, socket_path):
        body = json.dumps({
            'socketPath': socket_path,
            'bootStrapInfoTimeout': 5,
            'info': {
                'vyosPassword': self.secret,
                'managementNic': {'ip': '10.0.0.1'},
            },
        })
        return {
            http.REQUEST_HEADER: {http.TASK_UUID: '00000000000000000000000000000000'},
            http.REQUEST_BODY: body,
        }

    def test_exception_path_masks_vyos_password_in_replyerror_log(self):
        plugin = virtualrouter_plugin.VirtualRouterPlugin()
        missing_socket = os.path.join(self.tmpdir, 'missing.sock')
        req = self._build_req(missing_socket)
        warn_logs = []
        debug_logs = []

        with patch.object(kvmagent.logger, 'warn', side_effect=warn_logs.append), \
                patch.object(virtualrouter_plugin.logger, 'debug', side_effect=debug_logs.append):
            rsp_str = plugin.set_bootstrap_info(req)

        rsp = json.loads(rsp_str)
        self.assertFalse(rsp['success'])
        self.assertEqual(len(warn_logs), 1)
        self.assertNotIn(self.secret, warn_logs[0])
        self.assertIn('*****', warn_logs[0])
        for msg in debug_logs:
            self.assertNotIn(self.secret, msg)

    def test_register_async_uri_attaches_cmd_for_replyerror_masking(self):
        class DemoCmd(kvmagent.AgentCommand):
            @log.sensitive_fields('info.vyosPassword')
            def __init__(self):
                super(DemoCmd, self).__init__()

        class DemoPlugin(object):
            @kvmagent.replyerror
            def handle(self, req):
                raise RuntimeError('boom')

        server = http.HttpServer()
        demo = DemoPlugin()
        server.register_async_uri('/demo/bootstrap', demo.handle, cmd=DemoCmd())
        req = self._build_req('/nonexistent/socket')
        warn_logs = []

        with patch.object(kvmagent.logger, 'warn', side_effect=warn_logs.append):
            rsp_str = demo.handle(req)

        rsp = json.loads(rsp_str)
        self.assertFalse(rsp['success'])
        self.assertEqual(len(warn_logs), 1)
        self.assertNotIn(self.secret, warn_logs[0])
        self.assertIn('*****', warn_logs[0])

    def test_malformed_body_falls_back_to_redacted_without_leaking(self):
        class DemoCmd(kvmagent.AgentCommand):
            @log.sensitive_fields('info.vyosPassword')
            def __init__(self):
                super(DemoCmd, self).__init__()

        @kvmagent.replyerror
        def handler(req):
            raise RuntimeError('parse boom')

        handler._sensitive_cmd = DemoCmd()
        bad_req = {http.REQUEST_BODY: 'not-json-' + self.secret}
        warn_logs = []

        with patch.object(kvmagent.logger, 'warn', side_effect=warn_logs.append):
            rsp_str = handler(bad_req)

        rsp = json.loads(rsp_str)
        self.assertFalse(rsp['success'])
        self.assertEqual(len(warn_logs), 1)
        self.assertNotIn(self.secret, warn_logs[0])
        self.assertIn('<redacted>', warn_logs[0])

    def test_non_sensitive_handler_preserves_original_replyerror_args(self):
        @kvmagent.replyerror
        def handler(req):
            raise RuntimeError('plain boom')

        req = {http.REQUEST_BODY: json.dumps({'name': 'plain-value'})}
        warn_logs = []

        with patch.object(kvmagent.logger, 'warn', side_effect=warn_logs.append):
            rsp_str = handler(req)

        rsp = json.loads(rsp_str)
        self.assertFalse(rsp['success'])
        self.assertEqual(len(warn_logs), 1)
        self.assertIn('plain-value', warn_logs[0])


if __name__ == '__main__':
    unittest.main()
