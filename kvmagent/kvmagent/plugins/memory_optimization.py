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
import threading
import time
import traceback
import errno
import fcntl
import shutil
from contextlib import closing, contextmanager
try:
    import http.client as stdlib_http
except ImportError:  # pragma: no cover - Python 2 deployment baseline
    import httplib as stdlib_http

from kvmagent import kvmagent
from kvmagent.plugins import memory_writeback_backends
from kvmagent.plugins.memory_writeback_backends import eligible, probe_writeback_backends, writeback_ready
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
    def __init__(self, reason):
        Exception.__init__(self, reason)
        self.reason = reason


class MemoryOptimizationPlugin(kvmagent.KvmAgent):
    STATE_PATH = '/memory/optimization/state'
    APPLY_PATH = '/memory/optimization/apply'
    MIGRATION_HOLD_PATH = '/memory/optimization/migration-hold'
    VM_EFFICIENCY_PATH = '/memory/optimization/vm-efficiency'
    ACCOUNTING_PATH = '/memory/optimization/accounting'
    WRITEBACK_BACKENDS_PATH = '/memory/optimization/writeback-backends'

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
    # Why the drain of the latest configuration was refused, until it goes through.
    MAINTENANCE_BLOCK = 'maintenance-block'
    KSM_PAGES_TO_SCAN = 2000
    KSM_SLEEP_MILLIS = 20
    MANAGED_ZRAM_UNIT = 'zram-memory.service'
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
    # A preparation whose executor has exited successfully; the Agent starts the service and finalizes it.
    FINALIZE_STAGES = ('AWAITING_SERVICE_READBACK', 'FINALIZING')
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
        # Preparation requests this Agent received and has not answered, including those waiting for the host lock.
        self._preparing_requests = []
        self._preparing_lock = threading.Lock()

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
        server = kvmagent.get_http_server()
        for path, handler in (
                (self.STATE_PATH, self.state),
                (self.APPLY_PATH, self.apply_request),
                (self.MIGRATION_HOLD_PATH, self.migration_hold),
                (self.VM_EFFICIENCY_PATH, self.vm_efficiency),
                (self.ACCOUNTING_PATH, self.accounting),
                (self.WRITEBACK_BACKENDS_PATH, self.writeback_backends)):
            server.register_async_uri(path, handler)

    def stop(self):
        pass

    def _retire_legacy_records(self):
        """Move an earlier Agent's operation journal aside; nothing reads it now."""
        legacy = [name for name in self._listdir(self.operation_dir)
                  if name not in ('applied-generation', 'accepted-generation', self.BACKEND_IDENTITY,
                                  self.MAINTENANCE_BLOCK, self.HOST_LOCK, 'executors')]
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
            try:
                os.makedirs(self.operation_dir, 0o700)
            except OSError as exc:
                if exc.errno != errno.EEXIST or not os.path.isdir(self.operation_dir):
                    raise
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

    @contextmanager
    def _preparing(self, request_id):
        with self._preparing_lock:
            self._preparing_requests.append(request_id)
        try:
            yield
        finally:
            with self._preparing_lock:
                self._preparing_requests.remove(request_id)

    def _preparation_received(self, request_id):
        with self._preparing_lock:
            return request_id in self._preparing_requests

    @staticmethod
    def _unreadable_evidence(host_uuid, request_id, path, exc):
        """Evidence that cannot be read proves nothing either way, so the request stays for a later check."""
        logger.error('Host[%s] writeback request %s: checking whether it changed nothing failed (evidence read %s): %s'
                     % (host_uuid, request_id, path, exc))
        return None

    def _backend_exit_evidence(self, host_uuid, unit, request_id):
        """Whether a request's executor got past its checks: True, False, or None when that cannot be read.

        The executor creates its request directory before it archives anything or writes this request's
        receipt, so the directory or a receipt it printed for this request shows it got that far. Before
        the directory it only sets aside records of an earlier preparation (an unreset failed receipt, the
        pool record of an earlier boot) and touches no disk."""
        state_dir = self._service_state_dir()
        if state_dir is not None:
            path = os.path.join(state_dir, 'backend-maintenance', request_id)
            try:
                os.lstat(path)
                return True
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    return self._unreadable_evidence(host_uuid, request_id, path, exc)
        # The printed receipt is the Agent's own file; it is kept when the service is removed.
        path = os.path.join(self.operation_dir, 'executors', '%s.receipt' % unit)
        printed = b''
        try:
            with open(path, 'rb') as stream:
                printed = stream.read()
        except (IOError, OSError) as exc:
            if exc.errno != errno.ENOENT:
                return self._unreadable_evidence(host_uuid, request_id, path, exc)
        if printed.strip():
            try:
                printed = json.loads(printed.decode('utf-8'))
                if not isinstance(printed, dict):
                    raise ValueError('invalid receipt %r' % (printed,))
            except ValueError as exc:
                # Includes a receipt whose bytes do not decode.
                return self._unreadable_evidence(host_uuid, request_id, path, exc)
            # A refusal prints the zero receipt or the earlier request's receipt.
            if printed.get('request_id') == request_id and printed.get('stage'):
                return True
        if state_dir is None:
            if self._managed_service_installed() or os.path.exists(self.service_binary):
                logger.error('host %s writeback request %s: the ZRAM service state directory in %s is unreadable or '
                             'unset; the request stays unconfirmed' % (host_uuid, request_id, self.zram_config_path))
                return None
            # The executor is the service's binary. Without the service its request directory cannot be
            # read, so only a request this Agent never launched is known to have changed nothing.
            path = os.path.join(self.operation_dir, 'executors', '%s.request' % unit)
            if os.path.lexists(path):
                logger.error('host %s writeback request %s: it was launched (%s) and the service that ran it is '
                             'gone with its state directory; the request stays unconfirmed'
                             % (host_uuid, request_id, path))
                return None
        return False

    def _launched_in_earlier_boot(self, unit, request_id):
        """Whether the request the Agent wrote for this executor names a boot other than the current one."""
        path = os.path.join(self.operation_dir, 'executors', '%s.request' % unit)
        try:
            with open(path, 'r') as stream:
                boot = json.load(stream).get('expected_host_boot_id')
        except (IOError, OSError) as exc:
            if exc.errno != errno.ENOENT:
                self._unreadable_evidence(self._load_host_uuid(), request_id, path, exc)
            return False
        except (ValueError, AttributeError) as exc:
            self._unreadable_evidence(self._load_host_uuid(), request_id, path, exc)
            return False
        current = self._current_boot_id()
        return bool(current) and isinstance(boot, STRING_TYPES) and boot not in ('', current)

    def _backend_refusal_path(self, request_id):
        return os.path.join(self.operation_dir, 'executors', 'zstack-memory-backend-%s.refused' % request_id)

    def _backend_refusal(self, request_id):
        """The recorded answer that this request failed, or None.

        A record that cannot be parsed still refuses the request, but it no longer shows how the request
        ended, so what it returns names no stage."""
        path = self._backend_refusal_path(request_id)
        try:
            with open(path, 'rb') as stream:
                recorded = stream.read()
        except (IOError, OSError) as exc:
            if exc.errno != errno.ENOENT:
                raise
            return None
        try:
            refusal = json.loads(recorded.decode('utf-8'))
            if not isinstance(refusal, dict) or not isinstance(refusal.get('reason'), STRING_TYPES) \
                    or not refusal['reason']:
                raise ValueError('invalid record %r' % (refusal,))
        except ValueError as exc:
            # Includes a record whose bytes do not decode.
            logger.error('Host[%s] writeback request %s: its refusal record %s cannot be parsed and refuses it for '
                         'the default reason: %s' % (self._load_host_uuid(), request_id, path, exc))
            refusal = {'request_id': request_id, 'reason': 'BACKEND_MAINTENANCE_FAILED'}
        return refusal

    def _record_backend_refusal(self, request_id, stage, reason):
        refusal = {'request_id': request_id, 'stage': stage, 'reason': reason,
                   'host_boot_id': self._current_boot_id()}
        self._atomic_write(self._backend_refusal_path(request_id), json.dumps(refusal).encode('utf-8'))
        return refusal

    def _failed_backend_request(self, host_uuid, request_id):
        """How a request without a receipt of its own ended, once that is recorded; None while it is not known.

        A request whose executor never ran, or stopped before its checks passed, changed nothing:
        FAILED_BEFORE_CHANGE. One that got past them and has no receipt left has failed for good,
        FAILED_REQUIRES_REVIEW, once its executor exited non-zero or was launched in an earlier boot: a
        request runs only in the boot it names. Nothing is decided while a prepare for it is in flight, and
        the answer is recorded under the host lock before it is given, so a prepare for this request
        arriving later cannot start it."""
        unit = 'zstack-memory-backend-%s' % request_id
        step = 'refusal record read'
        try:
            refusal = self._backend_refusal(request_id)
            if refusal:
                if (refusal.get('request_id') != request_id or
                        refusal.get('stage') not in ('FAILED_BEFORE_CHANGE', 'FAILED_REQUIRES_REVIEW')):
                    # It still refuses the request, but cannot show how the request ended.
                    logger.error('Host[%s] writeback request %s: its refusal record %s does not show how it ended '
                                 '(%r); the request stays unconfirmed'
                                 % (host_uuid, request_id, self._backend_refusal_path(request_id), refusal))
                    return None
                # The record keeps refusing this request after a reboot, so it holds in the current boot.
                return dict(refusal, host_boot_id=self._current_boot_id())
            executor, status = self._executor_state(unit)
            failed = executor == 'exited' and isinstance(status, INTEGER_TYPES) and status != 0
            if (not failed and executor != 'absent') or self._preparation_received(request_id):
                return None
            step = 'host lock'
            with self._host_lock(wait_seconds=0):
                receipt = self._receipt('backend')
                if ((isinstance(receipt, dict) and receipt.get('request_id') == request_id)
                        or self._preparation_received(request_id)):
                    return None
                executor, status = self._executor_state(unit)
                failed = executor == 'exited' and isinstance(status, INTEGER_TYPES) and status != 0
                if not failed and executor != 'absent':
                    return None
                evidence = self._backend_exit_evidence(host_uuid, unit, request_id)
                if evidence is None:
                    return None
                if not evidence:
                    stage = 'FAILED_BEFORE_CHANGE'
                    reason = self._executor_error(unit, 'BACKEND_MAINTENANCE_FAILED' if failed
                                                  else 'BACKEND_PREPARATION_NOT_STARTED')
                elif failed:
                    stage, reason = 'FAILED_REQUIRES_REVIEW', self._executor_error(unit, 'BACKEND_MAINTENANCE_FAILED')
                elif self._launched_in_earlier_boot(unit, request_id):
                    stage, reason = 'FAILED_REQUIRES_REVIEW', 'BACKEND_MAINTENANCE_BOOT_ID_MISMATCH'
                else:
                    return None
                step = 'refusal record write'
                return self._record_backend_refusal(request_id, stage, reason)
        except Converging:
            # A busy Host is checked again on a later query.
            return None
        except (IOError, OSError, ValueError) as exc:
            logger.error('Host[%s] writeback request %s: checking whether it changed nothing failed (%s): %s'
                         % (host_uuid, request_id, step, exc))
            return None

    def _finish_interrupted_backend_request(self, host_uuid, request_id):
        """Finish the request a takeover query names once its executor left only the Agent's steps.

        No prepare is resent for an interrupted preparation, and the management node holds the Host's
        configuration back while its outcome is unknown, so nothing else starts the service and finalizes.
        A request whose executor exited at a step only it advances is over for good: as a prepare would
        find, it is left for review. That is recorded before it is answered, so a later prepare for this
        request cannot start it. Returns True once the request is recorded as failed."""
        step = 'host lock'
        try:
            if self._preparation_received(request_id):
                return False
            with self._host_lock(wait_seconds=0):
                step = 'receipt read'
                receipt = self._receipt('backend')
                if (receipt.get('request_id') != request_id or
                        receipt.get('host_boot_id') not in (None, '', self._current_boot_id()) or
                        self._preparation_received(request_id)):
                    return False
                if receipt.get('stage') in self.FINALIZE_STAGES:
                    step = 'finalize'
                    self._finish_recorded_maintenance()
                    return False
                if not self._maintenance_abandoned('backend', receipt):
                    return False
                step = 'refusal record write'
                if self._backend_refusal(request_id) is None:
                    unit = 'zstack-memory-backend-%s' % request_id
                    reason = self._executor_error(unit, 'BACKEND_MAINTENANCE_REQUIRES_REVIEW')
                    logger.error('Host[%s] writeback request %s: its executor exited at stage %s, which only it '
                                 'advances; the request failed (%s) and is left for review'
                                 % (host_uuid, request_id, receipt.get('stage'), reason))
                    self._record_backend_refusal(request_id, 'FAILED_REQUIRES_REVIEW', reason)
                return True
        except Converging as exc:
            logger.info('Host[%s] writeback request %s is not finished yet (%s); a later query tries again'
                        % (host_uuid, request_id, exc.reason))
        except (IOError, OSError, ValueError, RuntimeError, Rejected, stdlib_http.HTTPException) as exc:
            logger.error('Host[%s] writeback request %s: finishing its preparation failed (%s), a later query '
                         'tries again: %s\n%s' % (host_uuid, request_id, step, exc, traceback.format_exc()))
        return False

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

    def _blocked_reason(self, generation, reason):
        """While a refused drain of this generation is retried, its steps (restarting the service, waiting
        behind the maintenance fence, draining again) are not why the configuration has not taken effect."""
        if reason != 'MAINTENANCE_BLOCKS_ACTIVATION':
            return reason
        try:
            block = self._maintenance_block(generation)
        except Converging:
            return reason
        return block['reason'] if block and block.get('generation') == generation else reason

    def _maintenance_block(self, generation):
        path = os.path.join(self.operation_dir, self.MAINTENANCE_BLOCK)
        try:
            with open(path, 'r') as stream:
                block = json.load(stream)
        except (IOError, OSError) as exc:
            if exc.errno == errno.ENOENT:
                return None
            logger.error('Host[%s] reading the drain refusal record %s for generation %s failed (read): %s'
                         % (self._load_host_uuid(), path, generation, exc))
            raise Converging('MAINTENANCE_BLOCK_STATE_UNKNOWN')
        except ValueError as exc:
            logger.error('Host[%s] reading the drain refusal record %s for generation %s failed (parse): %s'
                         % (self._load_host_uuid(), path, generation, exc))
            raise Converging('MAINTENANCE_BLOCK_STATE_UNKNOWN')
        valid = isinstance(block, dict) and isinstance(block.get('reason'), STRING_TYPES) \
            and isinstance(block.get('generation'), INTEGER_TYPES) and not isinstance(block.get('generation'), bool)
        if not valid:
            logger.error('Host[%s] reading the drain refusal record %s for generation %s failed (content): '
                         'invalid record %r' % (self._load_host_uuid(), path, generation, block))
            raise Converging('MAINTENANCE_BLOCK_STATE_UNKNOWN')
        return block

    def _record_maintenance_block(self, generation, reason):
        path = os.path.join(self.operation_dir, self.MAINTENANCE_BLOCK)
        try:
            self._atomic_write(path, json.dumps({'generation': generation, 'reason': reason}).encode('utf-8'))
        except (IOError, OSError) as exc:
            logger.error('Host[%s] recording why the drain of generation %s was refused (%s) in %s failed (write): %s'
                         % (self._load_host_uuid(), generation, reason, path, exc))
            raise Rejected('MAINTENANCE_BLOCK_RECORD_FAILED')

    def _clear_maintenance_block(self, generation):
        path = os.path.join(self.operation_dir, self.MAINTENANCE_BLOCK)
        try:
            os.remove(path)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                logger.error('Host[%s] clearing the drain refusal record %s for generation %s failed (clear): %s'
                             % (self._load_host_uuid(), path, generation, exc))
                raise Rejected('MAINTENANCE_BLOCK_RECORD_FAILED')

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
        return self._reply({'success': True, 'status': 'Succeeded', 'hostUuid': host_uuid,
                            'state': self._observe()})

    @kvmagent.replyerror
    def apply_request(self, req):
        return self._reply(self.apply(self._request_body(req)))

    def apply(self, command):
        """Converge the host to the desired configuration; safe to resend."""
        generation = command.get('generation') if isinstance(command, dict) else None
        result = {'generation': generation}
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
                block = self._maintenance_block(generation)
                if block and block.get('generation') != generation:
                    self._clear_maintenance_block(generation)
                self._converge(desired, generation)
                self._clear_maintenance_block(generation)
                self._record_applied_generation(generation)
            result.update({'success': True, 'status': 'Succeeded'})
        except Converging as exc:
            result.update({'success': True, 'status': 'Converging', 'reasonCode': self._blocked_reason(generation, exc.reason),
                           'retryAfterSeconds': exc.retry_after})
        except Rejected as exc:
            result.update({'success': False, 'status': 'Failed', 'reasonCode': self._blocked_reason(generation, exc.reason)})
        except Exception as exc:
            logger.error('Host[%s] memory optimisation apply of generation[%s] did not complete: %s' %
                         (self._load_host_uuid(), generation, exc))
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
            # The applied generation above stays as recorded; only the read-back is missing.
            logger.error('Host[%s] could not read back the state after applying generation[%s]: %s' %
                         (self._load_host_uuid(), generation, exc))
            result['state'] = {'reason': str(exc)}
        return result

    @staticmethod
    def _desired(value):
        if not isinstance(value, dict) or value.get('control') not in ('active', 'paused', 'drained'):
            raise Rejected('INVALID_DESIRED_CONFIGURATION')
        desired = {'control': value['control']}
        for section, fields in (('ksm', ('enabled', 'zeroPagesEnabled')),
                                ('zram', ('enabled', 'logicalCapacityBytes', 'ramLimitBytes')),
                                ('writeback', ('enabled',))):
            given = value.get(section) or {}
            if not isinstance(given, dict):
                raise Rejected('INVALID_DESIRED_CONFIGURATION')
            desired[section] = {}
            for field in fields:
                item = given.get(field)
                if field.endswith('Bytes'):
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
                    result = self._service('migration-hold', {
                        'action': command.get('holdAction', 'acquire'),
                        'operation_id': command.get('operationUuid'),
                        'pool_generation': command.get('poolGeneration', '')})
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
            participation = command.get('participation') or 'allow'
            # Platform allow/inherit is the service's durable auto rule; deny excludes the VM.
            mode = 'deny' if participation == 'deny' else 'auto'
            result = self._service('vm-policy', {'expected_instance_generation': generation,
                                                 'mode': mode, 'cpu_rule': command.get('cpuRule')},
                                   resource=vm_uuid)
            reply.update({'success': True, 'status': 'Succeeded', 'state': result})
        except Rejected as exc:
            reply.update({'success': False, 'status': 'Failed', 'reasonCode': exc.reason, 'state': {}})
        except Exception as exc:
            reply.update({'success': False, 'status': 'Failed', 'reasonCode': 'VM_POLICY_FAILED',
                          'reason': str(exc), 'state': {}})
        return self._reply(reply)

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
            if isinstance(command, dict) and command.get('action') == 'prepare' and not self._load_host_uuid():
                # A restarted Agent learns its Host when the management node reconnects. Until then it cannot
                # tell whose request this is, and the executor of an earlier one may still be at work.
                return self._reply({'operationUuid': command.get('operationUuid'), 'success': True,
                                    'status': 'Converging', 'reasonCode': 'HOST_IDENTITY_UNKNOWN',
                                    'retryAfterSeconds': self.PROGRESS_RETRY_SECONDS})
            self._check_host(command)
            if command.get('action') == 'prepare':
                return self._reply(self._prepare_writeback(command))
            operation, generation = command.get('operationUuid'), command.get('generation')
            # A management node that took over a preparation names it to learn how it ended.
            request_id, ended = None, False
            if (isinstance(operation, STRING_TYPES) and re.match(r'^[0-9a-f]{32}\Z', operation)
                    and isinstance(generation, INTEGER_TYPES) and not isinstance(generation, bool)
                    and generation > 0):
                request_id = 'backend-%d-%s' % (generation, operation[:16])
                ended = self._finish_interrupted_backend_request(host_uuid, request_id)
            capabilities = self.discover_capabilities()
            unit_state = self._service_unit_state() if self._reclaim_capability_unknown(capabilities) else None
            unknown = self._writeback_capability_unknown_during_stop(capabilities, unit_state)
            unsupported = self._writeback_unsupported(capabilities, unit_state)
            if unsupported:
                # The Host's own verdict, not a disk list it cannot have.
                state = {'hostUuid': host_uuid, 'status': 'UNSUPPORTED', 'reasons': unsupported,
                         'preparationReasons': unsupported, 'candidates': []}
                if request_id:
                    # How the named request ended is still read from this Host.
                    state['bootId'] = self._current_boot_id()
                    try:
                        state['maintenance'] = self._receipt('backend')
                    except Converging as exc:
                        logger.error('Host[%s] writeback request %s: its receipt cannot be read (%s); the request '
                                     'stays unconfirmed and a later query reads it again'
                                     % (host_uuid, request_id, exc.reason))
            else:
                state = self._writeback_inventory(host_uuid)
                if unknown and not self._writeback_capability_proven(capabilities, state):
                    reasons = list(state.get('preparationReasons') or [])
                    if 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN' not in reasons:
                        reasons.append('SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
                    state.update({'canPrepare': False, 'preparationReasons': reasons})
            if request_id and isinstance(state, dict):
                receipt = state.get('maintenance')
                if ended or not isinstance(receipt, dict) or receipt.get('request_id') != request_id:
                    failed = self._failed_backend_request(host_uuid, request_id)
                    if failed:
                        state['maintenance'] = failed
            result = {'success': True, 'status': 'Succeeded', 'hostUuid': host_uuid, 'state': state}
        except Rejected as exc:
            result = {'success': False, 'status': 'Failed', 'reasonCode': exc.reason,
                      'state': {}, 'hostUuid': host_uuid}
        except Exception as exc:
            result = {'success': False, 'status': 'Failed', 'reasonCode': 'WRITEBACK_INVENTORY_FAILED',
                      'reason': str(exc), 'state': {}, 'hostUuid': host_uuid}
        return self._reply(result)

    def _writeback_unsupported(self, capabilities=None, unit_state=None):
        """WRITEBACK_UNSUPPORTED and its cause when the Host is known not to support writeback, else None."""
        capabilities = capabilities or self.discover_capabilities()
        if capabilities.get('supported') is False:
            return ['WRITEBACK_UNSUPPORTED', capabilities.get('reasonCode') or 'ZRAM_WRITEBACK_UNAVAILABLE']
        if capabilities.get('writeback') is False and capabilities.get('zram') is False:
            cause = capabilities.get('zramReasonCode')
            if cause != 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN':
                return ['WRITEBACK_UNSUPPORTED', cause or 'ZRAM_WRITEBACK_UNAVAILABLE']
            if self._writeback_capability_unknown_during_stop(capabilities, unit_state):
                return None
            return ['WRITEBACK_UNSUPPORTED', cause]
        # A drain deliberately stops the managed service. Its kernel reclaim
        # qualification is unknown until activation, as in _converge; that is
        # not a negative writeback verdict during offline preparation.
        if self._writeback_capability_unknown_during_stop(capabilities, unit_state):
            return None
        if capabilities.get('writeback') is not False:
            return None
        return ['WRITEBACK_UNSUPPORTED', 'ZRAM_WRITEBACK_UNAVAILABLE']

    @staticmethod
    def _reclaim_capability_unknown(capabilities):
        interfaces = capabilities.get('interfaces') or {}
        return (capabilities.get('zramReasonCode') == 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN'
                and interfaces.get('cgroupv2') and interfaces.get('memory_reclaim'))

    def _writeback_capability_unknown_during_stop(self, capabilities, unit_state=None):
        return (self._reclaim_capability_unknown(capabilities)
                and (unit_state if unit_state is not None else self._service_unit_state()) in ('inactive', 'failed'))

    @staticmethod
    def _writeback_capability_proven(capabilities, inventory):
        interfaces = capabilities.get('interfaces') or {}
        pool_generation = inventory.get('poolGeneration')
        has_pool = pool_generation not in (None, '', 'none')
        proven_absent = (pool_generation == 'none' and inventory.get('canPrepare') is True
                         and not inventory.get('preparationReasons'))
        return bool(interfaces.get('zram_writeback') and (has_pool or proven_absent))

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
        'lifecycle-pause': ('POST', '/v1/lifecycle/pause', True),
        'lifecycle-activate-maintenance': ('POST', '/v1/lifecycle/activate-maintenance', True),
        'migration-hold': ('POST', '/v1/migration-hold', True),
        'backend-maintenance-finalize': ('POST', '/v1/backend-maintenance/finalize', True),
        'zram-pool-maintenance-finalize': ('POST', '/v1/zram-pool-maintenance/finalize', True),
        'tuning': ('PUT', '/v1/zram/tuning', True),
        'capacity': ('PUT', '/v1/zram/config', True),
        'host-cpu': ('PUT', '/v1/efficiency/policy', True),
        'vm-policy': ('PUT', '/v1/vms/%s/efficiency', True),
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
            swapping = self._managed_zram_swap_active(device)
        except (IOError, OSError, ValueError, IndexError, AttributeError):
            return False
        return bool(device) and disksize == '0' and memory_limit == '0' and backing == 'none' and not swapping

    def _managed_zram_swap_active(self, device=None):
        """Whether the configured, service-owned ZRAM device is still enabled as swap."""
        device = device or self._read_service_config().get('device') or ''
        if not device:
            raise ValueError('SERVICE_ZRAM_DEVICE_UNKNOWN')
        with open(self.PROC_SWAPS_PATH) as stream:
            return any(line.split()[:1] == [device] for line in stream.readlines()[1:])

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
        except (IOError, OSError, ValueError) as exc:
            logger.warn('the ZRAM service configuration %s cannot be read: %s' % (self.zram_config_path, exc))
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

    def _read_ksm_conf(self):
        """The customer's ksmtuned.conf as written: Python 3 text mode would turn its CRLF line ends into LF."""
        try:
            with open(self.KSM_CONF, 'rb') as stream:
                data = stream.read()
        except IOError as exc:
            if exc.errno != errno.ENOENT:
                raise
            return ''
        return data if isinstance(data, str) else data.decode('utf-8')

    def _release_ksm_config(self):
        """An unmanaged KSM keeps its running state; only the block this Agent added leaves the file.

        ksmtuned reads the file only when it starts, so a running ksmtuned is restarted to drop the block.
        The restart is recorded before the block leaves the file and cleared once it succeeds, so a failed
        restart is retried on the next pass; the record is under /run, as a reboot starts ksmtuned afresh."""
        existing = self._read_ksm_conf()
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
        restart = os.path.join(os.path.dirname(self.KSM_LOCK), self.KSM_TUNED_RESTART)
        if enabled is False:
            # Stopping comes first: a ksmtuned.conf the Agent cannot render must not keep KSM running.
            subprocess.check_call(['systemctl', 'stop', self.KSM_TUNED_UNIT])
            subprocess.check_call(['systemctl', 'stop', self.KSM_UNIT])
            # Stopping ksmtuned on purpose replaces a restart still owed.
            if os.path.exists(restart):
                os.remove(restart)
            self._write_ksm_sysfs('run', '0')
        if enabled is not None:
            skipped = None
            try:
                with open('/proc/meminfo', 'r') as stream:
                    memtotal_kb = parse_memtotal_kb(stream.read())
                existing = self._read_ksm_conf()
                content = render_config(existing, 1, pages, native_sleep_msec(sleep, memtotal_kb))
            except NativeKsmConfigError as exc:
                if enabled:
                    raise Rejected(str(exc))
                skipped = exc
            except (IOError, OSError) as exc:
                if enabled:
                    raise
                skipped = exc
            if skipped is not None:
                # KSM is already stopped; the managed block stays until the file can be rendered again.
                logger.error('Host[%s] stopped KSM but cannot update %s: %s' %
                             (self._load_host_uuid(), self.KSM_CONF, skipped))
                content = existing = None
            if enabled:
                if content != existing:
                    if current_tuned == 'active':
                        # As in _release_ksm_config, the restart is recorded before the file changes.
                        self._atomic_write(restart, b'')
                    self._publish_ksm_config(content)
                subprocess.check_call(['systemctl', 'start', self.KSM_UNIT])
                # ksmtuned waits for its first monitor interval; apply the values now.
                self._write_ksm_sysfs('pages_to_scan', str(pages))
                self._write_ksm_sysfs('sleep_millisecs', str(sleep))
                self._write_ksm_sysfs('run', '1')
                if current_tuned != 'active':
                    subprocess.check_call(['systemctl', 'start', self.KSM_TUNED_UNIT])
                elif os.path.exists(restart):
                    # ksmtuned reads its configuration when it starts.
                    subprocess.check_call(['systemctl', 'restart', self.KSM_TUNED_UNIT])
                if os.path.exists(restart):
                    os.remove(restart)
            elif content != existing:
                self._publish_ksm_config(content)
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
        if not os.path.exists(self.service_binary):
            state_dir = self._service_state_dir()
            receipt_name = {'pool': 'zram-pool-maintenance/current.json',
                            'backend': 'backend-maintenance/current.json'}[kind]
            if state_dir is not None:
                try:
                    os.lstat(os.path.join(state_dir, receipt_name))
                except OSError as exc:
                    if exc.errno == errno.ENOENT:
                        return {'stage': 'NOT_STARTED'}
            elif not self._managed_service_installed():
                # A Host without the service has no receipt of it.
                return {'stage': 'NOT_STARTED'}
        argument = {'pool': '--zram-pool-preparation-status', 'backend': '--backend-maintenance-status'}[kind]
        try:
            receipt = json.loads(self._bounded_command_output(
                [self.service_binary, '--config', self.zram_config_path, argument], 30))
        except (IOError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
            raise Converging('%s_MAINTENANCE_STATUS_UNKNOWN' % kind.upper())
        if not isinstance(receipt, dict) or not receipt.get('stage'):
            raise Converging('%s_MAINTENANCE_STATUS_UNKNOWN' % kind.upper())
        return receipt

    def _observe(self):
        """Report the host as it is; unknown values are omitted, never zero."""
        state = {'bootId': self._current_boot_id(), 'sampleTime': int(time.time() * 1000),
                 'appliedGeneration': self._applied_generation()}
        try:
            state['capabilities'] = self.discover_capabilities()
        except Exception as exc:
            logger.error('Host[%s] failed to observe memory optimization capabilities: %s' % (self._load_host_uuid(), exc))
            state['capabilities'] = {'supported': None, 'reasonCode': 'CAPABILITY_UNKNOWN', 'reason': str(exc)}
        try:
            state['ksm'] = self._observe_ksm()
        except Exception as exc:
            logger.error('Host[%s] failed to observe KSM: %s' % (self._load_host_uuid(), exc))
            state['ksm'] = {'reason': str(exc)}
        unit = self._service_unit_state() if self._managed_service_installed() else 'absent'
        zram = {'serviceState': unit}
        state['zram'] = zram
        native_vms = None
        if unit == 'active' and self._service_available():
            try:
                status = self._service('status')
                pool = status.get('host_zram') or {}
                lifecycle = status.get('lifecycle') or {}
                pool_generation = pool.get('pool_generation') or None
                if not pool_generation and self._no_recorded_pool() and self._zram_device_reset():
                    pool_generation = 'none'
                zram.update({'poolGeneration': pool_generation,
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
                # Fields read before the failure are kept; the rest stay unknown.
                logger.error('Host[%s] failed to observe the ZRAM service: %s' % (self._load_host_uuid(), exc))
                zram['reason'] = str(exc)
        elif unit in ('inactive', 'failed'):
            # The stopped service cannot report its pool. Only a reset kernel device and
            # missing service record prove there is no pool; all other cases stay unknown.
            if self._no_recorded_pool() and self._zram_device_reset():
                zram['poolGeneration'] = 'none'
        state['control'] = self._observed_control(unit, zram)
        state['managed'] = unit == 'active'
        state['vms'], state['inventoryComplete'] = self._complete_vm_inventory(native_vms)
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
                    if isinstance(native, dict) and native.get('state') == self.DRAINED:
                        if self._managed_zram_swap_active():
                            return 'unknown'
                        return 'drained'
                    if isinstance(native, dict) and str(native.get('error') or '').startswith(
                            'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT'):
                        # After a reboot the service stays down until the next apply reclaims its backend.
                        return 'unknown'
            except Converging:
                return 'unknown'
            except (IOError, OSError, ValueError, AttributeError):
                return 'unknown'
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
        # A running service with an unknown reclaim verdict must keep the request pending.
        unknown = self._reclaim_capability_unknown(capabilities)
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
        if not self._managed_service_installed():
            return
        if not self._managed_service_never_used():
            # A maintenance step the service has recorded is finished before anything else.
            self._finish_recorded_maintenance()
        unit = self._service_unit_state()
        if unit == 'starting':
            raise Converging('SERVICE_STARTING')
        if unit == 'active' and unknown and (zram_wanted or writeback_wanted) and control == 'active':
            raise Converging('SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
        if unit == 'active' and self._drained_while_running():
            if self._observing_after_start():
                # Still observing after its start, the service sets aside an earlier boot's pool and fence itself.
                raise Converging('WAITING_FOR_POOL', self.WAIT_RETRY_SECONDS)
            # Started over a drained pool (by hand, or at boot): rebuild it stopped, as any drained pool.
            self._bounded_command_output(['systemctl', 'stop', self.MANAGED_ZRAM_UNIT], 60)
            unit = self._service_unit_state()
            if unit not in ('inactive', 'failed'):
                raise Converging('SERVICE_STOPPING')
            if not self._is_drained():
                raise Rejected('MAINTENANCE_BLOCKS_ACTIVATION')
        if (unit in ('inactive', 'failed') and (zram_wanted or desired['zram']['enabled'] is False)
                and self._backend_reclaim_required()):
            if zram_wanted and desired['writeback']['enabled'] is not False:
                # A reboot left the backend claimed in the earlier boot; prepare the same disk again.
                self._start_backend_maintenance(self._reboot_backend_request(generation))
            else:
                # Without writeback, or without ZRAM, the Host does not claim the disk again; a later
                # writeback needs the disk prepared again.
                self._release_backend_config()
        drained = unit in ('inactive', 'failed') and self._is_drained()
        if drained:
            # The drain went through; whatever refused it before no longer holds.
            self._clear_maintenance_block(generation)
        if unknown and control == 'paused' and zram_wanted:
            if unit == 'active':
                self._converge_service(desired, generation, control, capabilities)
            raise Converging('SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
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
        if zram_wanted and control == 'active':
            capabilities = self._ensure_service(capabilities)
            unknown = self._reclaim_capability_unknown(capabilities)
            if not capabilities.get('zram') and not unknown:
                desired['zram'] = dict.fromkeys(desired['zram'])
                desired['writeback'] = {'enabled': None}
                zram_wanted = False
                writeback_wanted = False
            if unknown and (zram_wanted or writeback_wanted):
                raise Converging('SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
        device = self._previous_backend_device()
        if writeback_wanted and device and self._backend_identity().get('device') != device:
            # A backend prepared before its identity was kept, or on another disk: record it while it is active.
            self._writeback_inventory(self._load_host_uuid())
        self._converge_service(desired, generation, control, capabilities)

    def _is_drained(self):
        native = self._drain_check()
        if not isinstance(native, dict) or native.get('state') != self.DRAINED:
            return False
        try:
            return not self._managed_zram_swap_active()
        except (IOError, OSError, ValueError, AttributeError):
            return False

    def _observing_after_start(self):
        reason = str((self._service('status').get('host_zram') or {}).get('reason') or '')
        return reason.endswith('STARTUP_OBSERVATION_IN_PROGRESS')

    def _drained_while_running(self):
        """The service waits behind a drain fence no preparation has lifted, with no pool."""
        if not self._service_available():
            return False
        status = self._service('status')
        return (status.get('maintenance_blocks_activation') is True and
                not (status.get('host_zram') or {}).get('pool_generation'))

    def _ensure_service(self, capabilities):
        probe_again = False
        if self._managed_service_never_used() or capabilities.get('serviceActivationRequired'):
            self._activate_managed_service()
            probe_again = True
        self._ensure_swappiness()
        unit = self._service_unit_state()
        if unit != 'active':
            self._start_service()
            probe_again = True
        if probe_again:
            capabilities = self.discover_capabilities()
        if self._reclaim_capability_unknown(capabilities) or not capabilities.get('zram'):
            return capabilities
        self._authorize_reclaim()
        return capabilities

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
        config_changed = False
        if config.get('managed') is not True:
            raise Rejected('SERVICE_CONFIG_NOT_MANAGED')

        def running_mode():
            try:
                status = self._service('status')
            except (IOError, OSError, RuntimeError, Rejected, ValueError, stdlib_http.HTTPException) as exc:
                # Still retried, but told apart from a service that is only starting.
                logger.error('Host[%s] failed to read the running mode of unit[%s] while authorizing reclaim: %s' %
                             (self._load_host_uuid(), self.MANAGED_ZRAM_UNIT, exc))
                raise Converging('SERVICE_STATUS_UNAVAILABLE')
            return status.get('mode')

        if config.get('mode') == 'reclaim' and config.get('resource_authorized') is True:
            service_mode = running_mode()
            if service_mode == 'reclaim':
                return
            if service_mode != 'observe':
                raise Converging('SERVICE_STARTING')
        elif config.get('mode') == 'observe' and config.get('resource_authorized') is False:
            config['mode'] = 'reclaim'
            config['resource_authorized'] = True
            self._atomic_write(self.zram_config_path,
                               json.dumps(config, sort_keys=True, indent=2).encode('utf-8') + b'\n')
            config_changed = True
        else:
            raise Rejected('SERVICE_CONFIG_UNEXPECTED')
        command = ['systemctl', 'restart', self.MANAGED_ZRAM_UNIT]
        try:
            self._bounded_command_output(command, 30)
        except (IOError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            logger.error('Host[%s] failed to restart unit[%s] with command[%s]: %s' %
                         (self._load_host_uuid(), self.MANAGED_ZRAM_UNIT, command, exc))
            raise Converging('SERVICE_STARTING')
        if config_changed:
            raise Converging('SERVICE_STARTING')
        if running_mode() != 'reclaim':
            raise Converging('SERVICE_STARTING')

    def _converge_service(self, desired, generation, control, capabilities):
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
        if control == 'paused' and self._reclaim_capability_unknown(capabilities):
            pending_capacity = False
            if not changes and managed and efficiency and pool_generation:
                capacity_state = self._service('capacity-state')
                pending_capacity = capacity_state.get('apply_state') not in (None, 'APPLIED')
            if cpu.get('efficiency_enabled') is True:
                self._set_efficiency(cpu, EfficiencyMode.DISABLED)
            if lifecycle.get('paused') is not True:
                self._service('lifecycle-pause', {'action': 'pause'})
            if changes or pending_capacity:
                raise Converging('SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
            return
        if changes and cpu.get('efficiency_enabled') is True:
            # Stop reclaim while the pool, tuning or VM scope change underneath it.
            self._set_efficiency(cpu, EfficiencyMode.DISABLED)
        if 'capacity' in changes:
            self._service('capacity', {
                'logical_capacity': self._capacity_value(zram['logicalCapacityBytes']),
                'physical_memory_limit': self._capacity_value(zram['ramLimitBytes'])})
        if 'tuning' in changes:
            self._set_writeback(WritebackMode.ENABLED if tuned['enabled'] is True else WritebackMode.DISABLED)
        if control == 'paused':
            # A paused Host stops reclaim; a capacity still to apply waits for Resume to drain and rebuild.
            self._set_efficiency(cpu, EfficiencyMode.DISABLED)
            if lifecycle.get('paused') is not True:
                self._service('lifecycle-pause', {'action': 'pause'})
            return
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
        if lifecycle.get('paused') is True:
            if activating:
                # A rebuilt pool opens only through the service's activation checks.
                self._activate_after_maintenance(generation)
            elif not prepared:
                self._service('lifecycle-pause', {'action': 'resume'})
        if zram['enabled'] is True and not pool_generation:
            pool = self._service('status').get('host_zram') or {}
            if not pool.get('pool_generation'):
                state, exit_status = self._executor_state('zstack-memory-drain-%d' % generation)
                if state == 'exited' and exit_status != 0:
                    # The drain of this generation was refused before the service started again without its
                    # pool; record and report why, as the drain step does.
                    self._drain(generation)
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
                self._clear_maintenance_block(generation)
                return
            reason = self._retire_failed_executor(unit, 'DRAIN_FAILED')
            self._record_maintenance_block(generation, reason)
            raise Rejected(reason)
        if state == 'unknown':
            raise Converging('DRAIN_EXECUTOR_STATE_UNKNOWN')
        if self._service_unit_state() in ('inactive', 'failed') and not self._is_drained():
            # Only the running service keeps the Host disabled for the drain and sets aside an earlier
            # boot's pool; the drain step refuses both while it is stopped.
            self._start_service()
        if self._service_unit_state() == 'active':
            status = self._service('status')
            pool = (status.get('host_zram') or {}).get('pool_generation')
            self._service('lifecycle-pause', {'action': 'pause'})
            self._set_efficiency(self._service('host-cpu-state'), EfficiencyMode.DISABLED)
            if not pool and not self._no_recorded_pool():
                if self._observing_after_start():
                    raise Converging('WAITING_FOR_POOL', self.WAIT_RETRY_SECONDS)
                raise Rejected('DRAIN_POOL_IDENTITY_UNKNOWN')
            if not pool and self._zram_device_reset():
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
        if not (receipt.get('stage') == 'APPLIED' and bool(receipt.get('pool_generation')) and
                (not boot or boot == self._current_boot_id())):
            return False
        # Once the service opened it, the preparation is spent: a later pause is an ordinary one.
        state_dir = self._service_state_dir()
        if state_dir is None or not receipt.get('request_id'):
            return True
        try:
            with open(os.path.join(state_dir, 'maintenance-activations', 'activate-%s' % receipt['request_id'],
                                   'receipt.json'), 'r') as stream:
                activation = json.load(stream)
        except (IOError, OSError, ValueError):
            return True
        return not (isinstance(activation, dict) and activation.get('stage') == 'UNPAUSED' and
                    activation.get('pool_generation') == receipt.get('pool_generation'))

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
            if stage not in self.FINALIZE_STAGES:
                if self._maintenance_abandoned(kind, receipt):
                    # Nothing advances it in this boot; like a recorded failure it is left for review.
                    raise Rejected('%s_MAINTENANCE_REQUIRES_REVIEW' % kind.upper())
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

    def _maintenance_abandoned(self, kind, receipt):
        """Whether a preparation stopped at a stage only its executor advances, with that executor gone.

        The stage is read again after the executor is seen stopped, so one it wrote while exiting is not missed."""
        stage, request_id = receipt.get('stage'), receipt.get('request_id') or ''
        if stage in ('NOT_STARTED', 'APPLIED', 'FAILED_REQUIRES_REVIEW', None) + self.FINALIZE_STAGES:
            return False
        if kind == 'backend':
            unit = 'zstack-memory-backend-%s' % request_id
        else:
            # The pool executor's unit is named by the generation its request id starts with.
            generation = re.match(r'^pool-([0-9]+)-', request_id)
            if not generation:
                return False
            unit = 'zstack-memory-zram-pool-%s' % generation.group(1)
        return (self._executor_state(unit)[0] in ('exited', 'absent') and
                self._receipt(kind).get('stage') == stage)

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
        no_recorded_pool = self._no_recorded_pool()
        if unit == 'active':
            host_zram = status.get('host_zram') if isinstance(status, dict) else None
            if not isinstance(host_zram, dict) or 'pool_generation' not in host_zram:
                reasons.append('POOL_GENERATION_UNKNOWN')
            elif host_zram.get('pool_generation'):
                pool_generation = host_zram.get('pool_generation')
                reasons.append('MEMORY_SERVICE_NOT_STOPPED')
            else:
                pool_generation = 'none'
        elif unit in ('inactive', 'failed'):
            native = self._drain_check() or {}
            if native.get('state') == self.DRAINED:
                pool_generation = native.get('pool_generation')
            elif no_recorded_pool or str(native.get('error') or '').startswith(
                    'BACKEND_RECLAIM_REQUIRED_AFTER_REBOOT'):
                # A check that failed proves nothing: the pool may still be recorded.
                pool_generation = 'none'
                if self._service_state_dir() is None:
                    reasons.append('POOL_GENERATION_UNKNOWN')
                if 'BACKEND_IDENTITY_CHANGED_REQUIRES_MAINTENANCE' in str(native.get('error') or ''):
                    # The prepared disk came back under another device in this boot; a reboot reclaims it.
                    reasons.append('PREPARED_BACKEND_IDENTITY_MISMATCH')
                if not self._zram_device_reset():
                    # A first use needs the device the released pool left behind to be reset by a reboot.
                    reasons.append('BACKEND_MAINTENANCE_FIRST_USE_NOT_EMPTY')
        if not pool_generation and 'POOL_GENERATION_UNKNOWN' not in reasons:
            reasons.append('POOL_GENERATION_UNKNOWN')
        state_dir = self._service_state_dir()
        if pool_generation == 'none' and no_recorded_pool and state_dir is not None:
            # The native prepare safety check rejects this leftover pool evidence when no pool record exists.
            # Report it in inventory before the user submits a destructive action. Preparing again the disk
            # an earlier boot claimed sets aside the other records first.
            owner = self._backend_owner(state_dir)
            names = (('zram-ownership.json', 'maintenance') if owner and self._reclaimable_claim(owner)
                     else self.LEFTOVER_POOL_RECORDS)
            if any(os.path.lexists(os.path.join(state_dir, name)) for name in names):
                reasons.append('BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED')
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
        self._refuse_candidates_for_the_claim(inventory, pool_generation, receipt)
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

    # Pool records a preparation without a pool refuses, as the executor checks them.
    LEFTOVER_POOL_RECORDS = ('zram-ownership.json', 'capacity-effective.json', 'ram-admission.json',
                             'maintenance', 'writeback-schedule.json')

    def _backend_owner(self, state_dir):
        """The service's backend claim, {} when it cannot be read, or None without one."""
        if state_dir is None:
            return None
        path = os.path.join(state_dir, 'backend-ownership.json')
        try:
            with open(path, 'r') as stream:
                owner = json.load(stream)
        except (IOError, OSError) as exc:
            if exc.errno == errno.ENOENT:
                return None
            owner = exc
        except ValueError as exc:
            owner = exc
        if not isinstance(owner, dict):
            # The executor refuses a claim it cannot read, as one of another disk.
            logger.error('Host[%s] the writeback backend claim %s cannot be read: %s'
                         % (self._load_host_uuid(), path, owner))
            return {}
        return owner

    def _reclaimable_claim(self, owner, device=None):
        """A claim of an earlier boot, without a reserve, that a preparation of its disk takes over."""
        configured = owner.get('configured') or {}
        return (bool(configured.get('device')) and device in (None, configured.get('device')) and
                configured.get('minimum_filesystem_free_bytes') == 0 and not configured.get('file_path') and
                (owner.get('identity') or {}).get('boot_id') not in (None, '', self._current_boot_id()))

    def _refuse_candidates_for_the_claim(self, inventory, pool_generation, receipt):
        """Mark the disks the executor refuses to prepare because of the backend claim it has on record.

        Without a pool only the disk an earlier boot claimed is prepared again, or, in the boot of the claim,
        another disk replaces the prepared one. A drained pool without a backend takes only the claimed disk."""
        if pool_generation in (None, '') or (pool_generation != 'none' and self._previous_backend_device()):
            return
        owner = self._backend_owner(self._service_state_dir())
        if owner is None:
            return
        no_pool = pool_generation == 'none'
        code = ('BACKEND_MAINTENANCE_POOL_ABSENCE_UNQUALIFIED' if no_pool
                else 'BACKEND_MAINTENANCE_EXISTING_OWNER_MISMATCH')
        configured = owner.get('configured') or {}
        for candidate in inventory.get('candidates') or []:
            if not isinstance(candidate, dict) or candidate.get('state') != 'NEEDS_OFFLINE_PREPARATION':
                continue
            device = candidate.get('device')
            if no_pool:
                allowed = self._reclaimable_claim(owner, device) or (
                    (owner.get('identity') or {}).get('boot_id') == self._current_boot_id() and
                    configured.get('device') != device and self._prepared_backend_switch(configured, receipt))
            else:
                allowed = (configured.get('device') == device and not configured.get('file_path') and
                           configured.get('minimum_filesystem_free_bytes') == 0)
            if not allowed:
                candidate.update({'state': 'INELIGIBLE', 'reasons': [code]})

    def _prepared_backend_switch(self, configured, receipt):
        """The claimed disk is the backend a preparation without a pool applied in this boot."""
        device = configured.get('device')
        # The executor checks the earlier preparation as one made without a pool.
        if (not device or self._previous_backend_device() != device or receipt.get('stage') != 'APPLIED' or
                receipt.get('host_boot_id') != self._current_boot_id() or
                receipt.get('pool_generation') not in (None, '', 'none')):
            return False
        records = {}
        for name in ('backend-settings.json', 'backend-setup.json'):
            try:
                with open(os.path.join(self._service_state_dir(), name), 'r') as stream:
                    records[name] = json.load(stream)
            except (IOError, OSError, ValueError):
                return False
        settings, setup = records['backend-settings.json'], records['backend-setup.json']
        return (isinstance(settings, dict) and isinstance(setup, dict) and settings.get('apply_state') == 'APPLIED'
                and (settings.get('desired') or {}).get('device') == device and setup.get('state') == 'APPLIED'
                and (setup.get('plan') or {}).get('device') == device)

    def _remember_backend_identity(self, inventory):
        """Keep the persistent identifiers of the backend disk once prepared; a reboot changes all the others.

        Returns False when an active backend disk is left without that record: its configured device
        is unknown or another one, or the disk has no persistent identifier."""
        device = self._previous_backend_device()
        active = [candidate for candidate in inventory.get('candidates') or []
                  if isinstance(candidate, dict) and candidate.get('state') == 'ACTIVE']
        # A disk prepared to replace the backend is recorded before its pool makes it active.
        for candidate in [item for item in inventory.get('candidates') or [] if writeback_ready(item)]:
            if not (device and candidate.get('device') == device):
                continue
            stable = candidate.get('stableIdentity') or {}
            identity = dict((key, stable.get(key) or '') for key in ('serial', 'wwn', 'byIdPath'))
            if not any(identity.values()):
                break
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
            if os.listdir(os.path.join(sysfs_path, 'holders')) != [os.path.basename(device)]:
                return False
        except (IOError, OSError, ValueError):
            return False
        # As for an active backend: a partition's disk must have no holder of its own.
        filesystem = memory_writeback_backends._LocalFilesystem()
        return memory_writeback_backends._held_only_by_zram(
            filesystem, sysfs_path, 'part' if filesystem.exists(os.path.join(sysfs_path, 'partition')) else 'disk')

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
            with self._preparing(request_id), self._host_lock(self._lock_wait(command)), \
                    self._failing_for_good(request_id, reply):
                self._finish_recorded_maintenance()
                receipt = self._receipt('backend')
                if not (receipt.get('request_id') == request_id and receipt.get('stage') == 'APPLIED'):
                    executor_state, _ = self._executor_state('zstack-memory-backend-%s' % request_id)
                    if executor_state == 'running':
                        # A retry for this same operation must wait for its in-flight preparation,
                        # even though stopping the service makes reclaim capability unobservable.
                        raise Converging('BACKEND_PREPARING')
                    if executor_state == 'unknown':
                        raise Converging('BACKEND_EXECUTOR_STATE_UNKNOWN')
                    if executor_state == 'exited':
                        if receipt.get('request_id') != request_id:
                            # Its unit shows the failure until that is recorded, and is cleared only then.
                            raise Rejected(self._executor_error('zstack-memory-backend-%s' % request_id,
                                                                'BACKEND_MAINTENANCE_FAILED'))
                        self._finish_exited_backend_executor(
                            'zstack-memory-backend-%s' % request_id, request_id)
                        receipt = self._receipt('backend')
                        if not (receipt.get('request_id') == request_id and receipt.get('stage') == 'APPLIED'):
                            raise Converging('BACKEND_PREPARING')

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
                    capabilities = self.discover_capabilities()
                    unit_state = self._service_unit_state() if self._reclaim_capability_unknown(capabilities) else None
                    unknown = self._writeback_capability_unknown_during_stop(capabilities, unit_state)
                    unsupported = self._writeback_unsupported(capabilities, unit_state)
                    if unsupported:
                        raise Rejected(unsupported[0])
                    inventory = self._writeback_inventory(command['hostUuid'])
                    proven = self._writeback_capability_proven(capabilities, inventory)
                    if unknown and not proven:
                        reasons = inventory.get('preparationReasons') or []
                        transient = ('POOL_GENERATION_UNKNOWN', 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
                        hard_reason = next((reason for reason in reasons if reason not in transient), None)
                        if hard_reason:
                            raise Rejected(hard_reason)
                        reason = ('POOL_GENERATION_UNKNOWN' if 'POOL_GENERATION_UNKNOWN' in reasons
                                  else 'SERVICE_RECLAIM_CAPABILITY_UNKNOWN')
                        raise Converging(reason)
                    if inventory.get('canPrepare') is not True:
                        reasons = inventory.get('preparationReasons') or []
                        raise Rejected(reasons[0] if reasons else 'BACKEND_MAINTENANCE_NOT_ELIGIBLE')
                    request = build_backend_maintenance_request(inventory, {
                        'requestId': request_id, 'candidateId': command.get('candidateId'),
                        'expectedHostBootId': command.get('expectedHostBootId'),
                        'expectedPoolGeneration': command.get('expectedPoolGeneration'),
                        'backendCapacityBytes': command.get('backendCapacityBytes'),
                        'resetConfirmed': command.get('resetConfirmed')})
                    self._stop_service_without_pool(inventory)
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
            # Every failure under the host lock is decided there; here the lock itself could not be taken.
            logger.error('writeback backend preparation was not decided: %s\n%s' % (exc, traceback.format_exc()))
            reply.update({'success': True, 'status': 'Converging', 'reasonCode': 'BACKEND_MAINTENANCE_FAILED',
                          'retryAfterSeconds': self.PROGRESS_RETRY_SECONDS, 'reason': str(exc)})
        return reply

    @contextmanager
    def _failing_for_good(self, request_id, reply):
        """Under the host lock, answer a preparation as failed only once it is over, and keep it over.

        A request recorded as failed is refused for the recorded reason. A failure of any other request is
        recorded before it is answered, unless the request's own receipt already keeps it from running; one
        that came after the executor's checks is answered with the receipt or record that shows it."""
        ended = None
        try:
            ended = self._backend_refusal(request_id)
            if ended:
                raise Rejected(ended['reason'])
            yield
        except Converging:
            raise
        except Exception as exc:
            cause = traceback.format_exc()
            if ended is None:
                try:
                    ended = self._failed_preparation(request_id, exc)
                except Converging:
                    logger.warn('Host[%s] writeback request %s is not over, so its failed step is tried again: '
                                '%s\n%s' % (self._load_host_uuid(), request_id, exc, cause))
                    raise
            if ended and ended.get('stage') != 'FAILED_BEFORE_CHANGE':
                reply['state'] = {'maintenance': ended}
            if isinstance(exc, (Rejected, ValueError)):
                raise
            logger.error('writeback backend preparation did not complete: %s\n%s' % (exc, cause))
            reply['reason'] = str(exc)
            raise Rejected('BACKEND_MAINTENANCE_FAILED')

    def _failed_preparation(self, request_id, exc):
        """What shows that a preparation failing with exc is over, or None when exc refused its command.

        Raises Converging while the request is not over: its executor may run, or its own receipt of this
        boot is neither failed nor abandoned, so it has changed the Host or still may and the failed step
        is tried again. Once such a request is applied only the checks of the command refuse it."""
        unit = 'zstack-memory-backend-%s' % request_id
        reason = (exc.reason if isinstance(exc, Rejected) else str(exc) if isinstance(exc, ValueError)
                  else 'BACKEND_MAINTENANCE_FAILED')
        try:
            receipt = self._receipt('backend')
            if receipt.get('request_id') != request_id:
                executor, status = self._executor_state(unit)
                # systemd also reports a unit it has not started yet as exited with status 0.
                if executor in ('running', 'unknown') or (executor == 'exited' and status == 0):
                    raise Converging(reason)
                # Only a request proven to have changed nothing failed before any change.
                evidence = self._backend_exit_evidence(self._load_host_uuid(), unit, request_id)
                ended = self._record_backend_refusal(
                    request_id, 'FAILED_BEFORE_CHANGE' if evidence is False else 'FAILED_REQUIRES_REVIEW', reason)
                if executor == 'exited':
                    self._retire_failed_executor(unit, reason)
                return ended
            if receipt.get('host_boot_id') not in (None, '', self._current_boot_id()):
                # It ran in an earlier boot and cannot run in this one.
                return None
            if receipt.get('stage') == 'FAILED_REQUIRES_REVIEW' or self._maintenance_abandoned('backend', receipt):
                return receipt
            if receipt.get('stage') == 'APPLIED' and isinstance(exc, Rejected):
                return None
            raise Converging(reason)
        except (IOError, OSError, ValueError) as failure:
            logger.error('Host[%s] writeback request %s: recording that it failed (%s) in %s failed: %s'
                         % (self._load_host_uuid(), request_id, reason, self._backend_refusal_path(request_id),
                            failure))
            raise Converging(reason)

    def _same_backend_preparation(self, receipt, command):
        target = receipt.get('target_identity') or {}
        return (receipt.get('candidate_id') == command.get('candidateId') and
                receipt.get('host_boot_id') == command.get('expectedHostBootId') and
                target.get('capacity_bytes') == command.get('backendCapacityBytes') and
                (receipt.get('pool_generation') or 'none') == command.get('expectedPoolGeneration') and
                command.get('resetConfirmed') is True)

    def _prepared_backend_current(self, receipt, host_uuid):
        """A repeated request succeeds only while the disk it prepared is still the backend resource it prepared.

        A reboot ends every claim. Within the boot the request fails only when the backend the service has
        ready is seen to be another resource or on another disk. While its own is not seen ready, because
        the service was not read or this Agent's probe of the disk did not complete, the request waits."""
        if receipt.get('host_boot_id') not in (None, '', self._current_boot_id()):
            return False
        target = receipt.get('target_identity') or {}
        device, path = target.get('canonical_device'), target.get('file_path')
        resource_uuid = receipt.get('backend_resource_uuid')
        ready = [item for item in self._writeback_inventory(host_uuid).get('candidates') or []
                 if writeback_ready(item) and item.get('resourceUuid')]
        if any(item.get('resourceUuid') == resource_uuid and
               ((device and item.get('device') == device) or (path and item.get('path') == path))
               for item in ready):
            return True
        if not ready:
            raise Converging('BACKEND_SERVICE_READBACK_PENDING')
        return False

    def _stop_service_without_pool(self, inventory):
        """A service without a pool holds no VM memory; stop it for the offline step, as a drain does."""
        if inventory.get('poolGeneration') != 'none' or self._service_unit_state() != 'active':
            return
        self._service('lifecycle-pause', {'action': 'pause'})
        self._set_efficiency(self._service('host-cpu-state'), EfficiencyMode.DISABLED)
        if (self._service('status').get('host_zram') or {}).get('pool_generation'):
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
            return self._finish_exited_backend_executor(unit, request['request_id'])
        if state == 'unknown':
            raise Converging('BACKEND_EXECUTOR_STATE_UNKNOWN')
        if self._service_unit_state() not in ('inactive', 'failed'):
            raise Rejected('MEMORY_SERVICE_NOT_STOPPED')
        self._run_executor(unit, '--prepare-backend-maintenance', request)
        raise Converging('BACKEND_PREPARING')

    def _finish_exited_backend_executor(self, unit, request_id):
        """Finish or report an already-exited executor; this path cannot start a new one."""
        receipt = self._receipt('backend')
        if receipt.get('request_id') == request_id and receipt.get('stage') != 'FAILED_REQUIRES_REVIEW':
            self._finish_recorded_maintenance()
            return
        raise Rejected(self._retire_failed_executor(unit, receipt.get('reason') or 'BACKEND_MAINTENANCE_FAILED'))
