from zstacklib.utils import http
from zstacklib.utils import shell
from zstacklib.utils import log
from zstacklib.utils import jsonobject
from zstacklib.utils import daemon
from zstacklib.utils import linux
from zstacklib.utils import filedb
from zstacklib.utils import lock
from zstacklib.utils import network_ipv6
from zstacklib.utils.bash import *
import os
import os.path
import time
import traceback
import pprint
import functools
import threading

logger = log.get_logger(__name__)

SHELL_HOST_PORT_FORMAT = '%s:%s'
IPV4_WILDCARD_ADDRESS = '0.0.0.0'
IPV6_WILDCARD_ADDRESS = '::'
IPV6_INTERFACE_PROC_PATH = '/proc/net/if_inet6'
IPV6_V6ONLY_PROC_PATH = '/proc/sys/net/ipv6/bindv6only'
SSL_CERT_PROCESS_FLAG = 'cert='


def format_host_port_for_url(host, port):
    return SHELL_HOST_PORT_FORMAT % (network_ipv6.format_url_host(host), port)


def is_ipv6_stack_available():
    return os.path.exists(IPV6_INTERFACE_PROC_PATH)


def is_dual_stack_wildcard_supported():
    if not is_ipv6_stack_available():
        return False

    try:
        with open(IPV6_V6ONLY_PROC_PATH) as fd:
            return fd.read().strip() == '0'
    except (IOError, OSError):
        return False


def get_websockify_bind_host(proxy_hostname):
    if proxy_hostname == IPV4_WILDCARD_ADDRESS and is_dual_stack_wildcard_supported():
        return IPV6_WILDCARD_ADDRESS
    return proxy_hostname


def format_host_port_for_websockify_bind(host, port):
    return format_host_port_for_url(get_websockify_bind_host(host), port)


def format_host_port_for_websockify_target(host, port):
    if host.startswith(network_ipv6.IPV6_BRACKET_PREFIX) and host.endswith(network_ipv6.IPV6_BRACKET_SUFFIX):
        host = host[1:-1]
    return SHELL_HOST_PORT_FORMAT % (host, port)


def get_websockify_processes():
    _, out, _ = bash_roe("ps -eo pid,args")
    processes = []
    for line in out.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2:
            continue

        pid, args = fields
        if 'zstack' not in args or 'websockify.websocketproxy.websockify_init' not in args:
            continue

        try:
            processes.append((int(pid), args))
        except ValueError:
            continue

    return processes


class AgentResponse(object):
    def __init__(self, success=True, error=None):
        self.success = success
        self.error = error if error else ''

class AgentCommand(object):
    def __init__(self):
        pass

class EstablishProxyCmd(AgentCommand):
    def __init__(self):
        super(EstablishProxyCmd, self).__init__()
        self.token = None
        self.targetSchema = None
        self.targetHostname = None
        self.targetPort = None
        self.proxyHostname = None
        self.vmUuid = None
        self.scheme = None
        self.idleTimeout = None
        self.tlsVersion = None

class EstablishProxyRsp(AgentResponse):
    def __init__(self):
        super(EstablishProxyRsp, self).__init__()
        self.proxyPort = None
        self.token = None

class CheckAvailabilityCmd(AgentCommand):
    def __init__(self):
        super(CheckAvailabilityCmd, self).__init__()
        self.proxyHostname = None
        self.proxyPort = None
        self.targetPort = None
        self.targetHostname = None
        self.targetSchema = None
        self.scheme = None
        self.token = None
        self.proxyIdentity = None
        self.expiredDate = None

class CheckAvailabilityRsp(AgentResponse):
    def __init__(self):
        super(CheckAvailabilityRsp, self).__init__()
        self.available = None

def replyerror(func):
    @functools.wraps(func)
    def wrap(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            content = traceback.format_exc()
            err = '%s\n%s\nargs:%s' % (str(e), content, pprint.pformat([args, kwargs]))
            rsp = AgentResponse()
            rsp.success = False
            rsp.error = str(e)
            logger.warn(err)
            return jsonobject.dumps(rsp)

    return wrap

class ConsoleProxyError(Exception):
    ''' console proxy error '''

class ConsoleProxyAgent(object):

    PORT = 7758
    http_server = http.HttpServer(PORT, mtls=True)
    http_server.logfile_path = log.get_logfile_path()

    CHECK_AVAILABILITY_PATH = "/console/check"
    ESTABLISH_PROXY_PATH = "/console/establish"
    DELETE_PROXY_PATH = "/console/delete"
    PING_PATH = "/console/ping"

    TOKEN_FILE_DIR = "/var/lib/zstack/consoleProxy/"
    PROXY_LOG_DIR = "/var/log/zstack/consoleProxy/"
    DB_NAME = "consoleProxy"

    BM2_INSTANCE_NGINX_CONF_DIR = "/var/lib/zstack/nginx/baremetal/v2/management_node/"

    #TODO: sync db status and current running processes
    def __init__(self):
        self.http_server.register_async_uri(self.CHECK_AVAILABILITY_PATH, self.check_proxy_availability)
        self.http_server.register_async_uri(self.ESTABLISH_PROXY_PATH, self.establish_new_proxy)
        self.http_server.register_async_uri(self.DELETE_PROXY_PATH, self.delete)
        self.http_server.register_sync_uri(self.PING_PATH, self.ping)

        if not os.path.exists(self.PROXY_LOG_DIR):
            os.makedirs(self.PROXY_LOG_DIR, 0o755)
        if not os.path.exists(self.TOKEN_FILE_DIR):
            os.makedirs(self.TOKEN_FILE_DIR, 0o755)

        self.db = filedb.FileDB(self.DB_NAME)

        self.token_ctrl = ConsoleTokenFileController()


    def _make_token_file_name(self, prefix, timeout):
        return '%s_%s' % (prefix, time.time() + timeout)


    def _get_token_name_prefix(self, cmd):
        return '_'.join(cmd.token.split('_')[:2])

    def _get_pid_on_port(self, port):
        out = shell.ShellCmd('netstat -anp | grep ":%s" | grep LISTEN' % port)
        out(False)
        out = out.stdout.strip()
        if "" == out:
            return None

        pid = out.split()[-1].split('/')[0]
        try:
            pid = int(pid)
            return pid
        except:
            return None


    def _check_proxy_availability(self, args):
        targetSchema = args['targetSchema']
        if targetSchema == 'vnc':
            return self._check_vnc_proxy_availability(args)

        if targetSchema == 'http':
            return self._check_http_proxy_availability(args)

        return False


    def _check_http_proxy_availability(self, args):
        ret, out, err = bash_roe("systemctl status zstack-baremetal-nginx.service")
        if ret != 0:
            # try to restart the service
            bash_roe("systemctl start zstack-baremetal-nginx.service")
            ret, out, err = bash_roe("systemctl status zstack-baremetal-nginx.service")
            if ret != 0:
                logger.warn('zstack-baremetal-nginx.service is not running, availability false')
                return False
        return True


    def _check_vnc_proxy_availability(self, args):
        proxyPort = args['proxyPort']
        targetHostname = args['targetHostname']
        targetPort = args['targetPort']
        token = args['token']

        pid = self._get_pid_on_port(proxyPort)
        if not pid:
            logger.debug('no websockify on proxy port[%s], availability false' % proxyPort)
            return False

        with open(os.path.join('/proc', str(pid), 'cmdline'), 'r') as fd:
            process_cmdline = fd.read()

        if 'websockify' not in process_cmdline:
            logger.debug('process[pid:%s] on proxy port[%s] is not websockify process, availability false' % (pid, proxyPort))
            return False

        info_str = self.db.get(token)
        if not info_str:
            logger.debug('cannot find information for process[pid:%s] on proxy port[%s], availability false' % (pid, proxyPort))
            return False

        info = jsonobject.loads(info_str)
        if token != info['token']:
            logger.debug('metadata[token] for process[pid:%s] on proxy port[%s] are changed[%s --> %s], availability false' % (pid, proxyPort, token, info['token']))
            return False

        if targetPort != info['targetPort']:
            logger.debug('metadata[targetPort] for process[pid:%s] on proxy port[%s] are changed[%s --> %s], availability false' % (pid, proxyPort, targetPort, info['targetPort']))
            return False

        if targetHostname != info['targetHostname']:
            logger.debug('metadata[targetHostname] for process[pid:%s] on proxy port[%s] are changed[%s --> %s], availability false' % (pid, proxyPort, targetHostname, info['targetHostname']))
            return False

        return True

    @replyerror
    def ping(self, req):
        return jsonobject.dumps(AgentResponse())

    @replyerror
    def check_proxy_availability(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])

        ret = self._check_proxy_availability({
            'proxyPort':cmd.proxyPort,
            'targetSchema': cmd.targetSchema,
            'targetHostname':cmd.targetHostname,
            'targetPort':cmd.targetPort,
            'token':cmd.token
            })

        rsp = CheckAvailabilityRsp()
        rsp.available = ret

        return jsonobject.dumps(rsp)

    @replyerror
    @lock.lock('console-proxy')
    def delete(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = AgentResponse()

        if not cmd.targetSchema or cmd.targetSchema == 'vnc':
            return self._delete_vnc_proxy(req)

        if cmd.targetSchema == 'http':
            return self._delete_http_proxy(req)

        rsp.error("unknown target schema %s" % cmd.targetSchema)
        rsp.sucess = False
        return jsonobject.dumps(rsp)


    def _delete_http_proxy(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = AgentResponse()

        # make sure the service is running
        ret, out, err = bash_roe("systemctl status zstack-baremetal-nginx.service")
        if ret != 0:
            ret, out, err = bash_roe("systemctl start zstack-baremetal-nginx.service")
            if ret != 0:
                rsp.error = "failed to start zstack-baremetal-nginx.service"
                rsp.success = False
            return jsonobject.dumps(rsp)

        # remote nginx configuration for bm instance
        conf_path = os.path.join(self.BM2_INSTANCE_NGINX_CONF_DIR, cmd.vmUuid + ".conf")
        if os.path.exists(conf_path):
            os.remove(conf_path)

        # reload the service
        ret, out, err = bash_roe("systemctl reload zstack-baremetal-nginx.service")
        if ret != 0:
            rsp.error = "failed to reload zstack-baremetal-nginx.service"
            rsp.success = False
        return jsonobject.dumps(rsp)


    def _delete_vnc_proxy(self, req):
        def kill_proxy_process():
            target_host_port = format_host_port_for_websockify_target(cmd.targetHostname, cmd.targetPort)
            out = shell.ShellCmd(
                "netstat -ntp | grep '%s *ESTABLISHED.*python'" % target_host_port)
            out(False)
            pids = [line.strip().split(' ')[-1].split('/')[0] for line in out.stdout.splitlines()]
            for pid in pids:
                try:
                    os.kill(int(pid), 15)
                except OSError:
                    continue

        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        token_file = ConsoleTokenFile(cmd.token)
        self.token_ctrl.cancel_delete_token_task(token_file)
        self.token_ctrl.delete_token_file(token_file)
        kill_proxy_process()
        logger.debug('deleted a vnc proxy by command: %s' % req[http.REQUEST_BODY])

        rsp = AgentResponse()
        return jsonobject.dumps(rsp)

    @replyerror
    @lock.lock('console-proxy')
    def establish_new_proxy(self, req):
        # check parameters, generate token file,set db,check process is alive,start process if not,
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = EstablishProxyRsp()
        port_conflict_msg = None
        ##
        def check_parameters():
            if not cmd.targetHostname:
                raise ConsoleProxyError('targetHostname cannot be null')
            if not cmd.targetPort:
                raise ConsoleProxyError('targetPort cannot be null')
            if not cmd.token:
                raise ConsoleProxyError('token cannot be null')
            if not cmd.proxyHostname:
                raise ConsoleProxyError('proxyHostname cannot be null')
            if not cmd.expiredDate:
                raise ConsoleProxyError('expiredDate cannot be null')

        def check_port_conflict():
            if cmd.proxyPort is None or str(cmd.proxyPort).isdigit() is False:
                raise ConsoleProxyError('proxyPort is None or is not a Number')
            system_port_cmd = 'sysctl -n net.ipv4.ip_local_port_range'
            ret, out, err = bash_roe(system_port_cmd)
            if ret != 0:
                logger.warn(err)
            elif out.strip() is None:
                logger.warn("None is net.ipv4.ip_local_port_range in current system")
            else:
                port_range = out.strip().split()
                if len(port_range) == 2 and str(port_range[0]).isdigit() and str(port_range[1]).isdigit():
                    if int(port_range[0]) < int(cmd.proxyPort) < int(port_range[1]):
                        port_conflict_msg = "cmd.proxyPort [%s] is probably conflict with linux ip_local_port_range: %s" % (cmd.proxyPort, port_range)
                        logger.warn(port_conflict_msg)

        try:
            check_parameters()
            check_port_conflict()
        except ConsoleProxyError as e:
            err = linux.get_exception_stacktrace()
            logger.warn(err)
            rsp.error = str(e)
            rsp.success = False
            return jsonobject.dumps(rsp)

        if not cmd.targetSchema or cmd.targetSchema == 'vnc':
            return self._establish_new_vnc_proxy(req)

        if cmd.targetSchema == 'http':
            return self._establish_new_http_proxy(req)

        rsp.error("unknown target schema %s" % cmd.targetSchema)
        rsp.sucess = False
        return jsonobject.dumps(rsp)


    def _establish_new_http_proxy(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = EstablishProxyRsp()
        rsp.proxyPort = cmd.proxyPort
        rsp.token = cmd.token

        # make sure the service is running
        ret, out, err = bash_roe("systemctl status zstack-baremetal-nginx.service")
        if ret != 0:
            ret, out, err = bash_roe("systemctl start zstack-baremetal-nginx.service")
            if ret != 0:
                rsp.error = "failed to start zstack-baremetal-nginx.service"
                rsp.success = False
            return jsonobject.dumps(rsp)

        # add new nginx configuration for bm instance
        if not os.path.exists(self.BM2_INSTANCE_NGINX_CONF_DIR):
            os.makedirs(self.BM2_INSTANCE_NGINX_CONF_DIR, exist_ok=True)

        conf_path = os.path.join(self.BM2_INSTANCE_NGINX_CONF_DIR, cmd.vmUuid + ".conf")
        with open(conf_path, 'w') as f:
            content = "location ^~/%s/ { proxy_set_header Host $host; proxy_pass http://%s; }" % (
                cmd.token, format_host_port_for_url(cmd.targetHostname, cmd.targetPort))
            f.write(content)

        # reload the service
        ret, out, err = bash_roe("systemctl reload zstack-baremetal-nginx.service")
        if ret != 0:
            rsp.error = "failed to reload zstack-baremetal-nginx.service"
            rsp.success = False
        return jsonobject.dumps(rsp)


    def _establish_new_vnc_proxy(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = EstablishProxyRsp()
        log_file = os.path.join(self.PROXY_LOG_DIR, cmd.proxyHostname)
        proxy_host_port = format_host_port_for_websockify_bind(cmd.proxyHostname, cmd.proxyPort)
        request_proxy_host_port = format_host_port_for_url(cmd.proxyHostname, cmd.proxyPort)
        target_host_port = format_host_port_for_websockify_target(cmd.targetHostname, cmd.targetPort)

        token_file = ConsoleTokenFile(cmd.token)
        token_file.flush_write('%s: %s' % (cmd.token, target_host_port))
        self.token_ctrl.submit_delete_token_task(token_file, cmd.expiredDate)

        info = {
                 'proxyHostname': cmd.proxyHostname,
                 'proxyPort': cmd.proxyPort,
                 'targetHostname': cmd.targetHostname,
                 'targetPort': cmd.targetPort,
                 'token': cmd.token,
                 'logFile': log_file,
                 'tokenFile': token_file.get_absolute_path(),
                }
        info_str = jsonobject.dumps(info)
        self.db.set(cmd.token, info_str)
        rsp.proxyPort = cmd.proxyPort
        logger.debug('successfully add new vnc proxy token file %s' % info_str)

        ## kill garbage websockify process: same proxyip:proxyport, different cert file
        def kill_websockify_process(host_port):
            for pid, args in get_websockify_processes():
                if host_port not in args:
                    continue

                try:
                    os.kill(pid, 15)
                except OSError:
                    continue

        def kill_garbage_websockify_process(host_port):
            for pid, args in get_websockify_processes():
                if host_port not in args:
                    continue
                if cmd.sslCertFile and cmd.sslCertFile in args:
                    continue
                if not cmd.sslCertFile and SSL_CERT_PROCESS_FLAG not in args:
                    continue

                try:
                    os.kill(pid, 15)
                except OSError:
                    continue

        kill_garbage_websockify_process(proxy_host_port)
        if request_proxy_host_port != proxy_host_port:
            kill_websockify_process(request_proxy_host_port)

        ## if websockify process exists, then return
        alive = False
        for _, args in get_websockify_processes():
            if args.find(proxy_host_port) != -1:
                alive = True
                break
        if alive:
            return jsonobject.dumps(rsp)

        ##start a new websockify process
        timeout = cmd.idleTimeout
        if not timeout:
            timeout = 600

        @in_bash
        def start_proxy():
            LOG_FILE = log_file
            PROXY_HOST_PORT = proxy_host_port
            TOKEN_FILE_DIR = self.TOKEN_FILE_DIR 
            TIMEOUT = timeout
            TLS_VERSION = "--ssl-version=%s" % cmd.tlsVersion if cmd.tlsVersion else ""
            start_cmd = '''python -c "from zstacklib.utils import log; import websockify; log.configure_log('{{LOG_FILE}}'); websockify.websocketproxy.websockify_init()" {{PROXY_HOST_PORT}} -D --target-config={{TOKEN_FILE_DIR}} --idle-timeout={{TIMEOUT}} {{TLS_VERSION}}'''
            if cmd.sslCertFile:
                start_cmd += ' --cert=%s' % cmd.sslCertFile
            ret,out,err = bash_roe(start_cmd)
            if ret != 0:
                err = []
                err.append('failed to execute bash command: %s' % start_cmd)
                err.append('return code: %s' % ret)
                err.append('stdout: %s' % out)
                err.append('stderr: %s' % err)
                raise ConsoleProxyError('\n'.join(err))

        start_proxy()
        logger.debug('successfully establish new vnc proxy%s' % info_str)
        return jsonobject.dumps(rsp)


class ConsoleProxyDaemon(daemon.Daemon):
    def __init__(self, pidfile, py_process_name):
        super(ConsoleProxyDaemon, self).__init__(pidfile, py_process_name)

    def run(self):
        self.agent = ConsoleProxyAgent()
        self.agent.http_server.start()

class ConsoleTokenFile(object):
    def __init__(self, token=None, directory=ConsoleProxyAgent.TOKEN_FILE_DIR):
        self.directory = directory
        self.token = token

    def get_absolute_path(self):
        return os.path.join(self.directory, self.token)

    def flush_write(self, context):
        with open(self.get_absolute_path(), 'w') as f:
            f.write(context)


class ConsoleTokenFileController(object):
    def __init__(self, token_dir=ConsoleProxyAgent.TOKEN_FILE_DIR):
        self.token_dir = token_dir
        self.timers = {}

        # recreate token dir to avoid abuse of existing tokens
        # because currently the console proxy is started as a subprocess of the agent
        # if the agent is restarted, the console proxy will be restarted as well so 
        # all the console connections will be broken
        if os.path.exists(token_dir):
            linux.rm_dir_force(token_dir)
            linux.mkdir(token_dir)

    def delete_token_file(self, token_file):
        shell.call("rm -f %s" % token_file.get_absolute_path())

    def cancel_delete_token_task(self, token_file):
        timer = self.timers.get(token_file.token)
        if timer and timer.is_alive():
            timer.cancel()
            logger.debug('cancel the task of deleting the token file[%s]' % token_file.get_absolute_path())

    def submit_delete_token_task(self, token_file, expiredDate):
        interval = float(expiredDate) / 1000 - time.time()
        self.cancel_delete_token_task(token_file)
        timer = threading.Timer(interval, self.delete_token_file, args=[token_file])
        self.timers[token_file.token] = timer
        timer.start()
        logger.info("the token file[%s] will be deleted after %s seconds" % (token_file.get_absolute_path(), interval))
