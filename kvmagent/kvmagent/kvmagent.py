'''

@author: frank
'''

from zstacklib.utils import plugin
from zstacklib.utils import http
from zstacklib.utils import log
from zstacklib.utils import jsonobject
from zstacklib.utils import daemon
from zstacklib.utils import linux
from zstacklib.utils import qemu
import os.path
import traceback
import pprint
import functools
import sys
import commands
import platform

reload(sys)
sys.setdefaultencoding('utf-8')

logger = log.get_logger(__name__)


class KvmError(Exception):
    '''kvm error'''

class BlockJobError(Exception):
    '''block job error'''

class KvmAgent(plugin.Plugin):
    '''
    classdocs
    '''

    def __init__(self):
        '''
        Constructor
        '''
        linux.recover_fake_dead('kvmagent')
        super(KvmAgent, self).__init__()

ha_cleanup_handlers = [] # type: list[function]

def register_ha_cleanup_handler(handler):
    # type: (function) -> None
    logger.debug('start registered ha cleanup handler %s' % handler)
    global ha_cleanup_handlers
    ha_cleanup_handlers.append(handler)
    logger.debug('success registered ha cleanup handlers %s' % ha_cleanup_handlers)

metric_collectors = []  # type: list[function]

def register_prometheus_collector(collector):
    # type: (function) -> None
    logger.debug('start registered %s' % collector)
    global metric_collectors
    metric_collectors.append(collector)
    logger.debug('success registered %s' % metric_collectors)

_rest_service = None
_qemu_path = None
host_arch = linux.HOST_ARCH

def new_rest_service(config={}):
    global _rest_service
    if not _rest_service:
        _rest_service = KvmRESTService(config)
    return _rest_service

def get_http_server():
    return _rest_service.http_server

def get_host_yum_release():
    return commands.getoutput("rpm -q zstack-release 2>/dev/null | awk -F'-' '{print $3}'").strip()

def get_host_os_type():
    dist, version, _ = platform.dist()
    if dist.lower() in linux.DIST_WITH_RPM_DEB:
        dist = "%s%s" % (dist.lower(), version)
    is_debian = any(map(lambda x: x in dist.lower(), linux.DEB_BASED_OS))
    return 'debian' if is_debian else 'redhat'


def get_qemu_path():
    global _qemu_path
    if not _qemu_path:
        try:
            _qemu_path = qemu.get_path()
        except Exception as e:
            raise KvmError(e.message)

    return _qemu_path
        
    
class KvmRESTService(object):
    http_server = http.HttpServer()
    http_server.logfile_path = log.get_logfile_path()
    
    NO_DAEMON = 'no_deamon'
    PLUGIN_PATH = 'plugin_path'
    WORKSPACE = 'workspace'
    
    def __init__(self, config={}):
        self.config = config
        plugin_path = self._get_config(self.PLUGIN_PATH)
        if not plugin_path:
            plugin_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'plugins')
        self.plugin_path = plugin_path
        self.plugin_rgty = plugin.PluginRegistry(self.plugin_path)
    
    def _get_config(self, name):
        return None if not self.config.has_key(name) else self.config[name]
    
    def start(self, in_thread=True):
        config = {}
        self.plugin_rgty.configure_plugins(config)
        self.plugin_rgty.start_plugins()
        if in_thread:
            self.http_server.start_in_thread()
        else:
            self.http_server.start()
    
    def stop(self):
        self.plugin_rgty.stop_plugins()
        self.http_server.stop()

class AgentResponse(object):
    def __init__(self, success=True, error=None):
        self.success = success
        self.error = error if error else ''

class AgentCommand(object):
    def __init__(self):
        pass

def _build_url_for_test(paths):
    builder = http.UriBuilder('http://localhost:7070')
    for p in paths:
        builder.add_path(p)
    return builder.build()

def _resolve_sensitive_cmd(wrap):
    cmd = getattr(wrap, '_sensitive_cmd', None)
    if cmd is not None:
        return cmd
    server = getattr(KvmRESTService, 'http_server', None)
    if server is None:
        return None
    for handlers in (getattr(server, 'async_uri_handlers', {}), getattr(server, 'sync_uri_handlers', {})):
        for uri_obj in handlers.values():
            if uri_obj.cmd is not None and getattr(uri_obj.func, '__func__', uri_obj.func) is wrap:
                return uri_obj.cmd
    return None


def _mask_request_arg(cmd, value):
    if not isinstance(value, dict) or http.REQUEST_BODY not in value:
        return value
    body = value.get(http.REQUEST_BODY)
    if not body:
        return value
    sanitized = dict(value)
    try:
        sanitized[http.REQUEST_BODY] = log.mask_sensitive_field(cmd, body)
    except Exception:
        sanitized[http.REQUEST_BODY] = '<redacted>'
    return sanitized


def _mask_replyerror_args(wrap, args, kwargs):
    cmd = _resolve_sensitive_cmd(wrap)
    if not cmd or not hasattr(cmd, log.SENSITIVE_FIELD_NAME):
        return [args, kwargs]
    masked_args = tuple(_mask_request_arg(cmd, arg) for arg in args)
    masked_kwargs = dict((k, _mask_request_arg(cmd, v)) for k, v in kwargs.items())
    return [masked_args, masked_kwargs]


def replyerror(func):
    @functools.wraps(func)
    def wrap(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            content = traceback.format_exc()
            err = '%s\n%s\nargs:%s' % (str(e), content, pprint.pformat(_mask_replyerror_args(wrap, args, kwargs)))
            rsp = AgentResponse()
            rsp.success = False
            rsp.error = str(e)
            logger.warn(err)
            return jsonobject.dumps(rsp)
    return wrap


def deleteImage(path):
     linux.rm_file_checked(path)
     logger.debug('successfully delete %s' % path)
     if (path.endswith('.qcow2')):
        imfFiles = [".imf",".imf2"]
        for f in imfFiles:
            filePath = path.replace(".qcow2", f)
            linux.rm_file_force(filePath)
     linux.rm_file_force('%s.json' % path)
     pdir = os.path.dirname(path)
     linux.rmdir_if_empty(pdir)


class KvmDaemon(daemon.Daemon):
    def __init__(self, pidfile, py_process_name, config={}):
        super(KvmDaemon, self).__init__(pidfile, py_process_name)
        
    def run(self):
        self.agent = new_rest_service()
        self.agent.start(in_thread=False)

SEND_COMMAND_URL = 'SEND_COMMAND_URL'
HOST_UUID = 'HOST_UUID'
VERSION = 'VERSION'
configs = {}
PHYSICALMEMORY_USAGE_ALARM_THRESHOLD = 'kvmagent.physicalmemory.usage.alarm.threshold'
PHYSICALMEMORY_USAGE_HARDLIMIT = 'kvmagent.physicalmemory.usage.hardlimit'
