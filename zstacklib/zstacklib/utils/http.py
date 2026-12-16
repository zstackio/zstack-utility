'''

@author: frank
'''
import copy
import socket
import ssl
import traceback
import types

import cherrypy
from . import thread
import threading

import urllib3
from zstacklib.utils import jsonobject
from zstacklib.utils import log
from zstacklib.utils import linux
from zstacklib.utils import network_ipv6
from zstacklib.utils import debug

TASK_UUID = 'taskuuid'
ERROR_CODE = 'error'
REQUEST_HEADER = 'header'
REQUEST_BODY = 'body'
CALLBACK_URI = 'callbackurl'
_ALLOW_HTTP = 'tools.agent_identity.allow_http'
_agent_transport = None

logger = log.get_logger(__name__)
debug.install_runtime_tracedumper()

class SyncUri(object):
    def __init__(self):
        self.uri = None
        self.func = None
        self.controller = None
        self.cmd = None

class RawUri(object):
    def __init__(self):
        self.uri = None
        self.func = None
        self.controller = None

class AsyncUri(SyncUri):
    def __init__(self):
        super(AsyncUri, self).__init__()
        self.callback_uri = None

class Request(object):
    def __init__(self):
        self.headers = None
        self.body = None
        self.method = None
        self.query_string = None

    @staticmethod
    def from_cherrypy_request(creq):
        req = Request()
        req.headers = copy.copy(creq.headers)
        req.body = creq.body.fp.read().decode() if creq.body else None
        req.method = copy.copy(creq.method)
        req.query_string = copy.copy(creq.query_string) if creq.query_string else None
        return req

class SyncUriHandler(object):
    def _check_response(self, rsp):
        if rsp is not None and not isinstance(rsp, str):
            raise Exception('Response body must be string')

    def __init__(self, uri_obj):
        # type:(SyncUri) -> None
        self.uri_obj = uri_obj

    def _do_index(self, req):
        task_uuid = cherrypy.request.headers.get(TASK_UUID)
        if task_uuid:
            err = '[ERROR]: find async task uuid[%s] in header, did you wrongly register sync uri for async call???' % task_uuid
            logger.debug(err)
            raise Exception(err)

        entity = {REQUEST_HEADER : req.headers}
        entity[REQUEST_BODY] = req.body if req.body else None
        return self.uri_obj.func(entity)

    @cherrypy.expose
    def index(self):
        # sync request does not have taskuuid in design, use function name for tracking
        task_uuid = self.uri_obj.func.__name__
        log.set_task_uuid(task_uuid)
        try:
            req = Request.from_cherrypy_request(cherrypy.request)
            logger.debug('sync http call: %s' % req.body)
            rsp = self._do_index(req)
            self._check_response(rsp)
            logger.debug("sync http reply to %s: \"%s\"" % (cherrypy.url(), rsp))
            return rsp
        finally:
            log.set_task_uuid(None)

class RawUriHandler(object):
    def __init__(self, uri_obj):
        self.uri_obj = uri_obj

    @cherrypy.config(**{'response.timeout': 7200}) # default is 300s
    @cherrypy.expose
    def index(self):
        # sync request does not have taskuuid in design, use function name for tracking
        task_uuid = self.uri_obj.func.__name__
        log.set_task_uuid(task_uuid)
        try:
            logger.debug('raw http handler: %s' % self.uri_obj.uri)
            return self.uri_obj.func(cherrypy.request)
        except cherrypy.HTTPError as e:
            content = traceback.format_exc()
            logger.warn('[WARN]: %s]' % content)
            cherrypy.response.status = e.status
            return e._message
        except Exception as e:
            content = traceback.format_exc()
            logger.warn('[WARN]: %s]' % content)
            cherrypy.response.status = 500
            return str(e)
        finally:
            log.set_task_uuid(None)

class RawUriStreamHandler(object):
    def __init__(self, uri_obj):
        self.uri_obj = uri_obj

    @cherrypy.config(**{'response.timeout': 7200}) # default is 300s
    @cherrypy.expose
    def index(self, **kwargs):
        # sync request does not have taskuuid in design, use function name for tracking
        task_uuid = self.uri_obj.func.__name__
        log.set_task_uuid(task_uuid)
        try:
            logger.debug('raw http handler: %s' % self.uri_obj.uri)
            return self.uri_obj.func(cherrypy.request, cherrypy.response, **kwargs)
        except Exception as e:
            content = traceback.format_exc()
            logger.warn('[WARN]: %s]' % content)
            cherrypy.response.status = 500
            return str(e)
        finally:
            log.set_task_uuid(None)

    index._cp_config = {'response.stream': True}


class AsyncUirHandler(SyncUriHandler):
    HANDLER_DICT = {}
    HANDLER_DICT_LOCK = threading.Lock()
    STOP_WORLD = False

    def __init__(self, uri_obj):
        # type:(AsyncUri) -> None
        super(AsyncUirHandler, self).__init__(uri_obj)

    @thread.AsyncThread
    def _run_index(self, task_uuid, request, callback_uri):
        log.set_task_uuid(task_uuid)
        with self.HANDLER_DICT_LOCK:
            if task_uuid in self.HANDLER_DICT:
                logger.info("ignored duplicated task: {}".format(task_uuid))
                return
            self.HANDLER_DICT[task_uuid] = callback_uri

        headers = {TASK_UUID : task_uuid}
        try:
            content = super(AsyncUirHandler, self)._do_index(request)
            self._check_response(content)
        except Exception as e:
            content = traceback.format_exc()
            logger.warn('[WARN]: unhandled error: %s]' % content)
            headers[ERROR_CODE] = str(e)

        try:
            logger.debug("async http call handler finished[task uuid: %s] to %s: %s" % (task_uuid, callback_uri, content))
            json_post(callback_uri, content, headers, management=True)
            logger.debug("async http reply[task uuid: %s]" % task_uuid)
        finally:
            with self.HANDLER_DICT_LOCK:
                self.HANDLER_DICT.pop(task_uuid, None)

    def _get_callback_uri(self, req):
        callback_uri = None
        if CALLBACK_URI in req.headers:
            callback_uri = req.headers[CALLBACK_URI]
        else:
            callback_uri = self.uri_obj.callback_uri

        if not callback_uri:
            raise Exception('Unable to find callback uri either in headers of request or in registered uri object')

        if _agent_transport is not None:
            _agent_transport.validate_url(callback_uri)
        return callback_uri

    @cherrypy.expose
    def index(self):
        if self.STOP_WORLD:
            err = 'kvmagent is stopping'
            logger.warn(err)
            raise cherrypy.HTTPError(400, err)

        if TASK_UUID not in cherrypy.request.headers:
            err = 'taskUuid missing in request header'
            logger.warn(err)
            raise cherrypy.HTTPError(400, err)

        task_uuid = cherrypy.request.headers[TASK_UUID]
        log.set_task_uuid(task_uuid)
        req = Request.from_cherrypy_request(cherrypy.request)
        try:
            callback_uri = self._get_callback_uri(req)
        except ValueError as error:
            raise cherrypy.HTTPError(400, str(error))

        filter_body = log.mask_sensitive_field(self.uri_obj.cmd, req.body)
        logger.debug('async http call[task uuid: %s], body: %s' % (task_uuid, filter_body))
        self._run_index(task_uuid, req, callback_uri)

def tool_disable_multipart_preprocessing():
    """A cherrypy Tool extension to disable default multipart processing"""
    cherrypy.request.body.processors.pop('multipart', None)
    cherrypy.request.body.processors.pop('multipart/form-data', None)

class HttpServer(object):
    '''
    classdocs
    '''

    def __init__(self, port=7070, async_callback_uri=None, mtls=False):
        '''
        Constructor
        '''
        self.mtls = mtls
        self.async_callback_uri = async_callback_uri
        self.async_uri_handlers = {}
        self.sync_uri_handlers = {}
        self.raw_uri_handlers = {}
        self.server = None
        self.server_conf = None
        self.logfile_path = log.get_logfile_path()
        self.port = port
        self.mapper = None

    def register_async_uri(self, uri, func, callback_uri=None, cmd=None):
        # type:(str, callable, str, object) -> None
        async_uri_obj = AsyncUri()
        async_uri_obj.callback_uri = callback_uri
        if async_uri_obj.callback_uri is None:
            async_uri_obj.callback_uri = self.async_callback_uri
        async_uri_obj.uri = uri
        async_uri_obj.func = func
        async_uri_obj.cmd = cmd
        async_uri_obj.controller = AsyncUirHandler(async_uri_obj)

        self.async_uri_handlers[uri] = async_uri_obj

    def register_sync_uri(self, uri, func, cmd=None):
        # type:(str, callable, object) -> None
        sync_uri = SyncUri()
        sync_uri.func = func
        sync_uri.uri = uri
        sync_uri.cmd = cmd
        sync_uri.controller = SyncUriHandler(sync_uri)
        self.sync_uri_handlers[uri] = sync_uri

    def register_raw_uri(self, uri, func, allow_http=False):
        raw_uri = RawUri()
        raw_uri.func = func
        raw_uri.uri = uri
        raw_uri.controller = RawUriHandler(raw_uri)
        raw_uri.controller._cp_config = {_ALLOW_HTTP: allow_http}
        self.raw_uri_handlers[uri] = raw_uri

    def register_raw_stream_uri(self, uri, func, allow_http=False):
        raw_uri = RawUri()
        raw_uri.func = func
        raw_uri.uri = uri
        raw_uri.controller = RawUriStreamHandler(raw_uri)
        raw_uri.controller._cp_config = {_ALLOW_HTTP: allow_http}
        self.raw_uri_handlers[uri] = raw_uri

    def unregister_uri(self, uri):
        del self.async_callback_uri[uri]

    def _add_mapping(self, uri_obj):
        if not self.mapper:
            self.mapper = cherrypy.dispatch.RoutesDispatcher()
        self.mapper.connect(
            name=uri_obj.uri, route=uri_obj.uri,
            controller=uri_obj.controller, action="index"
        )
        if not uri_obj.uri.endswith('/'):
            nuri = uri_obj.uri + '/'
            self.mapper.connect(
                name=nuri, route=nuri,
                controller=uri_obj.controller, action="index"
            )
            logger.debug(
                'function[%s] registered uri: %s' %
                (uri_obj.func.__name__, nuri)
            )
        else:
            nuri = uri_obj.uri.rstrip('/')
            self.mapper.connect(
                name=nuri, route=nuri,
                controller=uri_obj.controller, action="index"
            )
            logger.debug(
                'function[%s] registered uri: %s' %
                (uri_obj.func.__name__, nuri)
            )

    def _build(self):
        for akey in list(self.async_uri_handlers.keys()):
            aval = self.async_uri_handlers[akey]
            self._add_mapping(aval)
        for skey in list(self.sync_uri_handlers.keys()):
            sval = self.sync_uri_handlers[skey]
            self._add_mapping(sval)
        for skey in list(self.raw_uri_handlers.keys()):
            sval = self.raw_uri_handlers[skey]
            self._add_mapping(sval)

        self.server_conf = {'request.dispatch': self.mapper}

        cherrypy.engine.autoreload.unsubscribe()
        site_config = network_ipv6.build_cherrypy_socket_config(self.port)

        if self.mtls:
            from zstacklib.utils.agent_transport import AgentTransport
            global _agent_transport
            _agent_transport = AgentTransport()
            site_config.update({
                'server.ssl_module': 'builtin',
                'server.ssl_certificate': str(_agent_transport.certificate),
                'server.ssl_private_key': str(_agent_transport.private_key),
                'server.ssl_context': _agent_transport.server_context(),
            })

            def authenticate_management_peer(allow_http=False):
                environ = cherrypy.request.wsgi_environ
                if environ['wsgi.url_scheme'] == 'http':
                    if allow_http:
                        return
                    raise cherrypy.NotFound()
                try:
                    _agent_transport.authorize(environ)
                except (ValueError, OSError) as error:
                    raise cherrypy.HTTPError(403, str(error))

            cherrypy.tools.agent_identity = cherrypy.Tool(
                'before_request_body', authenticate_management_peer, priority=5
            )
            self.server_conf['tools.agent_identity.on'] = True
            if any(uri.controller._cp_config[_ALLOW_HTTP]
                   for uri in self.raw_uri_handlers.values()):
                from cheroot.server import ssl_adapters
                from cheroot.ssl.builtin import BuiltinSSLAdapter

                class DataSSLAdapter(BuiltinSSLAdapter):
                    def wrap(self, sock):
                        if sock.recv(1, socket.MSG_PEEK) == b'\x16':
                            return super(DataSSLAdapter, self).wrap(sock)
                        return sock, {
                            'wsgi.url_scheme': 'http',
                            'HTTPS': 'off'
                        }

                ssl_adapters['agent-data'] = DataSSLAdapter
                site_config['server.ssl_module'] = 'agent-data'

        # Set the socket connect timeout to 15 seconds, keeping it consistent with the default value of the control plane.
        site_config['server.socket_timeout'] = 15

        # remove limitation of request body size, default is 100MB.
        site_config['server.max_request_body_size'] = 0

        # disable cherrypy multipart preprocessing
        cherrypy.tools.disable_multipart = cherrypy.Tool(
                'on_start_resource',
                tool_disable_multipart_preprocessing)
        site_config['tools.disable_multipart.on'] = True
        # if cherrypy.__version__ < '12.0.0':
        #    site_config['engine.timeout_monitor.on'] = False

        cherrypy.config.update(site_config)
        cherrypy.log.error_log.propagate = 0  # NOTE(weiw): disable cherrypy logging

        self.server = cherrypy.tree.mount(root=None, config={'/' : self.server_conf})

        if not self.logfile_path:
            self.logfile_path = '/var/log/zstack/zstack.log'

        cherrypy.log.error_file = ""
        cherrypy.log.access_file = ""
        cherrypy.log.screen = False
        self.server.log.error_file = ''
        self.server.log.access_file = ''
        self.server.log.screen = False
        self.server.log.access_log = logger
        self.server.log.error_log = logger

    def start(self):
        self._build()
        cherrypy.quickstart(self.server)

    @thread.AsyncThread
    def start_in_thread(self):
        self.start()

    @staticmethod
    def query_string_to_object(query_string):
        params = {}
        pairs = query_string.split('&')
        for p in pairs:
            (k, v) = p.split('=')
            params[k] = v
        return params

    def stop(self):
        cherrypy.engine.exit()

def print_curl_command(uri, methmod, headers, body):
    hstr = ""
    for k in headers:
        hstr += "-H '%s:%s' " % (k, headers[k])
    mstr = "-X %s" % methmod
    bstr = "-d '%s'" % body if body != None and body.strip() != "" else ""
    cstr = " ".join(["curl %s" % uri, mstr, hstr, bstr])
    print("\n\033[34mCopy as cURL: %s \033[0m\n" % cstr)


def json_post(
    uri, body=None, headers={}, method='POST', fail_soon=False,
    print_curl=False, management=False
):
    # Only MN callbacks and reports use the Agent identity.
    # Image downloads and other HTTP clients keep their own transport.
    management = management or any(
        name.lower() == 'commandpath' for name in headers
    )
    use_mtls = management and _agent_transport is not None
    ret = []
    def post(_):
        try:
            if use_mtls:
                ret.append(
                    _agent_transport.post(
                        uri, body, headers, method,
                        retries=urllib3.util.retry.Retry(15)
                    )
                )
                return True
            pool = urllib3.PoolManager(timeout=120.0, retries=urllib3.util.retry.Retry(15))
            header = {'Content-Type': 'application/json', 'Connection': 'close'}
            content = None
            for k in list(headers.keys()):
                header[k] = headers[k]

            if body is not None:
                assert isinstance(body, str)
                header['Content-Length'] = str(len(body))
                if print_curl: print_curl_command(uri, method, header, body)
                resp = pool.urlopen(method, uri, headers=header, body=str(body))
                content = resp.data
                resp.close()
            else:
                header['Content-Length'] = '0'
                if print_curl: print_curl_command(uri, method, header, body)
                resp = pool.urlopen(method, uri, headers=header)
                content = resp.data
                resp.close()

            pool.clear()
            ret.append(content)
            return True
        except Exception as e:
            if fail_soon:
                raise
            if use_mtls:
                from zstacklib.utils.agent_transport import (
                    AgentAuthenticationError, AgentConfigurationError,
                    AgentResponseError,
                )
                if isinstance(
                    e, (
                        AgentAuthenticationError, AgentConfigurationError,
                        AgentResponseError, ssl.SSLCertVerificationError
                    )
                ) or (
                    isinstance(e, ssl.SSLError)
                    and getattr(e, "reason", None) in (
                        'TLSV1_ALERT_UNKNOWN_CA',
                        'SSLV3_ALERT_BAD_CERTIFICATE',
                        'SSLV3_ALERT_UNSUPPORTED_CERTIFICATE',
                        'SSLV3_ALERT_CERTIFICATE_EXPIRED',
                        'TLSV1_ALERT_CERTIFICATE_REQUIRED',
                        'WRONG_VERSION_NUMBER'
                    )
                ):
                    raise

            logger.warn('[WARN]: %s' % linux.get_exception_stacktrace())
            return False

    if fail_soon:
        post(None)
    else:
        if not linux.wait_callback_success(
            post, ignore_exception_in_callback=not use_mtls
        ):
            raise Exception('unable to post to %s, body: %s, see before error' % (uri, body))

    return ret[0].decode() if isinstance(ret[0], bytes) else ret[0]


def json_dump_post(uri, body=None, headers=None, fail_soon=False, print_curl=False):
    if headers is None:
        headers = {}
    content = None
    if body is not None:
        content = jsonobject.dumps(body)
    return json_post(uri, content, headers, fail_soon=fail_soon, print_curl=print_curl)

def json_dump_get(uri, body=None, headers={}, fail_soon=False, print_curl=False):
    content = None
    if body is not None:
        content = jsonobject.dumps(body)
    return json_post(uri, content, headers, 'GET', fail_soon=fail_soon, print_curl=print_curl)

class LimitedSizedReader(cherrypy._cpreqbody.SizedReader):
    maxlinesize = 16 << 20 # 16 MB

    def readline(self, size=None):
        """Read a line from the request body and return it."""
        chunks = []
        total = 0
        while size is None or size > 0:
            chunksize = self.bufsize
            if size is not None and size < self.bufsize:
                chunksize = size
            data = self.read(chunksize)
            if not data:
                break
            pos = data.find(cherrypy._cpcompat.ntob('\n')) + 1
            if pos:
                chunks.append(data[:pos])
                remainder = data[pos:]
                self.buffer += remainder
                self.bytes_read -= len(remainder)
                break
            else:
                chunks.append(data)

            total += len(data)
            if total >= self.maxlinesize:
                break

        return cherrypy._cpcompat.ntob('').join(chunks)

cherrypy._cpreqbody.SizedReader = LimitedSizedReader

class UriBuilder(object):
    def _invalid_uri(self, uri):
        raise Exception('invalid uri[%s]' % uri)

    def _host_for_url(self):
        host = str(self.host)
        if ':' in host and not host.startswith('['):
            return '[%s]' % host
        return host

    def _parse_port(self, port, uri):
        if not port:
            self._invalid_uri(uri)

        try:
            return int(port)
        except ValueError:
            self._invalid_uri(uri)

    def _parse(self, uri):
        scheme = 'https' if uri.startswith('https') else uri[0:4]
        if scheme not in ['http', 'https']:
            raise Exception('uri[%s] is not started with scheme[http, https]' % uri)
        self.scheme = scheme

        rest = uri[len(scheme):]
        if not rest.startswith('://'):
            self._invalid_uri(uri)

        rest = rest[3:]
        slash = rest.find('/')
        authority = rest if slash == -1 else rest[0:slash]
        rest = '' if slash == -1 else rest[slash:]

        if authority.startswith('['):
            end = authority.find(']')
            if end == -1:
                self._invalid_uri(uri)

            self.host = authority[0:end + 1]
            port = authority[end + 1:]
            if port.startswith(':'):
                self.port = self._parse_port(port[1:], uri)
            elif port:
                self._invalid_uri(uri)
            else:
                self.port = 443 if self.scheme == 'https' else 80
        else:
            colon = authority.find(':')
            if colon != -1:
                self.host = authority[0:colon]
                self.port = self._parse_port(authority[colon + 1:], uri)
            else:
                self.host = authority
                self.port = 443 if self.scheme == 'https' else 80

        self.paths = [p.strip('/') for p in rest.split('/')]
        self.paths = [x for x in self.paths if x != '']
        print((self.paths))
        self.paths = [] if not self.paths else self.paths


    def __init__(self, uri=None):
        self.scheme = 'http'
        self.host = None
        self.port = 7070
        self.paths = []
        if uri:
            self._parse(uri)


    def add_path(self, p):
        self.paths.append(p)

    def build(self):
        if not self.host:
            raise Exception('host cannot be None')

        self.paths = [p.strip('/') for p in self.paths]
        path = '/'.join(self.paths)
        ret = '%s://%s:%s/%s' % (self.scheme, self._host_for_url(), self.port, path)
        return ret + '/' if not ret.endswith('/') else ret


def build_url(args):
    builder = UriBuilder()
    builder.scheme = args[0]
    builder.host = args[1]
    builder.port = args[2]
    builder.paths = args[3:]
    return builder.build()

def path_msg(path, msg=None):
    return path if not msg else '%s %s' % (path, msg)
