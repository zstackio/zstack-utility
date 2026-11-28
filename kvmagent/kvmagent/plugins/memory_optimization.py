# -*- coding: utf-8 -*-
"""Host memory optimisation for the KVM agent.

The management node owns the desired configuration and resends it until the
host reports it applied. The Agent keeps no operation journal: every apply
reads the host, works out the remaining steps and runs them through the
distribution's native KSM units and the ZRAM service's idempotent API.
Destructive pool and backend steps are recorded by the service itself.
"""
import json
import os
import platform
import re
import shlex
import socket
import stat
import subprocess
import tempfile
import time
import traceback
import errno
import fcntl
import shutil
import ctypes
import hashlib
import mmap
import struct
import sys
import cherrypy
from contextlib import closing, contextmanager
try:
    import http.client as stdlib_http
except ImportError:  # pragma: no cover - Python 2 deployment baseline
    import httplib as stdlib_http

from kvmagent import kvmagent
from kvmagent.plugins.memory_writeback_backends import eligible, probe_writeback_backends, writeback_ready
from kvmagent.plugins import memory_swap_disks
from kvmagent.plugins.memory_writeback_maintenance import (
    build_backend_maintenance_request, read_backend_maintenance_status)
from kvmagent.plugins.memory_optimization_ksm_native import (
    MANAGED_BEGIN, NativeKsmConfigError, native_sleep_msec, parse_memtotal_kb, remove_config, render_config)
from zstacklib.utils import http
from zstacklib.utils import jsonobject
from zstacklib.utils import linux
from zstacklib.utils import log
from zstacklib.utils import zram_driver

logger = log.get_logger(__name__)
try:
    STRING_TYPES = (basestring,)
except NameError:
    STRING_TYPES = (str,)
try:
    INTEGER_TYPES = (int, long)
except NameError:
    INTEGER_TYPES = (int,)


class _UnixHTTPConnection(stdlib_http.HTTPConnection):
    """HTTPConnection transport that keeps stdlib chunked decoding."""
    def __init__(self, socket_path, timeout):
        stdlib_http.HTTPConnection.__init__(self, 'localhost', timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def _accounting_wire_identity(value):
    """Keep uint64 identity tokens exact across generic Java/JS JSON maps.

    Python decodes the service's integer JSON without losing precision. Do
    this before serializing the Agent response; converting a Java Double
    later cannot recover lost bits. Metrics remain numeric for charts.
    Return a copy so the collector's native inventory is not modified.
    """
    identity_fields = frozenset(('pool_generation', 'sequence', 'cgroup_id',
                                'cgroup_inode', 'mm_context_id', 'start_time',
                                'sampled_monotonic_ns'))
    if isinstance(value, list):
        return [_accounting_wire_identity(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in identity_fields and item is not None:
            if isinstance(item, bool) or not isinstance(item, INTEGER_TYPES + STRING_TYPES):
                raise ValueError('INVALID_ACCOUNTING_IDENTITY:%s' % key)
            decimal = str(item)
            if not re.match(r'^(0|[1-9][0-9]*)\Z', decimal) or int(decimal) > (1 << 64) - 1:
                raise ValueError('INVALID_ACCOUNTING_IDENTITY:%s' % key)
            result[key] = decimal
        else:
            result[key] = _accounting_wire_identity(item)
    return result


class _Descriptor(object):
    """A descriptor from os.open, closed when its with block ends."""

    def __init__(self, path, flags):
        self.descriptor = os.open(path, flags)

    def __enter__(self):
        return self.descriptor

    def __exit__(self, *exc_info):
        os.close(self.descriptor)
        return False


def _product_vm_uuid(value):
    if isinstance(value, STRING_TYPES) and re.match(
            r'^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z', value):
        return value.replace('-', '').lower()
    return value


class EfficiencyMode(object):
    """Whether the service reclaims idle VM memory; only its request carries the boolean.

    ENABLED and DISABLED are the only instances, so a value of another mode or a string is refused.
    """
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return 'EfficiencyMode.%s' % self.name


EfficiencyMode.ENABLED = EfficiencyMode('ENABLED')
EfficiencyMode.DISABLED = EfficiencyMode('DISABLED')


class WritebackMode(object):
    """Whether the service writes ZRAM pages back to the backend; only its request carries the boolean.

    ENABLED and DISABLED are the only instances, so a value of another mode or a string is refused.
    """
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return 'WritebackMode.%s' % self.name


WritebackMode.ENABLED = WritebackMode('ENABLED')
WritebackMode.DISABLED = WritebackMode('DISABLED')


class Converging(Exception):
    """A multi-step change is in progress; the caller resends the request."""
    def __init__(self, reason, retry_after=5):
        Exception.__init__(self, reason)
        self.reason = reason
        self.retry_after = retry_after


class Rejected(Exception):
    """The host refused the change; its current state is kept."""
    def __init__(self, reason, details=None):
        Exception.__init__(self, reason)
        self.reason = reason
        self.details = details


class MemoryOptimizationPlugin(kvmagent.KvmAgent):
    STATE_PATH = '/memory/optimization/state'
    APPLY_PATH = '/memory/optimization/apply'
    MIGRATION_HOLD_PATH = '/memory/optimization/migration-hold'
    VM_EFFICIENCY_PATH = '/memory/optimization/vm-efficiency'
    ACCOUNTING_PATH = '/memory/optimization/accounting'
    WRITEBACK_BACKENDS_PATH = '/memory/optimization/writeback-backends'
    SWAP_DISKS_PATH = '/memory/optimization/swap-disks'

    DEFAULT_SOCKET = '/run/zram-efficiency-admission/control.sock'
    DEFAULT_MONITOR_SOCKET = '/run/zram-efficiency-admission/monitor.sock'
    DEFAULT_REQUEST_BYTES = 1 * 1024 * 1024
    DEFAULT_RESPONSE_BYTES = 16 * 1024 * 1024
    DEFAULT_COMMUNICATION_SECONDS = 30
    KSM_UNIT = 'ksm.service'
    KSM_TUNED_UNIT = 'ksmtuned.service'
    NATIVE_KSM_FILES = ('/usr/sbin/ksmtuned', '/usr/libexec/ksmctl',
                        '/usr/lib/systemd/system/ksm.service',
                        '/usr/lib/systemd/system/ksmtuned.service')
    # The persistent identifiers of the disk serving as the writeback backend.
    BACKEND_IDENTITY = 'backend-identity'
    # The disk-swap backend's swap disk this Agent prepared.
    SWAP_DISK_RECORD = 'swap-disk'
    KSM_PAGES_TO_SCAN = 2000
    KSM_SLEEP_MILLIS = 20
    MANAGED_ZRAM_UNIT = 'zram-memory.service'
    MANAGED_HOT_MEMORY_UNIT = 'zstack-hotmem.service'
    HOT_MEMORY_CONFIG = '/etc/zram-memory/hotmem.json'
    # ZRAM is the Host's swap; at swappiness 0 (some distributions' default) reclaim moves no VM memory.
    SWAPPINESS_PATH = '/proc/sys/vm/swappiness'
    SYS_BLOCK_PATH = '/sys/block'
    PROC_SWAPS_PATH = '/proc/swaps'
    SWAPPINESS_CONF = '/etc/sysctl.d/99-zstack-zram.conf'
    ZRAM_SWAPPINESS = 60
    KSM_CONF = '/etc/ksmtuned.conf'
    KSM_LOCK = '/run/zstack/memory-optimization/ksm.writer.lock'
    KSM_TUNED_RESTART = 'ksmtuned.restart-pending'
    OPERATION_DIR = '/var/lib/zstack/memory-optimization/operations'
    # Shared with the RPM installer, which must not upgrade the service mid-change.
    HOST_LOCK = '.host-control.flock'
    ZRAM_CONFIG = '/etc/zram-memory/config.json'
    ZRAM_CONFIG_TEMPLATE = '/usr/share/zstack-zram/config.json'
    DRAINED = 'WITHDRAWN_SWAP_INACTIVE_POOL_PRESERVED'
    ACTIVATION_WAIT_REASONS = ('MAINTENANCE_ACTIVATION_NATIVE_NOT_READY', 'MAINTENANCE_ACTIVATION_RUNTIME_NOT_QUIESCENT')
    # The service's DefaultCapacity(); a numeric 50 equals 50.0 in the comparison.
    SERVICE_DEFAULT_CAPACITY = {'logical_capacity': {'percent_of_host': 50},
                                'physical_memory_limit': {'percent_of_logical': 100}}
    # The service's earlier default RAM limit: a pool created with it keeps it until a capacity is set.
    EARLIER_DEFAULT_RAM_LIMIT = {'percent_of_logical': 50}
    PROGRESS_RETRY_SECONDS = 5
    WAIT_RETRY_SECONDS = 30

    def __init__(self, service_call=None):
        super(MemoryOptimizationPlugin, self).__init__()
        self.service_call = service_call or self._call_local_service
        self.config = None
        self.host_uuid = None
        self.socket_path = self.DEFAULT_SOCKET
        self.monitor_socket_path = self.DEFAULT_MONITOR_SOCKET
        self.request_bytes = self.DEFAULT_REQUEST_BYTES
        self.response_bytes = self.DEFAULT_RESPONSE_BYTES
        self.communication_seconds = self.DEFAULT_COMMUNICATION_SECONDS
        self.operation_dir = self.OPERATION_DIR
        self.service_binary = '/usr/local/libexec/zram-efficiency'
        self.zram_config_path = self.ZRAM_CONFIG
        self.zram_config_template_path = self.ZRAM_CONFIG_TEMPLATE
        self._swap_direct_type_cache = None
        self._swap_direct_capability_cache = None
        self._swap_direct_libvirt_cache = None
        self._swap_direct_unproven_cache = None
        self._swap_direct_digest_cache = {}

    def configure(self, config):
        # KvmRESTService shares this dict with HostPlugin, whose connect
        # handshake fills HOST_UUID later. Preserve even an empty dict.
        if config is None:
            config = {}
        self.config = config
        self.host_uuid = config.get('hostUuid', self.host_uuid)
        self.socket_path = config.get('socketPath', self.socket_path)
        self.monitor_socket_path = config.get(
            'monitorSocketPath', os.path.join(os.path.dirname(self.socket_path), 'monitor.sock'))
        for name, attribute in (('requestBytes', 'request_bytes'),
                                ('responseBytes', 'response_bytes'),
                                ('communicationSeconds', 'communication_seconds')):
            value = config.get(name, getattr(self, attribute))
            integer_budget = name != 'communicationSeconds'
            valid_type = isinstance(value, int) if integer_budget else isinstance(value, (int, float))
            if isinstance(value, bool) or not valid_type or value <= 0:
                raise ValueError('invalid memory service %s' % name)
            setattr(self, attribute, value)
        self.operation_dir = config.get('operationDir', self.operation_dir)
        self.service_binary = config.get('serviceBinary', self.service_binary)
        self.zram_config_path = config.get('zramConfig', self.zram_config_path)

    def start(self):
        self._retire_legacy_records()
        self._restore_ksm_tuning("agent-startup")
        try:
            with self._host_lock():
                self._swap_disk_manager(self._load_host_uuid()).restore()
        except Exception as exc:
            logger.warning('Cannot restore managed swap disk at Agent startup: %s', exc)
        # The daemon stops through CherryPy's SIGTERM handler, not KvmRESTService.stop().
        # Restore before the HTTP server waits for its worker threads to drain.
        cherrypy.engine.subscribe('stop', self.stop, priority=0)
        server = kvmagent.get_http_server()
        for path, handler in (
                (self.STATE_PATH, self.state),
                (self.APPLY_PATH, self.apply_request),
                (self.MIGRATION_HOLD_PATH, self.migration_hold),
                (self.VM_EFFICIENCY_PATH, self.vm_efficiency),
                (self.ACCOUNTING_PATH, self.accounting),
                (self.WRITEBACK_BACKENDS_PATH, self.writeback_backends),
                (self.SWAP_DISKS_PATH, self.swap_disks)):
            server.register_async_uri(path, handler)

    def stop(self):
        self._restore_ksm_tuning('agent-stop')

    def _restore_ksm_tuning(self, reason):
        if not self._service_available():
            return  # The service restores its durable record on its next start.
        try:
            with self._host_lock():
                self._service('ksm-recovery', {'action': 'restore-ksm-recovery', 'reason': reason})
        except Exception as exc:
            logger.warning('KSM temporary tuning recovery failed during %s; record retained: %s', reason, exc)

    def _retire_legacy_records(self):
        """Move an earlier Agent's operation journal aside; nothing reads it now."""
        legacy = [name for name in self._listdir(self.operation_dir)
                  if name not in ('applied-generation', 'accepted-generation', self.BACKEND_IDENTITY,
                                  self.SWAP_DISK_RECORD, self.HOST_LOCK, 'executors')]
        if not legacy:
            return
        target = '%s-legacy-%d' % (self.operation_dir, int(time.time()))
        try:
            os.makedirs(target, 0o700)
            for name in legacy:
                shutil.move(os.path.join(self.operation_dir, name), os.path.join(target, name))
        except (IOError, OSError) as exc:
            # Unread history must not keep the Agent from starting.
            logger.warn('unable to move legacy memory optimisation records to %s: %s' % (target, exc))
            return
        logger.info('moved %d legacy memory optimisation records to %s' % (len(legacy), target))

    @staticmethod
    def _listdir(path):
        try:
            return os.listdir(path)
        except (IOError, OSError):
            return []

    # ------------------------------------------------------------------ util

    @staticmethod
    def _request_body(req):
        body = req.get(http.REQUEST_BODY, '{}')
        command = jsonobject.loads(body)
        # jsonobject objects expose attributes, while the local service
        # accepts normal JSON objects.
        return json.loads(jsonobject.dumps(command))

    def _reply(self, payload):
        return jsonobject.dumps(payload)

    def _load_host_uuid(self):
        # Do not cache: a later /host/connect may refresh the identity.
        if self.config is not None and kvmagent.HOST_UUID in self.config:
            return self.config[kvmagent.HOST_UUID]
        return self.host_uuid

    def _check_host(self, command):
        if not isinstance(command, dict):
            raise Rejected('INVALID_REQUEST')
        host_uuid = self._load_host_uuid()
        if not host_uuid or command.get('hostUuid') != host_uuid:
            raise Rejected('HOST_IDENTITY_UNKNOWN')
        return host_uuid

    @staticmethod
    def _current_boot_id():
        try:
            with open('/proc/sys/kernel/random/boot_id', 'r') as stream:
                return stream.read().strip()
        except (IOError, OSError):
            return None

    @staticmethod
    def _valid_identifier(value):
        return isinstance(value, STRING_TYPES) and re.match(r'^[A-Za-z0-9_.:-]{1,128}\Z', value) is not None

    def _lock_wait(self, command):
        """Wait for the host lock at most half the caller's budget, so a busy Host answers in progress in time."""
        budget = (command.get('communication') or {}).get('communicationSeconds') if isinstance(command, dict) else None
        if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
            budget = self.communication_seconds
        return budget / 2.0

    @contextmanager
    def _host_lock(self, wait_seconds=None):
        """Serialize host changes between concurrent requests to this Agent."""
        if not os.path.isdir(self.operation_dir):
            os.makedirs(self.operation_dir, 0o700)
        deadline = linux.monotime() + (self.communication_seconds if wait_seconds is None else wait_seconds)
        with open(os.path.join(self.operation_dir, self.HOST_LOCK), 'a') as lock:
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (IOError, OSError) as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES):
                        raise
                    if linux.monotime() >= deadline:
                        raise Converging('HOST_OPERATION_IN_PROGRESS')
                    time.sleep(0.1)
            # Closing the lock file when the with block ends releases the lock.
            yield

    @staticmethod
    def _atomic_write(path, data, mode=0o600):
        directory = os.path.dirname(path)
        if not os.path.isdir(directory):
            os.makedirs(directory, 0o700)
        fd, temporary = tempfile.mkstemp(prefix='.memopt-', dir=directory)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.rename(temporary, path)
            with _Descriptor(directory, os.O_RDONLY) as directory_fd:
                os.fsync(directory_fd)
        except Exception:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise

    def _applied_generation(self, record='applied-generation'):
        try:
            with open(os.path.join(self.operation_dir, record), 'r') as stream:
                value = stream.read().strip()
            return int(value) if re.match(r'^[0-9]{1,19}\Z', value) else None
        except (IOError, OSError):
            return None

    def _record_applied_generation(self, generation, record='applied-generation'):
        self._atomic_write(os.path.join(self.operation_dir, record),
                           ('%d\n' % generation).encode('utf-8'))

    @staticmethod
    def _bounded_command_output(command, timeout_seconds):
        """Run a small local command with a Python 2-compatible poll deadline."""
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        deadline = linux.monotime() + timeout_seconds
        while process.poll() is None:
            remaining = deadline - linux.monotime()
            if remaining <= 0:
                # This terminates only the client process (for example systemctl).
                for terminate in (process.terminate, process.kill):
                    try:
                        terminate()
                    except OSError:
                        pass
                    if process.poll() is not None:
                        break
                process.wait()
                raise RuntimeError('BOUNDED_COMMAND_TIMEOUT')
            time.sleep(min(0.05, remaining))
        output = process.communicate()[0]
        if process.returncode != 0:
            error = subprocess.CalledProcessError(process.returncode, command)
            error.output = output
            raise error
        if not isinstance(output, STRING_TYPES):
            output = output.decode('utf-8', 'replace')
        return output

    def _unit_properties(self, unit, *names):
        try:
            output = self._bounded_command_output(
                ['systemctl', 'show', unit] + ['--property=%s' % name for name in names], 10)
        except (IOError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            # The caller reports the unit as unknown; the cause is only here.
            logger.error('Host[%s] systemctl show %s failed: %s\n%s'
                         % (self._load_host_uuid(), unit, exc, traceback.format_exc()))
            return {}
        return dict(line.split('=', 1) for line in output.splitlines() if '=' in line)

    def _service_unit_state(self):
        """Return active, starting, inactive, failed or unknown for the managed unit."""
        values = self._unit_properties(self.MANAGED_ZRAM_UNIT, 'Id', 'ActiveState', 'SubState')
        if values.get('Id') != self.MANAGED_ZRAM_UNIT:
            return 'unknown'
        active, sub = values.get('ActiveState'), values.get('SubState')
        if active == 'active' and sub in ('running', 'listening'):
            return 'active'
        if active in ('activating', 'reloading'):
            return 'starting'
        if active == 'inactive':
            return 'inactive'
        if active == 'failed':
            return 'failed'
        return 'unknown'

    def _executor_state(self, unit):
        """Return (running|exited|absent|unknown, exit status) for a transient executor."""
        values = self._unit_properties(unit, 'LoadState', 'ActiveState', 'SubState',
                                       'ExecMainCode', 'ExecMainStatus')
        if not values:
            return 'unknown', None
        if values.get('LoadState') == 'not-found':
            return 'absent', None
        active, sub, status = values.get('ActiveState'), values.get('SubState'), values.get('ExecMainStatus')
        if active in ('activating', 'deactivating') or (active == 'active' and sub != 'exited'):
            return 'running', None
        if status and status.isdigit() and (active == 'failed' or sub in ('exited', 'dead')):
            return 'exited', int(status)
        return 'unknown', None

    def _run_executor(self, unit, argument, request=None):
        """Start one service CLI step as a transient unit; its files live under executors/."""
        directory = os.path.join(self.operation_dir, 'executors')
        paths = dict((kind, os.path.join(directory, '%s.%s' % (unit, kind)))
                     for kind in ('request', 'receipt', 'stderr'))
        command = ['systemd-run', '--unit=%s' % unit, '--no-block',
                   '--property=UMask=0077', '--property=RemainAfterExit=yes',
                   '--property=TimeoutStartSec=infinity',
                   '--property=StandardOutput=file:%s' % paths['receipt'],
                   '--property=StandardError=file:%s' % paths['stderr']]
        if request is not None:
            self._atomic_write(paths['request'], json.dumps(request, sort_keys=True).encode('utf-8'))
            command.append('--property=StandardInput=file:%s' % paths['request'])
        elif not os.path.isdir(directory):
            os.makedirs(directory, 0o700)
        command += [self.service_binary, '--config', self.zram_config_path, argument]
        subprocess.check_call(command)
        return paths

    def _retire_failed_executor(self, unit, default):
        """Read a failed step's coded error, then clear its unit so a resend runs the step again."""
        error = self._executor_error(unit, default)
        try:
            self._bounded_command_output(['systemctl', 'reset-failed', unit], 30)
        except (IOError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            logger.warn('unable to clear the failed memory executor %s: %s' % (unit, exc))
        return error

    def _executor_error(self, unit, default):
        """Read the service CLI's coded error from its stderr record."""
        path = os.path.join(self.operation_dir, 'executors', '%s.stderr' % unit)
        try:
            with open(path, 'r') as stream:
                value = json.load(stream)
            raw = value.get('error') if isinstance(value, dict) else None
            code = raw.split(': ', 1)[0] if isinstance(raw, STRING_TYPES) else None
            if code and re.match(r'^[A-Z][A-Z0-9_]{2,127}\Z', code):
                return code
        except (IOError, OSError, ValueError, TypeError):
            pass
        return default

    # ------------------------------------------------------------- handlers

    @kvmagent.replyerror
    def state(self, req):
        command = self._request_body(req)
        try:
            host_uuid = self._check_host(command)
        except Rejected as exc:
            return self._reply({'success': False, 'status': 'Failed', 'reasonCode': exc.reason, 'state': {}})
        # VM configuration reads must not discover/account every VM and pool.
        single_vm = command.get('vmMemoryState') is True or command.get('vmIdentity') is True
        state = {} if single_vm else self._observe()
        if command.get('vmIdentity') is True:
            # A binding needs this VM's current instance only.
            vm_uuid = command.get('resourceUuid')
            try:
                if not self._valid_identifier(vm_uuid):
                    raise Rejected('VM_IDENTITY_REQUIRED')
                fresh = self._service('vm-identities', {'vm_uuids': [vm_uuid]})
                identity = next((value for key, value in (fresh.get('identities') or {}).items()
                                 if _product_vm_uuid(key) == vm_uuid), {})
                if identity.get('instance_generation'):
                    state['vms'] = {vm_uuid: {'instanceGeneration': identity['instance_generation']}}
            except Exception as exc:
                logger.warning('VM[%s] identity is unknown: %s', vm_uuid, exc)
        elif command.get('vmMemoryState') is True and not self._service_available():
            # No memory optimization service on this Host (another OS or architecture):
            # page sharing is set when the VM starts, as before.
            state['vmMemoryState'] = {'supported': False, 'reasonCode': 'KSM_RUNTIME_UNSUPPORTED_NEXT_START'}
        elif command.get('vmMemoryState') is True:
            vm_uuid = command.get('resourceUuid')
            try:
                if not self._valid_identifier(vm_uuid):
                    raise Rejected('VM_IDENTITY_REQUIRED')
                policy = self._service('vm-policy-state', resource=vm_uuid)
                previous = policy.get('identity') or {}
                old = previous.get('instance_generation')
                if not old or _product_vm_uuid(previous.get('uuid')) != vm_uuid:
                    raise RuntimeError('VM_IDENTITY_UNKNOWN')
                try:
                    proof = self._vm_ksm_backend(vm_uuid)
                except Rejected as exc:
                    if exc.reason != 'KSM_RUNTIME_UNSUPPORTED_NEXT_START':
                        raise
                    proof = None
                fresh = self._service('vm-identities', {'vm_uuids': [vm_uuid]})
                identity = next((value for key, value in (fresh.get('identities') or {}).items()
                                 if _product_vm_uuid(key) == vm_uuid), {})
                if identity.get('instance_generation') != old or (proof is not None and
                        (identity.get('pid') != proof['pid'] or str(identity.get('start_time')) != proof['startTime'])):
                    raise RuntimeError('INSTANCE_GENERATION_CONFLICT')
                # The policy GET may fall back to a sampled identity. Only the
                # live identity lookup above can confirm its binding evidence,
                # including when QEMU lacks the online merge capability.
                state['vms'] = {vm_uuid: {'instanceGeneration': old,
                                         'binding_generation': policy.get('binding_generation'),
                                         'binding_mode': policy.get('binding_mode')}}
                state['vmMemoryState'] = dict(proof, supported=True, instanceGeneration=old) if proof is not None else {
                    'supported': False, 'reasonCode': 'KSM_RUNTIME_UNSUPPORTED_NEXT_START'}
            except Exception as exc:
                state.pop('vms', None)  # Never confirm a binding for a replaced/unknown process.
                state['vmMemoryState'] = {'reasonCode': 'VM_MEMORY_STATE_UNKNOWN', 'reason': str(exc)}
        if command.get('swapDirectResult') is True and state.get('inventoryComplete') \
                and command.get('resourceUuid') in (state.get('vms') or {}):
            from zstacklib.utils import qmp
            result = qmp.execute_qmp_command(command['resourceUuid'], 'query-migrate', raise_exception=False,
                                             command_timeout=self.QMP_READ_TIMEOUT)
            state['swapDirectResult'] = result.get('x-swap-direct') if isinstance(result, dict) else None
        if command.get('swapDirectPreflight') is True:
            try:
                with self._host_lock(self._lock_wait(command)):
                    state['swapDirect'] = self._swap_direct_preflight(command, state)
            except Exception as exc:
                state['swapDirect'] = {'supported': False, 'reasonCode': getattr(exc, 'reason', 'SWAP_DIRECT_PREFLIGHT_FAILED'),
                                       'reason': str(exc)}
        return self._reply({'success': True, 'status': 'Succeeded', 'hostUuid': host_uuid, 'state': state})

    # Pages out one private page and prints the swap type its pagemap entry shows.
    SWAP_TYPE_PROBE = (
        "import ctypes, mmap, struct, time\n"
        "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "page = mmap.mmap(-1, 4096, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)\n"
        "page.write(b'memtier-probe' * 100)\n"
        "address = ctypes.addressof(ctypes.c_char.from_buffer(page))\n"
        "result = 'NOT_SWAPPED'\n"
        "for _ in range(50):\n"
        "    if libc.madvise(ctypes.c_void_p(address), ctypes.c_size_t(4096), 21) != 0:\n"
        "        result = 'MADVISE_FAILED'\n"
        "        break\n"
        "    with open('/proc/self/pagemap', 'rb') as stream:\n"
        "        stream.seek(address // 4096 * 8)\n"
        "        entry = struct.unpack('Q', stream.read(8))[0]\n"
        "    if entry & (1 << 62):\n"
        "        result = str(entry & 0x1f)\n"
        "        break\n"
        "    time.sleep(0.05)\n"
        "print(result)\n")

    @classmethod
    def _probe_swap_type(cls):
        """Prototype lab.py probe: page out one private 4KiB page and read its swap type.

        It runs in a child moved to the root cgroup: the agent itself may be kept out of
        swap (MemorySwapMax=0 protects management processes), and then its own page could
        never be paged out.
        """
        try:
            output = cls._bounded_command_output(
                ['/bin/sh', '-c', 'echo $$ > /sys/fs/cgroup/cgroup.procs 2>/dev/null; exec "$0" -c "$1"',
                 sys.executable, cls.SWAP_TYPE_PROBE], 10).strip()
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            raise Rejected('SWAP_DIRECT_PROBE_NOT_SWAPPED')
        if output == 'MADVISE_FAILED':
            raise Rejected('SWAP_DIRECT_PROBE_MADVISE_FAILED')
        if not re.match(r'^[0-9]+\Z', output):
            raise Rejected('SWAP_DIRECT_PROBE_NOT_SWAPPED')
        return int(output)

    def _swap_direct_backing_pages(self, pid, memory_bytes, device, rdev, swap_type, proc='/proc'):
        """Conservative preparation-only estimate; never faults guest memory in.

        This prototype's GET returns EAGAIN for a written-back object before
        issuing backend IO. Only unchanged swapped PTEs in the unique anonymous
        guest-size mapping count. Unsupported layouts/identity changes yield 0.
        """
        root = os.path.join(proc, str(pid))
        try:
            with open(os.path.join(root, 'stat')) as stream:
                identity = stream.read().rsplit(')', 1)[1].split()[19]
            with open(os.path.join(root, 'maps')) as stream:
                maps = stream.read()
            ranges = []
            for line in maps.splitlines():
                fields = line.split()
                start, end = [int(value, 16) for value in fields[0].split('-')]
                if len(fields) == 5 and fields[1] == 'rw-p' and fields[4] == '0' and end - start == memory_bytes:
                    ranges.append((start, end))
            if len(ranges) != 1:
                return 0, 'guest_mapping_unconfirmed'
            start, end = ranges[0]
            count, scanned = 0, 0
            deadline = time.time() + 20
            scratch = ctypes.create_string_buffer(4096)
            with _Descriptor(device, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC) as fd, \
                    open(os.path.join(root, 'pagemap'), 'rb', 0) as pagemap:
                if os.fstat(fd).st_rdev != rdev:
                    return 0, 'device_changed'
                address = start
                while address < end and time.time() < deadline:
                    pages = min(8192, (end - address) // 4096)
                    pagemap.seek(address // 4096 * 8)
                    raw = pagemap.read(pages * 8)
                    entries = struct.unpack('=%dQ' % pages, raw)
                    swapped = [(i, entry) for i, entry in enumerate(entries)
                               if entry & (1 << 62) and entry & 31 == swap_type]
                    for offset in range(0, len(swapped), 512):
                        group = swapped[offset:offset + 512]
                        objs = ctypes.create_string_buffer(40 * len(group))
                        for i, (_, entry) in enumerate(group):
                            struct.pack_into('=QQQIIiI', objs, i * 40, (entry >> 5) & ((1 << 50) - 1),
                                             ctypes.addressof(scratch), 0, 4096, 0, 0, 0)
                        batch = bytearray(struct.pack('=QII32s', ctypes.addressof(objs), len(group), 0, b''))
                        fcntl.ioctl(fd, 0xc0305aa0, batch, True)
                        done = struct.unpack('=QII32s', batch)[2]
                        pagemap.seek(address // 4096 * 8)
                        current = struct.unpack('=%dQ' % pages, pagemap.read(pages * 8))
                        for i, (index, entry) in enumerate(group[:done]):
                            result = struct.unpack_from('=QQQIIiI', objs, i * 40)[5]
                            if result == -errno.EAGAIN and current[index] == entry:
                                count += 1
                    address += pages * 4096
                    scanned += pages
            with open(os.path.join(root, 'stat')) as stream:
                if stream.read().rsplit(')', 1)[1].split()[19] != identity:
                    return 0, 'process_changed'
            with open(os.path.join(root, 'maps')) as stream:
                current_maps = stream.read()
            # Other QEMU mappings may grow; the admitted guest range must remain.
            expected = next(line for line in maps.splitlines() if line.startswith('%x-%x ' % (start, end)))
            if expected not in current_maps.splitlines():
                return 0, 'guest_mapping_changed'
            return count, 'native_get_pagemap' if address == end else 'native_get_pagemap_partial'
        except (IOError, OSError, ValueError, IndexError, struct.error, StopIteration):
            return 0, 'estimate_unavailable'

    @staticmethod
    def _swap_direct_process_generation(pid, emulator=None):
        if not pid or int(pid) <= 0:
            raise Rejected('SWAP_DIRECT_PROCESS_IDENTITY_UNKNOWN')
        with open('/proc/%s/stat' % pid) as stream:
            generation = (int(pid), stream.read().rsplit(')', 1)[1].split()[19])
        if emulator:
            for path in ('/proc/%s/exe' % pid, emulator):
                value = os.stat(path)
                generation += ((value.st_dev, value.st_ino, value.st_size, value.st_mtime, value.st_ctime),)
        return generation

    @staticmethod
    def _swap_direct_kernel_abi(device, device_stat):
        # GET/PUT with nr=0 proves the ABI without reading or writing any pages.
        batch = bytearray(struct.pack('=QII32s', 0, 0, 0, b''))
        with _Descriptor(device, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC) as fd:
            if os.fstat(fd).st_rdev != device_stat.st_rdev:
                raise Rejected('SWAP_DIRECT_DEVICE_CHANGED')
            fcntl.ioctl(fd, 0xc0305aa0, batch, True)
            fcntl.ioctl(fd, 0xc0305aa1, batch, True)

    # Seconds a read-only monitor query may take. A VM whose monitor is busy (it is being
    # migrated, say) or stuck is skipped, not waited for.
    QMP_READ_TIMEOUT = 10

    def _file_sha256(self, path):
        """The digest of an executable, computed once for each file identity."""
        value = os.stat(path)
        key = (value.st_dev, value.st_ino, value.st_size, value.st_mtime, value.st_ctime)
        cached = self._swap_direct_digest_cache.get(key)
        if cached is None:
            digest = hashlib.sha256()
            with open(path, 'rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            if len(self._swap_direct_digest_cache) >= 16:
                self._swap_direct_digest_cache.clear()
            cached = self._swap_direct_digest_cache[key] = digest.hexdigest()
        return cached

    # A pool holding less than this tells too little about how well guest memory compresses.
    SWAP_DIRECT_POOL_RATIO_MIN_BYTES = 64 << 20

    @classmethod
    def _swap_direct_cold_pool_bytes(cls, cold_bytes, mm_stat):
        """Pool memory the destination needs for these cold pages: they arrive compressed, so
        this pool's own ratio of memory used to data stored, plus a quarter; never more than
        the pages themselves."""
        original, used = mm_stat[0], mm_stat[2]
        if original < cls.SWAP_DIRECT_POOL_RATIO_MIN_BYTES:
            return cold_bytes
        return min(cold_bytes, (cold_bytes * used * 5 + original * 4 - 1) // (original * 4))

    def _swap_direct_qemu(self, conn, vm_uuid=None):
        from zstacklib.utils import qmp
        from xml.etree import ElementTree

        digest = self._file_sha256
        # Callers may hold the Host lock: unresponsive monitors must not keep it for long.
        deadline = linux.monotime() + 3 * self.QMP_READ_TIMEOUT
        # A QEMU that did not answer (busy with a migration, say) proves nothing either way.
        unanswered = False
        for domain in conn.listAllDomains(0):
            name = _product_vm_uuid(domain.UUIDString())
            if not domain.isActive() or (vm_uuid and name != vm_uuid):
                continue
            if linux.monotime() > deadline:
                unanswered = True
                break
            pid = linux.get_vm_pid(name)
            if not pid:
                continue
            emulator = ElementTree.fromstring(domain.XMLDesc(0)).findtext('devices/emulator')
            if not emulator:
                continue
            generation = self._swap_direct_process_generation(pid, emulator)
            actual_hash = digest('/proc/%s/exe' % pid)
            if actual_hash != digest(emulator):
                continue
            parameters = qmp.execute_qmp_command(name, 'query-migrate-parameters', raise_exception=False,
                                                 command_timeout=self.QMP_READ_TIMEOUT)
            caps = qmp.execute_qmp_command(name, 'query-migrate-capabilities', raise_exception=False,
                                           command_timeout=self.QMP_READ_TIMEOUT) if isinstance(parameters, dict) else None
            if not isinstance(parameters, dict) or not isinstance(caps, list):
                unanswered = True
                continue
            if 'x-swap-direct-type' not in parameters \
                    or 'x-swap-direct-zobj' not in parameters \
                    or not any(isinstance(c, dict) and c.get('capability') == 'x-swap-direct' for c in (caps or [])):
                continue
            if generation != self._swap_direct_process_generation(pid, emulator):
                raise Rejected('SWAP_DIRECT_QEMU_IDENTITY_CHANGED')
            return ({'qemuSha256': actual_hash, 'probeVmUuid': name,
                     '_pid': pid, '_emulator': emulator, '_generation': generation}, domain)
        # Only a QEMU that answered without the protocol is worth remembering.
        raise Rejected('SWAP_DIRECT_RUNNING_QEMU_BUSY' if unanswered else 'SWAP_DIRECT_RUNNING_QEMU_PROTOCOL_UNCONFIRMED')

    def _swap_direct_running_qemus(self, conn):
        """The running QEMU processes and their executables: while none has changed,
        asking them again proves nothing new."""
        from xml.etree import ElementTree
        found = []
        for domain in conn.listAllDomains(0):
            if not domain.isActive():
                continue
            pid = linux.get_vm_pid(_product_vm_uuid(domain.UUIDString()))
            try:
                emulator = ElementTree.fromstring(domain.XMLDesc(0)).findtext('devices/emulator')
                if pid and emulator:
                    found.append(self._swap_direct_process_generation(pid, emulator))
            except (IOError, OSError, ValueError, IndexError, Rejected):
                continue
        return tuple(sorted(found))

    @staticmethod
    def _swap_direct_guest_memory(domain):
        """QEMU moves only private anonymous 4 KiB guest memory directly.

        A VM with huge pages, file or memfd memory, or shared memory is refused
        here, so that it migrates the ordinary way instead of failing in QEMU.
        """
        from xml.etree import ElementTree
        root = ElementTree.fromstring(domain.XMLDesc(0))
        backing = root.find('memoryBacking')
        source = backing.find('source') if backing is not None else None
        access = backing.find('access') if backing is not None else None
        if backing is not None and (backing.find('hugepages') is not None
                                    or (source is not None and source.get('type') in ('file', 'memfd'))
                                    or (access is not None and access.get('mode') == 'shared')):
            raise Rejected('SWAP_DIRECT_GUEST_MEMORY_UNSUPPORTED')
        if any(cell.get('memAccess') == 'shared' for cell in root.findall('cpu/numa/cell')) \
                or any(device.get('model') in ('nvdimm', 'virtio-pmem') for device in root.findall('devices/memory')):
            raise Rejected('SWAP_DIRECT_GUEST_MEMORY_UNSUPPORTED')

    def _swap_direct_preflight(self, command, state, estimate_backing=True):
        """Explicit experimental preflight, never part of periodic observation.

        libvirt's cookie and incoming QEMU perform the final peer protocol/FD
        checks before transferring RAM. Here we verify the held native pool and
        a running QEMU with the exact executable the destination will launch.
        """
        import libvirt

        if platform.machine() != 'x86_64' or os.sysconf('SC_PAGE_SIZE') != 4096:
            raise Rejected('SWAP_DIRECT_PAGE_SIZE_UNSUPPORTED')
        status = self._service('status')
        pool = status.get('host_zram') or {}
        generation = pool.get('pool_generation')
        if not generation or generation != command.get('poolGeneration') or not state.get('bootId'):
            raise Rejected('SWAP_DIRECT_POOL_IDENTITY_CHANGED')
        holds = (status.get('lifecycle') or {}).get('migrationHolds') or []
        if not any(h.get('operation_id') == command.get('operationUuid') and h.get('pool_generation') == generation for h in holds):
            raise Rejected('SWAP_DIRECT_MIGRATION_HOLD_MISSING')
        # A cache read by the MN may predate a reboot or pool replacement.
        # Re-evaluate the Host gate against this observation before device access.
        capability = self._swap_direct_capability(state)
        if capability.get('supported') is not True:
            raise Rejected(capability.get('reasonCode') or 'SWAP_DIRECT_HOST_CAPABILITY_UNCONFIRMED')
        device = pool.get('device')
        if not isinstance(device, STRING_TYPES) or not re.match(r'^/dev/zram[0-9]+\Z', device) \
                or self._read_service_config().get('device') != device:
            raise Rejected('SWAP_DIRECT_MANAGED_DEVICE_REQUIRED')
        with open(self.PROC_SWAPS_PATH) as stream:
            swaps = [line.split() for line in stream.readlines()[1:] if line.strip()]
        if len(swaps) != 1 or swaps[0][0] != device:
            raise Rejected('SWAP_DIRECT_EXCLUSIVE_ZRAM_REQUIRED')
        device_stat = os.lstat(device)
        if not stat.S_ISBLK(device_stat.st_mode):
            raise Rejected('SWAP_DIRECT_BLOCK_DEVICE_REQUIRED')
        base = os.path.join(self.SYS_BLOCK_PATH, os.path.basename(device))
        with open(os.path.join(base, 'comp_algorithm')) as stream:
            selected = re.findall(r'\[([A-Za-z0-9_-]{1,31})\]', stream.read())
        if len(selected) != 1:
            raise Rejected('SWAP_DIRECT_COMPRESSOR_UNKNOWN')
        backend = (pool.get('backend') or {}).get('identity') or {}
        with open(os.path.join(base, 'backing_dev')) as stream:
            backing = stream.read().strip()
        # A pool without a writeback disk moves only compressed objects; one with a
        # disk must be the disk the service prepared in this boot.
        if backing == 'none':
            backend = {}
        elif not backend or backend.get('boot_id') != state['bootId']:
            raise Rejected('SWAP_DIRECT_BACKEND_IDENTITY_UNKNOWN')
        source = command.get('swapDirectSource') is True
        if not source:
            # This experimental profile admits the full guest RAM plus enough
            # native pool/backend capacity for every currently swapped page.
            try:
                memory_bytes = int(command['swapDirectMemoryBytes'])
                cold_bytes = int(command['swapDirectColdBytes'])
                # Cold pages arrive compressed: the pool needs about the source's estimate,
                # the whole size when the source gave none.
                cold_pool_bytes = int(command.get('swapDirectColdPoolBytes') or cold_bytes)
                if memory_bytes <= 0 or cold_bytes < 0 or not 0 <= cold_pool_bytes <= cold_bytes:
                    raise ValueError('invalid source sizes')
                swap_free = (int(swaps[0][2]) - int(swaps[0][3])) * 1024
                with open('/proc/meminfo') as stream:
                    mem_available = next(int(line.split()[1]) * 1024 for line in stream if line.startswith('MemAvailable:'))
                with open(os.path.join(base, 'mm_stat')) as stream:
                    mm = [int(value) for value in stream.read().split()]
                writeback_pages = int(command.get('swapDirectWritebackPages') or 0)
                if writeback_pages < 0:
                    raise ValueError('invalid writeback pages')
                if backend:
                    with open(os.path.join(base, 'bd_stat')) as stream:
                        backing_used = int(stream.read().split()[0]) * 4096
                    backing_free = int(backend['capacity_bytes']) - 4096 - backing_used
            except (KeyError, ValueError, IndexError, StopIteration):
                raise Rejected('SWAP_DIRECT_CAPACITY_UNKNOWN')
            if not backend and writeback_pages:
                # Written-back pages go straight to the destination's writeback disk.
                raise Rejected('SWAP_DIRECT_DESTINATION_WRITEBACK_REQUIRED')
            if mem_available < memory_bytes or swap_free < cold_bytes \
                    or (backend and backing_free < cold_bytes) \
                    or (mm[3] > 0 and mm[3] - mm[2] < cold_pool_bytes):
                raise Rejected('SWAP_DIRECT_DESTINATION_CAPACITY_INSUFFICIENT')
        self._swap_direct_kernel_abi(device, device_stat)
        cache_key = (state['bootId'], generation, device_stat.st_rdev, device_stat.st_ino)
        if not self._swap_direct_type_cache or self._swap_direct_type_cache[0] != cache_key:
            self._swap_direct_type_cache = (cache_key, self._probe_swap_type())
        source = command.get('swapDirectSource') is True
        vm_uuid = command.get('resourceUuid')
        if not state.get('inventoryComplete'):
            raise Rejected('SWAP_DIRECT_VM_IDENTITY_UNKNOWN')
        identity = (state.get('vms') or {}).get(vm_uuid) or {}
        if source and (not command.get('expectedInstanceGeneration') or
                       identity.get('instanceGeneration') != command['expectedInstanceGeneration']):
            raise Rejected('SWAP_DIRECT_VM_IDENTITY_CHANGED')
        if not source and vm_uuid in (state.get('vms') or {}):
            raise Rejected('SWAP_DIRECT_DESTINATION_VM_PRESENT')

        with closing(libvirt.openReadOnly('qemu:///system')) as conn:
            libvirt_version = conn.getLibVersion()
            proof, domain = self._swap_direct_qemu(conn, vm_uuid if source else None)
            pid = proof['_pid']
            emulator = proof['_emulator']
            qemu_generation = proof['_generation']
            # Re-read the VM identity after the QEMU probe; the observation may have gone stale.
            fresh = self._service('vm-identities', {'vm_uuids': [vm_uuid]})
            identity = next((value for key, value in (fresh.get('identities') or {}).items()
                             if _product_vm_uuid(key) == vm_uuid), {})
            if source:
                if identity.get('instance_generation') != command.get('expectedInstanceGeneration'):
                    raise Rejected('SWAP_DIRECT_VM_IDENTITY_CHANGED')
                if (int(identity.get('pid') or 0), str(identity.get('start_time'))) != qemu_generation[:2]:
                    raise Rejected('SWAP_DIRECT_VM_IDENTITY_CHANGED')
            elif identity:
                raise Rejected('SWAP_DIRECT_DESTINATION_VM_PRESENT')
            if self._swap_direct_process_generation(pid, emulator) != qemu_generation:
                raise Rejected('SWAP_DIRECT_VM_IDENTITY_CHANGED')
            proof.pop('_pid')
            proof.pop('_emulator')
            proof.pop('_generation')
            if source:
                self._swap_direct_guest_memory(domain)
                with open('/proc/%s/status' % pid) as stream:
                    cold_bytes = next(int(line.split()[1]) * 1024 for line in stream if line.startswith('VmSwap:'))
                memory_bytes = domain.maxMemory() * 1024
                with open(os.path.join(base, 'mm_stat')) as stream:
                    mm = [int(value) for value in stream.read().split()]
                proof.update(memoryBytes=str(memory_bytes), coldBytes=str(cold_bytes),
                             coldPoolBytes=str(self._swap_direct_cold_pool_bytes(cold_bytes, mm)))
                if estimate_backing and not backend:
                    # Nothing can be written back without a writeback disk.
                    proof.update(backingPages='0', backingEstimate='no_backing_device')
                elif estimate_backing:
                    pages, quality = self._swap_direct_backing_pages(pid, memory_bytes, device,
                                                                    device_stat.st_rdev, self._swap_direct_type_cache[1])
                    proof.update(backingPages=str(pages), backingEstimate=quality)
        backend = dict((key, str(value) if isinstance(value, INTEGER_TYPES) and not isinstance(value, bool) else value)
                       for key, value in backend.items())
        return dict(proof, supported=True, protocol=1, hostUuid=self._load_host_uuid(), bootId=state['bootId'],
                    kernelRelease=platform.release(), libvirtVersion=libvirt_version,
                    poolGeneration=generation, instanceGeneration=identity.get('instance_generation'),
                    device=int(os.path.basename(device)[4:]), rdev=str(device_stat.st_rdev),
                    swapType=self._swap_direct_type_cache[1], compressor=selected[0], backendIdentity=backend)

    def prepare_swap_direct(self, vm_uuid, request):
        """Recheck the local prepared identity and use libvirt's typed-parameter path."""
        if not isinstance(request, dict) or not self._valid_identifier(request.get('operationUuid')):
            raise Rejected('SWAP_DIRECT_OPERATION_REQUIRED')
        source = request.get('source') or {}
        destination = request.get('destination') or {}
        if source.get('hostUuid') != self._load_host_uuid():
            raise Rejected('SWAP_DIRECT_SOURCE_HOST_MISMATCH')
        query = {'resourceUuid': vm_uuid, 'operationUuid': request['operationUuid'], 'swapDirectSource': True,
                 'poolGeneration': source.get('poolGeneration'),
                 'expectedInstanceGeneration': source.get('instanceGeneration')}
        with self._host_lock():
            actual = self._swap_direct_preflight(query, self._observe(), estimate_backing=False)
        for key in ('bootId', 'poolGeneration', 'instanceGeneration', 'device', 'rdev', 'swapType',
                    'compressor', 'qemuSha256', 'backendIdentity'):
            if actual.get(key) != source.get(key):
                raise Rejected('SWAP_DIRECT_PREPARED_IDENTITY_CHANGED:%s' % key)
        if destination.get('supported') is not True or source['compressor'] != destination.get('compressor'):
            raise Rejected('SWAP_DIRECT_PEER_NOT_PREPARED')
        params = {'x-swap-direct': True, 'x-swap-direct-compressor': source['compressor']}
        for side, info in (('source', source), ('dest', destination)):
            for field, key, maximum in (('type', 'swapType', 31), ('device', 'device', 65535), ('rdev', 'rdev', (1 << 64) - 1)):
                value = info.get(key)
                if isinstance(value, float) and value.is_integer():
                    value = int(value)
                if isinstance(value, bool) or not re.match(r'^(0|[1-9][0-9]*)\Z', str(value)) or not 0 <= int(value) <= maximum:
                    raise Rejected('SWAP_DIRECT_INVALID_DEVICE_IDENTITY')
                params['x-swap-direct-%s-%s' % (side, field)] = int(value)
        return params

    @kvmagent.replyerror
    def apply_request(self, req):
        return self._reply(self.apply(self._request_body(req)))

    def apply(self, command):
        """Converge the host to the desired configuration; safe to resend."""
        generation = command.get('generation') if isinstance(command, dict) else None
        result = {'generation': generation}
        hot_memory = None
        hot_memory_error = None
        try:
            self._check_host(command)
            if isinstance(generation, bool) or not isinstance(generation, INTEGER_TYPES) or generation < 1:
                raise Rejected('INVALID_GENERATION')
            desired = self._desired(command.get('desired'))
            with self._host_lock(self._lock_wait(command)):
                # A delayed request must not take the Host back to an older configuration,
                # also while a newer one is still converging.
                known = [value for value in (self._applied_generation(), self._applied_generation('accepted-generation'))
                         if value is not None]
                if known and generation < max(known):
                    raise Rejected('STALE_GENERATION')
                self._record_applied_generation(generation, 'accepted-generation')
                try:
                    self._converge(desired, generation)
                finally:
                    # Independent observation must not gate KSM/ZRAM or hide their result.
                    # Keep its outcome in the existing observed-state map.
                    try:
                        self._converge_hot_memory(desired.get('hotMemory') or {})
                        hot_memory = {'success': True, 'status': 'Succeeded'}
                    except Converging as exc:
                        hot_memory_error = exc
                        hot_memory = {'success': True, 'status': 'Converging', 'reasonCode': exc.reason,
                                      'retryAfterSeconds': exc.retry_after}
                    except Rejected as exc:
                        hot_memory_error = exc
                        hot_memory = {'success': False, 'status': 'Failed', 'reasonCode': exc.reason}
                    except Exception as exc:
                        logger.warn('hot-memory apply did not complete: %s' % exc)
                        hot_memory_error = Rejected('HOT_MEMORY_APPLY_FAILED')
                        hot_memory = {'success': False, 'status': 'Failed',
                                      'reasonCode': 'HOT_MEMORY_APPLY_FAILED', 'reason': str(exc)}
                # A service that is still starting or stopping is asked again shortly, as
                # before. One that is not installed or does not start is reported in the
                # state and does not fail the generation: KSM and ZRAM have converged, and
                # a Host without the observer must not be shown as failed for them.
                if isinstance(hot_memory_error, Converging):
                    raise hot_memory_error
                self._record_applied_generation(generation)
            result.update({'success': True, 'status': 'Succeeded'})
        except Converging as exc:
            result.update({'success': True, 'status': 'Converging', 'reasonCode': exc.reason,
                           'retryAfterSeconds': exc.retry_after})
        except (Rejected, memory_swap_disks.Rejected) as exc:
            result.update({'success': False, 'status': 'Failed', 'reasonCode': exc.reason})
            details = getattr(exc, 'details', None)
            if details:
                result['details'] = details
        except Exception as exc:
            logger.warn('memory optimisation apply did not complete: %s' % exc)
            reason = str(exc)
            result.update({'success': False, 'status': 'Failed',
                           'reasonCode': reason if re.match(r'^[A-Z][A-Z0-9_:]+\Z', reason) else 'MEMORY_APPLY_FAILED',
                           'reason': reason})
        result['appliedGeneration'] = self._applied_generation()
        # The latest generation this Host took, applied or only accepted: a STALE_GENERATION reply tells the
        # sender what to number above, also on a Host that recorded no accepted generation.
        taken = [value for value in (self._applied_generation(), self._applied_generation('accepted-generation'))
                 if value is not None]
        result['acceptedGeneration'] = max(taken) if taken else None
        try:
            result['state'] = self._observe()
        except Exception as exc:
            result['state'] = {'reason': str(exc)}
        if hot_memory is not None:
            observed = result['state'].get('hotMemory')
            result['state']['hotMemory'] = dict(observed if isinstance(observed, dict) else {}, **hot_memory)
        return result

    @staticmethod
    def _desired(value):
        if not isinstance(value, dict) or value.get('control') not in ('active', 'paused', 'drained'):
            raise Rejected('INVALID_DESIRED_CONFIGURATION')
        desired = {'control': value['control']}
        if 'reclaim' in value:
            reclaim = value['reclaim']
            if not isinstance(reclaim, dict) or reclaim.get('backend') not in ('zram', 'swap'):
                raise Rejected('INVALID_DESIRED_CONFIGURATION')
            desired['reclaim'] = {'backend': reclaim['backend']}
        for section, fields in (('ksm', ('enabled', 'zeroPagesEnabled')),
                                ('zram', ('enabled', 'logicalCapacityBytes', 'ramLimitBytes')),
                                ('writeback', ('enabled',)),
                                ('hotMemory', ('enabled', 'interval'))):
            given = value.get(section) or {}
            if not isinstance(given, dict):
                raise Rejected('INVALID_DESIRED_CONFIGURATION')
            desired[section] = {}
            for field in fields:
                item = given.get(field)
                if section == 'hotMemory' and field == 'interval':
                    if item is not None and (isinstance(item, bool) or not isinstance(item, INTEGER_TYPES) or
                                             not 300 <= item <= 86400):
                        raise Rejected('INVALID_DESIRED_CONFIGURATION')
                elif field.endswith('Bytes'):
                    if item is not None and (isinstance(item, bool) or not isinstance(item, INTEGER_TYPES) or
                                             item <= 0 or item % 4096):
                        raise Rejected('INVALID_DESIRED_CONFIGURATION')
                elif item is not None and not isinstance(item, bool):
                    raise Rejected('INVALID_DESIRED_CONFIGURATION')
                desired[section][field] = item
        return desired

    @kvmagent.replyerror
    def migration_hold(self, req):
        command = self._request_body(req)
        try:
            self._check_host(command)
            with self._host_lock(self._lock_wait(command)):
                try:
                    request = {'action': command.get('holdAction', 'acquire'),
                               'operation_id': command.get('operationUuid'),
                               'pool_generation': command.get('poolGeneration', '')}
                    # Only a cold-page direct destination asks for a writeback quota. A service
                    # without that field rejects it, so an ordinary hold must not carry it.
                    if request['action'] == 'acquire':
                        pages = int(command.get('writebackPages') or 0)
                        if pages > 0:
                            request['writeback_pages'] = pages
                    result = self._service('migration-hold', request)
                except Rejected as exc:
                    if exc.reason == 'MIGRATION_HOLD_WAITING_FOR_IN_FLIGHT':
                        # A reclaim runs for a few seconds; the hold is taken between two of them.
                        raise Converging(exc.reason, 1)
                    raise
            reply = {'success': True, 'status': 'Succeeded', 'state': result}
        except Converging as exc:
            reply = {'success': True, 'status': 'Converging', 'reasonCode': exc.reason,
                     'retryAfterSeconds': exc.retry_after, 'state': {}}
        except Rejected as exc:
            reply = {'success': False, 'status': 'Failed', 'reasonCode': exc.reason, 'state': {}}
        except Exception as exc:
            reply = {'success': False, 'status': 'Failed', 'reasonCode': 'MIGRATION_HOLD_FAILED',
                     'reason': str(exc), 'state': {}}
        reply['operationUuid'] = command.get('operationUuid') if isinstance(command, dict) else None
        return self._reply(reply)

    @kvmagent.replyerror
    def vm_efficiency(self, req):
        """Bind a VM's service policy to its running instance, or exclude it."""
        command = self._request_body(req)
        reply = {'operationUuid': command.get('operationUuid') if isinstance(command, dict) else None}
        try:
            self._check_host(command)
            if command.get('action') == 'revoke':
                # The VM has left this host; the service binds policy to the
                # instance generation, so nothing remains to undo here.
                reply.update({'success': True, 'status': 'Succeeded', 'state': {'phase': 'REVOKED'}})
                return self._reply(reply)
            vm_uuid = command.get('resourceUuid')
            generation = command.get('expectedInstanceGeneration')
            if not self._valid_identifier(vm_uuid) or not isinstance(generation, STRING_TYPES) or not generation:
                raise Rejected('VM_IDENTITY_REQUIRED')
            if command.get('action') == 'set-ksm':
                result = self._vm_ksm(command)
                reply.update({'success': True, 'status': 'Succeeded', 'state': result})
                return self._reply(reply)
            participation = command.get('participation') or 'allow'
            # Platform allow/inherit is the service's durable auto rule; deny excludes the VM.
            mode = 'deny' if participation == 'deny' else 'auto'
            result = self._service('vm-policy', {'expected_instance_generation': generation,
                                                 'mode': mode, 'cpu_rule': command.get('cpuRule')},
                                   resource=vm_uuid)
            try:
                actual = self._service('vm-policy-state', resource=vm_uuid)
            except Exception:
                # The policy write succeeded; an unavailable immediate readback is unconfirmed.
                reply.update({'success': True, 'status': 'Converging',
                              'reasonCode': 'VM_POLICY_STATE_UNCONFIRMED', 'retryAfterSeconds': 1,
                              'state': {'instance_generation': generation, 'mode': mode}})
                return self._reply(reply)
            if actual.get('instance_generation') != generation or actual.get('mode') != mode:
                raise Rejected('VM_POLICY_READBACK_MISMATCH')
            reply.update({'success': True, 'status': 'Succeeded', 'state': actual})
        except Rejected as exc:
            reply.update({'success': False, 'status': 'Failed', 'reasonCode': exc.reason, 'state': {}})
            if exc.details is not None:
                reply['reason'] = exc.details
        except Exception as exc:
            reply.update({'success': False, 'status': 'Failed', 'reasonCode': 'VM_POLICY_FAILED',
                          'reason': str(exc), 'state': {}})
        return self._reply(reply)

    def _vm_ksm_backend(self, vm_uuid):
        """Discover the running domain's actual RAM backends; never guess an ID."""
        import libvirt
        from zstacklib.utils import qmp
        from xml.etree import ElementTree
        with closing(libvirt.openReadOnly(None)) as conn:
            domain = conn.lookupByUUIDString('%s-%s-%s-%s-%s' %
                                             (vm_uuid[:8], vm_uuid[8:12], vm_uuid[12:16],
                                              vm_uuid[16:20], vm_uuid[20:]))
            if not domain.isActive():
                raise Rejected('VM_NOT_RUNNING')
            xml = ElementTree.fromstring(domain.XMLDesc(0))
            domain_id = domain.ID()
            pid = linux.get_vm_pid(vm_uuid)
            if not pid:
                raise Rejected('VM_IDENTITY_UNKNOWN')
            with open('/proc/%s/stat' % pid) as stream:
                start_time = stream.read().rsplit(')', 1)[1].split()[19]
            memory = qmp.execute_qmp_command(vm_uuid, 'query-memdev', raise_exception=False)
            children = qmp.execute_qmp_command(vm_uuid, 'qom-list', path='/objects', raise_exception=False)
            if not isinstance(memory, list) or not memory or not isinstance(children, list):
                raise Rejected('KSM_RUNTIME_UNSUPPORTED_NEXT_START')
            names = set(item.get('name') for item in children
                        if str(item.get('type', '')).startswith('child<memory-backend-'))
            backends = []
            for item in memory:
                name = item.get('id')
                if not isinstance(name, STRING_TYPES) or not re.match(r'^[A-Za-z0-9_.-]+\Z', name) or name not in names:
                    raise Rejected('KSM_RUNTIME_UNSUPPORTED_NEXT_START')
                path = '/objects/' + name
                properties = qmp.execute_qmp_command(vm_uuid, 'qom-list', path=path, raise_exception=False)
                if not isinstance(properties, list) or not any(p.get('name') == 'merge' and p.get('type') == 'bool'
                                                             for p in properties):
                    raise Rejected('KSM_RUNTIME_UNSUPPORTED_NEXT_START')
                merge = qmp.execute_qmp_command(vm_uuid, 'qom-get', path=path, property='merge')
                if not isinstance(merge, bool):
                    raise Rejected('KSM_RUNTIME_READBACK_UNKNOWN')
                backends.append({'path': path, 'merge': merge})
            with open('/proc/%s/stat' % pid) as stream:
                if stream.read().rsplit(')', 1)[1].split()[19] != start_time or domain.ID() != domain_id:
                    raise Rejected('INSTANCE_GENERATION_CONFLICT')
            return {'pid': int(pid), 'startTime': start_time, 'domainId': domain_id,
                    'liveNoSharePages': xml.find('memoryBacking/nosharepages') is not None, 'backends': backends}

    @staticmethod
    def _mem_available(proc='/proc'):
        with open(os.path.join(proc, 'meminfo')) as stream:
            return next(int(line.split()[1]) * 1024 for line in stream if line.startswith('MemAvailable:'))

    @staticmethod
    def _vm_ksm_headroom(pid, start_time, proc='/proc', count_merged=False):
        """Use a conservative mapping bound before a bounded, non-faulting scan.

        RSS excludes shared zero mappings on supported kernels. The complete
        mergeable VMA size bounds those too, without reading pagemap or flags.
        With count_merged the merged pages are always counted.
        """
        from array import array
        # Python 2 lacks array('Q'); unsigned long is 64-bit on supported Linux hosts.
        if os.sysconf('SC_PAGE_SIZE') != 4096 or array('L').itemsize != 8:
            raise Rejected('KSM_UNMERGE_ESTIMATE_UNSUPPORTED')
        root = os.path.join(proc, str(pid))
        started = linux.monotime()
        with open(os.path.join(root, 'smaps')) as stream:
            ranges, current = [], None
            for line in stream:
                if re.match(r'^[0-9a-f]+-[0-9a-f]+ ', line):
                    current = tuple(int(v, 16) for v in line.split()[0].split('-'))
                elif line.startswith('VmFlags:') and 'mg' in line.split()[1:] and current:
                    if current[1] < 1 << 63:
                        ranges.append(current)
        with open(os.path.join(root, 'stat')) as stream:
            if stream.read().rsplit(')', 1)[1].split()[19] != start_time:
                raise Rejected('INSTANCE_GENERATION_CONFLICT')
        available = MemoryOptimizationPlugin._mem_available(proc)
        upper = sum(end - start for start, end in ranges)
        required = upper * 3 // 2 + 4 * 1024 ** 3
        if available > required and not count_merged:
            # These mechanism-specific counters were not measured on this path.
            return {'ksmBytes': None, 'zeroPageBytes': None, 'unmergeUpperBoundBytes': upper,
                    'availableBytes': available, 'requiredBytes': required}
        budget = min(120, max(20, (upper * 2 + 1024 ** 3 - 1) // 1024 ** 3))
        deadline = started + budget
        total_pages, scanned = upper // 4096, 0
        ksm_pages, zero_pages = 0, 0
        cache = {}
        with open(os.path.join(root, 'pagemap'), 'rb') as pagemap, open(os.path.join(proc, 'kpageflags'), 'rb') as flags:
            for start, end in ranges:
                for begin in range(start // 4096, end // 4096, 8192):
                    if linux.monotime() > deadline:
                        raise Rejected('KSM_UNMERGE_ESTIMATE_TIMEOUT', 'scanned=%d/%d pages (%.2f%%), budget=%ds' %
                                       (scanned, total_pages, scanned * 100.0 / max(1, total_pages), budget))
                    count = min(8192, end // 4096 - begin)
                    pagemap.seek(begin * 8)
                    raw = pagemap.read(count * 8)
                    if len(raw) != count * 8:
                        raise Rejected('KSM_UNMERGE_ESTIMATE_UNAVAILABLE')
                    # Group physical lookups within this block, retaining all aliases.
                    present = sorted(entry & ((1 << 55) - 1) for entry in struct.unpack('=%dQ' % count, raw)
                                     if entry & (1 << 63))
                    for pfn in present:
                        if not pfn:
                            raise Rejected('KSM_UNMERGE_ESTIMATE_UNAVAILABLE')
                        index = pfn // 1024
                        block = cache.get(index)
                        if block is None:
                            if len(cache) >= 256:
                                cache.clear()
                            flags.seek(index * 8192)
                            raw_flags = flags.read(8192)
                            if not raw_flags or len(raw_flags) % 8:
                                raise Rejected('KSM_UNMERGE_ESTIMATE_UNAVAILABLE')
                            block = array('L', raw_flags)
                            cache[index] = block
                        try:
                            value = block[pfn % 1024]
                        except IndexError:
                            raise Rejected('KSM_UNMERGE_ESTIMATE_UNAVAILABLE')
                        if value & (1 << 21):
                            ksm_pages += 1
                        elif value & (1 << 24):
                            zero_pages += 1
                    scanned += count
        if linux.monotime() > deadline:
            raise Rejected('KSM_UNMERGE_ESTIMATE_TIMEOUT', 'scanned=%d/%d pages (%.2f%%), budget=%ds' %
                           (scanned, total_pages, scanned * 100.0 / max(1, total_pages), budget))
        with open(os.path.join(root, 'stat')) as stream:
            if stream.read().rsplit(')', 1)[1].split()[19] != start_time:
                raise Rejected('INSTANCE_GENERATION_CONFLICT')
        available = MemoryOptimizationPlugin._mem_available(proc)
        merged = (ksm_pages + zero_pages) * 4096
        required = merged * 3 // 2 + 4 * 1024 ** 3
        return {'ksmBytes': ksm_pages * 4096, 'zeroPageBytes': zero_pages * 4096,
                'unmergeUpperBoundBytes': merged, 'availableBytes': available, 'requiredBytes': required}

    # Turning page sharing off stops the guest while its merged pages are copied back.
    # Plan for about a second per GiB merged (2.1 s for 2 GiB measured on the supported
    # kernel); actual time varies.

    def _vm_ksm(self, command):
        vm_uuid = command['resourceUuid']
        enabled = command.get('ksmEnabled')
        if not isinstance(enabled, bool):
            raise Rejected('KSM_BOOLEAN_REQUIRED')
        generation = command['expectedInstanceGeneration']

        def identity():
            reply = self._service('vm-identities', {'vm_uuids': [vm_uuid]})
            found = next((v for k, v in (reply.get('identities') or {}).items()
                          if _product_vm_uuid(k) == vm_uuid), {})
            if found.get('instance_generation') != generation or _product_vm_uuid(found.get('uuid')) != vm_uuid:
                raise Rejected('INSTANCE_GENERATION_CONFLICT')
            return found

        # The evidence is read without the Host lock: the unmerge estimate can scan for
        # up to two minutes, and migrations of other VMs must not wait behind it.
        current_identity = identity()
        proof = self._vm_ksm_backend(vm_uuid)
        if current_identity.get('pid') != proof['pid'] or str(current_identity.get('start_time')) != proof['startTime']:
            raise Rejected('INSTANCE_GENERATION_CONFLICT')
        changing = [item for item in proof['backends'] if item['merge'] != enabled]
        if not changing:
            if not enabled:
                active = (self._service('status').get('lifecycle') or {}).get('ksmRecovery') or {}
                if (active.get('phase') == 'Prepared' and _product_vm_uuid(active.get('vm_uuid')) == vm_uuid
                        and active.get('instance_generation') == generation):
                    with self._host_lock(min(15, self._lock_wait(command))):
                        self._reject_ksm_when_stopping()
                        fresh_identity = identity()
                        current = self._vm_ksm_backend(vm_uuid)
                        if (fresh_identity.get('pid') != current_identity.get('pid')
                                or str(fresh_identity.get('start_time')) != str(current_identity.get('start_time'))
                                or any(current.get(key) != proof.get(key)
                                       for key in ('pid', 'startTime', 'domainId'))
                                or any(item['merge'] is not False for item in current['backends'])):
                            raise Rejected('INSTANCE_GENERATION_CONFLICT')
                        active = (self._service('status').get('lifecycle') or {}).get('ksmRecovery') or {}
                        if (active.get('phase') == 'Prepared' and _product_vm_uuid(active.get('vm_uuid')) == vm_uuid
                                and active.get('instance_generation') == generation):
                            recovery_operation = active.get('operation_id')
                            if not self._valid_identifier(recovery_operation):
                                raise Rejected('KSM_RECOVERY_HOST_BUSY')
                            self._service('ksm-recovery', {
                                'action': 'activate-ksm-recovery',
                                'operation_id': recovery_operation,
                                'vm_uuid': active['vm_uuid'],
                                'instance_generation': active['instance_generation'],
                            })
                        proof = current
            return dict(proof, applied=True)
        operation = command.get('operationUuid')
        if not self._valid_identifier(operation):
            raise Rejected('KSM_OPERATION_REQUIRED')
        if not enabled:
            headroom = self._vm_ksm_headroom(proof['pid'], proof['startTime'])
            # The bounded mapping upper bound is sufficient for the memory safety check.
            proof['headroom'] = headroom
            if headroom['availableBytes'] <= headroom['requiredBytes']:
                raise Rejected('KSM_UNMERGE_INSUFFICIENT_MEMORY: available=%d required>%d' %
                               (headroom['availableBytes'], headroom['requiredBytes']))
        with self._host_lock(min(15, self._lock_wait(command))):
            return self._vm_ksm_apply(command, enabled, identity, current_identity, proof, changing)

    @staticmethod
    def _reject_ksm_when_stopping():
        states = cherrypy.engine.states
        if cherrypy.engine.state in (states.STOPPING, states.STOPPED, states.EXITING):
            raise Rejected('AGENT_STOPPING')

    def _vm_ksm_apply(self, command, enabled, identity, current_identity, proof, changing):
        """The short step under the Host lock: recheck, fence the recovery, change QEMU."""
        from zstacklib.utils import qmp
        self._reject_ksm_when_stopping()
        vm_uuid, generation, operation = command['resourceUuid'], command['expectedInstanceGeneration'], command['operationUuid']
        active = (self._service('status').get('lifecycle') or {}).get('ksmRecovery') or {}
        pending = active and active.get('phase') not in ('Restored', 'Invalidated')
        if pending and (_product_vm_uuid(active.get('vm_uuid')) != vm_uuid
                        or active.get('instance_generation') != generation):
            # Refused before the setting is saved: another VM owns this Host's recovery.
            raise Rejected('KSM_RECOVERY_HOST_BUSY')
        if not enabled:
            # Memory may have been taken while the estimate ran.
            available = self._mem_available()
            if available <= proof['headroom']['requiredBytes']:
                raise Rejected('KSM_UNMERGE_INSUFFICIENT_MEMORY: available=%d required>%d' %
                               (available, proof['headroom']['requiredBytes']))
        if pending:
            self._service('ksm-recovery', {'action': 'restore-ksm-recovery',
                                          'operation_id': active['operation_id'], 'reason': 'cancelled'})
        recovery = {'operation_id': operation, 'vm_uuid': current_identity['uuid'], 'instance_generation': generation}
        prepared = False
        changed_backends = []
        try:
            # Fence the whole two-minute recovery window before changing QEMU.
            if not enabled:
                self._service('ksm-recovery', dict(recovery, action='prepare-ksm-recovery'))
                prepared = True
            identity()
            check = self._vm_ksm_backend(vm_uuid)
            if any(check[key] != proof[key] for key in ('pid', 'startTime', 'domainId', 'backends')):
                raise Rejected('INSTANCE_GENERATION_CONFLICT')
            for item in changing:
                # The monitor may report an error after QEMU accepted the write.
                changed_backends.append(item)
                qmp.execute_qmp_command(vm_uuid, 'qom-set', path=item['path'], property='merge', value=enabled)
                if qmp.execute_qmp_command(vm_uuid, 'qom-get', path=item['path'], property='merge') is not enabled:
                    raise Rejected('KSM_RUNTIME_READBACK_MISMATCH')
            identity()
            if prepared:
                self._service('ksm-recovery', dict(recovery, action='activate-ksm-recovery'))
            return dict(self._vm_ksm_backend(vm_uuid), applied=True, headroom=proof.get('headroom'))
        except Exception:
            def rollback_instance_is_current():
                try:
                    identity()
                    current = self._vm_ksm_backend(vm_uuid)
                    return all(current.get(key) == proof.get(key)
                               for key in ('pid', 'startTime', 'domainId'))
                except Exception:
                    return False

            rollback_complete = rollback_instance_is_current()
            for item in reversed(changed_backends) if rollback_complete else ():
                try:
                    # QMP resolves VM UUID for each command. Revalidate immediately
                    # before every read/write so a known replacement is never touched.
                    if not rollback_instance_is_current():
                        rollback_complete = False
                        break
                    current_merge = qmp.execute_qmp_command(vm_uuid, 'qom-get', path=item['path'], property='merge')
                    if current_merge is not item['merge']:
                        if not rollback_instance_is_current():
                            rollback_complete = False
                            break
                        qmp.execute_qmp_command(vm_uuid, 'qom-set', path=item['path'], property='merge', value=item['merge'])
                        if not rollback_instance_is_current():
                            rollback_complete = False
                            break
                        if qmp.execute_qmp_command(vm_uuid, 'qom-get', path=item['path'], property='merge') is not item['merge']:
                            rollback_complete = False
                except Exception as exc:
                    rollback_complete = False
                    logger.warning('KSM backend rollback remains pending: %s', exc)
            if rollback_complete:
                rollback_complete = rollback_instance_is_current()
            if prepared and rollback_complete:
                try:
                    self._service('ksm-recovery', dict(recovery, action='restore-ksm-recovery', reason='operation-failed'))
                except Exception as exc:
                    logger.warning('KSM operation failed and tuning recovery is pending: %s', exc)
            elif prepared:
                logger.warning('KSM operation failed; host recovery remains armed for retry')
            raise

    @kvmagent.replyerror
    def accounting(self, req):
        command = self._request_body(req)
        try:
            self._check_host(command)
            report = _accounting_wire_identity(self._service('accounting', {}))
            result = {'success': True, 'status': 'Succeeded', 'state': report,
                      'hostUuid': command.get('hostUuid')}
        except Exception as exc:
            result = {'success': False, 'status': 'Failed', 'state': {},
                      'reason': str(exc), 'hostUuid': command.get('hostUuid') if isinstance(command, dict) else None}
        return self._reply(result)

    @kvmagent.replyerror
    def writeback_backends(self, req):
        command = self._request_body(req)
        host_uuid = command.get('hostUuid') if isinstance(command, dict) else None
        try:
            self._check_host(command)
            if command.get('action') == 'prepare':
                return self._reply(self._prepare_writeback(command))
            result = {'success': True, 'status': 'Succeeded', 'hostUuid': host_uuid,
                      'state': self._writeback_inventory(host_uuid)}
        except Rejected as exc:
            result = {'success': False, 'status': 'Failed', 'reasonCode': exc.reason,
                      'state': {}, 'hostUuid': host_uuid}
        except Exception as exc:
            result = {'success': False, 'status': 'Failed', 'reasonCode': 'WRITEBACK_INVENTORY_FAILED',
                      'reason': str(exc), 'state': {}, 'hostUuid': host_uuid}
        return self._reply(result)

    def swap_disks(self, req):
        """The disk-swap backend's swap disk: query, prepare (candidateId, overwrite) or disable."""
        command = self._request_body(req)
        host_uuid = command.get('hostUuid') if isinstance(command, dict) else None
        try:
            self._check_host(command)
            action = command.get('action') or 'query'
            disks = self._swap_disk_manager(host_uuid)
            if action == 'query':
                state = disks.inventory()
            elif action in ('prepare', 'disable'):
                with self._host_lock(self._lock_wait(command)):
                    if action == 'prepare':
                        if self._managed_service_installed() and self._service_unit_state() not in ('inactive', 'failed'):
                            # The ZRAM service runs only for ZRAM; it is drained and stopped first.
                            raise Rejected('MEMORY_SERVICE_NOT_STOPPED')
                        state = disks.prepare(command.get('candidateId'), command.get('overwrite') is True)
                    else:
                        state = disks.disable()
                    try:
                        from kvmagent.plugins.host_plugin import get_swap_devices
                        state['swapDevices'] = get_swap_devices()
                    except Exception as exc:
                        logger.warn('failed to collect swap devices after %s on Host[%s]: %s' %
                                    (action, host_uuid, exc))
            else:
                raise Rejected('INVALID_SWAP_DISK_ACTION')
            result = {'success': True, 'status': 'Succeeded', 'hostUuid': host_uuid, 'state': state}
        except (Rejected, memory_swap_disks.Rejected) as exc:
            result = {'success': False, 'status': 'Failed', 'reasonCode': exc.reason, 'state': {},
                      'hostUuid': host_uuid}
            if getattr(exc, 'details', None):
                result['details'] = exc.details
        except Exception as exc:
            logger.error('Host[%s] swap disk request failed: %s\n%s' % (host_uuid, exc, traceback.format_exc()))
            result = {'success': False, 'status': 'Failed', 'reasonCode': 'SWAP_DISK_REQUEST_FAILED',
                      'reason': str(exc), 'state': {}, 'hostUuid': host_uuid}
        return self._reply(result)

    def _swap_disk_manager(self, host_uuid):
        return memory_swap_disks.SwapDisks(host_uuid, os.path.join(self.operation_dir, self.SWAP_DISK_RECORD),
                                           writeback_device=self._previous_backend_device())

    # ------------------------------------------------------------ service

    SERVICE_ROUTES = {
        'status': ('GET', '/v1/status', False),
        'capabilities': ('GET', '/v1/capabilities', False),
        'backend-view': ('GET', '/v1/zram/backend', False),
        'tuning-state': ('GET', '/v1/zram/tuning', False),
        'capacity-state': ('GET', '/v1/zram/config', False),
        'host-cpu-state': ('GET', '/v1/efficiency/policy', False),
        'accounting': ('GET', '/v1/memory/accounting', False),
        'backend-maintenance': ('GET', '/v1/backend-maintenance', False),
        'zram-pool-maintenance': ('GET', '/v1/zram-pool-maintenance', False),
        'vm-identities': ('POST', '/v1/vm-identities', True),
        'ksm-recovery': ('POST', '/v1/lifecycle', True),
        'lifecycle-pause': ('POST', '/v1/lifecycle/pause', True),
        'lifecycle-activate-maintenance': ('POST', '/v1/lifecycle/activate-maintenance', True),
        'migration-hold': ('POST', '/v1/migration-hold', True),
        'backend-maintenance-finalize': ('POST', '/v1/backend-maintenance/finalize', True),
        'zram-pool-maintenance-finalize': ('POST', '/v1/zram-pool-maintenance/finalize', True),
        'tuning': ('PUT', '/v1/zram/tuning', True),
        'capacity': ('PUT', '/v1/zram/config', True),
        'host-cpu': ('PUT', '/v1/efficiency/policy', True),
        'vm-policy': ('PUT', '/v1/vms/%s/efficiency', True),
        'vm-policy-state': ('GET', '/v1/vms/%s/efficiency', False),
    }

    def _call_local_service(self, action, command):
        """Send one JSON request to the host service over its Unix socket."""
        method, path, control = self.SERVICE_ROUTES[action]
        command = dict(command or {})
        resource = command.pop('_resource', None)
        if '%s' in path:
            path = path % resource
        data = b'' if method == 'GET' else json.dumps(command).encode('utf-8')
        if len(data) > self.request_bytes:
            raise IOError('memory service request too large')
        with closing(_UnixHTTPConnection(self.socket_path if control else self.monitor_socket_path,
                                         timeout=self.communication_seconds)) as conn:
            conn.request(method, path, body=data,
                         headers={'Host': 'localhost', 'Content-Type': 'application/json',
                                  'Connection': 'close'})
            response = conn.getresponse()
            payload = response.read(self.response_bytes + 1)
            if len(payload) > self.response_bytes:
                raise IOError('memory service response too large')
            result = json.loads(payload.decode('utf-8'))
            if isinstance(result, dict):
                result['_http_status'] = response.status
            return result

    def _service_raw(self, action, payload=None, resource=None):
        payload = dict(payload or {})
        if resource is not None:
            payload['_resource'] = resource
        result = self.service_call(action, payload)
        if not isinstance(result, dict):
            raise RuntimeError('INVALID_SERVICE_RESPONSE:%s' % action)
        return result

    def _service(self, action, payload=None, resource=None):
        """Call the service and raise on any HTTP or service failure."""
        result = self._service_raw(action, payload, resource)
        code = result.get('_http_status')
        if isinstance(code, int) and code >= 300:
            raise Rejected(str(result.get('error') or 'SERVICE_%s_FAILED' % action.upper()))
        result = dict(result)
        result.pop('_http_status', None)
        return result

    def _service_available(self):
        return os.path.exists(self.socket_path)

    # --------------------------------------------------------- capabilities

    @staticmethod
    def host_release_from_os_release(content):
        """Match Host facts only; never infer support from an MN/repo label."""
        facts = {}
        try:
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                values = shlex.split(value, comments=True)
                if len(values) == 1:
                    facts[key] = values[0].lower()
        except ValueError:
            return 'unknown'
        if (facts.get('ID') == 'helix' and facts.get('VERSION_ID') in ('8.4', '8.4r')
                and 'green obsidian' in ' '.join(facts.get(key, '') for key in
                                               ('VERSION', 'VERSION_CODENAME', 'PRETTY_NAME'))):
            return 'h84r'
        if (facts.get('ID') in ('alinux', 'alinux4') and
                facts.get('VERSION_ID', '').lower().startswith('4')):
            return 'alinux4'
        if (facts.get('ID') in ('kylin', 'kylin-server') and
                facts.get('VERSION_ID', '').lower() in ('v10', '10', '10.0')):
            return 'kylinV10'
        return 'unknown'

    @staticmethod
    def installed_reclaim_candidate(release, running_kernel):
        # A UI restart hint only, never a qualification grant: cgroup v2 is on
        # but the running kernel lacks memory.reclaim while another default
        # boot kernel is installed.
        if (release not in ('h84r', 'alinux4') or
                not os.path.exists('/sys/fs/cgroup/cgroup.controllers') or
                os.path.exists('/sys/fs/cgroup/memory.reclaim')):
            return None
        try:
            output = subprocess.check_output(['grubby', '--default-kernel'], stderr=subprocess.STDOUT)
        except (OSError, subprocess.CalledProcessError):
            return None
        if not isinstance(output, str):
            output = output.decode('utf-8', 'replace')
        candidate = os.path.basename(output.strip())
        if candidate.startswith('vmlinuz-'):
            candidate = candidate[len('vmlinuz-'):]
        if not candidate or candidate == running_kernel or not os.path.isdir('/lib/modules/' + candidate):
            return None
        return candidate

    def _managed_service_installed(self):
        return os.path.isfile('/usr/lib/systemd/system/' + self.MANAGED_ZRAM_UNIT)

    def _managed_service_never_used(self):
        """An installed service that never ran has no state."""
        if not self._managed_service_installed() or self._service_available():
            return False
        state_dir = self._service_state_dir()
        return state_dir is not None and (not os.path.isdir(state_dir) or not os.listdir(state_dir))

    def _zram_device_reset(self):
        """Whether the service's zram device is as the first use requires: no size, memory limit, backing or swap."""
        try:
            device = self._read_service_config().get('device') or ''
            base = os.path.join(self.SYS_BLOCK_PATH, os.path.basename(device))
            with open(os.path.join(base, 'disksize')) as stream:
                disksize = stream.read().strip()
            with open(os.path.join(base, 'mm_stat')) as stream:
                memory_limit = stream.read().split()[3]
            with open(os.path.join(base, 'backing_dev')) as stream:
                backing = stream.read().strip()
            with open(self.PROC_SWAPS_PATH) as stream:
                swapping = any(line.split()[:1] == [device] for line in stream.readlines()[1:])
        except (IOError, OSError, ValueError, IndexError, AttributeError):
            return False
        return bool(device) and disksize == '0' and memory_limit == '0' and backing == 'none' and not swapping

    def _no_recorded_pool(self):
        """The service keeps its pool's record in its state directory until the pool is released."""
        state_dir = self._service_state_dir()
        if state_dir is None:
            return False
        try:
            os.lstat(os.path.join(state_dir, 'stock-pool.json'))
        except OSError as exc:
            # Only a missing record proves no pool; a directory that cannot be read proves nothing.
            return exc.errno == errno.ENOENT
        return False

    def _service_state_dir(self):
        try:
            state_dir = self._read_service_config().get('state_dir')
        except (IOError, OSError, ValueError):
            return None
        return state_dir if isinstance(state_dir, STRING_TYPES) and os.path.isabs(state_dir) else None

    def _activate_managed_service(self):
        """Start and enable the installed, never used ZRAM service on first use."""
        release = 'unknown'
        try:
            with open('/etc/os-release', 'r') as stream:
                release = self.host_release_from_os_release(stream.read())
        except (IOError, OSError):
            pass
        module = '/lib/modules/%s/updates/zstack-zram/zram.ko' % platform.release()
        if release == 'alinux4' and not os.path.exists(module):
            # Install the kmod that owns the running kernel's exact module path.
            subprocess.check_call('export YUM0=%s; yum -y --disablerepo=* --enablerepo=zstack-mn '
                                  '--exclude="kernel*" --setopt=install_weak_deps=False install %s'
                                  % (kvmagent.get_host_yum_release(), shlex.quote(module)), shell=True)
        subprocess.check_call(['systemctl', 'enable', '--now', self.MANAGED_ZRAM_UNIT])
        deadline = time.time() + self.DEFAULT_COMMUNICATION_SECONDS
        while not self._service_available():
            if time.time() > deadline:
                raise Converging('SERVICE_STARTING')
            time.sleep(1)

    def discover_capabilities(self):
        release = 'unknown'
        try:
            with open('/etc/os-release', 'r') as stream:
                release = self.host_release_from_os_release(stream.read())
        except (IOError, OSError):
            pass
        page_size = os.sysconf('SC_PAGE_SIZE')
        interfaces = {
            'ksm_run': os.path.exists('/sys/kernel/mm/ksm/run'),
            'ksm_pages_to_scan': os.path.exists('/sys/kernel/mm/ksm/pages_to_scan'),
            'ksm_sleep_millisecs': os.path.exists('/sys/kernel/mm/ksm/sleep_millisecs'),
            'ksm_zero_pages': os.path.exists('/sys/kernel/mm/ksm/use_zero_pages'),
            'ksm_zero_pages_counter': os.path.exists('/sys/kernel/mm/ksm/ksm_zero_pages'),
            'zram_mm_stat': os.path.exists('/sys/block/zram0/mm_stat'),
            'zram_writeback': os.path.exists('/sys/block/zram0/writeback'),
            'cgroupv2': os.path.exists('/sys/fs/cgroup/cgroup.controllers'),
            'memory_reclaim': os.path.exists('/sys/fs/cgroup/memory.reclaim'),
            'psi': (os.path.exists('/proc/pressure/memory') and
                    os.path.exists('/proc/pressure/io')),
        }
        arch = platform.machine()
        if arch != 'x86_64':
            return {'supported': False, 'reasonCode': 'UNSUPPORTED_ARCHITECTURE'}
        if release not in ('h84r', 'alinux4', 'kylinV10'):
            return {'supported': False, 'reasonCode': 'UNSUPPORTED_OS_RELEASE'}
        if int(page_size) != 4096:
            return {'supported': False, 'reasonCode': 'UNSUPPORTED_PAGE_SIZE'}
        # KSM is managed through the vendor ksm/ksmtuned units.
        ksm = (all(interfaces.get(item) for item in ('ksm_run', 'ksm_pages_to_scan', 'ksm_sleep_millisecs')) and
               all(os.path.isfile(path) for path in self.NATIVE_KSM_FILES))
        kernel = platform.release()
        qualification = {}
        reason = 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN'
        service_ready = self._service_available()
        if service_ready:
            try:
                native = self.service_call('capabilities', {})
                candidate = native.get('reclaim_qualification') if isinstance(native, dict) else None
                if (native.get('abiProfile') == 'zram-service-v1' and native.get('schemaVersion') == 1
                        and isinstance(candidate, dict) and candidate.get('kernel') == kernel
                        and candidate.get('architecture') == 'amd64' and candidate.get('page_size_bytes') == 4096
                        and isinstance(candidate.get('supported'), bool)):
                    qualification = candidate
                    reason = ('SUPPORTED' if candidate['supported'] else
                              candidate.get('reason_code') or 'UNSUPPORTED_RECLAIM_KERNEL')
                    if not candidate['supported'] and reason == 'SUPPORTED':
                        reason = 'UNSUPPORTED_RECLAIM_KERNEL'
            except Exception as exc:
                # Missing/old/unreachable service must not invent ZRAM support
                # or hide the independently usable KSM interface.
                logger.error('Host[%s] memory service did not report its reclaim qualification; ZRAM is not offered: %s\n%s'
                             % (self._load_host_uuid(), exc, traceback.format_exc()))
        zram = bool(interfaces.get('zram_mm_stat') and interfaces.get('cgroupv2') and
                    interfaces.get('memory_reclaim') and qualification.get('supported') is True)
        # An installed but inactive service is started by the first ZRAM apply;
        # its full qualification is checked again after activation.
        activation_required = release in ('h84r', 'alinux4') and self._managed_service_never_used()
        if activation_required and interfaces.get('cgroupv2') and interfaces.get('memory_reclaim'):
            zram, reason = True, 'SERVICE_INACTIVE'
        elif not interfaces.get('zram_mm_stat'):
            reason = 'ABI_INCOMPLETE'
        driver = None
        if release == 'alinux4' and not activation_required:
            # Keep disk and loaded module identities separate; the shared
            # observer performs no Host mutation.
            driver = zram_driver.inspect(release=release, architecture=arch, kernel=kernel)
            if driver.get('supported') is not True:
                zram = False
                reason = driver.get('reasonCode') or 'ZRAM_DRIVER_UNKNOWN'
                if driver.get('observationError'):
                    logger.error('Host[%s] ZRAM driver observation failed for kernel %s: %s'
                                 % (self._load_host_uuid(), kernel, driver['observationError']))
        # Report the first missing host precondition; the later ones would hide it.
        missing = next((code for name, code in (('cgroupv2', 'UNSUPPORTED_CGROUP_MEMORY'),
                                                ('memory_reclaim', 'UNSUPPORTED_MEMORY_RECLAIM'),
                                                # The managed reclaim host guards cannot qualify without PSI.
                                                ('psi', 'HOST_PSI_UNAVAILABLE'))
                        if not interfaces.get(name)), None)
        if missing:
            zram, reason = False, missing
        installed_candidate = self.installed_reclaim_candidate(release, kernel)
        reboot_required = not zram and installed_candidate is not None
        if reboot_required:
            reason = 'REBOOT_REQUIRED'
        capabilities = {
            'supported': bool(ksm or zram),
            'reasonCode': 'SUPPORTED' if (ksm or zram) else 'ABI_INCOMPLETE',
            'arch': arch, 'release': release, 'pageSize': int(page_size),
            'kernel': kernel,
            'ksm': ksm,
            'ksmZeroPages': bool(ksm and interfaces.get('ksm_zero_pages')),
            'ksmZeroPagesCounter': bool(ksm and interfaces.get('ksm_zero_pages_counter')),
            'zram': zram,
            'zramReasonCode': reason,
            'rebootRequired': reboot_required,
            'installedCandidateKernel': installed_candidate,
            'reclaimQualification': qualification,
            'writeback': bool(zram and interfaces.get('zram_writeback') and
                              (driver is None or driver.get('writebackSupported') is True)),
            'service': service_ready,
            'serviceActivationRequired': activation_required,
            'interfaces': interfaces,
        }
        if driver is not None:
            capabilities['zramDriver'] = driver
        return capabilities

    # ----------------------------------------------------------- native KSM

    @staticmethod
    def _read_ksm_sysfs(name):
        if name not in ('run', 'pages_to_scan', 'sleep_millisecs', 'use_zero_pages'):
            raise ValueError('KSM_SYSFS_ATTRIBUTE_INVALID')
        with open('/sys/kernel/mm/ksm/%s' % name, 'r') as stream:
            value = stream.read().strip()
        if not re.match(r'^(0|[1-9][0-9]*)\Z', value):
            raise ValueError('KSM_SYSFS_READBACK_INVALID:%s' % name)
        return value

    def _read_ksm_zero_pages(self):
        """Distinguish a missing optional sysfs interface from read failure."""
        try:
            return self._read_ksm_sysfs('use_zero_pages')
        except (IOError, OSError) as exc:
            if exc.errno == errno.ENOENT:
                return 'unsupported'
            raise

    @staticmethod
    def _write_ksm_sysfs(name, value):
        if name in ('run', 'use_zero_pages'):
            valid = value in ('0', '1')
        elif name in ('pages_to_scan', 'sleep_millisecs'):
            valid = isinstance(value, STRING_TYPES) and re.match(r'^[1-9][0-9]*\Z', value) is not None
        else:
            valid = False
        if not valid:
            raise ValueError('KSM_SYSFS_WRITE_INVALID')
        with open('/sys/kernel/mm/ksm/%s' % name, 'w') as stream:
            stream.write(value)
            stream.flush()
        if MemoryOptimizationPlugin._read_ksm_sysfs(name) != value:
            raise RuntimeError('KSM_SYSFS_WRITE_READBACK_MISMATCH:%s' % name)


    @staticmethod
    def _native_service_state(unit, operation):
        if unit not in ('ksm.service', 'ksmtuned.service') or operation not in ('active', 'enabled'):
            raise ValueError('KSM_SERVICE_QUERY_INVALID')
        try:
            output = subprocess.check_output(['systemctl', 'is-%s' % operation, unit],
                                             stderr=subprocess.STDOUT)
        except subprocess.CalledProcessError as exc:
            output = getattr(exc, 'output', '') or ''
        if not isinstance(output, str):
            output = output.decode('utf-8', 'replace')
        value = output.strip().splitlines()[-1] if output.strip() else ''
        if operation == 'active':
            return value if value in ('active', 'inactive', 'failed', 'activating', 'deactivating') else None
        return value if value in ('enabled', 'enabled-runtime', 'disabled', 'static',
                                  'indirect', 'masked', 'masked-runtime') else None

    @contextmanager
    def _ksm_writer_lock(self):
        lock_dir = os.path.dirname(self.KSM_LOCK)
        if not os.path.isdir(lock_dir):
            os.makedirs(lock_dir)
        deadline = linux.monotime() + 5
        with open(self.KSM_LOCK, 'a') as lock:
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (IOError, OSError) as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES) or linux.monotime() >= deadline:
                        raise RuntimeError('KSM_WRITER_LOCK_UNAVAILABLE')
                    time.sleep(0.05)
            # Closing the lock file when the with block ends releases the lock.
            yield

    def _release_ksm_config(self):
        """An unmanaged KSM keeps its running state; only the block this Agent added leaves the file.

        ksmtuned reads the file only when it starts, so a running ksmtuned is restarted to drop the block.
        The restart is recorded before the block leaves the file and cleared once it succeeds, so a failed
        restart is retried on the next pass; the record is under /run, as a reboot starts ksmtuned afresh."""
        try:
            with open(self.KSM_CONF, 'r') as stream:
                existing = stream.read()
        except IOError as exc:
            if exc.errno != errno.ENOENT:
                raise
            existing = ''
        managed = MANAGED_BEGIN in existing.splitlines()
        restart = os.path.join(os.path.dirname(self.KSM_LOCK), self.KSM_TUNED_RESTART)
        if not managed and not os.path.exists(restart):
            return
        tuned = self._native_service_state(self.KSM_TUNED_UNIT, 'active')
        if tuned not in ('active', 'inactive', 'failed'):
            # Without a settled state the restart could be missed; wait for one.
            raise Converging('KSM_TUNED_STATE_UNSETTLED')
        if managed:
            try:
                content = remove_config(existing)
            except NativeKsmConfigError as exc:
                raise Rejected(str(exc))
            if tuned == 'active':
                self._atomic_write(restart, b'')
            self._publish_ksm_config(content)
        # The record means ksmtuned ran when the block left the file; a failed restart leaves it failed,
        # so it is restarted until it runs again. A stopped ksmtuned reads the file when it starts.
        if os.path.exists(restart):
            subprocess.check_call(['systemctl', 'restart', self.KSM_TUNED_UNIT])
            os.remove(restart)

    def _publish_ksm_config(self, content):
        mode = stat.S_IMODE(os.stat(self.KSM_CONF).st_mode) if os.path.exists(self.KSM_CONF) else 0o644
        with self._ksm_writer_lock():
            self._atomic_write(self.KSM_CONF, content.encode('utf-8'), mode)

    def _observe_ksm(self):
        native = {'run': self._read_ksm_sysfs('run'),
                  'pages_to_scan': self._read_ksm_sysfs('pages_to_scan'),
                  'sleep_millisecs': self._read_ksm_sysfs('sleep_millisecs'),
                  'use_zero_pages': self._read_ksm_zero_pages()}
        ksm_active = self._native_service_state(self.KSM_UNIT, 'active')
        tuned_active = self._native_service_state(self.KSM_TUNED_UNIT, 'active')
        ksm = {'enabled': (True if ksm_active == 'active' and tuned_active == 'active' else
                           False if ksm_active == 'inactive' and tuned_active == 'inactive' else None),
               'serviceState': ksm_active or 'unknown',
               'tunedServiceState': tuned_active or 'unknown',
               'scanning': native['run'] == '1',
               'pagesToScan': int(native['pages_to_scan']),
               'sleepMillis': int(native['sleep_millisecs'])}
        if native['use_zero_pages'] in ('0', '1'):
            ksm['zeroPagesEnabled'] = native['use_zero_pages'] == '1'
        return ksm

    def _converge_ksm(self, ksm, control):
        """Run KSM through the vendor units; an unmanaged setting is left alone."""
        enabled, zero = ksm.get('enabled'), ksm.get('zeroPagesEnabled')
        if enabled is None:
            # The ksmtuned settings belong to KSM; zero pages may still be managed.
            self._release_ksm_config()
            if zero is None:
                return
        if not all(os.path.isfile(path) for path in self.NATIVE_KSM_FILES):
            raise Rejected('KSM_NATIVE_PROFILE_UNSUPPORTED')
        zero_value = self._read_ksm_zero_pages()
        if zero is True and zero_value == 'unsupported':
            # A kernel without zero-page merging keeps KSM running without it.
            zero = None
        if zero is not None and zero_value != 'unsupported':
            zero_value = '1' if zero else '0'
        # A paused or drained host stops the KSM it manages; resuming restarts it.
        if enabled is True and control != 'active':
            enabled = False
        pages, sleep = self.KSM_PAGES_TO_SCAN, self.KSM_SLEEP_MILLIS
        current_tuned = self._native_service_state(self.KSM_TUNED_UNIT, 'active')
        if enabled is not None:
            try:
                with open('/proc/meminfo', 'r') as stream:
                    memtotal_kb = parse_memtotal_kb(stream.read())
                try:
                    with open(self.KSM_CONF, 'r') as stream:
                        existing = stream.read()
                except IOError as exc:
                    if exc.errno != errno.ENOENT:
                        raise
                    existing = ''
                content = render_config(existing, 1, pages, native_sleep_msec(sleep, memtotal_kb))
            except NativeKsmConfigError as exc:
                raise Rejected(str(exc))
            if enabled:
                if content != existing:
                    self._publish_ksm_config(content)
                subprocess.check_call(['systemctl', 'start', self.KSM_UNIT])
                # ksmtuned waits for its first monitor interval; apply the values now.
                self._write_ksm_sysfs('pages_to_scan', str(pages))
                self._write_ksm_sysfs('sleep_millisecs', str(sleep))
                self._write_ksm_sysfs('run', '1')
                if current_tuned != 'active':
                    subprocess.check_call(['systemctl', 'start', self.KSM_TUNED_UNIT])
                elif content != existing:
                    # ksmtuned reads its configuration when it starts.
                    subprocess.check_call(['systemctl', 'restart', self.KSM_TUNED_UNIT])
            else:
                subprocess.check_call(['systemctl', 'stop', self.KSM_TUNED_UNIT])
                subprocess.check_call(['systemctl', 'stop', self.KSM_UNIT])
                # Stopping ksmtuned on purpose replaces a restart still owed from releasing KSM.
                restart = os.path.join(os.path.dirname(self.KSM_LOCK), self.KSM_TUNED_RESTART)
                if os.path.exists(restart):
                    os.remove(restart)
                if content != existing:
                    self._publish_ksm_config(content)
                self._write_ksm_sysfs('run', '0')
        if zero is not None and zero_value in ('0', '1') and self._read_ksm_zero_pages() != zero_value:
            self._write_ksm_sysfs('use_zero_pages', zero_value)
        expected_run = {True: '1', False: '0'}.get(enabled)
        if expected_run is not None and self._read_ksm_sysfs('run') != expected_run:
            raise RuntimeError('KSM_RUN_NOT_APPLIED')

    # --------------------------------------------------------- observation

    def _read_service_config(self):
        with open(self.zram_config_path, 'r') as stream:
            config = json.load(stream)
        if not isinstance(config, dict):
            raise ValueError('SERVICE_CONFIG_INVALID')
        return config

    def _drain_check(self):
        """The service's read-only native drain check; valid only while the unit is stopped."""
        try:
            output = self._bounded_command_output(
                [self.service_binary, '--config', self.zram_config_path, '--drain-check'], 30)
            native = json.loads(output)
        except subprocess.CalledProcessError as failed:
            # The service reports why it cannot check, for example a backend to reclaim after a reboot.
            try:
                native = json.loads(failed.output)
            except (TypeError, ValueError):
                return None
            return native if isinstance(native, dict) and native.get('error') else None
        except (IOError, OSError, ValueError, RuntimeError):
            return None
        return native if isinstance(native, dict) else None

    def _receipt(self, kind):
        """Read a maintenance receipt from the service, or offline while it is stopped."""
        action = {'pool': 'zram-pool-maintenance', 'backend': 'backend-maintenance'}[kind]
        if self._service_available() and self._service_unit_state() == 'active':
            try:
                if kind == 'backend':
                    plugin = self

                    class _Client(object):
                        def get(self, path):
                            return plugin._service(action, {})
                    return read_backend_maintenance_status(_Client())
                receipt = self._service(action, {})
                if receipt.get('stage'):
                    return receipt
            except Exception as exc:
                logger.error('Host[%s] reading the %s maintenance receipt from the running service failed, '
                             'reading it offline: %s\n%s' % (self._load_host_uuid(), kind, exc, traceback.format_exc()))
        argument = {'pool': '--zram-pool-preparation-status', 'backend': '--backend-maintenance-status'}[kind]
        try:
            receipt = json.loads(self._bounded_command_output(
                [self.service_binary, '--config', self.zram_config_path, argument], 30))
        except (IOError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
            raise Converging('%s_MAINTENANCE_STATUS_UNKNOWN' % kind.upper())
        if not isinstance(receipt, dict) or not receipt.get('stage'):
            raise Converging('%s_MAINTENANCE_STATUS_UNKNOWN' % kind.upper())
        return receipt

    def _swap_direct_capability(self, state):
        """Cache Host evidence, independently of migration holds and VM page scans."""
        import libvirt
        from xml.etree import ElementTree
        boot = state.get('bootId')
        pool = (state.get('zram') or {}).get('poolGeneration')
        capability = {'supported': False, 'bootId': boot, 'poolGeneration': pool}
        if not boot or not pool:
            capability['reasonCode'] = ('SWAP_DIRECT_HOST_IDENTITY_UNKNOWN' if not boot else
                                        'SWAP_DIRECT_MANAGED_POOL_REQUIRED')
            self._swap_direct_capability_cache = None
            return capability
        try:
            if platform.machine() != 'x86_64' or os.sysconf('SC_PAGE_SIZE') != 4096:
                raise Rejected('SWAP_DIRECT_PAGE_SIZE_UNSUPPORTED')
            native = (state.get('zram') or {}).get('pool') or {}
            if native.get('pool_generation') != pool:
                raise Rejected('SWAP_DIRECT_POOL_IDENTITY_CHANGED')
            daemon = self._swap_direct_process_generation(linux.get_libvirtd_pid())
            key = (boot, pool, daemon)
            if boot != self._current_boot_id():
                raise Rejected('SWAP_DIRECT_HOST_IDENTITY_UNKNOWN')
            cached = self._swap_direct_capability_cache
            if cached is not None and cached[0] == key:
                proof = cached[2]
                try:
                    current = proof is None or proof['_generation'] == self._swap_direct_process_generation(
                        proof['_pid'], proof['_emulator'])
                except (IOError, OSError, ValueError, IndexError, Rejected):
                    current = False
                if current:
                    return dict(cached[1])
            self._swap_direct_capability_cache = None
            proof = None
            with closing(libvirt.openReadOnly('qemu:///system')) as conn:
                marker = self._swap_direct_libvirt_cache
                if marker is not None and marker[0] == key:
                    marked = marker[1]
                else:
                    root = ElementTree.fromstring(conn.getCapabilities())
                    hosts = root.findall('host')
                    features = root.findall('host/migration_features')
                    markers = root.findall('host/migration_features/zstack_swap_direct')
                    marked = (root.tag == 'capabilities' and len(hosts) == 1 and len(features) == 1
                              and len(markers) == 1 and markers[0].attrib == {'version': '1'}
                              and len(markers[0]) == 0)
                    if boot != self._current_boot_id() or daemon != self._swap_direct_process_generation(linux.get_libvirtd_pid()):
                        raise Rejected('SWAP_DIRECT_LIBVIRT_IDENTITY_CHANGED')
                    # A missing QEMU later must not discard this daemon's proof.
                    self._swap_direct_libvirt_cache = (key, marked)
                if not marked:
                    capability['reasonCode'] = 'SWAP_DIRECT_LIBVIRT_CAPABILITY_UNCONFIRMED'
                else:
                    device = native.get('device')
                    if not isinstance(device, STRING_TYPES) or not re.match(r'^/dev/zram[0-9]+\Z', device) \
                            or self._read_service_config().get('device') != device:
                        raise Rejected('SWAP_DIRECT_MANAGED_DEVICE_REQUIRED')
                    device_stat = os.lstat(device)
                    if not stat.S_ISBLK(device_stat.st_mode):
                        raise Rejected('SWAP_DIRECT_BLOCK_DEVICE_REQUIRED')
                    try:
                        self._swap_direct_kernel_abi(device, device_stat)
                    except (IOError, OSError) as exc:
                        if exc.errno != errno.ENOTTY:
                            raise
                        capability['reasonCode'] = 'SWAP_DIRECT_KERNEL_ABI_UNSUPPORTED'
                    else:
                        # The same running QEMUs that did not prove the protocol are not asked
                        # again at every observation; a new or restarted one is, and so are all
                        # after ten minutes (a monitor may only have been busy).
                        running = self._swap_direct_running_qemus(conn)
                        unproven = self._swap_direct_unproven_cache
                        if unproven is not None and unproven[:2] == (key, running) \
                                and linux.monotime() - unproven[2] < 600:
                            raise Rejected('SWAP_DIRECT_RUNNING_QEMU_PROTOCOL_UNCONFIRMED')
                        try:
                            proof, _ = self._swap_direct_qemu(conn)
                        except Rejected as exc:
                            if exc.reason == 'SWAP_DIRECT_RUNNING_QEMU_PROTOCOL_UNCONFIRMED':
                                self._swap_direct_unproven_cache = (key, running, linux.monotime())
                            raise
                        self._swap_direct_unproven_cache = None
                        capability.update(supported=True, reasonCode=None)
            if boot != self._current_boot_id() or daemon != self._swap_direct_process_generation(linux.get_libvirtd_pid()):
                raise Rejected('SWAP_DIRECT_LIBVIRT_IDENTITY_CHANGED')
            self._swap_direct_capability_cache = (key, dict(capability), proof)
        except Exception as exc:
            # Unknown evidence (including no usable running QEMU) is retried by
            # the next ordinary Host observation, without creating a new timer.
            self._swap_direct_capability_cache = None
            capability.update(supported=False, reasonCode=(str(exc) if isinstance(exc, Rejected) else
                                                          'SWAP_DIRECT_HOST_CAPABILITY_UNKNOWN'))
        return capability


    def _observe(self):
        """Report the host as it is; unknown values are omitted, never zero."""
        state = {'bootId': self._current_boot_id(), 'sampleTime': int(time.time() * 1000),
                 'appliedGeneration': self._applied_generation()}
        try:
            state['capabilities'] = self.discover_capabilities()
        except Exception as exc:
            state['capabilities'] = {'supported': None, 'reasonCode': 'CAPABILITY_UNKNOWN', 'reason': str(exc)}
        try:
            state['ksm'] = self._observe_ksm()
        except Exception as exc:
            state['ksm'] = {'reason': str(exc)}
        observer = self._unit_properties(self.MANAGED_HOT_MEMORY_UNIT, 'LoadState', 'ActiveState')
        service_state = 'unknown'
        if observer.get('LoadState') == 'not-found':
            service_state = 'absent'
        elif observer.get('LoadState') == 'loaded':
            service_state = observer.get('ActiveState') or 'unknown'
        state['hotMemory'] = {'serviceState': service_state}
        unit = self._service_unit_state() if self._managed_service_installed() else 'absent'
        zram = {'serviceState': unit}
        state['zram'] = zram
        native_vms = None
        if unit == 'active' and self._service_available():
            try:
                status = self._service('status')
                pool = status.get('host_zram') or {}
                lifecycle = status.get('lifecycle') or {}
                zram.update({'poolGeneration': pool.get('pool_generation') or None,
                             'pool': pool, 'lifecycle': lifecycle,
                             'paused': lifecycle.get('paused'),
                             'maintenance': status.get('maintenance_blocks_activation'),
                             'pendingOperations': status.get('pending_operations') or [],
                             'mode': status.get('mode')})
                native_vms = status.pop('vms', None)
                status.pop('pool', None)
                zram['status'] = status
                zram['efficiencyEnabled'] = self._service('host-cpu-state').get('efficiency_enabled')
                zram['capacity'] = self._service('capacity-state')
                settings = (self._service('tuning-state').get('settings') or {})
                state['writeback'] = {'enabled': (settings.get('writeback') or {}).get('enabled'),
                                      'backend': status.get('backend_resource')}
            except Exception as exc:
                zram['reason'] = str(exc)
        state['control'] = self._observed_control(unit, zram)
        try:
            disk = self._swap_disk_manager(self._load_host_uuid()).current()
            if disk and not disk['reasons'] and unit in ('inactive', 'failed', 'absent'):
                state['reclaim'] = {'backend': 'swap'}
            elif disk:
                state['reclaim'] = {'reasons': disk['reasons'] or ['MEMORY_SERVICE_NOT_STOPPED']}
            elif zram.get('poolGeneration'):
                state['reclaim'] = {'backend': 'zram'}
        except Exception as exc:
            state['reclaim'] = {'reason': str(exc)}
        state['managed'] = unit == 'active'
        state['vms'], state['inventoryComplete'] = self._complete_vm_inventory(native_vms)
        state['capabilities']['swapDirect'] = self._swap_direct_capability(state)
        return state

    def _observed_control(self, unit, zram):
        if unit == 'active':
            if zram.get('maintenance') or zram.get('paused'):
                return 'paused'
            return 'active' if zram.get('lifecycle') else 'unknown'
        if unit in ('inactive', 'failed'):
            # The check takes the service's state lock, which a running apply may be using.
            try:
                with self._host_lock(wait_seconds=0):
                    native = self._drain_check()
            except Converging:
                return 'unknown'
            if isinstance(native, dict) and native.get('state') == self.DRAINED:
                return 'drained'
            return 'stopped'
        return 'absent' if unit == 'absent' else 'unknown'

    def _complete_vm_inventory(self, native_vms):
        native_vms = native_vms if isinstance(native_vms, dict) else {}
        domains, complete = self._libvirt_vm_generations()
        if not complete:
            return native_vms, False
        inventory = dict((key, {'identityReason': 'VM_IDENTITY_UNAVAILABLE'}) for key in domains)
        if not domains or not self._service_available():
            return inventory, True
        # Batch by the existing transport byte budget, not a VM count limit.
        batches, batch = [], []
        empty = len(json.dumps({'vm_uuids': []}).encode('utf-8'))
        size = empty
        for key in sorted(domains):
            extra = len(json.dumps(key).encode('utf-8')) + (2 if batch else 0)
            if batch and size + extra > self.request_bytes:
                batches.append(batch)
                batch, size = [], empty
                extra = len(json.dumps(key).encode('utf-8'))
            batch.append(key)
            size += extra
        if batch:
            batches.append(batch)
        unresolved = {}
        for batch in batches:
            try:
                response = self.service_call('vm-identities', {'vm_uuids': batch})
                identities = dict((_product_vm_uuid(key), value) for key, value in
                                  (response.get('identities') or {}).items())
            except Exception as exc:
                # Present but unresolvable is not absent and is not an old
                # generation. MN must refuse lifecycle changes for that VM.
                unresolved.update((key, str(exc)) for key in batch)
                continue
            for key in batch:
                identity = identities.get(key)
                if not isinstance(identity, dict) or _product_vm_uuid(identity.get('uuid')) != key:
                    unresolved[key] = 'no identity reported'
                    continue
                generation = identity.get('instance_generation')
                if not isinstance(generation, STRING_TYPES) or not generation:
                    unresolved[key] = 'no instance generation reported'
                    continue
                previous = native_vms.get(key) or {}
                previous_identity = (previous.get('stats') or {}).get('identity') or {}
                # Keep sampled fields only for the same verified process incarnation.
                item = dict(previous) if previous_identity.get('instance_generation') == generation else {}
                item['instanceGeneration'] = generation
                item['identity'] = _accounting_wire_identity(identity)
                inventory[key] = item
        if unresolved:
            logger.error('Host[%s] memory service did not resolve the identities of %d of %d VMs (%s): %s'
                         % (self._load_host_uuid(), len(unresolved), sum(len(batch) for batch in batches),
                            ', '.join(sorted(unresolved)[:10]), '; '.join(sorted(set(unresolved.values())))))
        return inventory, True

    def _libvirt_vm_generations(self):
        """Running domains; the identity of each is resolved by the service."""
        try:
            import libvirt
            with closing(libvirt.openReadOnly(None)) as conn:
                result = {}
                for domain in conn.listAllDomains(0):
                    if domain.isActive():
                        vm_uuid = _product_vm_uuid(domain.UUIDString())
                        result[vm_uuid] = {'instanceGeneration': '%s:%s' % (vm_uuid, domain.ID())}
                return result, True
        except Exception as exc:
            # The VM inventory is reported incomplete; the cause is only here.
            logger.error('Host[%s] listing the running domains from libvirt failed: %s\n%s'
                         % (self._load_host_uuid(), exc, traceback.format_exc()))
            return {}, False

    # ----------------------------------------------------------- converge

    def _converge(self, desired, generation):
        capabilities = self.discover_capabilities()
        interfaces = capabilities.get('interfaces') or {}
        # Only a service that is not running is asked again once it starts; a running service
        # whose answer was not understood leaves ZRAM unmanaged like any other verdict.
        unknown = (capabilities.get('zramReasonCode') == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN'
                   and not capabilities.get('service')
                   and interfaces.get('cgroupv2') and interfaces.get('memory_reclaim'))
        # What the Host cannot run stays unmanaged instead of failing the configuration;
        # the observation reports the capability and its reason.
        if not capabilities.get('ksm'):
            desired['ksm'] = {'enabled': None, 'zeroPagesEnabled': None}
        if not capabilities.get('zram') and not unknown:
            # A stopped (e.g. drained) service cannot report its qualification; it checks
            # the kernel again when it starts, so only a known verdict leaves ZRAM unmanaged.
            desired['zram'] = dict.fromkeys(desired['zram'])
            desired['writeback'] = {'enabled': None}
        zram_wanted = desired['zram']['enabled'] is True
        writeback_wanted = desired['writeback']['enabled'] is True
        if writeback_wanted and not zram_wanted:
            raise Rejected('WRITEBACK_REQUIRES_ZRAM')
        control = desired['control']
        self._converge_ksm(desired['ksm'], control)
        backend = (desired.get('reclaim') or {}).get('backend')
        if backend:
            disks = self._swap_disk_manager(self._load_host_uuid())
            if backend == 'swap' and control == 'active':
                # Keep a working ZRAM pool until the administrator selects a swap disk.
                unit = self._service_unit_state() if self._managed_service_installed() else 'inactive'
                if unit not in ('inactive', 'failed'):
                    disk = disks.current()
                    if not disk:
                        raise Converging('SWAP_DISK_NOT_CONFIGURED', 60)
                    if disk['reasons'] not in ([], ['SWAP_DISK_NOT_ENABLED']):
                        raise Rejected(disk['reasons'][0])
                    if unit == 'starting':
                        raise Converging('SERVICE_STARTING')
                    # At boot systemd may start the daemon even on a Host using disk swap.
                    if unit != 'active' or not self._no_recorded_pool() or not self._zram_device_reset():
                        raise Rejected('MEMORY_SERVICE_NOT_STOPPED')
                    status = self._service('status')
                    pool = status.get('host_zram') or {}
                    if (pool.get('pool_generation', 'unknown') or
                            not (pool.get('reason') or '').startswith('NO_QUALIFIED_MANAGED_POOL')):
                        raise Rejected('MEMORY_SERVICE_NOT_STOPPED')
                    if (status.get('maintenance_blocks_activation') is not False or
                            (status.get('lifecycle') or {}).get('migrationHolds') or status.get('pending_operations')):
                        raise Converging('HOST_OPERATION_IN_PROGRESS')
                    self._stop_service_without_pool()
                    if self._service_unit_state() not in ('inactive', 'failed'):
                        raise Converging('SERVICE_STOPPING')
                if disks.restore():
                    return
                raise Converging('SWAP_DISK_NOT_CONFIGURED', 60)
            if backend == 'zram' and disks.current():
                # Changing an inherited default must not erase a host's configured disk.
                raise Converging('SWAP_DISK_ALREADY_CONFIGURED', 60)
        if not self._managed_service_installed():
            return
        if not self._managed_service_never_used():
            # A maintenance step the service has recorded is finished before anything else.
            self._finish_recorded_maintenance()
        unit = self._service_unit_state()
        if unit == 'starting':
            raise Converging('SERVICE_STARTING')
        if unit == 'active' and self._drained_while_running():
            # Started over a drained pool (by hand, or at boot): rebuild it stopped, as any drained pool.
            self._bounded_command_output(['systemctl', 'stop', self.MANAGED_ZRAM_UNIT], 60)
            unit = self._service_unit_state()
            if unit not in ('inactive', 'failed'):
                raise Converging('SERVICE_STOPPING')
            if not self._is_drained():
                raise Rejected('MAINTENANCE_BLOCKS_ACTIVATION')
        if unit in ('inactive', 'failed') and zram_wanted and self._backend_reclaim_required():
            if desired['writeback']['enabled'] is not False:
                # A reboot left the backend claimed in the earlier boot; prepare the same disk again.
                self._start_backend_maintenance(self._reboot_backend_request(generation))
            else:
                # Without writeback the Host runs RAM-only instead of claiming the disk again.
                self._release_backend_config()
        drained = unit in ('inactive', 'failed') and self._is_drained()
        if control == 'drained':
            if not drained:
                self._drain(generation)
            return
        if drained:
            if not zram_wanted or control != 'active':
                return
            # Resume, or the capacity rebuild that drained this pool.
            self._prepare_pool_after_drain(generation)
        if not (zram_wanted or self._service_available()):
            return
        if zram_wanted:
            self._ensure_service(capabilities)
        device = self._previous_backend_device()
        if writeback_wanted and device and self._backend_identity().get('device') != device:
            # A backend prepared before its identity was kept, or on another disk: record it while it is active.
            self._writeback_inventory(self._load_host_uuid())
        self._converge_service(desired, generation, control)

    def _run_hot_memory_command(self, command, unit, starting):
        try:
            self._bounded_command_output(command, 30)
        except RuntimeError:
            state = self._unit_properties(unit, 'ActiveState', 'SubState')
            active, sub = state.get('ActiveState'), state.get('SubState')
            if starting and active == 'active' and sub == 'running':
                return
            if not starting and active in ('inactive', 'failed'):
                return
            if starting and active in ('inactive', 'failed'):
                raise Rejected('HOT_MEMORY_SERVICE_START_FAILED')
            if not starting and active == 'active' and sub == 'running':
                raise Rejected('HOT_MEMORY_SERVICE_STOP_FAILED')
            raise Converging('HOT_MEMORY_SERVICE_STARTING' if starting
                             else 'HOT_MEMORY_SERVICE_STOPPING')

    def _converge_hot_memory(self, desired):
        enabled = desired.get('enabled')
        if enabled is None:
            return
        unit = self.MANAGED_HOT_MEMORY_UNIT
        state = self._unit_properties(unit, 'LoadState', 'ActiveState', 'UnitFileState')
        if state.get('LoadState') != 'loaded':
            if not enabled:
                # Not installed, masked or unreadable: there is nothing to turn off, except
                # an observer left running after its package was removed.
                if state.get('ActiveState') == 'active':
                    self._run_hot_memory_command(['systemctl', 'stop', unit], unit, False)
                return
            raise Rejected('HOT_MEMORY_SERVICE_NOT_INSTALLED' if state.get('LoadState') == 'not-found'
                           else 'HOT_MEMORY_SERVICE_STATE_UNKNOWN')
        active = state.get('ActiveState')
        if not enabled:
            if active not in ('inactive', 'failed') or state.get('UnitFileState') == 'enabled':
                self._run_hot_memory_command(['systemctl', 'disable', '--now', unit], unit, False)
            if self._unit_properties(unit, 'ActiveState').get('ActiveState') not in ('inactive', 'failed'):
                raise Converging('HOT_MEMORY_SERVICE_STOPPING')
            return
        interval = desired.get('interval') or 600
        config = {}
        try:
            with open(self.HOT_MEMORY_CONFIG, 'r') as stream:
                config = json.load(stream)
        except (IOError, OSError) as exc:
            if exc.errno != errno.ENOENT:
                raise
        if not isinstance(config, dict):
            raise Rejected('HOT_MEMORY_CONFIG_INVALID')
        changed = config.get('interval_seconds') != interval
        if changed:
            config['interval_seconds'] = interval
            self._atomic_write(self.HOT_MEMORY_CONFIG,
                               json.dumps(config, sort_keys=True, indent=2).encode('utf-8') + b'\n')
        if active == 'failed':
            self._bounded_command_output(['systemctl', 'reset-failed', unit], 30)
        if active != 'active' or state.get('UnitFileState') != 'enabled':
            self._run_hot_memory_command(['systemctl', 'enable', '--now', unit], unit, True)
        if changed and active == 'active':
            self._run_hot_memory_command(['systemctl', 'restart', unit], unit, True)
        current = self._unit_properties(unit, 'ActiveState', 'SubState')
        if current.get('ActiveState') == 'activating':
            raise Converging('HOT_MEMORY_SERVICE_STARTING')
        if current.get('ActiveState') != 'active' or current.get('SubState') != 'running':
            raise Rejected('HOT_MEMORY_SERVICE_START_FAILED')

    def _is_drained(self):
        native = self._drain_check()
        return isinstance(native, dict) and native.get('state') == self.DRAINED

    def _drained_while_running(self):
        """The service waits behind a drain fence no preparation has lifted, with no pool."""
        if not self._service_available():
            return False
        status = self._service('status')
        return (status.get('maintenance_blocks_activation') is True and
                not (status.get('host_zram') or {}).get('pool_generation'))

    def _ensure_service(self, capabilities):
        if self._managed_service_never_used() or capabilities.get('serviceActivationRequired'):
            self._activate_managed_service()
        self._ensure_swappiness()
        unit = self._service_unit_state()
        if unit != 'active':
            self._start_service()
        self._authorize_reclaim()

    def _ensure_swappiness(self):
        """Raise a zero swappiness for ZRAM now and across reboots; a value above zero is left alone."""
        try:
            with open(self.SWAPPINESS_PATH, 'r') as stream:
                if int(stream.read().strip()) > 0:
                    return
            self._atomic_write(self.SWAPPINESS_CONF, ('# ZStack memory optimization: ZRAM reclaim needs swappiness '
                                                      'above 0.\nvm.swappiness = %d\n' % self.ZRAM_SWAPPINESS).encode('utf-8'), 0o644)
            with open(self.SWAPPINESS_PATH, 'w') as stream:
                stream.write(str(self.ZRAM_SWAPPINESS))
        except (IOError, OSError, ValueError):
            raise Rejected('HOST_SWAPPINESS_ZERO')

    def _start_service(self):
        try:
            self._bounded_command_output(['systemctl', 'start', self.MANAGED_ZRAM_UNIT], 30)
        except (IOError, OSError, RuntimeError, subprocess.CalledProcessError):
            pass
        unit = self._service_unit_state()
        if unit == 'starting' or (unit == 'active' and not self._service_available()):
            raise Converging('SERVICE_STARTING')
        if unit != 'active':
            raise Rejected('MEMORY_SERVICE_START_FAILED')

    def _authorize_reclaim(self):
        """The packaged config starts in observe mode; the first ZRAM enable authorizes reclaim."""
        config = self._read_service_config()
        if config.get('managed') is not True:
            raise Rejected('SERVICE_CONFIG_NOT_MANAGED')
        if config.get('mode') == 'reclaim' and config.get('resource_authorized') is True:
            return
        if config.get('mode') != 'observe' or config.get('resource_authorized') is not False:
            raise Rejected('SERVICE_CONFIG_UNEXPECTED')
        config['mode'] = 'reclaim'
        config['resource_authorized'] = True
        self._atomic_write(self.zram_config_path,
                           json.dumps(config, sort_keys=True, indent=2).encode('utf-8') + b'\n')
        try:
            self._bounded_command_output(['systemctl', 'restart', self.MANAGED_ZRAM_UNIT], 30)
        except (IOError, OSError, RuntimeError, subprocess.CalledProcessError):
            pass
        raise Converging('SERVICE_STARTING')

    def _converge_service(self, desired, generation, control):
        zram, writeback = desired['zram'], desired['writeback']
        status = self._service('status')
        lifecycle = status.get('lifecycle') or {}
        pool_generation = (status.get('host_zram') or {}).get('pool_generation')
        cpu = self._service('host-cpu-state')
        # Reclaim belongs to ZRAM: an unmanaged one (none on the MN) keeps reclaim as it was, like an unmanaged KSM.
        managed = zram['enabled'] is not None
        efficiency = bool(zram['enabled'] or writeback['enabled']) if managed else cpu.get('efficiency_enabled') is True
        prepared = (control != 'paused' and lifecycle.get('paused') is True and not pool_generation and
                    self._maintenance_prepared())
        # The rebuilt pool opens for ZRAM only; with ZRAM off it stays paused behind its fence until ZRAM is on.
        activating = prepared and zram['enabled'] is not False
        # The service activates a rebuilt pool only with writeback off; the converge after it turns writeback on.
        tuned = {'enabled': False} if activating else writeback
        changes = self._service_changes(zram, tuned, efficiency, cpu)
        if changes and cpu.get('efficiency_enabled') is True:
            # Stop reclaim while the pool, tuning or VM scope change underneath it.
            self._set_efficiency(cpu, EfficiencyMode.DISABLED)
        if 'capacity' in changes:
            self._service('capacity', {
                'logical_capacity': self._capacity_value(zram['logicalCapacityBytes']),
                'physical_memory_limit': self._capacity_value(zram['ramLimitBytes'])})
        if 'tuning' in changes:
            self._set_writeback(WritebackMode.ENABLED if tuned['enabled'] is True else WritebackMode.DISABLED)
        if managed and efficiency:
            capacity = self._service('capacity-state')
            if capacity.get('apply_state') == 'RECONCILING' and pool_generation:
                # The running service reconciles its unknown operations itself and refuses a drain until then.
                raise Converging(capacity.get('reason') or 'RECONCILING')
            if capacity.get('apply_state') not in (None, 'APPLIED') and pool_generation:
                # A live pool takes a new capacity only through drain and rebuild.
                self._drain(generation)
                raise Converging('CAPACITY_MAINTENANCE')
        self._set_efficiency(cpu, EfficiencyMode.ENABLED if efficiency else EfficiencyMode.DISABLED)
        if control == 'paused':
            if lifecycle.get('paused') is not True:
                self._service('lifecycle-pause', {'action': 'pause'})
            return
        if lifecycle.get('paused') is True:
            if activating:
                # A rebuilt pool opens only through the service's activation checks.
                self._activate_after_maintenance(generation)
            elif not prepared:
                self._service('lifecycle-pause', {'action': 'resume'})
        if zram['enabled'] is True and not pool_generation:
            pool = self._service('status').get('host_zram') or {}
            if not pool.get('pool_generation'):
                raise Converging(self._waiting_for_pool(pool), self.WAIT_RETRY_SECONDS)

    # Pool waits that end by themselves: no VM to reclaim yet, or the service still observing.
    ORDINARY_POOL_WAITS = ('VM_INVENTORY_EMPTY', 'STARTUP_OBSERVATION_IN_PROGRESS')

    @classmethod
    def _waiting_for_pool(cls, pool):
        """Name the service's coded cause when something other than an ordinary wait blocks the pool."""
        reason = str(pool.get('reason') or '')
        cause = reason.split(': ')[1] if reason.startswith('NO_QUALIFIED_MANAGED_POOL: ') else ''
        if not re.match(r'^[A-Z][A-Z0-9_]{2,127}\Z', cause) or cause in cls.ORDINARY_POOL_WAITS:
            return 'WAITING_FOR_POOL'
        return 'WAITING_FOR_POOL: ' + cause

    def _service_changes(self, zram, writeback, efficiency, cpu):
        changes = []
        if zram['enabled'] is not None and efficiency:
            desired = (self._service('capacity-state').get('desired') or {}).get('configured') or {}
            for side, value in (('logical_capacity', zram['logicalCapacityBytes']),
                                ('physical_memory_limit', zram['ramLimitBytes'])):
                if not self._same_capacity(side, desired.get(side) or {}, self._capacity_value(value)):
                    changes.append('capacity')
        if writeback['enabled'] is not None:
            settings = self._service('tuning-state').get('settings') or {}
            if (settings.get('writeback') or {}).get('enabled') is not (writeback['enabled'] is True):
                changes.append('tuning')
        return sorted(set(changes))

    @classmethod
    def _same_capacity(cls, side, configured, wanted):
        # A side without a unit is the service default, which the service stores as its percentage.
        if not wanted:
            return configured in ({}, cls.SERVICE_DEFAULT_CAPACITY[side]) or (
                side == 'physical_memory_limit' and configured == cls.EARLIER_DEFAULT_RAM_LIMIT)
        return configured == wanted

    @staticmethod
    def _capacity_value(value):
        # A side without a unit restores the service default.
        return {'bytes': value} if value is not None else {}

    def _set_efficiency(self, cpu, mode):
        if mode is not EfficiencyMode.ENABLED and mode is not EfficiencyMode.DISABLED:
            raise ValueError('unknown efficiency mode %r' % (mode,))
        enabled = mode is EfficiencyMode.ENABLED
        if cpu.get('efficiency_enabled') is enabled:
            return
        self._service('host-cpu', {'efficiency_enabled': enabled,
                                   'idle_cpu_threshold_percent': cpu.get('idle_cpu_threshold_percent', 5),
                                   'idle_duration_seconds': cpu.get('idle_duration_seconds', 60)})
        cpu['efficiency_enabled'] = enabled

    def _set_writeback(self, mode):
        if mode is not WritebackMode.ENABLED and mode is not WritebackMode.DISABLED:
            raise ValueError('unknown writeback mode %r' % (mode,))
        settings = dict(self._service('tuning-state').get('settings') or {})
        writeback = dict(settings.get('writeback') or {})
        writeback['enabled'] = mode is WritebackMode.ENABLED
        settings['writeback'] = writeback
        result = self._service_raw('tuning', {'settings': settings})
        if result.get('error') == 'TUNING_REQUIRES_QUIESCENT_EXECUTOR':
            raise Converging('WAITING_FOR_QUIESCENT_EXECUTOR')
        if isinstance(result.get('_http_status'), int) and result['_http_status'] >= 300:
            raise Rejected(str(result.get('error') or 'SERVICE_TUNING_FAILED'))

    # --------------------------------------------------- drain and rebuild

    def _drain(self, generation):
        """Withdraw the pool's swap while preserving it; the service CLI does the native work."""
        unit = 'zstack-memory-drain-%d' % generation
        state, exit_status = self._executor_state(unit)
        if state == 'running':
            raise Converging('DRAINING')
        if state == 'exited':
            if exit_status == 0 and self._is_drained():
                return
            raise Rejected(self._retire_failed_executor(unit, 'DRAIN_FAILED'))
        if state == 'unknown':
            raise Converging('DRAIN_EXECUTOR_STATE_UNKNOWN')
        if self._service_unit_state() == 'active':
            status = self._service('status')
            pool = (status.get('host_zram') or {}).get('pool_generation')
            if not pool and not self._no_recorded_pool():
                raise Rejected('DRAIN_POOL_IDENTITY_UNKNOWN')
            if (status.get('lifecycle') or {}).get('migrationHolds'):
                # A VM is migrating to or from this Host. Withdrawing the pool's swap
                # now would fail a cold-page direct migration that is putting pages
                # into it; the drain starts once the migration has released its hold.
                raise Converging('MIGRATION_IN_PROGRESS')
            self._service('lifecycle-pause', {'action': 'pause'})
            self._set_efficiency(self._service('host-cpu-state'), EfficiencyMode.DISABLED)
            if not pool:
                # No pool (e.g. a reboot emptied a RAM-only one) has nothing to drain;
                # held paused, as the management node holds such a Host, none forms.
                return
            self._bounded_command_output(['systemctl', 'stop', self.MANAGED_ZRAM_UNIT], 60)
        if self._service_unit_state() not in ('inactive', 'failed'):
            raise Converging('SERVICE_STOPPING')
        self._run_executor(unit, '--drain')
        raise Converging('DRAINING')

    def _prepare_pool_after_drain(self, generation):
        """Rebuild a drained pool: re-prepare its backend disk, or reset the RAM-only pool."""
        native = self._drain_check() or {}
        pool_generation = native.get('pool_generation')
        if not pool_generation:
            raise Converging('DRAIN_POOL_IDENTITY_UNKNOWN')
        config = self._read_service_config()
        if config.get('backend'):
            self._start_backend_maintenance(self._drained_backend_request(generation, pool_generation, config))
        else:
            self._start_pool_preparation(generation, pool_generation)

    def _start_pool_preparation(self, generation, pool_generation):
        request_id = 'pool-%d-%s' % (generation, pool_generation[:16])
        unit = 'zstack-memory-zram-pool-%d' % generation
        state, exit_status = self._executor_state(unit)
        if state == 'running':
            raise Converging('POOL_PREPARING')
        if state == 'exited':
            receipt = self._receipt('pool')
            if receipt.get('request_id') == request_id and receipt.get('stage') != 'FAILED_REQUIRES_REVIEW':
                self._finish_recorded_maintenance()
                return
            raise Rejected(self._retire_failed_executor(unit, receipt.get('reason') or 'ZRAM_POOL_PREPARATION_FAILED'))
        if state == 'unknown':
            raise Converging('POOL_EXECUTOR_STATE_UNKNOWN')
        self._run_executor(unit, '--prepare-zram-pool', {
            'request_id': request_id,
            'expected_control_operation_uuid': request_id,
            'expected_host_boot_id': self._current_boot_id(),
            'expected_pool_generation': pool_generation,
            'reset_confirmed': True})
        raise Converging('POOL_PREPARING')

    def _prepared_receipt(self):
        """The preparation of the current drain: the backend's on a Host with one, else the RAM pool's.

        Each kind keeps only its latest receipt, so the other kind's may be of an earlier drain cycle.
        """
        return self._receipt('backend' if self._read_service_config().get('backend') else 'pool')

    def _maintenance_prepared(self):
        """A completed preparation left a rebuilt pool for the service to activate.

        A backend prepared without a pool (e.g. after a reboot) has none; its pool is created on first use.
        """
        receipt = self._prepared_receipt()
        boot = receipt.get('host_boot_id')
        # The service activates only preparations of the current boot; an earlier one's device is gone.
        return (receipt.get('stage') == 'APPLIED' and bool(receipt.get('pool_generation')) and
                (not boot or boot == self._current_boot_id()))

    def _activate_after_maintenance(self, generation):
        receipt = self._prepared_receipt()
        pool_generation = receipt.get('pool_generation')
        if receipt.get('stage') != 'APPLIED' or not pool_generation:
            raise Converging('MAINTENANCE_NOT_FINALIZED')
        # The service activates only the exact preparation it recorded; one activation per preparation.
        prepared = receipt.get('request_id') or 'generation-%d' % generation
        result = self._service_raw('lifecycle-activate-maintenance', {
            'request_id': 'activate-%s' % prepared,
            'expected_control_operation_uuid': receipt.get('expected_control_operation_uuid') or prepared,
            'expected_host_boot_id': receipt.get('host_boot_id') or self._current_boot_id(),
            'expected_pool_generation': pool_generation})
        code = result.get('_http_status')
        if isinstance(code, int) and code >= 300:
            error = str(result.get('error') or 'MAINTENANCE_ACTIVATION_FAILED')
            if error == 'MAINTENANCE_ACTIVATION_VM_INVENTORY_NOT_READY':
                # No running VM to reclaim yet, as for a new pool; the pool opens once one runs.
                raise Converging(error, self.WAIT_RETRY_SECONDS)
            if error in self.ACTIVATION_WAIT_REASONS:
                # A just-started service has no fresh host sample or is still settling; ask again.
                raise Converging(error)
            raise Rejected(error)

    def _finish_recorded_maintenance(self):
        """Start the service for a recorded preparation, verify it, then finalize."""
        for kind in ('pool', 'backend'):
            receipt = self._receipt(kind)
            stage = receipt.get('stage')
            if stage in ('NOT_STARTED', 'APPLIED', None):
                continue
            if receipt.get('host_boot_id') not in (None, '', self._current_boot_id()):
                # Recorded before a reboot; the reboot reclaim prepares the backend again.
                continue
            if stage == 'FAILED_REQUIRES_REVIEW':
                if self._service_unit_state() in ('inactive', 'failed') and not self._is_drained():
                    # Nothing was reset; return a cold service to where it was.
                    self._start_service()
                raise Rejected(receipt.get('reason') or '%s_MAINTENANCE_REQUIRES_REVIEW' % kind.upper())
            if stage not in ('AWAITING_SERVICE_READBACK', 'FINALIZING'):
                raise Converging('%s_MAINTENANCE_%s' % (kind.upper(), stage))
            if self._service_unit_state() != 'active':
                self._start_service()
            if kind == 'backend':
                ready, reason = self._backend_readback_ready(receipt)
                if not ready:
                    raise Converging(reason)
            elif not self._pool_readback_ready():
                raise Converging('ZRAM_POOL_SERVICE_READBACK_PENDING')
            self._service_raw('%s-maintenance-finalize' % ('zram-pool' if kind == 'pool' else 'backend'),
                              {'request_id': receipt.get('request_id')})
            if self._receipt(kind).get('stage') != 'APPLIED':
                raise Converging('%s_MAINTENANCE_FINALIZE_PENDING' % kind.upper())

    def _pool_readback_ready(self):
        status = self._service('status')
        pool = status.get('host_zram') or {}
        return (self._service('host-cpu-state').get('efficiency_enabled') is False and
                status.get('maintenance_blocks_activation') is True and not pool.get('pool_generation'))

    def _backend_readback_ready(self, receipt):
        """Require the disabled host policy and the exact prepared backend before finalize."""
        if self._service('host-cpu-state').get('efficiency_enabled') is not False:
            return False, 'HOST_MEMORY_OPTIMIZATION_NOT_DISABLED'
        resource = self._service('status').get('backend_resource') or {}
        detail = self._service('backend-view')
        resource_uuid = receipt.get('backend_resource_uuid')
        if (not resource_uuid or resource.get('resource_uuid') != resource_uuid or
                resource.get('state') != 'PREPARED' or resource.get('active') is not False or
                detail.get('claimed') is not True or detail.get('identity_qualified') is not True or
                detail.get('ownership_generation') != resource_uuid):
            return False, 'BACKEND_SERVICE_READBACK_PENDING'
        return True, None

    # --------------------------------------------------- writeback backend

    def _writeback_inventory(self, host_uuid):
        backend, config, observation_error = {}, {}, None
        status = None
        if self._service_unit_state() == 'active' and self._service_available():
            try:
                status = self._service('status')
                detail = self._service('backend-view')
                backend = dict(detail)
                backend['backend_resource'] = status.get('backend_resource')
                config = detail.get('configured') or {}
            except (IOError, OSError, ValueError, RuntimeError, Rejected, stdlib_http.HTTPException) as exc:
                # An offline service does not make a blank disk PREPARED.
                logger.error('Host[%s] reading the writeback backend from the memory service failed: %s\n%s'
                             % (host_uuid, exc, traceback.format_exc()))
                observation_error = 'BACKEND_SERVICE_OBSERVATION_UNAVAILABLE'
        inventory = probe_writeback_backends(host_uuid, backend, config)
        if not isinstance(inventory, dict):
            return inventory
        reasons = []
        pool_generation = None
        unit = self._service_unit_state()
        if unit == 'active':
            pool_generation = (status or {}).get('host_zram', {}).get('pool_generation') if status else None
            if pool_generation:
                reasons.append('MEMORY_SERVICE_NOT_STOPPED')
            else:
                pool_generation = 'none'
        elif unit in ('inactive', 'failed'):
            native = self._drain_check() or {}
            if native.get('state') == self.DRAINED:
                pool_generation = native.get('pool_generation')
            elif self._no_recorded_pool() or str(native.get('error') or '').startswith(
                    'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT'):
                # A check that failed proves nothing: the pool may still be recorded.
                pool_generation = 'none'
                if 'BACKEND_IDENTITY_CHANGED_REQUIRES_MAINTENANCE' in str(native.get('error') or ''):
                    # The prepared disk came back under another device in this boot; a reboot reclaims it.
                    reasons.append('PREPARED_BACKEND_IDENTITY_MISMATCH')
                if not self._zram_device_reset():
                    # A first use needs the device the released pool left behind to be reset by a reboot.
                    reasons.append('BACKEND_MAINTENANCE_FIRST_USE_NOT_EMPTY')
        if not pool_generation:
            reasons.append('POOL_GENERATION_UNKNOWN')
        receipt = self._receipt('backend')
        # A preparation left unfinished before a reboot is set aside by the next one.
        if (receipt.get('stage') not in ('NOT_STARTED', 'APPLIED') and
                receipt.get('host_boot_id') in (None, '', self._current_boot_id())):
            reasons.append('BACKEND_MAINTENANCE_UNRESOLVED')
        previous = self._previous_backend_device()
        for candidate in inventory.get('candidates') or []:
            if (previous and isinstance(candidate, dict) and candidate.get('device') == previous and
                    candidate.get('reasons') == ['ACTIVE_BLOCK_HOLDERS'] and
                    self._held_only_by_zram(candidate)):
                # The drained pool's own backend: the service re-verifies its identity.
                candidate.update({'state': 'NEEDS_OFFLINE_PREPARATION',
                                  'reasons': ['NEEDS_OFFLINE_PREPARATION']})
        if not any(isinstance(item, dict) and item.get('state') == 'NEEDS_OFFLINE_PREPARATION'
                   for item in inventory.get('candidates') or []):
            reasons.append('NO_ELIGIBLE_WRITEBACK_CANDIDATE')
        if observation_error:
            inventory.setdefault('reasons', []).append(observation_error)
            if inventory.get('status') == 'AVAILABLE':
                inventory['status'] = 'PARTIAL'
        inventory.update({'poolGeneration': pool_generation, 'maintenance': receipt,
                          'canPrepare': not reasons, 'preparationReasons': reasons})
        try:
            recorded = self._remember_backend_identity(inventory)
        except (IOError, OSError) as exc:
            active = [item.get('device') for item in inventory.get('candidates') or []
                      if isinstance(item, dict) and item.get('state') == 'ACTIVE']
            logger.error('Host[%s] unable to record the identity of writeback backend %s: %s\n%s'
                         % (self._load_host_uuid(), active, exc, traceback.format_exc()))
            recorded = False
        if not recorded:
            # Without a record a reboot does not reset the disk; the query itself still answers.
            inventory.setdefault('reasons', []).append('BACKEND_IDENTITY_NOT_RECORDED')
        return inventory

    def _remember_backend_identity(self, inventory):
        """Keep the persistent identifiers of the active backend disk; a reboot changes all the others.

        Returns False when an active backend disk is left without that record: its configured device
        is unknown or another one, or the disk has no persistent identifier."""
        device = self._previous_backend_device()
        active = [candidate for candidate in inventory.get('candidates') or []
                  if isinstance(candidate, dict) and candidate.get('state') == 'ACTIVE']
        for candidate in active:
            if not (device and candidate.get('device') == device):
                continue
            stable = candidate.get('stableIdentity') or {}
            identity = dict((key, stable.get(key) or '') for key in ('serial', 'wwn', 'byIdPath'))
            if not any(identity.values()):
                return False
            identity['device'] = device
            if identity != self._backend_identity():
                self._atomic_write(os.path.join(self.operation_dir, self.BACKEND_IDENTITY),
                                   json.dumps(identity, sort_keys=True).encode('utf-8'))
            return True
        return not active

    def _backend_identity(self):
        try:
            with open(os.path.join(self.operation_dir, self.BACKEND_IDENTITY), 'r') as stream:
                identity = json.load(stream)
        except (IOError, OSError, ValueError):
            return {}
        return identity if isinstance(identity, dict) else {}

    def _release_backend_config(self):
        config = self._read_service_config()
        if 'backend' in config:
            del config['backend']
            self._atomic_write(self.zram_config_path,
                               json.dumps(config, sort_keys=True, indent=2).encode('utf-8') + b'\n')
        try:
            os.remove(os.path.join(self.operation_dir, self.BACKEND_IDENTITY))
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                raise

    def _previous_backend_device(self):
        try:
            backend = self._read_service_config().get('backend') or {}
        except (IOError, OSError, ValueError):
            return None
        return backend.get('device') if isinstance(backend, dict) else None

    def _held_only_by_zram(self, candidate):
        identity = candidate.get('stableIdentity') or {}
        sysfs_path = identity.get('sysfsPath') or ''
        if not sysfs_path.startswith(('/sys/devices/', '/sys/block/')):
            return False
        try:
            device = self._read_service_config().get('device') or ''
            return os.listdir(os.path.join(sysfs_path, 'holders')) == [os.path.basename(device)]
        except (IOError, OSError, ValueError):
            return False

    def _prepare_writeback(self, command):
        """Prepare the selected disk as the writeback backend; resend to advance."""
        reply = {'operationUuid': command.get('operationUuid')}
        generation = command.get('generation')
        try:
            if isinstance(generation, bool) or not isinstance(generation, INTEGER_TYPES) or generation < 1:
                raise Rejected('INVALID_GENERATION')
            operation = command.get('operationUuid')
            if not isinstance(operation, STRING_TYPES) or not re.match(r'^[0-9a-f]{32}\Z', operation):
                raise Rejected('INVALID_OPERATION_UUID')
            # Each preparation the management node starts is its own request; its resends advance it.
            request_id = 'backend-%d-%s' % (generation, operation[:16])
            with self._host_lock(self._lock_wait(command)):
                self._finish_recorded_maintenance()
                receipt = self._receipt('backend')
                if receipt.get('request_id') == request_id and receipt.get('stage') == 'APPLIED':
                    if not command.get('expectedHostBootId'):
                        raise Rejected('BACKEND_MAINTENANCE_CONFIRMATION_REQUIRED')
                    if not self._same_backend_preparation(receipt, command):
                        # The same request id on another boot, disk, capacity or pool: its success is not this one.
                        raise Rejected('BACKEND_MAINTENANCE_REQUEST_CONFLICT')
                    if not self._prepared_backend_current(receipt, command['hostUuid']):
                        raise Rejected('BACKEND_NOT_CURRENT')
                    reply.update({'success': True, 'status': 'Succeeded', 'state': {'maintenance': receipt}})
                else:
                    inventory = self._writeback_inventory(command['hostUuid'])
                    if inventory.get('canPrepare') is not True:
                        reasons = inventory.get('preparationReasons') or []
                        raise Rejected(reasons[0] if reasons else 'BACKEND_MAINTENANCE_NOT_ELIGIBLE')
                    request = build_backend_maintenance_request(inventory, {
                        'requestId': request_id, 'candidateId': command.get('candidateId'),
                        'expectedHostBootId': command.get('expectedHostBootId'),
                        'expectedPoolGeneration': command.get('expectedPoolGeneration'),
                        'backendCapacityBytes': command.get('backendCapacityBytes'),
                        'resetConfirmed': command.get('resetConfirmed')})
                    if inventory.get('poolGeneration') == 'none' and self._service_unit_state() == 'active':
                        self._stop_service_without_pool()
                    self._start_backend_maintenance(request)
                    reply.update({'success': True, 'status': 'Succeeded',
                                  'state': {'maintenance': self._receipt('backend')}})
        except Converging as exc:
            reply.update({'success': True, 'status': 'Converging', 'reasonCode': exc.reason,
                          'retryAfterSeconds': exc.retry_after})
        except (Rejected, ValueError) as exc:
            reply.update({'success': False, 'status': 'Failed',
                          'reasonCode': exc.reason if isinstance(exc, Rejected) else str(exc)})
        except Exception as exc:
            logger.error('writeback backend preparation did not complete: %s\n%s' % (exc, traceback.format_exc()))
            reply.update({'success': False, 'status': 'Failed', 'reasonCode': 'BACKEND_MAINTENANCE_FAILED',
                          'reason': str(exc)})
        return reply

    def _same_backend_preparation(self, receipt, command):
        target = receipt.get('target_identity') or {}
        return (receipt.get('candidate_id') == command.get('candidateId') and
                receipt.get('host_boot_id') == command.get('expectedHostBootId') and
                target.get('capacity_bytes') == command.get('backendCapacityBytes') and
                (receipt.get('pool_generation') or 'none') == command.get('expectedPoolGeneration') and
                command.get('resetConfirmed') is True)

    def _prepared_backend_current(self, receipt, host_uuid):
        """A repeated request succeeds only while the disk it prepared is still the backend resource it prepared."""
        target = receipt.get('target_identity') or {}
        device, path = target.get('canonical_device'), target.get('file_path')
        resource_uuid = receipt.get('backend_resource_uuid')
        return bool(resource_uuid) and any(
            writeback_ready(item) and item.get('resourceUuid') == resource_uuid and
            ((device and item.get('device') == device) or (path and item.get('path') == path))
            for item in self._writeback_inventory(host_uuid).get('candidates') or [])

    def _stop_service_without_pool(self):
        """Pause the service and verify it still has no pool before stopping it."""
        self._service('lifecycle-pause', {'action': 'pause'})
        self._set_efficiency(self._service('host-cpu-state'), EfficiencyMode.DISABLED)
        if (self._service('status').get('host_zram') or {}).get('pool_generation', 'unknown'):
            raise Rejected('MEMORY_SERVICE_NOT_STOPPED')
        self._bounded_command_output(['systemctl', 'stop', self.MANAGED_ZRAM_UNIT], 60)

    def _drained_backend_request(self, generation, pool_generation, config):
        """Re-prepare the drained pool's own backend disk for the rebuilt pool."""
        inventory = self._writeback_inventory(self._load_host_uuid())
        previous = (config.get('backend') or {}).get('device')
        candidate = next((item for item in inventory.get('candidates') or []
                          if eligible(item) and item.get('device') == previous), None)
        if candidate is None or inventory.get('canPrepare') is not True:
            reasons = inventory.get('preparationReasons') or []
            raise Rejected(reasons[0] if reasons else 'DRAINED_BACKEND_NOT_ELIGIBLE')
        return build_backend_maintenance_request(inventory, {
            'requestId': 'backend-%d-%s' % (generation, pool_generation[:16]),
            'candidateId': candidate.get('identity'),
            'expectedHostBootId': self._current_boot_id(),
            'expectedPoolGeneration': pool_generation,
            'backendCapacityBytes': candidate.get('capacityBytes', candidate.get('capacity_bytes')),
            'resetConfirmed': True})

    def _backend_reclaim_required(self):
        native = self._drain_check() or {}
        error = str(native.get('error') or '')
        if error.startswith('state directory already in use'):
            # An executor finishing a maintenance still holds the service state; the service cannot start yet.
            raise Converging('HOST_OPERATION_IN_PROGRESS')
        return error.startswith('BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT')

    def _reboot_backend_request(self, generation):
        """Prepare again the configured disk the last preparation claimed, while it is still eligible.

        Every identity the service recorded for that claim is bound to the earlier boot, so the disk
        is the configured device with the recorded capacity and the serial, WWN and by-id path this
        Agent kept while it was active. Without those, a same-sized disk under the same name is not
        reset.
        """
        boot = self._current_boot_id()
        request_id = 'backend-%d-%s' % (generation, boot.replace('-', '')[:16])
        if self._executor_state('zstack-memory-backend-%s' % request_id)[0] != 'absent':
            # Already started in this boot; the executor's own state decides the next step.
            return {'request_id': request_id}
        target = self._receipt('backend').get('target_identity') or {}
        device = (self._read_service_config().get('backend') or {}).get('device')
        recorded = self._backend_identity()
        inventory = self._writeback_inventory(self._load_host_uuid())
        candidate = next((item for item in inventory.get('candidates') or []
                          if isinstance(item, dict) and device and item.get('device') == device and
                          item.get('device') == target.get('canonical_device') and
                          item.get('capacityBytes', item.get('capacity_bytes')) == target.get('capacity_bytes') and
                          eligible(item) and self._same_backend_disk(item, recorded)), None)
        if candidate is None:
            raise Rejected('REBOOT_BACKEND_NOT_ELIGIBLE')
        if inventory.get('canPrepare') is not True:
            reasons = inventory.get('preparationReasons') or []
            raise Rejected(reasons[0] if reasons else 'REBOOT_BACKEND_NOT_ELIGIBLE')
        return build_backend_maintenance_request(inventory, {
            'requestId': request_id,
            'candidateId': candidate.get('identity'),
            'expectedHostBootId': boot,
            'expectedPoolGeneration': 'none',
            'backendCapacityBytes': candidate.get('capacityBytes', candidate.get('capacity_bytes')),
            'resetConfirmed': True})

    @staticmethod
    def _same_backend_disk(candidate, recorded):
        stable = candidate.get('stableIdentity') or {}
        return (recorded.get('device') == candidate.get('device') and
                any(recorded.get(key) for key in ('serial', 'wwn', 'byIdPath')) and
                all(stable.get(key) == recorded[key] for key in ('serial', 'wwn', 'byIdPath') if recorded.get(key)))

    def _start_backend_maintenance(self, request):
        unit = 'zstack-memory-backend-%s' % request['request_id']
        state, exit_status = self._executor_state(unit)
        if state == 'running':
            raise Converging('BACKEND_PREPARING')
        if state == 'exited':
            receipt = self._receipt('backend')
            if receipt.get('request_id') == request['request_id'] and receipt.get('stage') != 'FAILED_REQUIRES_REVIEW':
                self._finish_recorded_maintenance()
                return
            raise Rejected(self._retire_failed_executor(unit, receipt.get('reason') or 'BACKEND_MAINTENANCE_FAILED'))
        if state == 'unknown':
            raise Converging('BACKEND_EXECUTOR_STATE_UNKNOWN')
        if self._service_unit_state() not in ('inactive', 'failed'):
            raise Rejected('MEMORY_SERVICE_NOT_STOPPED')
        self._run_executor(unit, '--prepare-backend-maintenance', request)
        raise Converging('BACKEND_PREPARING')
