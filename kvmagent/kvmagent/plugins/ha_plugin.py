from kvmagent import kvmagent
from zstacklib.utils import bash
from zstacklib.utils import jsonobject
from zstacklib.utils import http
from zstacklib.utils import log
from zstacklib.utils import shell
from zstacklib.utils import linux
from zstacklib.utils import lvm
from zstacklib.utils import thread
from zstacklib.utils import qemu
from zstacklib.utils import qemu_img
from zstacklib.utils import ceph
from zstacklib.utils import sanlock
from zstacklib.utils import xmlobject
from zstacklib.utils import jsonobject
from zstacklib.utils import iscsi
from zstacklib.utils import lock
from zstacklib.utils.ovn import delVnicFromOvsByVmUuidIfExist
import os.path
import time
import traceback
import threading
import rados
import rbd
import json
from zstacklib.utils.version import NumericVersion
import abc
import functools
import pprint
import inspect
import random
import re
import xml.etree.ElementTree as etree
from zstacklib.utils import iproute
import zstacklib.utils.ip as ipUtils
from zstacklib.utils.report import Report

logger = log.get_logger(__name__)

try:
    string_types = (basestring,)
except NameError:
    string_types = (str,)

HA_NETWORK_GROUP_ROUTE_NAME = 'haNetworkGroup'
ZS_XML_NAMESPACE = 'http://zstack.org'

ha_network_group_vm_uuids_lock = threading.RLock()
ha_network_group_vm_uuids = frozenset()
host_business_nic_route_snapshot_lock = threading.RLock()
host_business_nic_route_snapshot = None


FENCER_KILL_VM_BATCH_SIZE = 16


def _run_fencer_vm_kills(vms, kill_vm):
    start = thread.AsyncThread(kill_vm)
    handles = []
    for index, vm in enumerate(vms):
        try:
            handles.append(start(vm))
        except Exception as exc:
            logger.warn('cannot start fencer thread, completing remaining VM kills serially: %s' % exc)
            for handle in handles:
                handle.join()
            for remaining in vms[index:]:
                kill_vm(remaining)
            return
        if len(handles) >= FENCER_KILL_VM_BATCH_SIZE:
            for handle in handles:
                handle.join()
            handles = []
    for handle in handles:
        handle.join()


def find_namespace_node(root, path, name):
    ns = {'zs': ZS_XML_NAMESPACE}

    ps = path.split('.')
    cnode = root
    for p in ps:
        cnode = cnode.find(p)
        if cnode is None:
            return None

    return cnode.find('zs:%s' % name, ns)


def find_child_node_by_name(parent, node_name):
    if parent is None:
        return None

    child = parent.find(node_name)
    if child is not None:
        return child

    for n in list(parent):
        if n.tag.endswith('}%s' % node_name):
            return n

    return None


def find_zstack_metadata_node(root, name):
    zs = find_namespace_node(root, 'metadata', 'zstack')
    if zs is None:
        return None

    return find_child_node_by_name(zs, name)


def _normalize_vm_uuids(vm_uuids):
    return frozenset(vm_uuid for vm_uuid in vm_uuids if isinstance(vm_uuid, string_types) and vm_uuid)


def set_ha_network_group_vm_uuids(vm_uuids):
    global ha_network_group_vm_uuids

    with ha_network_group_vm_uuids_lock:
        ha_network_group_vm_uuids = _normalize_vm_uuids(vm_uuids)


def is_vm_managed_by_ha_network_group(vm_uuid):
    with ha_network_group_vm_uuids_lock:
        return vm_uuid in ha_network_group_vm_uuids


def reset_host_business_nic_route_snapshot():
    global host_business_nic_route_snapshot

    with host_business_nic_route_snapshot_lock:
        host_business_nic_route_snapshot = None


def update_host_business_nic_route_snapshot(route_snapshot):
    global host_business_nic_route_snapshot

    with host_business_nic_route_snapshot_lock:
        if route_snapshot == host_business_nic_route_snapshot:
            return False

        host_business_nic_route_snapshot = route_snapshot
        return True

EOF = "this_is_end"

class UmountException(Exception):
    pass

class AgentRsp(object):
    def __init__(self):
        self.success = True
        self.error = None


class CephFencerInitialization(object):
    def __init__(self, worker_count):
        self.worker_count = worker_count
        self.condition = threading.Condition()
        self.ready_workers = 0
        self.error = None
        self.aborted = False
        self.committed = False
        self.finished_workers = 0

    def report_ready(self):
        with self.condition:
            if self.aborted:
                return False
            self.ready_workers += 1
            self.condition.notify_all()
            return True

    def report_failure(self, pool_name, error):
        with self.condition:
            if self.error is None:
                self.error = 'failed to initialize ceph fencer on pool[%s]: %s' % (pool_name, error)
            self.condition.notify_all()

    def wait_for_ready(self, timeout):
        deadline = linux.monotime() + timeout
        with self.condition:
            while not self.aborted and self.error is None and self.ready_workers < self.worker_count:
                remaining = deadline - linux.monotime()
                if remaining <= 0:
                    break
                self.condition.wait(remaining)

            if self.aborted:
                return False, self.error or 'ceph fencer initialization was canceled'
            if self.error is not None:
                return False, self.error
            if self.ready_workers != self.worker_count:
                return False, 'timed out waiting for ceph fencer initialization'
            return True, None

    def abort(self, error):
        with self.condition:
            if self.error is None:
                self.error = error
            self.aborted = True
            self.condition.notify_all()

    def commit(self, publish):
        with self.condition:
            if self.aborted:
                return False
            publish()
            self.committed = True
            self.condition.notify_all()
        return True

    def wait_for_commit(self, timeout):
        deadline = linux.monotime() + timeout
        with self.condition:
            while not self.committed and not self.aborted:
                remaining = deadline - linux.monotime()
                if remaining <= 0:
                    if self.error is None:
                        self.error = 'timed out waiting for ceph fencer setup decision'
                    self.aborted = True
                    self.condition.notify_all()
                    return False
                self.condition.wait(remaining)
            return self.committed and not self.aborted

    def finish_workers(self, count=1):
        with self.condition:
            self.finished_workers += count
            return self.finished_workers == self.worker_count

class CephHostHeartbeatCheckRsp(AgentRsp):
    def __init__(self):
        super(CephHostHeartbeatCheckRsp, self).__init__()
        self.result = None
        self.vmUuids = []


class CheckFileSystemVmStateRsp(AgentRsp):
    def __init__(self):
        super(CheckFileSystemVmStateRsp, self).__init__()
        self.result = None
        self.vmUuids = []

class CheckShareBlockVmStateRsp(AgentRsp):
    def __init__(self):
        super(CheckShareBlockVmStateRsp, self).__init__()
        self.result = None
        self.vmUuids = []

class CheckIscsiVmStateRsp(AgentRsp):
    def __init__(self):
        super(CheckIscsiVmStateRsp, self).__init__()
        self.result = None
        self.vmUuids = []

class CheckCbdVmStateRsp(AgentRsp):
    def __init__(self):
        super(CheckCbdVmStateRsp, self).__init__()
        self.result = None
        self.vmUuids = []

class GetVmFencerRuleRsp(AgentRsp):
    def __init__(self):
        super(GetVmFencerRuleRsp, self).__init__()
        self.allowRules = None
        self.blockRules = None

class FenceVmOnSuspectHostCmd(kvmagent.AgentCommand):
    @log.sensitive_fields("targetHostPrivateKey")
    def __init__(self):
        super(FenceVmOnSuspectHostCmd, self).__init__()
        self.vmUuid = None
        self.targetHostUuid = None
        self.targetHostIp = None
        self.targetHostExtraIps = None
        self.targetHostUsername = None
        self.targetHostPrivateKey = None
        self.targetHostSshPort = None
        self.sshTimeoutSec = None

class FenceVmOnSuspectHostRsp(AgentRsp):
    def __init__(self):
        super(FenceVmOnSuspectHostRsp, self).__init__()

class DelVpcHaFromHostRsp(AgentRsp):
    def __init__(self):
        super(DelVpcHaFromHostRsp, self).__init__()

class ScanRsp(AgentRsp):
    def __init__(self):
        super(ScanRsp, self).__init__()
        self.result = None


class SanlockScanRsp(AgentRsp):
    def __init__(self):
        super(SanlockScanRsp, self).__init__()
        self.result = None  # type: dict[str, bool]
        self.vmUuids = []


class ReportPsStatusCmd(object):
    def __init__(self):
        self.hostUuid = None
        self.psUuids = None
        self.psStatus = None
        self.reason = None

class ReportSelfFencerCmd(object):
    def __init__(self):
        self.hostUuid = None
        self.psUuids = None
        self.reason = None
        self.fencerFailure = None


class ReportHaNetworkGroupStatusCmd(object):
    def __init__(self):
        self.hostUuid = None
        self.networkGroupStatus = None
        self.failedVmUuids = None


class FencerStateRsp(AgentRsp):
    def __init__(self):
        super(FencerStateRsp, self).__init__()
        self.psUuids = None


class AbstractHaFencer(object):
    _ha_fencers = {}

    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        self._ha_fencers[self.get_ha_fencer_name()] = self
        self.storage_name = None
        self.ha_fencer = None
        self.failure = 0
        self.interval = interval
        self.max_attempts = max_attempts
        self.ps_uuid = ps_uuid
        self.run_fencer_list = run_fencer_list

    def inspect_fencer(self):
        self.ha_fencer = None
        ha_fencer = {}
        classes = inspect.getmembers(
            inspect.getmodule(inspect.currentframe()),
            lambda member: inspect.isclass(member) and issubclass(member, AbstractHaFencer) and member is not AbstractStorageFencer
        )
        for class_tuple in classes:
            _, class_obj = class_tuple
            if class_obj != AbstractHaFencer:
                clazz = class_obj(self.interval, self.max_attempts, self.ps_uuid, self.run_fencer_list)
                ha_fencer[clazz.get_ha_fencer_name()] = clazz
        self.ha_fencer = ha_fencer

    def get_ha_fencers(self):
        return self.ha_fencer

    def get_ha_fencer_name(self):
        pass

    def exec_fencer(self):
        raise NotImplementedError

    def exec_fencer_list(self, fencer_init, update_fencer):
        if self.ha_fencer is None or update_fencer:
            self.is_fencer_regenerated(fencer_init)

        if self.run_fencer_list is None:
            return
        self.run_fencer_list = set(list(self.run_fencer_list))

        threads = []
        for fencer in self.run_fencer_list:
            if fencer in self.ha_fencer:
                thread_obj = thread.ThreadFacade.run_in_thread(target=self.ha_fencer[fencer].exec_fencer)
                threads.append(thread_obj)

        for t in threads:
            t.join()

    def is_fencer_regenerated(self, fencer_init):
        self.inspect_fencer()
        self.ha_fencer.update(fencer_init)

    def is_fencer_public_args_change(self, interval, maxAttempts, fencer_list):
        if interval == self.interval and \
            maxAttempts == self.max_attempts and \
            set(fencer_list) == set(self.run_fencer_list):
            return False
        return True

    def update_fencer_public_args_change(self, interval, maxAttempts, fencer_list):
        logger.debug("AbstractHaFencer fencer args changed:\n"
                     "health check interval: %s -> %s\n"
                     "max_attempts: %s -> %s\n"
                     "fencer_list: %s -> %s\n " % (
                         self.interval, interval,
                         self.max_attempts, maxAttempts,
                         self.run_fencer_list, fencer_list))
        self.interval = interval
        self.max_attempts = maxAttempts
        self.run_fencer_list = fencer_list

    def is_fencer_private_args_change(self, cmd):
        raise NotImplementedError

    def update_ha_fencer(self, cmd, ha_fencer):
        raise NotImplementedError

    def fencer_args_check(self, cmd, fencer_name, fencer_list):
        if self.is_fencer_public_args_change(cmd.interval, cmd.maxAttempts, fencer_list):
            self.update_fencer_public_args_change(cmd.interval, cmd.maxAttempts, fencer_list)

        if self.ha_fencer[fencer_name].is_fencer_private_args_change(cmd):
            fencer_name, fencer_class = self.ha_fencer[fencer_name].update_ha_fencer(cmd, self.ha_fencer)
            self.update_child_fencer(fencer_name, fencer_class)

    def update_child_fencer(self, fencer_name, fencer_class):
        self.ha_fencer[fencer_name] = fencer_class


class PhysicalNicFencer(AbstractHaFencer):
    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        super(PhysicalNicFencer, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.name = self.get_ha_fencer_name()
        self.falut_nic_count = {} #type: dict[str, int]

    def exec_fencer(self):
        vm_use_falut_nic_pids_dict, falut_nic = self.find_vm_use_falut_nic()

        if len(vm_use_falut_nic_pids_dict) == 0:
            return
        reason = "because physical nic[%s] status has been checked %s times and is still down" % (",".join(falut_nic), self.max_attempts)
        kill_vm_use_pid(vm_use_falut_nic_pids_dict, reason)

    def get_ha_fencer_name(self):
        return "hostBusinessNic"

    def _parse_enable_ha_from_xml(self, xml, vm_uuid):
        if not xml:
            return None

        try:
            root = etree.fromstring(xml)
        except Exception as e:
            logger.debug('failed to parse vm %s xml when checking enableHa, %s' % (vm_uuid, e))
            return None

        enable_ha_node = find_zstack_metadata_node(root, 'enableHa')
        if enable_ha_node is None:
            if root.tag == 'zstack' or root.tag.endswith('}zstack'):
                zstack_node = root
            else:
                metadata_node = root.find('metadata')
                zstack_node = find_child_node_by_name(metadata_node, 'zstack')
            enable_ha_node = find_child_node_by_name(zstack_node, 'enableHa')

        if enable_ha_node is None or enable_ha_node.text is None:
            return None

        return enable_ha_node.text.strip().lower() == 'true'

    def get_vm_enable_ha(self, vm_uuid, xml=None):
        r, metadata_xml, stderr = bash.bash_roe("timeout 5 virsh metadata %s --uri %s --key zstack" % (vm_uuid, ZS_XML_NAMESPACE))
        if r == 0:
            enable_ha = self._parse_enable_ha_from_xml(metadata_xml, vm_uuid)
            if enable_ha is not None:
                return enable_ha
        else:
            logger.debug('failed to read vm %s zstack metadata from virsh, %s' % (vm_uuid, stderr))

        if not xml:
            file_name = '%s.xml' % vm_uuid
            xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
            if not xml:
                xml = bash.bash_o('timeout 5 virsh dumpxml %s' % vm_uuid)

        enable_ha = self._parse_enable_ha_from_xml(xml, vm_uuid)
        if enable_ha is None:
            logger.debug('cannot find enableHa metadata for vm %s, default to false' % vm_uuid)
            return False

        return enable_ha

    def get_vm_business_nic_route(self, vm_uuid, xml=None):
        if is_block_fencer(self.get_ha_fencer_name(), vm_uuid):
            return None

        if is_vm_managed_by_ha_network_group(vm_uuid):
            return HA_NETWORK_GROUP_ROUTE_NAME

        if not self.get_vm_enable_ha(vm_uuid, xml):
            return None

        return self.get_ha_fencer_name()

    def _is_vm_bridge_related_to_fault_nic(self, bridge_nics, falut_nic):
        return any(self.is_bridge_related_to_nic(bridge_nic, falut_nic) for bridge_nic in bridge_nics)

    def _collect_vm_route_for_fault_nic(self, vm_uuid, xml, bridge_nics, falut_nic,
                                        affected_host_business_nic_vm_uuids,
                                        affected_ha_network_group_vm_uuids):
        if not self._is_vm_bridge_related_to_fault_nic(bridge_nics, falut_nic):
            return False

        route = self.get_vm_business_nic_route(vm_uuid, xml)
        if route == HA_NETWORK_GROUP_ROUTE_NAME:
            affected_ha_network_group_vm_uuids.append(vm_uuid)
            return False

        if route != self.get_ha_fencer_name():
            return False

        affected_host_business_nic_vm_uuids.append(vm_uuid)
        return True

    def _get_vm_pid(self, vm_uuid):
        vm_pid = linux.get_vm_pid(vm_uuid)
        if not vm_pid:
            logger.warn('vm %s pid not found' % vm_uuid)
            return None

        return vm_pid

    def _build_vm_business_nic_route_snapshot(self, falut_nic, affected_host_business_nic_vm_uuids,
                                              affected_ha_network_group_vm_uuids):
        return (
            tuple(sorted(set(falut_nic))),
            tuple(sorted(set(affected_host_business_nic_vm_uuids))),
            tuple(sorted(set(affected_ha_network_group_vm_uuids)))
        )

    def log_business_nic_route_snapshot(self, falut_nic, affected_host_business_nic_vm_uuids,
                                  affected_ha_network_group_vm_uuids):
        route_snapshot = self._build_vm_business_nic_route_snapshot(
            falut_nic,
            affected_host_business_nic_vm_uuids,
            affected_ha_network_group_vm_uuids
        )
        if not update_host_business_nic_route_snapshot(route_snapshot):
            return

        logger.debug('hostBusinessNic routing for down nics[%s], affected hostBusinessNic vms:%s, '
                     'affected haNetworkGroup vms:%s' % (
                         ','.join(route_snapshot[0]),
                         list(route_snapshot[1]),
                         list(route_snapshot[2])
                     ))

    def find_vm_use_falut_nic(self):
        vm_use_falut_nic_pids_dict = {}
        falut_nic, current_down_nics = self.find_falut_business_nic()
        if len(falut_nic) == 0:
            if len(current_down_nics) == 0:
                reset_host_business_nic_route_snapshot()
            return vm_use_falut_nic_pids_dict, falut_nic

        vm_in_process_uuid_list = find_vm_uuid_list_by_process()
        if len(vm_in_process_uuid_list) == 0:
            logger.debug("no vm processes running, skip virsh check for faulted nics")
            return vm_use_falut_nic_pids_dict, falut_nic

        r = bash.bash_r("timeout 5 virsh list")
        affected_host_business_nic_vm_uuids = []
        affected_ha_network_group_vm_uuids = []
        if r == 0:
            vm_use_falut_nic_pids_dict, affected_host_business_nic_vm_uuids, affected_ha_network_group_vm_uuids = (
                self.find_vm_use_falut_nic_with_virsh(falut_nic)
            )
        else:
            vm_use_falut_nic_pids_dict, affected_host_business_nic_vm_uuids, affected_ha_network_group_vm_uuids = (
                self.find_vm_use_falut_nic_without_virsh(falut_nic)
            )

        self.log_business_nic_route_snapshot(
            falut_nic,
            affected_host_business_nic_vm_uuids,
            affected_ha_network_group_vm_uuids
        )
        return vm_use_falut_nic_pids_dict, falut_nic


    def is_bridge_related_to_nic(self, bridge, nic):
        if len(bridge) == 0:
            return False

        if '_' in bridge:
            bridge = bridge.split('_')[1]

        if '.' in bridge:
            bridge = bridge.split('.')[0]

        if len(bridge) == 0:
            return False

        if bridge.strip() in nic:
            return True

        return False


    # get interface and bridge from xml
    def find_vm_use_falut_nic_without_virsh(self, falut_nic):
        vm_use_falut_nic_pids_dict = {}
        affected_host_business_nic_vm_uuids = []
        affected_ha_network_group_vm_uuids = []
        vm_in_process_uuid_list = find_vm_uuid_list_by_process()
        for vm_uuid in vm_in_process_uuid_list:
            file_name = '%s.xml' % vm_uuid
            xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
            if not xml:
                logger.warn('cannot read xml file %s' % file_name)
                continue

            vm = linux.VmStruct()
            vm.uuid = vm_uuid
            vm.load_from_xml(xml)
            if not self._collect_vm_route_for_fault_nic(
                    vm_uuid, xml, vm.bridges, falut_nic,
                    affected_host_business_nic_vm_uuids,
                    affected_ha_network_group_vm_uuids):
                continue

            vm_pid = self._get_vm_pid(vm_uuid)
            if not vm_pid:
                continue

            vm_use_falut_nic_pids_dict[vm_uuid] = vm_pid

        logger.debug("vm_use_falut_nic_pids_dict: %s" % vm_use_falut_nic_pids_dict)
        return vm_use_falut_nic_pids_dict, affected_host_business_nic_vm_uuids, affected_ha_network_group_vm_uuids


    def _vm_may_use_faulted_nic_by_xml(self, vm_uuid, falut_nic):
        """Pre-filter: check via libvirt live XML whether VM uses a bridge
        related to any faulted NIC.  Returns True on match or when the XML
        cannot be read (safe fallback, let virsh decide).
        """
        file_name = "%s.xml" % vm_uuid
        xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
        if not xml:
            return True  # XML unreadable, fall back to virsh

        vm = linux.VmStruct()
        vm.uuid = vm_uuid
        try:
            vm.load_from_xml(xml)
        except Exception as e:
            logger.warn("cannot parse xml file %s, fallback to virsh: %s" % (file_name, str(e)))
            return True

        for bridge_nic in vm.bridges:
            if self.is_bridge_related_to_nic(bridge_nic, falut_nic):
                return True
        return False

    def find_vm_use_falut_nic_with_virsh(self, falut_nic):
        vm_use_falut_nic_pids_dict = {}
        affected_host_business_nic_vm_uuids = []
        affected_ha_network_group_vm_uuids = []
        vm_in_process_uuid_list = find_vm_uuid_list_by_virsh()
        for vm_uuid in vm_in_process_uuid_list:
            file_name = '%s.xml' % vm_uuid
            xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
            # Skip expensive virsh domiflist when XML shows VM has no bridge
            # related to faulted NICs (core fix for ZSTAC-79557)
            if not self._vm_may_use_faulted_nic_by_xml(vm_uuid, falut_nic):
                logger.debug("vm %s has no bridge related to faulted nics per XML, skip virsh" % vm_uuid)
                continue

            bridge_nics = shell.call("timeout 5 virsh domiflist %s | grep bridge | awk '{print $3}'" % vm_uuid).splitlines()
            if not self._collect_vm_route_for_fault_nic(
                    vm_uuid, xml, bridge_nics, falut_nic,
                    affected_host_business_nic_vm_uuids,
                    affected_ha_network_group_vm_uuids):
                continue

            vm_pid = self._get_vm_pid(vm_uuid)
            if not vm_pid:
                continue

            vm_use_falut_nic_pids_dict[vm_uuid] = vm_pid
        logger.debug("vm_use_falut_nic_pids_dict: %s" % vm_use_falut_nic_pids_dict)
        return vm_use_falut_nic_pids_dict, affected_host_business_nic_vm_uuids, affected_ha_network_group_vm_uuids

    def _get_business_nics(self):
        nics = []
        nics.extend(ipUtils.get_host_physicl_nics())
        nics.extend(self.get_nomal_bond_nic())
        return nics

    def _get_current_down_business_nics(self, nics):
        down_nics = []
        for nic in nics:
            try:
                links = iproute.query_links(nic)
                if not links or (links[0].state or '').upper() != 'UP':
                    down_nics.append(nic)
            except Exception as e:
                logger.warn('failed to query nic[%s] state, skip current down-nic sample, %s' % (nic, e))

        return down_nics

    def find_falut_business_nic(self):
        nics = sorted(set(self._get_business_nics()))
        current_down_nics = set(self._get_current_down_business_nics(nics))
        self.falut_nic_count = {
            nic: self.falut_nic_count.get(nic, 0)
            for nic in nics
        }
        for new_nic in nics:
            if new_nic in current_down_nics:
                self.falut_nic_count[new_nic] += 1
            else:
                self.falut_nic_count[new_nic] = 0

        falut_nic = [nic for nic, count in self.falut_nic_count.items() if count > self.max_attempts]
        return falut_nic, list(current_down_nics)

    def get_nomal_bond_nic(self):
        bond_path = "/proc/net/bonding/"
        if os.path.exists(bond_path):
            return os.listdir(bond_path)
        return []

    def is_fencer_private_args_change(self, cmd):
        pass

    def update_ha_fencer(self, cmd, ha_fencer):
        pass


class AbstractStorageFencer(AbstractHaFencer):
    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        super(AbstractStorageFencer, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.name = self.get_ha_fencer_name()

    def get_ha_fencer_name(self):
        raise NotImplementedError

    def write_fencer_heartbeat(self):
        raise NotImplementedError

    def read_fencer_heartbeat(self, host_uuid, ps_uuid):
        raise NotImplementedError

    def exec_fencer(self):
        pass

    def fencer_backend_ready(self, ps_uuid):
        return True

    def check_fencer_heartbeat(self, host_uuid, storage_check_timeout, interval, max_attempts, ps_uuid):
        heartbeat_success = False
        lastest_heartbeat_count = None
        vm_uuids = []

        logger.debug("check if host %s is still alive" % host_uuid)
        wait_heartbeat_count_failure = 0
        remain_timeout = storage_check_timeout
        while wait_heartbeat_count_failure < int(max_attempts) + 1:
            if lastest_heartbeat_count:
                time.sleep(interval + remain_timeout)
            remain_timeout = storage_check_timeout

            current_heartbeat_count, current_vm_uuids = self.read_fencer_heartbeat(host_uuid, ps_uuid)
            logger.debug("host last heartbeat is %s, host current heartbeat count is %s, vm running : %s" %
                         (lastest_heartbeat_count, current_heartbeat_count, current_vm_uuids))

            if current_heartbeat_count is None:
                wait_heartbeat_count_failure += 1
                continue

            if lastest_heartbeat_count is None:
                lastest_heartbeat_count = current_heartbeat_count
                continue

            heartbeat_success = current_heartbeat_count != lastest_heartbeat_count
            if heartbeat_success and lastest_heartbeat_count is not None:
                vm_uuids = current_vm_uuids
                logger.debug("host[uuid:%s]'s heartbeat updated, it is still alive, running vm_uuids: %s" % (
                host_uuid, vm_uuids))
                break
            else:
                wait_heartbeat_count_failure += 1

        if lastest_heartbeat_count is None:
            # no way to check if the host is still alive
            raise Exception("host[uuid:%s] heartbeat check failed, cannot read content from hb" % host_uuid)

        return heartbeat_success, vm_uuids

    def is_fencer_private_args_change(self, cmd):
        pass

    def update_ha_fencer(self, cmd, ha_fencer):
        pass

    def reset_failure_count(self):
        self.failure = 0



class HealthCheckResult(object):
    def __init__(self, storage_uuid):
        self.storage_uuid = storage_uuid
        self.no_way = False
        self.failed = None
        self.error = None
        self.io_timeout = None

class SblkHealthChecker(AbstractStorageFencer):
    ZSBLK_AGENT_PORT = "7276" # TODO port should be a configurable item.
    ZSBLKAGENT_HEARTBEAT_STATUS_PATH = "http://127.0.0.1:{}/zsblk-agent/vg/heartbeat/status".format(ZSBLK_AGENT_PORT)

    def __init__(self, interval = 5, max_attempts = 5, ps_uuid = None, run_fencer_list = None):
        super(SblkHealthChecker, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.vg_failures = {}   # type: dict[str, int]
        self.all_vgs = {}       # type: dict[str, object]
        self.fired_vgs = {}     # type: dict[str, float]
        self.fencer_created_time = {}     # type: dict[str, float]
        self.fencer_fire_cnt = {}         # type: dict[str, int]
        self.health_check_interval = 5
        self.storage_timeout = 5
        self.max_failure = 6
        self.host_uuid = None
        self.fencer_list = []
        self.do_heartbeat_on_sharedblock_call = None
        self.fail_if_no_path = False

    def inc_vg_failure_cnt(self, vg_uuid):
        count = self.vg_failures.get(vg_uuid)
        if count is None:
            self.vg_failures[vg_uuid] = 1
            return 1

        self.vg_failures[vg_uuid] = count+1
        return count+1

    def reset_vg_failure_cnt(self, vg_uuid):
        self.vg_failures.pop(vg_uuid, 0)

    def inc_fencer_fire_cnt(self, vg_uuid):
        count = self.fencer_fire_cnt.get(vg_uuid)
        if count is None:
            self.fencer_fire_cnt[vg_uuid] = 1
            return 1

        self.fencer_fire_cnt[vg_uuid] = count+1
        return count+1

    def reset_fencer_fire_cnt(self, vg_uuid):
        self.fencer_fire_cnt.pop(vg_uuid, 0)

    def get_fencer_fire_cnt(self, vg_uuid):
        cnt = self.fencer_fire_cnt.get(vg_uuid)
        return 0 if cnt is None else cnt

    def addvg(self, created_time, fencer_cmd):
        vg_uuid = fencer_cmd.vgUuid
        self.all_vgs[vg_uuid] = fencer_cmd
        self.fencer_created_time[vg_uuid] = created_time
        self.update_vm_ha_params(list(self.all_vgs.keys()), fencer_cmd)

    def delvg(self, vg_uuid):
        self.all_vgs.pop(vg_uuid, None)
        self.vg_failures.pop(vg_uuid, None)
        self.fencer_created_time.pop(vg_uuid, None)
        self.fencer_fire_cnt.pop(vg_uuid, None)
        self.fired_vgs.pop(vg_uuid, None)
        self.update_vm_ha_params(list(self.all_vgs.keys()))

    def update_vm_ha_params(self, vg_uuids, fencer_cmd=None):
        if len(vg_uuids) == 0:
            return
        update_shareblock_vm_ha_params(vg_uuids, fencer_cmd)

    def firevg(self, vg_uuid):
        self.fired_vgs[vg_uuid] = time.time()

    def get_vg_fencer_cmd(self, vg_uuid):
        return self.all_vgs.get(vg_uuid)

    def get_created_time(self, vg_uuid):
        return self.fencer_created_time.get(vg_uuid)

    def fencer_backend_ready(self, vg_uuid):
        sanlock_result = self._do_health_check_vg_by_sanlock([vg_uuid])
        zsblk_agent_result = self._do_health_check_vg_by_zsblkagent([vg_uuid])
        logger.debug("sblk fencer backend ready state: sanlock %s, zsblk-agent %s" % (not sanlock_result[vg_uuid].no_way,
                     not zsblk_agent_result[vg_uuid].no_way))
        return sanlock_result[vg_uuid].no_way is False or zsblk_agent_result[vg_uuid].no_way is False

    def _do_health_check_vg_by_zsblkagent(self, vg_list):
        @linux.ignore_error_retry(3, 0.5, return_after_exception={})
        def _read_heartbeat():
            r = http.json_dump_get(self.ZSBLKAGENT_HEARTBEAT_STATUS_PATH, fail_soon=True)
            return jsonobject.loads(r).__dict__

        hb = _read_heartbeat()
        return {vg: self._do_zsblkagent_heartbeat_check(vg, hb) for vg in vg_list}

    def _do_zsblkagent_heartbeat_check(self, vg_uuid, hb):
        res = HealthCheckResult(vg_uuid)
        last = hb.get(vg_uuid)

        max_renewal_failure_seconds = self.max_failure * (self.health_check_interval + self.storage_timeout)
        if not last or not last.lastCheck or abs(linux.get_current_timestamp() - last.lastCheck) > max_renewal_failure_seconds:
            res.no_way = True
            res.error = "no way to check vg %s" % vg_uuid
            return res

        if last.code == 0:
            res.failed = False
            return res

        res.failed = last.lastCheck - last.lastSuccess > max_renewal_failure_seconds
        if res.failed:
            res.io_timeout = last.code == -2
            res.error = ("vg %s heartbeat failed, details: zsblk-agent last renewal failed with %s and last check is %s, "
                       "last success is %s, max renewal failure is %s seconds" % (vg_uuid, last.error,
                                                                                  last.lastCheck, last.lastSuccess,
                                                                                  max_renewal_failure_seconds))
            logger.error(res.error)
        return res

    def _do_health_check_vg_by_sanlock(self, vg_list):
        # sanlock client command may fail to execute and succeed after retry
        @linux.ignore_error_retry(5, 0.5, return_after_exception=[])
        def _do_get_lockspaces():
            lines = bash.bash_errorout("sanlock client gets").splitlines()
            return [ s.split()[1] for s in lines if s.startswith('s ') ]

        lockspaces = _do_get_lockspaces()
        p = sanlock.SanlockClientStatusParser()
        return {vg: self._do_sanlock_heartbeat_check(vg, p.get_lockspace_record(vg), lockspaces) for vg in vg_list}

    def _do_sanlock_heartbeat_check(self, vg, r, lockspaces):
        res = HealthCheckResult(vg)
        if not r or r.get_lockspace() not in lockspaces:
            res.no_way = True
            return res

        if r.is_adding or r.get_renewal_last_result() == 1:
            res.failed = False
            return res

        if not sanlock.io_failed(r.get_renewal_last_result()):
            logger.warn("sanlock delta lease renewal failed with {} for vg {}, this doesn't look like an IO error".format(r.get_renewal_last_result(), vg))
            res.no_way = True
            return res

        def is_heartbeat_timeout(timeout):
            return abs(last_check - last_success) > timeout

        try:
            last_check = int(linux.monotime())
        except:
            last_check = r.get_renewal_last_attempt()

        last_success = r.get_renewal_last_success()
        max_renewal_failure_seconds = sanlock.calc_id_renewal_fail_seconds(r.get_io_timeout()) - r.get_io_timeout()
        max_renewal_warn_seconds = max_renewal_failure_seconds - 2 * r.get_io_timeout()

        failure = ("vg %s heartbeat failed, details: sanlock last renewal failed with %s and last check is %s, "
                   "last success is %s, max renewal failure is %s seconds" % (vg, r.get_renewal_last_result(),
                                                                              last_check, last_success,
                                                                              max_renewal_failure_seconds))
        if is_heartbeat_timeout(max_renewal_failure_seconds):
            res.failed = True
            res.error = failure
            res.io_timeout = r.get_renewal_last_result() == sanlock.SANLK_AIO_TIMEOUT
            logger.error(failure)
        elif is_heartbeat_timeout(max_renewal_warn_seconds):
            logger.warn(failure)

        return res


    def _do_health_check(self, storage_timeout, max_failure):
        # Step 1: Check all vgs by sanlock
        final_results = self._do_health_check_vg_by_sanlock(self.all_vgs.keys())

        # Step 2: Identify vgs that need additional check by zsblk-agent
        vgs_needing_zsblk_check = [vg for vg, r in final_results.items() if r.no_way]

        # Step 3: If needed, do zsblkagent check and update results
        if vgs_needing_zsblk_check:
            zsblk_results = self._do_health_check_vg_by_zsblkagent(vgs_needing_zsblk_check)
            final_results.update(zsblk_results)

        return final_results

    def get_record_vm_lun(self, vg_uuid, host_uuid):
        return '/dev/%s/host_%s' % (vg_uuid, host_uuid)

    def get_record_vm_device_map(self, vg_uuid):
        return '%s-host_%s' % (vg_uuid, self.host_uuid)


    def check_fencer_heartbeat(self, host_uuid, storage_check_timeout, interval, max_attempts, ps_uuid, hostId=None):
        heartbeat_suc_count = thread.AtomicInteger()
        vm_uuids = []
        exceptions = [None, None]

        def run_abstract_storage_checker():
            try:
                heartbeat_success, vm_uuid_list = AbstractStorageFencer.check_fencer_heartbeat(self, host_uuid, storage_check_timeout, interval, max_attempts, ps_uuid)
                if heartbeat_success:
                    heartbeat_suc_count.inc()
                vm_uuids.extend(vm_uuid_list)
            except Exception as e:
                exceptions[0] = e

        def run_sanlock_checker():
            try:
                if sanlock.check_host_liveness(ps_uuid, hostId, host_uuid):
                    heartbeat_suc_count.inc()
            except Exception as e:
                exceptions[1] = e

        checker_thread = [
            thread.ThreadFacade.run_in_thread(run_abstract_storage_checker),
            thread.ThreadFacade.run_in_thread(run_sanlock_checker)]
        for t in checker_thread:
            t.join()

        if exceptions[0] and exceptions[1]:
            logger.debug(str(exceptions[0]))
            logger.debug(str(exceptions[1]))
            raise Exception("no way to check heartbeat.")

        return heartbeat_suc_count.get() > 0, vm_uuids


    def read_fencer_heartbeat(self, host_uuid, vg_uuid):
        volume_abs_path = self.get_record_vm_lun(vg_uuid, host_uuid)

        # writer has been moved to sharedblock agent, ZSTAC-58438
        def read_content_from_lv():
            with open(volume_abs_path, "rb+") as f:
                content = f.read().replace(b'\x00', b'').decode()
                content = content.split(EOF)[0]
                if len(content) == 0:
                    return None, None

                sbl_data = json.loads(content)
                current_read_heartbeat_time = int(sbl_data.get('heartbeat_time'))
                if sbl_data.get('vm_uuids') is None:
                    current_vm_uuids = []
                else:
                    current_vm_uuids = sbl_data.get('vm_uuids').split(',')

                logger.debug("read shareblock current_read_heartbeat_time:%s, current_vm_uuids: %s" %
                             (current_read_heartbeat_time, current_vm_uuids))

                return current_read_heartbeat_time, current_vm_uuids

        if os.path.exists(volume_abs_path):
            return read_content_from_lv()

        shell.run("%s -asy %s" % (lvm.subcmd("lvchange"), volume_abs_path))
        if not os.path.exists(volume_abs_path):
            # Activate heartbeat lv without lock, this only applies to situations where lv will not be changed temporarily.
            shell.run("%s -asy %s" % (lvm.subcmd("lvchange", lockopts=["skipvg","skiplv"]), volume_abs_path))
            if os.path.exists(volume_abs_path):
                return read_content_from_lv()

        volume_abs_path = volume_abs_path if os.path.exists(volume_abs_path) else "/dev/mapper/%s-host_%s" % (vg_uuid, host_uuid)

        if os.path.exists(volume_abs_path):
            return read_content_from_lv()

        raise Exception("unable to read heartbeat for vg %s" % vg_uuid)

    def runonce(self, storage_timeout, max_failure):
        if len(self.all_vgs) == 0:
            return {}

        logger.debug('running sharedblock fencer health checker on %s' % list(self.all_vgs.keys()))
        return self._do_health_check(storage_timeout, max_failure)

    def get_ha_fencer_name(self):
        return "shareblockFcener"

    def write_fencer_heartbeat(self):
        # type: () -> dict[str, HealthCheckResult]
        return self.runonce(self.storage_timeout, self.max_failure)

    def exec_fencer(self):
        self.do_heartbeat_on_sharedblock_call(self.get_vg_fencer_cmd(self.ps_uuid))

    def is_fencer_private_args_change(self, cmd):
        if cmd.interval == self.health_check_interval and \
                cmd.storageCheckerTimeout == self.storage_timeout and \
                cmd.maxAttempts == self.max_failure and \
                cmd.fail_if_no_path == self.fail_if_no_path:
            return False
        return True

    def update_ha_fencer(self, cmd, ha_fencer):
        logger.debug("sharedblock fencer args changed:\n"
                     "health check interval: %s -> %s\n"
                     "storage_timeout: %s -> %s\n"
                     "max_failure: %s -> %s\n "
                     "fail_if_no_path: %s -> %s\n" % (
                         self.health_check_interval, cmd.interval,
                         self.storage_timeout, cmd.storageCheckerTimeout,
                         self.max_failure, cmd.maxAttempts,
                         self.fail_if_no_path, cmd.fail_if_no_path))

        fencer_class = ha_fencer[self.get_ha_fencer_name()]
        fencer_class.health_check_interval = cmd.interval
        fencer_class.storage_timeout = cmd.storageCheckerTimeout
        fencer_class.max_failure = cmd.maxAttempts
        fencer_class.host_uuid = cmd.hostUuid
        fencer_class.ps_uuid = cmd.vgUuid
        fencer_class.fail_if_no_path = cmd.fail_if_no_path
        return self.get_ha_fencer_name(), fencer_class


class FileSystemHeartbeatController(AbstractStorageFencer):
    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        super(FileSystemHeartbeatController, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.storage_failure = False
        self.report_storage_status = False
        self.max_attempts = 0
        self.host_uuid = None
        self.ps_uuid = None
        self.strategy = None
        self.storage_check_timeout = None
        self.heartbeat_object_name = None
        self.heartbeat_file_dir = 'zs-heartbeat'
        self.heartbeat_file_name = 'heartbeat-file-kvm-host-%s.hb'
        self.mount_path = None
        self.mounted_by_zstack = False
        self.options = None
        self.url = None
        self.interval = None
        self.name = self.get_ha_fencer_name()
        self.fencer_list = []
        self.fencer_triggered_callback = None
        self.try_remount_fs_callback = None
        self.created_time = None
        self._writing_vm_uuid = False

    def prepare_dir(self, dir_path):
        if not self.mounted_by_zstack or linux.is_mounted(self.mount_path):
            if not os.path.exists(dir_path):
                os.makedirs(dir_path, 0o755)
        else:
            if os.path.exists(dir_path):
                linux.rm_dir_force(dir_path)
        return dir_path

    def get_heartbeat_file_path(self):
        return os.path.join(self.get_heartbeat_dir(), self.heartbeat_file_name % self.host_uuid)

    def get_heartbeat_dir(self):
        return os.path.join(self.mount_path, self.heartbeat_file_dir)

    def prepare_heartbeat_dir(self):
        return self.prepare_dir(self.get_heartbeat_dir())

    def get_ha_fencer_name(self):
        return "fileSystemFencer"

    def touch_heartbeat_file(self):
        touch = shell.ShellCmd('timeout %s touch %s' % (self.storage_check_timeout, self.get_heartbeat_file_path()))
        touch(False)
        if touch.return_code != 0:
            logger.warn('unable to touch %s, %s %s' % (self.get_heartbeat_file_path(), touch.stderr, touch.stdout))
        return touch.return_code == 0

    def update_heartbeat_file(self):
        if self.touch_heartbeat_file() is False:
            return False
        if not self._writing_vm_uuid:
            self.write_vm_uuid()
        return True

    @thread.AsyncThread
    def write_vm_uuid(self):
        if self._writing_vm_uuid:
            return
        self._writing_vm_uuid = True
        try:
            heartbeat_file_path = self.get_heartbeat_file_path()

            vm_uuids = find_ps_running_vm(self.mount_path)

            content = {"heartbeat_time": time.time(),
                       "vm_uuids": None if len(vm_uuids) == 0 else ','.join(str(x) for x in vm_uuids)}

            with open(heartbeat_file_path, 'w') as f:
                f.write(json.dumps(content))
        finally:
            self._writing_vm_uuid = False

    def write_fencer_heartbeat(self):
        success_heartbeat = True

        if self.update_heartbeat_file():
            self.reset_failure_count()
            return success_heartbeat

        self.failure += 1
        if self.failure >= self.max_attempts:
            logger.warn('failed to touch the heartbeat file[%s] %s times, we lost the connection to the storage,'
                        'shutdown ourselves' % (self.get_heartbeat_file_path, self.max_attempts))

            success_heartbeat = False
        return success_heartbeat

    def read_fencer_heartbeat(self, host_uuid, ps_uuid):
        current_read_heartbeat_time = [None]
        current_vm_uuids = [None]
        record_vm_running_path = self.get_heartbeat_file_path()
        with open(record_vm_running_path, 'r') as f:
            content = f.read().strip()
            if len(content) == 0:
                return None, None

            sbl_data = json.loads(content)
            current_read_heartbeat_time[0] = int(sbl_data.get('heartbeat_time'))
            if sbl_data.get('vm_uuids') is None:
                current_vm_uuids[0] = []
            else:
                current_vm_uuids[0] = sbl_data.get('vm_uuids').split(',')

            logger.debug("read file system current_read_heartbeat_time: %s, current_vm_uuids: %s" %
                         (current_read_heartbeat_time[0], current_vm_uuids[0]))
            return current_read_heartbeat_time[0], current_vm_uuids[0]

    def check_storage_heartbeat(self):
        if self.write_fencer_heartbeat() is False:
            self.fencer_triggered_callback([self.ps_uuid], 'Disconnected')
            killed_vms, on_storage_vm_uuids = kill_vm_by_xml(self.max_attempts, self.strategy, self.mount_path, True)

            if len(killed_vms) != 0:
                self.fencer_triggered_callback([self.ps_uuid], ','.join(list(killed_vms.keys())))
                clean_network_config(list(killed_vms.keys()))

            self.after_kill_vm(killed_vms, on_storage_vm_uuids)
            self.reset_failure_count()

            if self.mounted_by_zstack and not linux.is_mounted(self.mount_path):
                self.try_remount_fs_callback(self.mount_path, self.ps_uuid, self.created_time, self, self.url, self.options)
                self.prepare_heartbeat_dir()

    def after_kill_vm(self, killed_vm_uuids_pids, on_storage_vm_uuids):
        # type: (dict[str, str], list[str]) -> None
        if not self.mounted_by_zstack:
            return

        killed_vm_uuids = killed_vm_uuids_pids.keys()
        not_kill_on_storage_vm_uuids = set(on_storage_vm_uuids) - killed_vm_uuids
        if self.strategy == 'Permissive':
            if len(not_kill_on_storage_vm_uuids) != 0:
                logger.debug('Permissive strategy, no need to umount fs due to vm %s is still running'
                            % not_kill_on_storage_vm_uuids)
                return
            else:
                logger.debug('Permissive strategy, but no vm is running on storage, umount fs')

        try:
            kill_and_umount(self.mount_path, mount_path_is_nfs(self.mount_path))
        except UmountException:
            killed_vm_pids = killed_vm_uuids_pids.values()
            if shell.run('ps -p %s' % ' '.join(killed_vm_pids)) == 0:
                virsh_list = shell.call("timeout 10 virsh list --all || echo 'cannot obtain virsh list'")
                logger.debug("virsh_list:\n" + virsh_list)
                logger.error('kill vm[pids:%s] failed because of unavailable fs[mountPath:%s].'
                             ' please retry "umount -f %s"' % (killed_vm_pids, self.mount_path, self.mount_path))
                return

    def exec_fencer(self):
        self.check_storage_heartbeat()


class CephHeartbeatController(AbstractStorageFencer):
    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        super(CephHeartbeatController, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.storage_failure = False
        self.report_storage_status = False
        self.max_attempts = None
        self.host_uuid = None
        self.pool_name = None
        self.primary_storage_uuid = None
        self.strategy = None
        self.storage_check_timeout = None
        self.heartbeat_object_name = None
        self.fencer_triggered_callback = None
        self.heartbeat_counter = 0
        self.ioctx = None
        self.interval = 0
        self.report_storage_status_callback = None

    def ceph_in_error_stat(self):
        # HEALTH_OK,HEALTH_WARN,HEALTH_ERR and others(may be empty)...
        health = shell.ShellCmd('timeout %s ceph health' % self.storage_check_timeout)
        health(False)
        # If the command times out, then exit with status 124
        if health.return_code == 124:
            logger.debug('ceph health command timeout, ceph is in error stat')
            return True

        health_status = health.stdout
        ceph_in_error_state = not (health_status.startswith('HEALTH_OK') or health_status.startswith('HEALTH_WARN'))
        if ceph_in_error_state:
            logger.debug("current ceph stat: %s, error detected" % health_status)

        return ceph_in_error_state

    def handle_heartbeat_failure(self):
        self.failure += 1
        logger.debug("heartbeat of host:%s on ceph storage:%s pool:%s failure(%d/%d)" %
                    (self.host_uuid, self.primary_storage_uuid, self.pool_name, self.failure, self.max_attempts))

        if self.failure >= self.max_attempts:
            logger.debug("heartbeat failure reached max attempts %s, check storage state" % self.max_attempts)
            # c.f. We discovered that, Ceph could behave the following:
            #  1. Create heart-beat file, failed with 'File exists'
            #  2. Query the hb file in step 1, and failed again with 'No such file or directory'
            if self.ceph_in_error_stat():
                logger.debug('ceph is in error state, check ha strategy next')

                # for example, pool name is aaa
                # add slash to confirm kill_vm matches vm with volume aaa/volume_path
                # but not aaa_suffix/volume_path
                vm_uuids, _ = kill_vm_by_xml(self.max_attempts, self.strategy, '%s/' % self.pool_name, False)
                if self.strategy == 'Permissive':
                    self.reset_failure_count()

                if vm_uuids:
                    try:
                        self.fencer_triggered_callback([self.primary_storage_uuid], ','.join(vm_uuids))
                    except Exception as e:
                        logger.debug('failed to report fencer triggered result to management node')
                        content = traceback.format_exc()
                        logger.warn(content)
                    clean_network_config(vm_uuids)

                self.storage_failure = True
                self.report_storage_status = True

            # reset the failure count
            self.reset_failure_count()

    def update_heartbeat_timestamp(self, ioctx, heartbeat_object_name, heartbeat_count, write_timeout=5):
        vm_in_ps_uuid_list = find_ps_running_vm(self.pool_name)
        content = {"heartbeat_count": str(heartbeat_count), "vm_uuids": None if len(vm_in_ps_uuid_list) == 0 else ','.join(str(x) for x in vm_in_ps_uuid_list)}
        completion = ioctx.aio_write_full(heartbeat_object_name, str(content))

        waited_time = 0
        while not completion.is_complete():
            time.sleep(1)
            waited_time += 1
            if waited_time == write_timeout:
                logger.debug("write operation to %s not finished util timeout, report update failure" % heartbeat_object_name)
                return False, waited_time

        del completion
        return True, waited_time

    def get_ha_fencer_name(self):
        return "cephFencer"

    def write_fencer_heartbeat(self):
        if self.heartbeat_counter > 100000:
            self.heartbeat_counter = 0
        else:
            self.heartbeat_counter += 1

        return self.update_heartbeat_timestamp(self.ioctx, self.heartbeat_object_name, self.heartbeat_counter, self.storage_check_timeout)

    def get_heartbeat_object_length(self):
        used_time = 0
        length = None
        err = None

        while used_time < self.storage_check_timeout:
            try:
                length = self.ioctx.stat(self.heartbeat_object_name)[0]
            except rados.ObjectNotFound as e:
                err = e
                logger.debug("failed to get ceph object %s length, %s" % (self.heartbeat_object_name, e))

            if length is not None:
                break

            time.sleep(1)
            used_time += 1

        return length, used_time, err

    def read_fencer_heartbeat(self, host_uuid, ps_uuid):
        current_heartbeat_count = [None]
        current_vm_uuids = [None]
        read_complete = threading.Event()

        def get_current_completion(_, content):
            try:
                ceph_data = eval(content)
                current_heartbeat_count[0] = int(ceph_data.get('heartbeat_count').strip())
                current_vm_uuids[0] = ceph_data.get('vm_uuids').split(',')
            finally:
                read_complete.set()

        length, used_time, err = self.get_heartbeat_object_length()
        if err is not None:
            logger.debug("failed to get ceph object %s length, %s" % (self.heartbeat_object_name, err))
            return None, None

        completion = self.ioctx.aio_read(self.heartbeat_object_name, int(length), 0, get_current_completion)

        # Wait for the completion to be done
        read_complete.wait(self.storage_check_timeout - used_time)

        logger.debug("read ceph current_heartbeat_count: %s, current_vm_uuids: %s" %
                     (current_heartbeat_count[0], current_vm_uuids[0]))
        return current_heartbeat_count[0], current_vm_uuids[0]

    def check_ceph_fencer(self):
        heartbeat_success, write_heartbeat_used_time = self.write_fencer_heartbeat()

        logger.debug('flags: [heartbeat_success: %s, storage_failure: %s, report_storage: %s]'
                     % (heartbeat_success,
                        self.storage_failure,
                        self.report_storage_status))

        if heartbeat_success and self.storage_failure and not self.report_storage_status:
            # if heartbeat recovered and storage failure has occured before
            # set report_storage_status to False to report fencer recoverd to management node
            self.report_storage_status = True
            self.storage_failure = False

        if self.report_storage_status:
            if self.storage_failure:
                self.report_storage_status_callback([self.primary_storage_uuid], 'Disconnected')
            else:
                self.report_storage_status_callback([self.primary_storage_uuid], 'Connected')
            # after fencer state reported, set fencer_state_reported to False
            self.report_storage_status = False

        if heartbeat_success:
            logger.debug(
                "heartbeat of host:%s on ceph storage:%s pool:%s success" % (self.host_uuid, self.primary_storage_uuid, self.pool_name))
            # reset failure count after heartbeat succeed
            self.reset_failure_count()
            # continue
        else:
            self.handle_heartbeat_failure()

    def exec_fencer(self):
        self.check_ceph_fencer()


class IscsiNodeStatus(object):
    def __init__(self, vm_uuids):
        self.vm_uuids = vm_uuids
        self.heartbeat_time = time.time()


class IscsiHeartbeatController(AbstractStorageFencer):
    ha_fencer_name = "iscsi"

    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        super(IscsiHeartbeatController, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.heartbeat_path = None
        self.host_id = -1
        self.heartbeat_required_space = 1024 * 1024  # 1MiB
        self.host_uuid = None
        self.covering_paths = []

        self.fencer_triggered_callback = None  # type: callable[list[str], str]
        self.report_storage_status_callback = None  # type: callable

    def get_ha_fencer_name(self):
        return IscsiHeartbeatController.ha_fencer_name

    def write_fencer_heartbeat(self):
        running_vm_uuids = set()
        for covering_path in self.covering_paths:
            running_vm_uuids.update(find_ps_running_vm(covering_path))

        if self._heartbeat_io_check() and self._fill_heartbeat_file(list(running_vm_uuids)):
            self.reset_failure_count()
            return True

        self.failure += 1
        if self.failure >= self.max_attempts:
            logger.warn('failed to touch the heartbeat file[%s] %s times, we lost the connection to the storage,'
                        'shutdown ourselves' % (self.heartbeat_path, self.max_attempts))

            return False

        return True

    def read_fencer_heartbeat(self, host_uuid, ps_uuid):
        # type: (str, str) -> (float, list[str])
        status = self._read_heartbeat_file()
        if not isinstance(status.heartbeat_time, (int, float)) or status.heartbeat_time <= 0:
            raise ValueError('invalid iSCSI heartbeat timestamp for host slot %s' % self.host_id)
        return status.heartbeat_time, status.vm_uuids

    def exec_fencer(self):
        try:
            self._exec_fencer()
        except Exception as e:
            logger.warn(linux.get_exception_stacktrace())

    def _exec_fencer(self):
        if self.write_fencer_heartbeat() is False:
            self.report_storage_status_callback([self.ps_uuid], 'Disconnected')
            killed_vms = self._kill_vm()

            if len(killed_vms) != 0:
                self.fencer_triggered_callback([self.ps_uuid], ','.join(list(killed_vms.keys())))
                clean_network_config(list(killed_vms.keys()))

            self.reset_failure_count()

    def is_fencer_private_args_change(self, cmd):
        pass

    def update_ha_fencer(self, cmd, ha_fencer):
        pass

    @bash.in_bash
    def _fill_heartbeat_file(self, vm_uuids):
        # type: (list[str]) -> bool
        offset = self.host_id * self.heartbeat_required_space
        tmp_file = linux.write_to_temp_file(jsonobject.dumps(IscsiNodeStatus(vm_uuids)) + EOF)

        cmd = "dd if=%s of=%s bs=%s seek=%s oflag=direct" % \
              (tmp_file, self.heartbeat_path, self.heartbeat_required_space, self.host_id)

        r, o, e = bash.bash_roe("timeout 20 " + cmd)
        linux.rm_file_force(tmp_file)
        return r == 0

    def _read_heartbeat_file(self):
        # type: () -> IscsiNodeStatus

        offset = self.host_id * self.heartbeat_required_space
        with open(self.heartbeat_path, 'r') as fd:
            fd.seek(offset)
            return jsonobject.loads(fd.read(1024*1024).split(EOF)[0])

    def _heartbeat_io_check(self):
        heartbeat_check = shell.ShellCmd('sg_inq %s' % self.heartbeat_path)
        heartbeat_check(False)
        if heartbeat_check.return_code != 0:
            logger.warn('failed to check heartbeat[%s], %s' % (self.heartbeat_path, heartbeat_check.stderr))
            return False

        return True

    def _kill_vm(self):
        running_vm_uuids = set()
        ret = {}
        for covering_path in self.covering_paths:
            running_vm_uuids.update(find_ps_running_vm(covering_path))

        for vm_uuid in running_vm_uuids:
            pid = linux.get_vm_pid(vm_uuid)
            linux.kill_process(pid)
            ret[vm_uuid] = pid
        return ret


class CbdNodeStatus(object):
    def __init__(self, vm_uuids):
        self.vm_uuids = vm_uuids
        self.heartbeat_time = time.time()


class CbdHeartbeatController(AbstractStorageFencer):
    ha_fencer_name = "cbd"

    def __init__(self, interval, max_attempts, ps_uuid, run_fencer_list):
        super(CbdHeartbeatController, self).__init__(interval, max_attempts, ps_uuid, run_fencer_list)
        self.heartbeat_path = None
        self.host_id = -1
        self.heartbeat_required_space = 1024 * 1024 # 1MiB
        self.host_uuid = None
        self.covering_paths = []

        self.fencer_triggered_callback = None  # type: callable[list[str], str]
        self.report_storage_status_callback = None  # type: callable

    def get_ha_fencer_name(self):
        return CbdHeartbeatController.ha_fencer_name

    def write_fencer_heartbeat(self):
        running_vm_uuids = set()
        for covering_path in self.covering_paths:
            running_vm_uuids.update(find_ps_running_vm(covering_path))

        if self._heartbeat_io_check() and self._fill_heartbeat_file(list(running_vm_uuids)):
            self.reset_failure_count()
            return True

        self.failure += 1
        if self.failure >= self.max_attempts:
            logger.warn('failed to touch the heartbeat file[%s] %s times, we lost the connection to the storage,'
                        'shutdown ourselves' % (self.heartbeat_path, self.max_attempts))

            return False

        return True

    def read_fencer_heartbeat(self, host_uuid, ps_uuid):
        # type: (str, str) -> (float, list[str])
        status = self._read_heartbeat_file()
        return status.heartbeat_time, status.vm_uuids

    def exec_fencer(self):
        try:
            self._exec_fencer()
        except Exception as e:
            logger.warn(linux.get_exception_stacktrace())

    def _exec_fencer(self):
        if self.write_fencer_heartbeat() is False:
            self.report_storage_status_callback([self.ps_uuid], 'Disconnected')
            killed_vms = self._kill_vm()

            if len(killed_vms) != 0:
                self.fencer_triggered_callback([self.ps_uuid], ','.join(list(killed_vms.keys())))
                clean_network_config(list(killed_vms.keys()))

            self.reset_failure_count()

    def is_fencer_private_args_change(self, cmd):
        pass

    def update_ha_fencer(self, cmd, ha_fencer):
        pass

    @bash.in_bash
    def _fill_heartbeat_file(self, vm_uuids):
        # type: (list[str]) -> bool
        offset = self.host_id * self.heartbeat_required_space
        content = jsonobject.dumps(CbdNodeStatus(vm_uuids)) + EOF
        tmp_file = linux.write_to_temp_file(content)

        cmd = 'qemu-io -c "write -q -s {} {} {}" -f cbd {}_zbs_:/etc/zbs/client.conf'.format(
            tmp_file, offset, len(content), self.heartbeat_path)

        r, o, e = bash.bash_roe("timeout 20 " + cmd)
        linux.rm_file_force(tmp_file)

        if r != 0:
            if linux.catch_bad_alloc_exception(r, e):
                return True
            logger.warn('failed to write heartbeat[%s], %s' % (self.heartbeat_path, e))
            return False

        return True

    def _read_heartbeat_file(self):
        # type: () -> CbdNodeStatus

        offset = self.host_id * self.heartbeat_required_space
        content = qemu.read_image_content("%s_zbs_:/etc/zbs/client.conf" % self.heartbeat_path, offset, 1024*1024, format="cbd")
        return jsonobject.loads(content.split(EOF)[0])

    @bash.in_bash
    def _heartbeat_io_check(self):
        cmd = 'timeout 20 qemu-io -c "read 0G 4k" -f cbd {}_zbs_:/etc/zbs/client.conf'.format(self.heartbeat_path)
        r, o, e = bash.bash_roe(cmd)
        if r != 0:
            if linux.catch_bad_alloc_exception(r, e):
                return True
            logger.warn('failed to check heartbeat[%s], %s' % (self.heartbeat_path, e))
            return False

        return True

    def _kill_vm(self):
        running_vm_uuids = set()
        ret = {}
        for covering_path in self.covering_paths:
            running_vm_uuids.update(find_ps_running_vm(covering_path))

        logger.info("cbd fencer found running vms on ps %s: %s" % (self.ps_uuid, running_vm_uuids))
        for vm_uuid in running_vm_uuids:
            pid = linux.get_vm_pid(vm_uuid)
            try:
                logger.info("cbd fencer try to kill vm %s with pid %s" % (vm_uuid, pid))
                linux.kill_process(pid, is_graceful=False)
            except Exception as e:
                # Actually, kill is only sending signal to the process,
                # even if the VM in uninterruptible sleep, this command will not fail.
                logger.warning("failed to kill vm %s with pid %s: %s" % (vm_uuid, pid, str(e)))
                continue

            logger.info("cbd fencer killed vm %s with pid %s" % (vm_uuid, pid))
            ret[vm_uuid] = pid
        return ret


last_multipath_run = time.time()
QEMU_VERSION = qemu.get_version()
@functools.lru_cache(maxsize=1)
def get_libvirt_version():
    return linux.get_libvirt_version()
host_storage_name = "hostStorageState"
LIVE_LIBVIRT_XML_DIR = "/var/run/libvirt/qemu"
global_allow_fencer_rule = {} # type: dict[str, list]
global_block_fencer_rule = {} # type: dict[str, list]
global_fencer_rule_lock = threading.Lock()
SHAREBLOCK_VM_HA_PARAMS_PATH = "/var/run/zstack/shareBlockVmHaParams"
WRITE_SHAREBLOCKVMHAPARAMS_LOCK = threading.Lock()


def create_shareblock_vm_ha_params(cmd):
    with WRITE_SHAREBLOCKVMHAPARAMS_LOCK:
        if os.path.exists(SHAREBLOCK_VM_HA_PARAMS_PATH):
            return
        with open(SHAREBLOCK_VM_HA_PARAMS_PATH, "w") as f:
            f.write(jsonobject.dumps(cmd))


def update_shareblock_vm_ha_params(vg_uuids, fencer_cmd=None):
    with WRITE_SHAREBLOCKVMHAPARAMS_LOCK:
        if not os.path.exists(SHAREBLOCK_VM_HA_PARAMS_PATH):
            return
        with open(SHAREBLOCK_VM_HA_PARAMS_PATH, 'r+') as f:
            cmd = f.read().strip()
            if len(cmd) == 0 or cmd == '{}':
                return

            cmd_json = json.loads(cmd)
            if fencer_cmd:
                cmd_json.update(fencer_cmd.__dict__)
            cmd_json["vgUuids"] = vg_uuids
            f.seek(0)
            f.truncate(0)
            f.write(jsonobject.dumps(cmd_json))

def stop_vg_heartbeat(vg_uuid):
    with WRITE_SHAREBLOCKVMHAPARAMS_LOCK:
        if not os.path.exists(SHAREBLOCK_VM_HA_PARAMS_PATH):
            return
        with open(SHAREBLOCK_VM_HA_PARAMS_PATH, 'r+') as f:
            param = f.read().strip()
            if len(param) == 0:
                return
            param_dict = json.loads(param)
            vg_list = param_dict.get("vgUuids")
            if isinstance(vg_list, list) and vg_uuid in vg_list:
                vg_list.remove(vg_uuid)

                f.seek(0)
                f.truncate(0)
                f.write(jsonobject.dumps(param_dict))

def remove_shareblock_vm_ha_params():
    with WRITE_SHAREBLOCKVMHAPARAMS_LOCK:
        if os.path.exists(SHAREBLOCK_VM_HA_PARAMS_PATH):
            os.remove(SHAREBLOCK_VM_HA_PARAMS_PATH)

def add_fencer_rule(cmd):
    with global_fencer_rule_lock:
        global global_allow_fencer_rule
        global_allow_fencer_rule.update(
            {rule['fencerName']: global_allow_fencer_rule.get(rule['fencerName'], []) + rule['vmUuids'] for rule in cmd['allowRules']})
        global global_block_fencer_rule
        global_block_fencer_rule.update(
            {rule['fencerName']: global_block_fencer_rule.get(rule['fencerName'], []) + rule['vmUuids'] for rule in cmd['blockRules']})
        logger.debug("add fencer rules %s, global allow fencer: %s, global block fencer: %s" %
                     (jsonobject.dumps(cmd), global_allow_fencer_rule, global_block_fencer_rule))


def remove_fencer_rule(cmd):
    with global_fencer_rule_lock:
        if cmd["allowRules"]:
            global global_allow_fencer_rule
            for rule in cmd["allowRules"]:
                if rule["fencerName"] not in global_allow_fencer_rule:
                    continue
                global_allow_fencer_rule[rule["fencerName"]] = \
                    [vm_uuid for vm_uuid in global_allow_fencer_rule[rule["fencerName"]] if vm_uuid not in rule["vmUuids"]]
                logger.debug("remove allow fencer rule %s, global allow fencer[%s]: %s" %
                             (jsonobject.dumps(cmd), rule["fencerName"], global_allow_fencer_rule[rule["fencerName"]]))

        if cmd["blockRules"]:
            global global_block_fencer_rule
            for rule in cmd["blockRules"]:
                if rule["fencerName"] not in global_block_fencer_rule:
                    continue
                global_block_fencer_rule[rule["fencerName"]] = \
                    [vm_uuid for vm_uuid in global_block_fencer_rule[rule["fencerName"]] if vm_uuid not in rule["vmUuids"]]
                logger.debug("remove block fencer rule %s, global block fencer[%s]: %s" %
                             (jsonobject.dumps(cmd), rule["fencerName"], global_block_fencer_rule[rule["fencerName"]]))


def is_allow_fencer(fencer_name, vm_uuid):
    with global_fencer_rule_lock:
        global global_allow_fencer_rule
        logger.debug("global allow fencer: %s" % global_allow_fencer_rule)
        if fencer_name in global_allow_fencer_rule:
            return vm_uuid in global_allow_fencer_rule[fencer_name]
        return False


def is_block_fencer(fencer_name, vm_uuid):
    with global_fencer_rule_lock:
        global global_block_fencer_rule
        logger.debug("global block fencer: %s" % global_block_fencer_rule)
        if fencer_name in global_block_fencer_rule:
            return vm_uuid in global_block_fencer_rule[fencer_name]
        return False


def clean_network_config(vm_uuids):
    for c in kvmagent.ha_cleanup_handlers:
        logger.debug('clean network config handler: %s\n' % c)
        thread.ThreadFacade.run_in_thread(c, (vm_uuids,))

zstack_uuid_pattern = "[0-9a-f]{8}[0-9a-f]{4}[1-5][0-9a-f]{3}[89ab][0-9a-f]{3}[0-9a-f]{12}"
live_vm_xml_pattern = re.compile(zstack_uuid_pattern + r'\.xml$')

def find_vm_uuid_list_by_process():
    vm_in_process_uuid_list = shell.call("ps -ef | grep -P -o '(qemu-kvm|qemu-system).*?-name\s+(guest=)?\K.*?,' | sed 's/.$//'")
    return vm_in_process_uuid_list.splitlines()

def find_vm_uuid_list_by_virsh():
    vm_in_virsh_uuid_list = shell.call("virsh list | egrep -o '%s' | sort | uniq" % zstack_uuid_pattern)
    return vm_in_virsh_uuid_list.splitlines()


def get_vm_root_disk_path(domain_status):
    def get_disk_path(disk):
        source = disk.find('source')
        if source is None:
            return None
        return source.get('file') or source.get('dev') or source.get('name') or source.get('path')

    candidates = []
    for disk in domain_status.findall('domain/devices/disk'):
        if disk.get('device', 'disk') != 'disk':
            continue
        if disk.find('boot') is not None:
            return get_disk_path(disk)
        target = disk.find('target')
        if target is not None and target.get('dev') in ('vda', 'sda', 'hda'):
            candidates.append(disk)
    return get_disk_path(candidates[0]) if len(candidates) == 1 else None


def find_ps_running_vm(store_uuid):
    if not store_uuid:
        return []
    vm_in_ps_uuid_list = []
    for file_name in os.listdir(LIVE_LIBVIRT_XML_DIR):
        if not live_vm_xml_pattern.match(file_name):
            continue
        xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
        if not xml:
            continue

        try:
            root_path = get_vm_root_disk_path(etree.fromstring(xml))
        except etree.ParseError as e:
            logger.warn('cannot parse live VM XML %s: %s' % (file_name, e))
            continue
        if not root_path or store_uuid not in root_path:
            continue

        vm_uuid = os.path.splitext(file_name)[0]
        pid = linux.get_vm_pid(vm_uuid)
        if pid and linux.process_exists(pid):
            vm_in_ps_uuid_list.append(vm_uuid)
    logger.debug('vm_in_ps_%s_uuid_list:' % store_uuid + str(vm_in_ps_uuid_list))
    return vm_in_ps_uuid_list


DISK_SOURCE_ATTRIBUTES = ('file', 'dev', 'name', 'path')


def get_vm_disk_paths(domain_status):
    devices = domain_status.find('domain/devices')
    if devices is None:
        return None

    disk_paths = set()
    for disk in devices.findall('disk'):
        if disk.find('source') is None and disk.get('device') != 'cdrom':
            return None
        for source in disk.iter('source'):
            paths = [source.get(attr) for attr in DISK_SOURCE_ATTRIBUTES if source.get(attr)]
            if not paths:
                return None
            disk_paths.update(paths)
    return disk_paths


def get_running_vm_disk_paths():
    disk_paths = set()
    try:
        for file_name in os.listdir(LIVE_LIBVIRT_XML_DIR):
            vm_uuid, extension = os.path.splitext(file_name)
            if extension != '.xml':
                continue
            pid = linux.get_vm_pid(vm_uuid)
            if not pid or not linux.process_exists(pid):
                continue
            paths = get_vm_disk_paths(etree.parse(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name)).getroot())
            if paths is None:
                return None
            disk_paths.update(paths)
    except (IOError, OSError, etree.ParseError) as e:
        logger.warn('cannot determine the disks of running VMs: %s' % e)
        return None
    return disk_paths


def not_exec_kill_vm(strategy, vm_uuid, fencer_name):
    return strategy == 'Permissive' and not is_allow_fencer(fencer_name, vm_uuid)


def kill_vm_by_xml(maxAttempts, strategy, mountPath, isFlushbufs = True):
    vm_pids_dict, on_storage_vm_uuids = get_runnning_vm_root_volume_on_ps(maxAttempts, strategy, mountPath, isFlushbufs)
    reason = "because we lost connection to the storage, failed to read the heartbeat file %s times" % maxAttempts
    kill_vm_use_pid(vm_pids_dict, reason)
    return vm_pids_dict, on_storage_vm_uuids


@bash.in_bash
def get_runnning_vm_root_volume_on_ps(maxAttempts, strategy, mountPath, isFlushbufs = True):
    # 1. get root volume from live vm xml
    # 2. make sure io has error
    # 3. filter for mountPaths
    vm_pids_dict = {}
    on_storage_vm_uuids = []
    for file_name in linux.listdir(LIVE_LIBVIRT_XML_DIR):
        xs = file_name.split(".")
        if len(xs) != 2 or xs[1] != "xml":
            continue

        xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
        if not mountPath in xml:
            continue

        vm = linux.VmStruct()
        vm.uuid = xs[0]
        vm.load_from_xml(xml)
        if not vm.root_volume:
            logger.warn("found strange vm[pid: %s, uuid: %s], can not find boot volume" % (vm.pid, vm.uuid))
            continue

        if not mountPath in vm.root_volume:
            continue

        on_storage_vm_uuids.append(vm.uuid)
        if not_exec_kill_vm(strategy, vm.uuid, host_storage_name):
            logger.debug("fencer detect ha strategy is %s skip fence vm[uuid:%s]" % (strategy, vm.uuid))
            continue

        if isFlushbufs:
            r = bash.bash_r("timeout 5 blockdev --flushbufs %s" % vm.root_volume)
            if r == 0:
                logger.debug("volume %s for vm %s io success, skiped" % (vm.root_volume, vm.uuid))
                continue

        vm.pid = linux.get_vm_pid(vm.uuid)
        vm.load_from_xml(xml)

        vm_pids_dict[vm.uuid] = vm.pid
    return vm_pids_dict, on_storage_vm_uuids


def kill_vm(maxAttempts, strategy, mountPaths=None, isFileSystem=None):
    virsh_list = shell.call("virsh list --all")
    logger.debug("virsh_list:\n" + virsh_list)
    
    vm_in_process_uuid_list = find_vm_uuid_list_by_process()
    logger.debug('vm_in_process_uuid_list:\n' + '\n'.join(vm_in_process_uuid_list))

    # kill vm's qemu process
    vm_pids_dict = {}
    on_storage_vm_uuids = []
    for vm_uuid in vm_in_process_uuid_list:
        vm_uuid = vm_uuid.strip()
        if not vm_uuid:
            continue

        if mountPaths and isFileSystem is not None \
                and not need_kill(vm_uuid, mountPaths, isFileSystem):
            continue

        on_storage_vm_uuids.append(vm_uuid)
        if not_exec_kill_vm(strategy, vm_uuid, host_storage_name):
            logger.debug("fencer detect ha strategy is %s skip fence vm[uuid:%s]" % (strategy, vm_uuid))
            continue

        vm_pid = linux.find_vm_pid_by_uuid(vm_uuid)
        if not vm_pid:
            logger.warn('vm %s pid not found' % vm_uuid)
            continue

        vm_pids_dict[vm_uuid] = vm_pid
    reason = "because we lost connection to the storage, failed to read the heartbeat file %s times" % maxAttempts
    kill_vm_use_pid(vm_pids_dict, reason)
    return vm_pids_dict, on_storage_vm_uuids

def kill_vm_use_pid(vm_pids_dict, reason):
    for vm_uuid, vm_pid in list(vm_pids_dict.items()):
        delVnicFromOvsByVmUuidIfExist(vm_uuid)
        kill = shell.ShellCmd('kill -9 %s' % vm_pid)
        kill(False)
        if kill.return_code == 0:
            logger.warn('kill the vm[uuid:%s, pid:%s] %s' % (vm_uuid, vm_pid, reason))
        else:
            logger.warn('failed to kill the vm[uuid:%s, pid:%s] %s' % (vm_uuid, vm_pid, kill.stderr))


def mount_path_is_nfs(mount_path):
    typ = shell.call("mount | grep '%s' | awk '{print $5}'" % mount_path)
    return typ.startswith('nfs')


@linux.retry(times=8, sleep_time=2)
def do_kill_and_umount(mount_path, is_nfs):
    kill_progresses_using_mount_path(mount_path)
    umount_fs(mount_path, is_nfs)


def kill_and_umount(mount_path, is_nfs):
    do_kill_and_umount(mount_path, is_nfs)
    if is_nfs:
        shell.ShellCmd("systemctl start nfs-client.target")(False)


def umount_fs(mount_path, is_nfs):
    if is_nfs:
        shell.ShellCmd("systemctl stop nfs-client.target")(False)
        time.sleep(2)
    o = shell.ShellCmd("umount -f %s" % mount_path)
    o(False)
    if o.return_code != 0:
        raise UmountException(o.stderr)


def kill_progresses_using_mount_path(mount_path):
    o = shell.ShellCmd("pkill -9 -e -f '%s'" % mount_path)
    o(False)
    logger.warn('kill the progresses with mount path: %s, killed process: %s' % (mount_path, o.stdout))


def get_block_vm_root_volume_path(vm_uuid, root_volume_path):
    file_name = "%s.xml" % vm_uuid
    xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
    xmlobj = xmlobject.loads(xml)
    sysinfo = xmlobj.sysinfo
    if xmlobject.has_element(sysinfo, "oemStrings") is not True:
        return root_volume_path

    oem_strings = sysinfo.oemStrings.get_child_node_as_list('entry')
    for oem_string in oem_strings:
        if oem_string.text_.startswith("storage:"):
            return oem_string.text_.replace("storage:", "") + root_volume_path

    return root_volume_path


def get_running_vm_root_volume_path(vm_uuid, is_file_system):
    # 1. get "-drive ... -device ... bootindex=1,
    # 2. get "-boot order=dc ... -drive id=drive-virtio-disk"
    # 3. make sure io has error
    # 4. filter for pv
    out = linux.find_vm_process_by_uuid(vm_uuid)
    if not out:
        logger.warn("can not find process of vm[uuid: %s]" % vm_uuid)
        return None

    pid = out.split(" ")[0]
    cmdline = out.split(" ", 3)[-1]
    if "bootindex=1" in cmdline:
        root_volume_path = find_root_volume_with_bootindex_from_ps_output(cmdline, vm_uuid, is_file_system)
    elif " -boot order=dc" in cmdline:
        # TODO: maybe support scsi volume as boot volume one day
        root_volume_path = find_root_volume_with_bootorder_from_ps_output(cmdline)
    else:
        logger.warn("found strange vm[pid: %s, cmdline: %s], can not find boot volume" % (pid, cmdline))
        return None

    if not root_volume_path:
        logger.warn("failed to find vm[uuid: %s] root volume path,"
                    " dump process info for debug, process dump:\n %s" % (vm_uuid, out))
    else:
        logger.debug("find vm[uuid: %s] root volume path %s" % (vm_uuid, root_volume_path))

    if is_file_system:
        if "/dev/disk/by-id/wwn" in root_volume_path:
            return get_block_vm_root_volume_path(vm_uuid, root_volume_path)
        return root_volume_path

    return root_volume_path.replace("rbd:", "")


def find_root_volume_with_bootindex_and_file_system_from_ps_output(cmdline):
    parts = cmdline.split("bootindex=1")
    if len(parts) <= 1:
        return None

    filename_parts = parts[0].split('filename')
    if len(filename_parts) > 1:
        return filename_parts[-1].split('"')[2]

    drive_parts = parts[0].split(" -drive file=")
    if len(drive_parts) > 1:
        return drive_parts[-1].split(",")[0]

    return None


def find_root_volume_with_bootindex_from_ps_output(cmdline, vm_uuid, is_file_system):
    # try to get vm running qemu version
    qemu_version = qemu.get_running_version(vm_uuid)
    if qemu_version == "":
        qemu_version = QEMU_VERSION

    if NumericVersion(get_libvirt_version()) >= NumericVersion("6.0.0") and NumericVersion(qemu_version) >= NumericVersion("4.2.0"):
        if is_file_system:
            root_volume_path = find_root_volume_with_bootindex_and_file_system_from_ps_output(cmdline)
        else:
            root_volume_path = cmdline.split("bootindex=1")[0].split('image')[0].split('"')[-3] + '/'
    else:
        root_volume_path = cmdline.split("bootindex=1")[0].split(" -drive file=")[-1].split(",")[0]

    return root_volume_path

def find_root_volume_with_bootorder_from_ps_output(cmdline):
    return cmdline.split("id=drive-virtio-disk0")[0].split(" -drive file=")[-1].split(",")[0]

def need_kill(vm_uuid, storage_paths, is_file_system):
    vm_path = get_running_vm_root_volume_path(vm_uuid, is_file_system)

    if not vm_path or vm_path == "" or any([vm_path.startswith(ps_path) for ps_path in storage_paths]):
        return True

    return False

def login_heartbeat_path(url):
    if not url.startswith("iscsi://"):
        raise Exception("unsupported install path[%s]" % url)
    heartbeat_path = iscsi.connect_iscsi_target(url, connect_all=True)

    def wait_device_to_show(_):
        return os.path.exists(heartbeat_path)

    if not linux.wait_callback_success(wait_device_to_show, timeout=30, interval=0.5):
        raise Exception('ISCSI device[%s] is not shown up after 30s' % heartbeat_path)
    return heartbeat_path


class CheckStorageVmUsageRsp(AgentRsp):
    def __init__(self):
        super(CheckStorageVmUsageRsp, self).__init__()
        self.unusedPrimaryStorageUuids = []


class HaPlugin(kvmagent.KvmAgent):
    SCAN_HOST_PATH = "/ha/scanhost"
    SANLOCK_SCAN_HOST_PATH = "/sanlock/scanhost"
    CEPH_HOST_HEARTBEAT_CHECK_PATH = "/ceph/host/heartbeat/check"
    SETUP_SELF_FENCER_PATH = "/ha/selffencer/setup"
    CANCEL_SELF_FENCER_PATH = "/ha/selffencer/cancel"
    CEPH_SELF_FENCER = "/ha/ceph/setupselffencer"
    CANCEL_CEPH_SELF_FENCER = "/ha/ceph/cancelselffencer"
    SHAREDBLOCK_SELF_FENCER = "/ha/sharedblock/setupselffencer"
    CANCEL_SHAREDBLOCK_SELF_FENCER = "/ha/sharedblock/cancelselffencer"
    ALIYUN_NAS_SELF_FENCER = "/ha/aliyun/nas/setupselffencer"
    CANCEL_NAS_SELF_FENCER = "/ha/aliyun/nas/cancelselffencer"
    ISCSI_SELF_FENCER = "/ha/iscsi/setupselffencer"
    CANCEL_ISCSI_SELF_FENCER = "/ha/iscsi/cancelselffencer"
    BLOCK_SELF_FENCER = "/ha/block/setupselffencer"
    CANCEL_BLOCK_SELF_FENCER = "/ha/block/cancelselffencer"
    FILESYSTEM_CHECK_VMSTATE_PATH = "/filesystem/check/vmstate"
    SHAREDBLOCK_CHECK_VMSTATE_PATH = "/sharedblock/check/vmstate"
    ISCSI_CHECK_VMSTATE_PATH = "/iscsi/check/vmstate"
    CHECK_STORAGE_VM_USAGE_PATH = "/ha/storage/vmusage"
    ADD_VM_FENCER_RULE_TO_HOST = "/add/vm/fencer/rule/to/host"
    REMOVE_VM_FENCER_RULE_FROM_HOST = "/remove/vm/fencer/rule/from/host"
    GET_VM_FENCER_RULE = "/get/vm/fencer/rule/"
    SETUP_CBD_SELF_FENCER_PATH = "/ha/cbd/setupselffencer"
    CANCEL_CBD_SELF_FENCER_PATH = "/ha/cbd/cancelselffencer"
    CBD_CHECK_VMSTATE_PATH = "/cbd/check/vmstate"
    SYNC_HA_NETWORK_GROUP_CONFIG_PATH = "/ha/networkgroup/sync"
    REPORT_HA_NETWORK_GROUP_STATUS_PATH = "/ha/networkgroup/report"
    FENCE_VM_ON_SUSPECT_HOST_PATH = "/ha/vm/fenceonsuspecthost"

    FENCER_STATE_PATH = "/ha/selffencer/state"

    NETWORK_GROUP_DEBUG_DUMP_PATH = "/var/log/zstack/NetworkHAGroup.json"

    RET_SUCCESS = "success"
    RET_FAILURE = "failure"
    RET_NOT_STABLE = "unstable"
    STORAGE_DISCONNECTED = "Disconnected"
    STORAGE_CONNECTED = "Connected"

    def __init__(self):
        # {ps_uuid: created_time} e.g. {'07ee15b2f68648abb489f43182bd59d7': 1544513500.163033}
        self.run_fencer_timestamp = {}  # type: dict[str, float]
        self.fencer_fire_timestamp = {}  # type: dict[str, float]
        self.global_storage_ha = []
        self.storage_status = {}  # type: dict[str, float]
        self.fencer_lock = threading.RLock()
        self.sblk_health_checker = SblkHealthChecker()
        self.sblk_fencer_running = False
        self.abstract_ha_fencer_checker = {}
        self.vpc_uuids = []
        self.vpc_lock = threading.RLock()

        self.fencer_storage_list = set()
        self.ceph_fencer_initializations = {}
        self.storage_covering_paths = {}  # type: dict[str, list[str]]

        self.ha_network_group_lock = threading.RLock()
        self.ha_network_group_config_version = -1
        self.ha_network_group_monitors = []
        self.ha_network_group_vm_rules = {}
        self.ha_network_groups = {}
        self.ha_network_group_monitor_failures = {}
        self.ha_network_group_last_status = {}
        self.ha_network_group_reporting_in_flight = False
        self.ha_network_group_report_generation = 0
        self.ha_network_group_monitor_running = False
        self.ha_network_group_monitor_thread_started = False
        self.ha_network_group_monitor_thread = None
        self.ha_network_group_interval = None
        self.ha_network_group_max_attempts = None
        self.ha_network_group_monitor_stop_event = threading.Event()

    @kvmagent.replyerror
    def cancel_ceph_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self.cancel_fencer(cmd.uuid)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def cancel_filesystem_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        for ps_uuid in cmd.psUuids:
            self.cancel_fencer(ps_uuid)

        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def cancel_aliyun_nas_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self.cancel_fencer(cmd.uuid)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def cancel_block_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self.cancel_fencer(cmd.uuid)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def cancel_iscsi_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self.cancel_fencer(cmd.uuid)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def cancel_cbd_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self.cancel_fencer(cmd.uuid)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def setup_aliyun_nas_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        created_time = time.time()
        self.setup_fencer(cmd.uuid, created_time)

        @thread.AsyncThread
        def heartbeat_on_aliyunnas():
            failure = 0

            while self.run_fencer(cmd.uuid, created_time):
                try:
                    time.sleep(cmd.interval)

                    mount_path = cmd.mountPath

                    test_file = os.path.join(mount_path, cmd.heartbeat, '%s-ping-test-file-%s' % (cmd.uuid, kvmagent.HOST_UUID))
                    touch = shell.ShellCmd('timeout 5 touch %s' % test_file)
                    touch(False)
                    if touch.return_code != 0:
                        logger.debug('touch file failed, cause: %s' % touch.stderr)
                        failure += 1
                    else:
                        failure = 0
                        linux.rm_file_force(test_file)
                        continue

                    if failure < cmd.maxAttempts:
                        continue

                    try:
                        logger.warn("aliyun nas storage %s fencer fired!" % cmd.uuid)

                        vm_uuids, _ = kill_vm(cmd.maxAttempts, cmd.strategy)

                        if vm_uuids:
                            self.report_self_fencer_triggered([cmd.uuid], ','.join(vm_uuids))
                            clean_network_config(vm_uuids)

                        # reset the failure count
                        failure = 0
                    except Exception as e:
                        logger.warn("kill vm failed, %s" % e)
                        content = traceback.format_exc()
                        logger.warn("traceback: %s" % content)
                    finally:
                        self.report_storage_status([cmd.uuid], self.STORAGE_DISCONNECTED)

                except Exception as e:
                    logger.debug('self-fencer on aliyun nas primary storage %s stopped abnormally' % cmd.uuid)
                    content = traceback.format_exc()
                    logger.warn(content)

            logger.debug('stop self-fencer on aliyun nas primary storage %s' % cmd.uuid)

        heartbeat_on_aliyunnas()
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def setup_block_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        created_time = time.time()
        self.setup_fencer(cmd.uuid, created_time)
        install_path = cmd.installPath
        heart_beat_wwn_path = install_path.replace("block://", "/dev/disk/by-id/wwn-0x")
        rsp = AgentRsp()

        if os.path.exists(heart_beat_wwn_path) is not True:
            try:
                bash.bash_roe("timeout 120 /usr/bin/rescan-scsi-bus.sh -u >/dev/null")
            except Exception as e:
                pass

        # recheck wwn path
        if os.path.exists(heart_beat_wwn_path) is not True:
            err_msg = "fail to find heartbeat lun, please make sure host is connected with ps"
            logger.debug(err_msg)
            rsp.success = False
            rsp.error = err_msg
            return jsonobject.dumps(rsp)

        def heartbeat_io_check(path):
            heartbeat_check = shell.ShellCmd('sg_inq %s' % path)
            heartbeat_check(False)
            if heartbeat_check.return_code != 0:
                return False

            return True

        @thread.AsyncThread
        def heartbeat_on_block():
            failure = 0

            while self.run_fencer(cmd.uuid, created_time):
                try:
                    time.sleep(cmd.interval)

                    successfully_check_heartbeat = heartbeat_io_check(heart_beat_wwn_path)
                    if successfully_check_heartbeat is not True:
                        logger.debug('heartbeat path %s is not accessible' % heart_beat_wwn_path)
                        failure += 1
                    else:
                        logger.debug('heartbeat path %s is accessible' % heart_beat_wwn_path)
                        failure = 0
                        continue

                    if failure < cmd.maxAttempts:
                        continue

                    try:
                        logger.warn("block storage %s fencer fired!" % cmd.uuid)

                        vm_uuids, _ = kill_vm(cmd.maxAttempts, cmd.strategy, cmd.uuid, True)

                        if vm_uuids:
                            self.report_self_fencer_triggered([cmd.uuid], ','.join(vm_uuids))
                            clean_network_config(vm_uuids)
                            bash.bash_roe("timeout 120 /usr/bin/rescan-scsi-bus.sh -r >/dev/null")
                            bash.bash_roe("timeout 120 /usr/bin/rescan-scsi-bus.sh -u >/dev/null")

                        # reset the failure count
                        failure = 0
                    except Exception as e:
                        logger.warn("kill vm failed, %s" % e)
                        content = traceback.format_exc()
                        logger.warn("traceback: %s" % content)
                    finally:
                        self.report_storage_status([cmd.uuid], 'Disconnected')

                except Exception as e:
                    logger.debug('self-fencer on block primary storage %s stopped abnormally' % cmd.uuid)
                    content = traceback.format_exc()
                    logger.warn(content)

            logger.debug('stop self-fencer on block primary storage %s' % cmd.uuid)

        heartbeat_on_block()
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def setup_cbd_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        created_time = time.time()
        self.setup_fencer(cmd.uuid, created_time)

        @thread.AsyncThread
        def heartbeat_on_cbd(fencer_key, hb_path, covering_paths):
            ps_uuid = cmd.uuid
            fencer_list = []
            if cmd.fencers is not None:
                fencer_list = cmd.fencers

            if host_storage_name in fencer_list:
                fencer_list.append(CbdHeartbeatController.ha_fencer_name)

            cbd_controller = CbdHeartbeatController(cmd.interval, cmd.maxAttempts, ps_uuid, fencer_list)
            cbd_controller.covering_paths = covering_paths
            cbd_controller.report_storage_status = False
            cbd_controller.storage_failure = False
            cbd_controller.failure = 0
            cbd_controller.strategy = cmd.strategy
            cbd_controller.storage_check_timeout = cmd.storageCheckerTimeout
            cbd_controller.host_uuid = cmd.hostUuid
            cbd_controller.host_id = cmd.hostId
            cbd_controller.heartbeat_required_space = cmd.heartbeatRequiredSpace
            cbd_controller.heartbeat_path = hb_path
            cbd_controller.fencer_triggered_callback = self.report_self_fencer_triggered
            cbd_controller.report_storage_status_callback = self.report_storage_status

            self.setup_fencer(fencer_key, created_time, origin_uuid=ps_uuid)
            update_fencer = True
            try:
                fencer_init = {cbd_controller.get_ha_fencer_name(): cbd_controller}
                logger.debug("cbd start run fencer list :%s" % ",".join(fencer_list))
                while self.run_fencer(fencer_key, created_time):
                    time.sleep(cmd.interval)
                    cbd_controller.exec_fencer_list(fencer_init, update_fencer)
                    update_fencer = False

                logger.debug('stop self-fencer on of cbd protocol storage ' + ps_uuid)
            except Exception as e:
                logger.debug('self-fencer on cbd protocol storage %s stopped abnormally, %s' % (ps_uuid, e))
                content = traceback.format_exc()
                logger.warn(content)
                self.report_storage_status([cmd.uuid], self.STORAGE_DISCONNECTED)

        # TODO: support multiple covering path for one heartbeat path
        new_fencer_keys = set()
        self.storage_covering_paths[cmd.uuid] = list(cmd.heartbeatPathByCoveringPaths.__dict__.keys())
        for pool_name, heartbeat_vol in cmd.heartbeatPathByCoveringPaths.__dict__.items():
            key = '%s-%s' % (cmd.uuid, pool_name)
            new_fencer_keys.add(key)
            heartbeat_on_cbd(key, heartbeat_vol, [pool_name])

        self.cancel_partial_fencer(cmd.uuid, lambda k: k.startswith(cmd.uuid + '-') and k not in new_fencer_keys)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def cbd_check_vmstate(self, req):
        rsp = CheckCbdVmStateRsp()
        cmd = jsonobject.loads(req[http.REQUEST_BODY])

        result = dict()
        running_vms = []
        for pool_name, hb_path in cmd.heartbeatPathByCoveringPaths.__dict__.items():
            cbd_controller = CbdHeartbeatController(cmd.interval, cmd.times, cmd.primaryStorageUuid, None)
            cbd_controller.heartbeat_path = hb_path
            cbd_controller.host_uuid = cmd.hostUuid
            cbd_controller.host_id = cmd.hostId
            cbd_controller.storage_check_timeout = cmd.storageCheckerTimeout
            cbd_controller.max_attempts = cmd.times
            cbd_controller.interval = cmd.interval
            cbd_controller.ps_uuid = cmd.primaryStorageUuid

            heartbeat_success, vm_uuids = cbd_controller.check_fencer_heartbeat(
                cbd_controller.host_id, cbd_controller.storage_check_timeout, cbd_controller.interval,
                cbd_controller.max_attempts, cmd.primaryStorageUuid)

            result[pool_name] = heartbeat_success
            if heartbeat_success and vm_uuids:
                running_vms.extend(vm_uuids)

        rsp.result = result
        rsp.vmUuids = list(set(running_vms))

        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def setup_iscsi_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        created_time = time.time()
        self.setup_fencer(cmd.uuid, created_time)

        heartbeat_path = login_heartbeat_path(cmd.heartbeatUrl)

        @thread.AsyncThread
        def heartbeat_on_iscsi(ps_uuid, covering_paths):
            fencer_list = []
            if cmd.fencers is not None:
                fencer_list = cmd.fencers

            if host_storage_name in fencer_list:
                fencer_list.append(IscsiHeartbeatController.ha_fencer_name)

            iscsi_controller = IscsiHeartbeatController(cmd.interval, cmd.maxAttempts, ps_uuid, fencer_list)
            iscsi_controller.covering_paths = covering_paths
            iscsi_controller.report_storage_status = False
            iscsi_controller.storage_failure = False
            iscsi_controller.failure = 0
            iscsi_controller.strategy = cmd.strategy
            iscsi_controller.storage_check_timeout = cmd.storageCheckerTimeout
            iscsi_controller.host_uuid = cmd.hostUuid
            iscsi_controller.host_id = cmd.hostId
            iscsi_controller.heartbeat_required_space = cmd.heartbeatRequiredSpace
            iscsi_controller.heartbeat_path = heartbeat_path
            iscsi_controller.fencer_triggered_callback = self.report_self_fencer_triggered
            iscsi_controller.report_storage_status_callback = self.report_storage_status

            update_fencer = True
            try:
                fencer_init = {iscsi_controller.get_ha_fencer_name(): iscsi_controller}
                logger.debug("iscsi start run fencer list :%s" % ",".join(fencer_list))
                while self.run_fencer(ps_uuid, created_time):
                    time.sleep(cmd.interval)
                    iscsi_controller.exec_fencer_list(fencer_init, update_fencer)
                    update_fencer = False

                logger.debug('stop self-fencer on of iscsi protocol storage ' + ps_uuid)
            except Exception as e:
                logger.debug('self-fencer on iscsi protocol storage %s stopped abnormally, %s' % (ps_uuid, e))
                content = traceback.format_exc()
                logger.warn(content)
                self.report_storage_status([cmd.uuid], self.STORAGE_DISCONNECTED)

        self.storage_covering_paths[cmd.uuid] = cmd.coveringPaths
        heartbeat_on_iscsi(cmd.uuid, cmd.coveringPaths)
        return jsonobject.dumps(AgentRsp())



    @kvmagent.replyerror
    def cancel_sharedblock_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self.cancel_fencer(cmd.vgUuid)
        if len(self.sblk_health_checker.all_vgs) == 0:
            remove_shareblock_vm_ha_params()
        return jsonobject.dumps(AgentRsp())

    def _get_report_url_and_host_uuid(self):
        url = Report.url
        host_uuid = Report.serverUuid

        if (not url or not host_uuid) and hasattr(self, 'config') and self.config is not None:
            if not url:
                url = self.config.get(kvmagent.SEND_COMMAND_URL)
            if not host_uuid:
                host_uuid = self.config.get(kvmagent.HOST_UUID)

        return url, host_uuid

    def report_self_fencer_state_changed_to_mn(self, ps_uuids, retry_times=12, sleep_times=3):

        url, host_uuid = self._get_report_url_and_host_uuid()
        if not url or not host_uuid:
            raise Exception('cannot find SEND_COMMAND_URL or HOST_UUID, unable to report self fencer status[psList:%s]' % ps_uuids)

        report_success = [False]
        @thread.AsyncThread
        @linux.retry(retry_times, sleep_times)
        def report_to_management_node():
            cmd = ReportSelfFencerCmd()
            cmd.psUuids = ps_uuids
            cmd.hostUuid = host_uuid
            logger.debug("report self fencer state changed to mn, ps list %s" % ps_uuids)
            http.json_dump_post(url, cmd, {'commandpath': '/kvm/reportselffencerstatechanged'}, fail_soon=True)
            report_success[0] = True

        def _wait(_):
            return report_success[0]

        report_to_management_node()
        if not linux.wait_callback_success(_wait, timeout=retry_times*sleep_times):
            raise Exception("report self fencer to mn failed for ps list %s" % ps_uuids)

    def do_heartbeat_on_sharedblock(self, cmd):

        def _pause_vm_on_vg(vg):
            for vm in lvm.get_running_vm_root_volume_on_vg(vg):
                shell.run("virsh suspend %s" % vm.uuid)

        def _pause_vm_if_network_failure(vg):
            try:
                self.report_self_fencer_state_changed_to_mn([vg])
            except Exception as e:
                logger.debug("unable report self fencer state to mn because manage network failures for vg %s" % vg)
                logger.debug(str(e))
                _pause_vm_on_vg(vg)
                return True

            logger.debug("report self fencer state to mn, skip fencer vg %s" % vg)
            return False

        def _do_fencer_vg(vg, res):
            # type: (str, HealthCheckResult) -> bool
            fire = self.sblk_health_checker.get_fencer_fire_cnt(vg)
            if self.fencer_fire_timestamp.get(vg) is not None and \
                    time.time() > self.fencer_fire_timestamp.get(vg) and \
                    time.time() - self.fencer_fire_timestamp.get(vg) < (30 * (fire + 1 if fire < 10 else 10)):
                logger.warn("last fencer fire: %s, now: %s, passed: %s seconds, within %s seconds, skip fire",
                            self.fencer_fire_timestamp[vg], time.time(),
                            time.time() - self.fencer_fire_timestamp.get(vg),
                            30 * (fire + 1 if fire < 10 else 10))
                return False

            self.fencer_fire_timestamp[vg] = time.time()
            logger.warn("sharedblock storage %s fencer fired!" % vg)
            self.report_storage_status([vg], self.STORAGE_DISCONNECTED, res.error, retry_times=6)
            self.sblk_health_checker.inc_fencer_fire_cnt(vg)

            if res.no_way:
                return _pause_vm_if_network_failure(vg)

            cmd = self.sblk_health_checker.get_vg_fencer_cmd(vg)

            # kill all vms with root volume on this VG
            vms = lvm.get_running_vm_root_volume_on_vg(vg)
            vms = [vm for vm in vms if not not_exec_kill_vm(cmd.strategy, vm.uuid, host_storage_name)]
            killed_vm_uuids = []

            def _kill_vm(vm):
                try:
                    if not_exec_kill_vm(cmd.strategy, vm.uuid, host_storage_name):
                        return
                    linux.kill_process(vm.pid, is_graceful=not res.io_timeout)
                    logger.warn(
                        'kill the vm[uuid:%s, pid:%s] because we lost connection to the storage.' % (vm.uuid, vm.pid))
                    killed_vm_uuids.append(vm.uuid)

                except Exception as e:
                    logger.warn(
                        'failed to kill the vm[uuid:%s, pid:%s] %s\n%s' % (vm.uuid, vm.pid, e, traceback.format_exc()))

            _run_fencer_vm_kills(vms, _kill_vm)

            for vm in vms:
                for volume in vm.volumes:
                    used_process = linux.linux_lsof(volume)
                    if len(used_process) == 0:
                        try:
                            lvm.deactive_lv(volume, False)
                        except Exception as e:
                            logger.debug("deactivate volume %s for vm %s failed, %s" % (volume, vm.uuid, e))
                            content = traceback.format_exc()
                            logger.warn("traceback: %s" % content)
                    else:
                        logger.debug("volume %s still used: %s, skip to deactivate" % (volume, used_process))

            if len(killed_vm_uuids) != 0:
                self.report_self_fencer_triggered([vg], ','.join(killed_vm_uuids))
                clean_network_config(killed_vm_uuids)

            lvm.remove_partial_lv_dm(vg)

            if lvm.check_vg_status(vg, cmd.storageCheckerTimeout, True)[0] is False:
                lvm.drop_vg_lock(vg)
                lvm.remove_device_map_for_vg(vg, keep_device_map=[self.sblk_health_checker.get_record_vm_device_map(vg)])

            return True

        def fire_fencer(failed_vgs):
            @thread.AsyncThread
            def _fire(vg, res):
                try:
                    if _do_fencer_vg(vg, res):
                        self.sblk_health_checker.firevg(vg)
                except Exception as e:
                    logger.warn("sharedblock fencer for vg %s failed, %s\n%s" % (vg, e, traceback.format_exc()))

            for vg_uuid, result in failed_vgs.items():
                _fire(vg_uuid, result)

        try:
            global last_multipath_run
            if self.sblk_health_checker.fail_if_no_path and time.time() - last_multipath_run > 3600:
                last_multipath_run = time.time()
                thread.ThreadFacade.run_in_thread(linux.set_fail_if_no_path)

            heartbeat_results = self.sblk_health_checker.write_fencer_heartbeat()
            failed_vgs = {vg: r for vg, r in heartbeat_results.items() if r.failed is True or r.no_way is True} # type: dict[str, HealthCheckResult]

            failed_check_vgs = [vg for vg, r in heartbeat_results.items() if r.no_way is True]
            if len(failed_check_vgs) != 0:
                with self.fencer_lock:
                    self.fencer_storage_list -= set(failed_check_vgs)

            no_fenced_vgs = {}
            if len(failed_vgs) != 0:
                logger.warn("sharedblock heartbeat failed on vgs %s" % failed_vgs.keys())
                for vg in failed_vgs:
                    self.storage_status.update({vg : self.STORAGE_DISCONNECTED})
                    if vg not in self.sblk_health_checker.fired_vgs:
                        no_fenced_vgs[vg] = failed_vgs[vg]

            if len(no_fenced_vgs) != 0:
                logger.warn("sharedblock fire fencers on vgs %s" % no_fenced_vgs.keys())
                fire_fencer(no_fenced_vgs)

            recovered_vg = []
            if len(self.sblk_health_checker.fired_vgs) != 0:
                for vg in self.sblk_health_checker.fired_vgs:
                    if vg not in failed_vgs:
                        recovered_vg.append(vg)

            if len(recovered_vg) != 0:
                logger.warn("sharedblock vgs %s recovered" % recovered_vg)
                for vg in recovered_vg:
                    self.storage_status.update({vg : self.STORAGE_CONNECTED})
                    self.sblk_health_checker.fired_vgs.pop(vg)
                    self.fencer_fire_timestamp.pop(vg, None)

            if len(self.sblk_health_checker.fired_vgs) != 0:
                logger.warn(
                    "sharedblock fencer for vgs %s fired before and not recover yet" % self.sblk_health_checker.fired_vgs)

        except Exception as e:
            logger.debug(
                'self-fencer on sharedblock primary storage stopped abnormally[%s], try again soon...' % e)
            content = traceback.format_exc()
            logger.warn(content)

    def setup_sharedblock_self_fencer_from_json(self, cmd):
        rsp = AgentRsp()
        fencer_list = []
        if cmd.fencers is not None:
            fencer_list = cmd.fencers

        if host_storage_name in fencer_list:
            fencer_list.append(self.sblk_health_checker.get_ha_fencer_name())

        fencer_name = self.sblk_health_checker.get_ha_fencer_name()

        @thread.AsyncThread
        def heartbeat_on_sharedblock():
            fencer_init = {}

            ha_fencer = AbstractHaFencer(cmd.interval, cmd.maxAttempts, cmd.vgUuid, fencer_list)
            update_fencer = True
            init_fencer_params(cmd)
            if self.sblk_health_checker.do_heartbeat_on_sharedblock_call is None:
                self.sblk_health_checker.do_heartbeat_on_sharedblock_call = self.do_heartbeat_on_sharedblock
            fencer_init[self.sblk_health_checker.get_ha_fencer_name()] = self.sblk_health_checker
            logger.debug("shareblock start run fencer list :%s" % ",".join(fencer_list))

            while True:
                time.sleep(self.sblk_health_checker.health_check_interval)
                if len(self.sblk_health_checker.all_vgs) > 0:
                    ha_fencer.exec_fencer_list(fencer_init, update_fencer)
                    update_fencer = False
                    self.abstract_ha_fencer_checker[fencer_name] = ha_fencer

        created_time = time.time()
        self.sblk_health_checker.addvg(created_time, cmd)

        def init_fencer_params(cmd):
            self.sblk_health_checker.health_check_interval = cmd.interval
            self.sblk_health_checker.storage_timeout = cmd.storageCheckerTimeout
            self.sblk_health_checker.max_failure = cmd.maxAttempts
            self.sblk_health_checker.host_uuid = cmd.hostUuid
            self.sblk_health_checker.ps_uuid = cmd.vgUuid

        with self.fencer_lock:
            if self.sblk_health_checker.get_ha_fencer_name() in self.abstract_ha_fencer_checker:
                self.abstract_ha_fencer_checker[fencer_name].fencer_args_check(cmd, fencer_name, fencer_list)

            if not self.sblk_fencer_running:
                logger.debug("sharedblock fencer start with vg [%s %s]" % (
                    (cmd.vgUuid, jsonobject.dumps(self.sblk_health_checker.get_vg_fencer_cmd(cmd.vgUuid)))))
                heartbeat_on_sharedblock()
                self.sblk_fencer_running = True
            else:
                logger.debug("sharedblock fencer already running, just add vg[%s %s]" %
                             (cmd.vgUuid, jsonobject.dumps(self.sblk_health_checker.get_vg_fencer_cmd(cmd.vgUuid))))

        ready = self.sblk_health_checker.fencer_backend_ready(cmd.vgUuid)
        if ready:
            self.setup_fencer(cmd.vgUuid, created_time)
        else:
            rsp.success = False
            rsp.error = "vg %s fencer backend is not ready yet. we will retry later." % cmd.vgUuid

        return rsp

    @kvmagent.replyerror
    def setup_sharedblock_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        create_shareblock_vm_ha_params(cmd)

        rsp = self.setup_sharedblock_self_fencer_from_json(cmd)
        return jsonobject.dumps(rsp)

    def _commit_ceph_fencer_initialization(self, ps_uuid, initialization, publish):
        with self.fencer_lock:
            if self.ceph_fencer_initializations.get(ps_uuid) is not initialization:
                return False
            if not initialization.commit(publish):
                return False
            self.ceph_fencer_initializations.pop(ps_uuid, None)
            return True

    @kvmagent.replyerror
    def setup_ceph_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = AgentRsp()

        pool_names = cmd.poolNames or []

        if not pool_names:
            rsp.success = False
            rsp.error = 'cannot setup ceph fencer without a pool name'
            return jsonobject.dumps(rsp)

        setup_timeout = cmd.storageCheckerTimeout

        created_time = time.time()

        def get_fencer_key(ps_uuid, pool_name):
            return '%s-%s' % (ps_uuid, pool_name)

        with self.fencer_lock:
            previous_initialization = self.ceph_fencer_initializations.get(cmd.uuid)
            if previous_initialization is not None:
                rsp.success = False
                rsp.error = 'previous ceph fencer initialization is still exiting'
                return jsonobject.dumps(rsp)
            self.cancel_fencer(cmd.uuid)
            initialization = CephFencerInitialization(len(pool_names))
            self.ceph_fencer_initializations[cmd.uuid] = initialization

        @thread.AsyncThread
        def heartbeat_on_ceph(ps_uuid, pool_name):
            ceph_controller = CephHeartbeatController(cmd.interval, cmd.maxAttempts, ps_uuid, None)
            ceph_controller.pool_name = pool_name
            ceph_controller.primary_storage_uuid = ps_uuid
            ceph_controller.max_attempts = cmd.maxAttempts
            ceph_controller.report_storage_status = False
            ceph_controller.storage_failure = False
            ceph_controller.strategy = cmd.strategy
            ceph_controller.storage_check_timeout = cmd.storageCheckerTimeout
            ceph_controller.host_uuid = cmd.hostUuid
            ceph_controller.heartbeat_object_name = ceph.get_heartbeat_object_name(cmd.uuid, cmd.hostUuid)
            ceph_controller.fencer_triggered_callback = self.report_self_fencer_triggered
            ceph_controller.report_storage_status_callback = self.report_storage_status
            fencer_list = []
            if cmd.fencers is not None:
                fencer_list = cmd.fencers

            if host_storage_name in fencer_list:
                fencer_list.append(ceph_controller.get_ha_fencer_name())

            ha_fencer = AbstractHaFencer(cmd.interval, cmd.maxAttempts, cmd.vgUuid, fencer_list)
            update_fencer = True
            try:
                logger.debug("config file: %s, pool name: %s" % (conf_path, pool_name))
                additional_conf_dict = {}
                fencer_init = {}
                if keyring_path:
                    additional_conf_dict['keyring'] = keyring_path
                rados_timeout = str(cmd.storageCheckerTimeout)
                additional_conf_dict['client_mount_timeout'] = rados_timeout
                additional_conf_dict['rados_mon_op_timeout'] = rados_timeout

                with rados.Rados(conffile=conf_path, conf=additional_conf_dict, name=username) as cluster:
                    logger.debug("connected to ceph[uuid: %s] cluster" % ceph_controller.primary_storage_uuid)
                    with cluster.open_ioctx(pool_name) as ioctx:
                        logger.debug("open ceph[uuid: %s] pool: %s]" % (ceph_controller.primary_storage_uuid, ceph_controller.pool_name))
                        ceph_controller.ioctx = ioctx
                        fencer_init[ceph_controller.get_ha_fencer_name()] = ceph_controller

                        if not initialization.report_ready() or not initialization.wait_for_commit(setup_timeout):
                            return

                        logger.debug("ceph start run fencer list :%s" % ",".join(fencer_list))
                        fencer_key = get_fencer_key(ps_uuid, pool_name)
                        while self.run_fencer(fencer_key, created_time):
                            time.sleep(cmd.interval)
                            ha_fencer.exec_fencer_list(fencer_init, update_fencer)
                            update_fencer = False
                        logger.debug('stop self-fencer on pool %s of ceph primary storage' % pool_name)
            except Exception as e:
                logger.debug('self-fencer on pool %s ceph primary storage stopped abnormally, %s' % (pool_name, e))
                content = traceback.format_exc()
                logger.warn(content)
                initialization.report_failure(pool_name, e)
                if initialization.committed:
                    self.report_storage_status([cmd.uuid], self.STORAGE_DISCONNECTED)
            finally:
                if initialization.finish_workers():
                    with self.fencer_lock:
                        if initialization.aborted and self.ceph_fencer_initializations.get(cmd.uuid) is initialization:
                            self.ceph_fencer_initializations.pop(cmd.uuid, None)

        started_workers = 0
        try:
            conf_path, keyring_path, username = ceph.update_ceph_client_access_conf(cmd.uuid, cmd.monUrls, cmd.userKey, cmd.manufacturer, cmd.fsId)
            for pool_name in pool_names:
                heartbeat_on_ceph(cmd.uuid, pool_name)
                started_workers += 1
            initialized, error = initialization.wait_for_ready(setup_timeout)
        except Exception as e:
            initialization.finish_workers(len(pool_names) - started_workers)
            initialized = False
            error = 'failed to start ceph fencer worker: %s' % e

        def publish_fencer_state():
            for pool_name in pool_names:
                self.setup_fencer(get_fencer_key(cmd.uuid, pool_name),
                                  created_time, origin_uuid=cmd.uuid)

        if initialized and self._commit_ceph_fencer_initialization(
                cmd.uuid, initialization, publish_fencer_state):
            return jsonobject.dumps(rsp)
        if initialized:
            error = initialization.error or 'ceph fencer initialization was canceled'

        initialization.abort(error or 'failed to initialize ceph fencer')
        with self.fencer_lock:
            if initialization.finished_workers == initialization.worker_count and \
                    self.ceph_fencer_initializations.get(cmd.uuid) is initialization:
                self.ceph_fencer_initializations.pop(cmd.uuid, None)
        rsp.success = False
        rsp.error = error
        return jsonobject.dumps(rsp)

    def try_remount_fs(self, mount_path, ps_uuid, created_time, file_system_controller, url, options):
        if mount_path_is_nfs(mount_path):
            shell.run("systemctl start nfs-client.target")

        while self.run_fencer(ps_uuid, created_time):
            if linux.is_mounted(path=mount_path) and file_system_controller.update_heartbeat_file():
                self.report_storage_status([ps_uuid], 'Connected')
                logger.debug("fs[uuid:%s] is reachable again, report to management" % ps_uuid)
                break
            try:
                logger.debug('fs[uuid:%s] is unreachable, it will be remounted after 180s' % ps_uuid)
                time.sleep(180)
                if not self.run_fencer(ps_uuid, created_time):
                    break
                linux.remount(url, mount_path, options)
                self.report_storage_status([ps_uuid], 'Connected')
                logger.debug("remount fs[uuid:%s] success, report to management" % ps_uuid)
                break
            except:
                logger.warn('remount fs[uuid:%s] fail, try again soon' % ps_uuid)
                kill_progresses_using_mount_path(mount_path)

        logger.debug('stop remount fs[uuid:%s]' % ps_uuid)

    @kvmagent.replyerror
    def setup_self_fencer(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])

        @thread.AsyncThread
        def heartbeat_file_fencer(mount_path, ps_uuid, mounted_by_zstack, url, options):
            file_system_controller = FileSystemHeartbeatController(cmd.interval, cmd.maxAttempts, ps_uuid, None)
            file_system_controller.mount_path = mount_path
            file_system_controller.ps_uuid = ps_uuid
            file_system_controller.mounted_by_zstack = mounted_by_zstack
            file_system_controller.url = url
            file_system_controller.options = options
            file_system_controller.host_uuid = cmd.hostUuid
            file_system_controller.interval = cmd.interval
            file_system_controller.max_attempts = cmd.maxAttempts
            file_system_controller.strategy = cmd.strategy
            file_system_controller.storage_check_timeout = cmd.storageCheckerTimeout
            file_system_controller.fencer_triggered_callback = self.report_self_fencer_triggered
            file_system_controller.try_remount_fs_callback = self.try_remount_fs
            fencer_list = []
            if cmd.fencers is not None:
                fencer_list = cmd.fencers

            if host_storage_name in fencer_list:
                fencer_list.append(file_system_controller.get_ha_fencer_name())

            file_system_controller.prepare_heartbeat_dir()
            heartbeat_file_path = file_system_controller.get_heartbeat_file_path()

            created_time = time.time()
            self.setup_fencer(ps_uuid, created_time)
            file_system_controller.created_time = created_time

            ha_fencer = AbstractHaFencer(cmd.interval, cmd.maxAttempts, cmd.vgUuid, fencer_list)
            update_fencer = True
            fencer_init = {}
            fencer_init[file_system_controller.get_ha_fencer_name()] = file_system_controller
            logger.debug("file system start run fencer list :%s" % ",".join(fencer_list))
            try:
                while self.run_fencer(ps_uuid, created_time):
                    time.sleep(file_system_controller.interval)
                    ha_fencer.exec_fencer_list(fencer_init, update_fencer)
                    update_fencer = False
                logger.debug('stop heartbeat[%s] for filesystem self-fencer' % heartbeat_file_path)

            except:
                content = traceback.format_exc()
                logger.warn(content)

        for mount_path, uuid, mounted_by_zstack, url, options in zip(cmd.mountPaths, cmd.uuids, cmd.mountedByZStack, cmd.urls, cmd.mountOptions):
            if not linux.timeout_isdir(mount_path):
                raise Exception('the mount path[%s] is not a directory' % mount_path)

            heartbeat_file_fencer(mount_path, uuid, mounted_by_zstack, url, options)

        return jsonobject.dumps(AgentRsp())


    @kvmagent.replyerror
    def scan_host(self, req):
        rsp = ScanRsp()

        success = 0
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        for i in range(0, cmd.times):
            if shell.run("nmap --host-timeout 10s -sP -PI %s --disable-arp-ping | grep -q 'Host is up'" % cmd.ip) == 0:
                success += 1

            if success == cmd.successTimes:
                rsp.result = self.RET_SUCCESS
                return jsonobject.dumps(rsp)

            time.sleep(cmd.interval)

        if success == 0:
            rsp.result = self.RET_FAILURE
            return jsonobject.dumps(rsp)

        # WE SUCCEED A FEW TIMES, IT SEEMS THE CONNECTION NOT STABLE
        success = 0
        for i in range(0, cmd.successTimes):
            if shell.run("nmap --host-timeout 10s -sP -PI %s --disable-arp-ping | grep -q 'Host is up'" % cmd.ip) == 0:
                success += 1

            time.sleep(cmd.successInterval)

        if success == cmd.successTimes:
            rsp.result = self.RET_SUCCESS
            return jsonobject.dumps(rsp)

        if success == 0:
            rsp.result = self.RET_FAILURE
            return jsonobject.dumps(rsp)

        rsp.result = self.RET_NOT_STABLE
        logger.info('scanhost[%s]: %s' % (cmd.ip, rsp.result))
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def file_system_check_vmstate(self, req):
        rsp = CheckFileSystemVmStateRsp()
        rsp.result = {}

        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        file_system_controller = FileSystemHeartbeatController(cmd.interval, cmd.times, cmd.primaryStorageUuid, None)
        file_system_controller.host_uuid = cmd.targetHostUuid
        file_system_controller.mount_path = cmd.mountPath
        ps_uuid = cmd.primaryStorageUuid

        record_vm_running_path = file_system_controller.get_heartbeat_file_path()

        if not os.path.exists(record_vm_running_path):
            rsp.result[ps_uuid] = False
            return jsonobject.dumps(rsp)

        logger.debug("check if host[%s] is still alive" % cmd.targetHostUuid)
        heartbeat_success, vm_running_uuids = file_system_controller.check_fencer_heartbeat(
            cmd.targetHostUuid, cmd.storageCheckerTimeout, cmd.interval, cmd.times, cmd.primaryStorageUuid)

        result = {ps_uuid: heartbeat_success}
        rsp.result = result
        rsp.vmUuids = vm_running_uuids
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def ceph_host_heartbeat_check(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = CephHostHeartbeatCheckRsp()

        ceph_controller = CephHeartbeatController(cmd.interval, cmd.times, cmd.primaryStorageUuid, None)
        result = {}
        runningVms = []

        ceph_conf, keyring_path, username = ceph.get_ceph_client_conf(cmd.primaryStorageUuid, cmd.manufacturer)

        if not os.path.exists(ceph_conf):
            rsp.success = False
            return jsonobject.dumps(rsp)

        additional_conf_dict = {}
        if keyring_path:
            # use additional_conf_dict to make keyring file a config of Rados connection
            # and resolve compatibility issue of open-source and other types of ceph storage.
            additional_conf_dict['keyring'] = keyring_path

        for pool_name in cmd.poolNames:
            image = None
            with rados.Rados(conffile=ceph_conf, conf=additional_conf_dict, name=username) as cluster:
                with cluster.open_ioctx(pool_name) as ioctx:
                    heartbeat_object_name = ceph.get_heartbeat_object_name(cmd.primaryStorageUuid, cmd.targetHostUuid)
                    if not heartbeat_object_name:
                        logger.debug("Failed to get heartbeat file info of pool %s" % pool_name)
                        continue

                    ceph_controller.ioctx = ioctx
                    ceph_controller.heartbeat_object_name = heartbeat_object_name
                    ceph_controller.host_uuid = cmd.targetHostUuid
                    ceph_controller.storage_check_timeout = cmd.storageCheckerTimeout
                    ceph_controller.max_attempts = cmd.times
                    ceph_controller.interval = cmd.interval

                    heartbeat_success, vm_uuids = ceph_controller.check_fencer_heartbeat(
                        ceph_controller.host_uuid, ceph_controller.storage_check_timeout, ceph_controller.interval,
                        ceph_controller.max_attempts, cmd.primaryStorageUuid)

                    result[pool_name] = heartbeat_success
                    if vm_uuids is not None:
                        runningVms.extend(vm_uuids)
                    if not heartbeat_success:
                        break

        rsp.result = result
        rsp.vmUuids = list(set(runningVms))
        return jsonobject.dumps(rsp)

    def _is_pre_fence_ssh_unreachable(self, rc, out, err):
        if rc != 255:
            return False

        output = "%s\n%s" % (out if out else "", err if err else "")
        unreachable_errors = [
            "Connection timed out",
            "No route to host",
            "Network is unreachable",
            "Connection refused",
        ]
        return any(e in output for e in unreachable_errors)

    @kvmagent.replyerror
    def fence_vm_on_suspect_host(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = FenceVmOnSuspectHostRsp()

        vm_uuid = cmd.vmUuid
        target_ip = cmd.targetHostIp.strip() if cmd.targetHostIp else ""
        target_ips = ([target_ip] if target_ip else []) + (cmd.targetHostExtraIps or [])

        if not target_ips:
            rsp.success = False
            rsp.error = "targetHostIp or targetHostExtraIps is required to fence vm[%s] on suspect host" % vm_uuid
            logger.warn(rsp.error)
            return jsonobject.dumps(rsp)

        target_user = cmd.targetHostUsername if cmd.targetHostUsername else "root"
        target_port = int(cmd.targetHostSshPort) if cmd.targetHostSshPort else 22
        target_private_key = cmd.targetHostPrivateKey
        ssh_timeout = int(cmd.sshTimeoutSec) if cmd.sshTimeoutSec else 20

        remote_cmd = (
            "(timeout 8 virsh destroy {uuid} >/dev/null 2>&1 || true); "
            "pkill -9 -f '[q]emu-[ks].*{uuid}' >/dev/null 2>&1 || true; "
            "sleep 1; "
            "if pgrep -f '[q]emu-[ks].*{uuid}' >/dev/null 2>&1; then echo QEMU_ALIVE; exit 2; fi; "
            "echo QEMU_DEAD"
        ).format(uuid=vm_uuid)

        private_key_file = linux.write_to_temp_file(target_private_key if target_private_key else "")
        os.chmod(private_key_file, 0o600)
        errors = []
        try:
            for target_ip in target_ips:
                ssh_argv = (
                    "timeout %d ssh -i %s -p %d "
                    "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
                    "-o ConnectTimeout=5 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 "
                    "-o BatchMode=no %s@%s %s"
                ) % (ssh_timeout, private_key_file, target_port, target_user, target_ip,
                     linux.shellquote(remote_cmd))

                logger.info("fence vm[%s] on suspect host[%s] via this peer" % (vm_uuid, target_ip))
                try:
                    s = shell.ShellCmd(ssh_argv)
                    s(False)
                except Exception as e:
                    error = "failed to execute ssh command for suspect host[%s]: %s" % (target_ip, str(e))
                    errors.append(error)
                    logger.error(error)
                    continue

                rc, out, err = s.return_code, s.stdout, s.stderr
                if rc == 0:
                    logger.info("vm[%s] confirmed dead on suspect host[%s]" % (vm_uuid, target_ip))
                    return jsonobject.dumps(rsp)
                elif self._is_pre_fence_ssh_unreachable(rc, out, err):
                    logger.info("ssh to suspect host[%s] failed (rc=%s, err=%s), treat as unreachable"
                                % (target_ip, rc, err))
                    continue
                elif rc == 2:
                    error = "qemu still alive on %s after force-destroy attempt" % target_ip
                else:
                    error = "failed to fence vm[%s] on suspect host[%s], ssh rc=%s, stdout=%s, stderr=%s" % (
                        vm_uuid, target_ip, rc, out, err)
                errors.append(error)
                logger.error(error)
        finally:
            linux.rm_file_force(private_key_file)

        if errors:
            rsp.success = False
            rsp.error = "pre-fence failures: [%s]" % "; ".join(errors)
            logger.error(rsp.error)

        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def sanlock_scan_host(self, req):
        def parseLockspaceHostIdPair(s):
            xs = s.split(':', 3)
            return xs[0].split()[-1], int(xs[1])

        def check_host_status(myHostId, lkspc, hostIds):
            hstatus = shell.call("timeout 5 sanlock client host_status -s %s -D" % lkspc)
            parser = sanlock.SanlockHostStatusParser(hstatus)

            result = {}
            if not parser.is_alive(myHostId):
                logger.info("[SANLOCK] current node has no LIVE records for lockspace: %s" % lkspc)
                return result

            for target in cmd.hostIds:
                hostId, psUuid = target.hostId, target.psUuid
                if psUuid not in lkspc: continue

                timed_out = parser.is_timed_out(hostId)
                if timed_out is not None:
                    result[psUuid + '_' + str(hostId)] = not timed_out
            return result

        rsp = SanlockScanRsp()
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        cstatus = shell.call("timeout 5 sanlock client gets -h 1")
        logger.info("[SANLOCK] reports client status:\n" + cstatus)
        pairs = [ parseLockspaceHostIdPair(line) for line in [x for x in cstatus.splitlines() if x.startswith('s')] ]

        if len(pairs) == 0:
            logger.info("[SANLOCK] host id not found")
            return jsonobject.dumps(rsp)

        result = {}
        for lkspc, hid in pairs:
            res = check_host_status(hid, lkspc, cmd.hostIds)
            result.update(res)

        if len(result) == 0:
            return jsonobject.dumps(rsp)

        rsp.result = result
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def sharedblock_check_vmstate(self, req):
        rsp = CheckShareBlockVmStateRsp()
        rsp.result = {}
        cmd = jsonobject.loads(req[http.REQUEST_BODY])

        heartbeat_success, vm_uuids = self.sblk_health_checker.check_fencer_heartbeat(
            cmd.hostUuid, cmd.storageCheckerTimeout, cmd.interval, cmd.times, cmd.psUuid, cmd.hostId)
        rsp.result[cmd.psUuid] = heartbeat_success
        rsp.vmUuids = vm_uuids
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def check_storage_vm_usage(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = CheckStorageVmUsageRsp()
        covering_paths = {ps_uuid: self.storage_covering_paths.get(ps_uuid) for ps_uuid in cmd.primaryStorageUuids}
        covering_paths = {ps_uuid: paths for ps_uuid, paths in covering_paths.items() if paths}
        if not covering_paths:
            return jsonobject.dumps(rsp)

        disk_paths = get_running_vm_disk_paths()
        if disk_paths is None:
            return jsonobject.dumps(rsp)

        rsp.unusedPrimaryStorageUuids = [ps_uuid for ps_uuid, paths in covering_paths.items()
                                         if not any(cover in disk for cover in paths for disk in disk_paths)]
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def iscsi_check_vmstate(self, req):
        rsp = CheckIscsiVmStateRsp()
        rsp.result = {}
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = CheckIscsiVmStateRsp()

        iscsi_controller = IscsiHeartbeatController(cmd.interval, cmd.times, cmd.primaryStorageUuid, None)
        iscsi_controller.heartbeat_path = login_heartbeat_path(cmd.heartbeatUrl)
        iscsi_controller.host_uuid = cmd.hostUuid
        iscsi_controller.host_id = cmd.hostId
        iscsi_controller.storage_check_timeout = cmd.storageCheckerTimeout
        iscsi_controller.max_attempts = cmd.times
        iscsi_controller.interval = cmd.interval
        iscsi_controller.ps_uuid = cmd.primaryStorageUuid

        heartbeat_success, vm_uuids = iscsi_controller.check_fencer_heartbeat(
            iscsi_controller.host_id, iscsi_controller.storage_check_timeout, iscsi_controller.interval,
            iscsi_controller.max_attempts, cmd.primaryStorageUuid)

        rsp.result = {cmd.primaryStorageUuid: heartbeat_success}
        rsp.vmUuids = list(set(vm_uuids))
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def get_fencer_state(self, req):
        rsp = FencerStateRsp()

        rsp.psUuids = list(self.fencer_storage_list)
        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def add_vm_fencer_rule_to_host(self, req):
        rsp = AgentRsp()
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        add_fencer_rule(cmd)

        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def remove_vm_fencer_rule_from_host(self, req):
        rsp = AgentRsp()
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        remove_fencer_rule(cmd)

        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def get_vm_fencer_rule(self, req):
        rsp = GetVmFencerRuleRsp()
        rsp.allowRules = global_allow_fencer_rule
        rsp.blockRules = global_block_fencer_rule
        return jsonobject.dumps(rsp)

    def _normalize_weighted_network_rules(self, raw_rules):
        if not isinstance(raw_rules, list):
            return []

        normalized_rules = []
        for rule in raw_rules:
            if not isinstance(rule, dict):
                continue

            resource = rule.get('resource')
            if not isinstance(resource, string_types) or not resource:
                continue

            try:
                weight = int(rule.get('weight', 0))
            except (TypeError, ValueError):
                weight = 0

            if weight <= 0:
                continue

            normalized_rules.append({
                'resource': resource,
                'weight': weight
            })

        return sorted(normalized_rules, key=lambda r: (r['resource'], r['weight']))

    def _normalize_vm_network_group_subgroups(self, groups):
        if not isinstance(groups, dict):
            return {}

        normalized_groups = {}
        for group_uuid, group_cfg in groups.items():
            if not isinstance(group_uuid, string_types) or not isinstance(group_cfg, dict):
                continue

            try:
                min_score = int(group_cfg.get('minScore', 1))
            except (TypeError, ValueError):
                min_score = 1

            rules = self._normalize_weighted_network_rules(group_cfg.get('rules') or [])
            if not rules:
                continue

            normalized_groups[group_uuid] = {
                'minScore': max(min_score, 1),
                'rules': rules
            }

        return normalized_groups

    def _normalize_ha_network_group_vm_rules(self, vm_rules):
        if not isinstance(vm_rules, dict):
            return {}

        normalized = {}
        for vm_uuid, vm_cfg in vm_rules.items():
            if not isinstance(vm_uuid, string_types) or not isinstance(vm_cfg, dict):
                continue

            groups = vm_cfg.get('groups')
            if not isinstance(groups, dict):
                logger.warn('ignore malformed ha network group vm config[%s], groups is not a dict' % vm_uuid)
                continue

            normalized_groups = self._normalize_vm_network_group_subgroups(groups)
            if not normalized_groups:
                logger.warn('ignore malformed ha network group vm config[%s], no valid groups found' % vm_uuid)
                continue

            normalized[vm_uuid] = {
                'groups': normalized_groups
            }

        return normalized

    def _normalize_ha_network_groups(self, network_groups):
        if not isinstance(network_groups, dict):
            return {}

        normalized = {}
        for group_uuid, group_cfg in network_groups.items():
            if not isinstance(group_uuid, string_types) or not isinstance(group_cfg, dict):
                continue

            rules = group_cfg.get('rules') or []
            if not isinstance(rules, list):
                logger.warn('ignore malformed ha network group[%s], rules is not a list' % group_uuid)
                continue

            normalized_rules = self._normalize_weighted_network_rules(rules)

            if not normalized_rules:
                logger.warn('ignore malformed ha network group[%s], no valid rules found' % group_uuid)
                continue

            try:
                min_required_score = int(group_cfg.get('minAvailableCount', 1))
            except (TypeError, ValueError):
                min_required_score = 1

            min_required_score = max(min_required_score, 1)
            total_weight = sum(rule['weight'] for rule in normalized_rules)
            if min_required_score > total_weight:
                logger.warn('ha network group[%s] minAvailableCount[%s] exceeds total weight[%s], group will always be Down' % (
                    group_uuid, min_required_score, total_weight
                ))

            normalized[group_uuid] = {
                'rules': normalized_rules,
                'minAvailableCount': min_required_score
            }

        return normalized

    def _build_ha_network_group_snapshot(self):
        with self.ha_network_group_lock:
            return {
                'configVersion': self.ha_network_group_config_version,
                'monitors': list(self.ha_network_group_monitors),
                'vmRules': json.loads(json.dumps(self.ha_network_group_vm_rules)),
                'networkGroups': json.loads(json.dumps(self.ha_network_groups))
            }

    def _query_interface_is_down(self, interface):
        try:
            links = iproute.query_links(interface)
            if not links:
                return True

            state = (links[0].state or '').upper()
            if state != 'UP':
                return True

            return False
        except Exception as e:
            logger.warn('failed to query nic[%s] state, skip current HA network group monitor sample, %s' % (
                interface, e
            ))
            return None

    def _interface_is_down(self, interface):
        return self._query_interface_is_down(interface) is True

    def _parse_enable_ha_from_xml(self, xml, vm_uuid):
        if not xml:
            return None

        try:
            root = etree.fromstring(xml)
        except Exception as e:
            logger.debug('failed to parse vm %s xml when checking enableHa in network group fencer, %s' % (vm_uuid, e))
            return None

        enable_ha_node = find_zstack_metadata_node(root, 'enableHa')
        if enable_ha_node is None:
            if root.tag == 'zstack' or root.tag.endswith('}zstack'):
                zstack_node = root
            else:
                metadata_node = root.find('metadata')
                zstack_node = find_child_node_by_name(metadata_node, 'zstack')
            enable_ha_node = find_child_node_by_name(zstack_node, 'enableHa')

        if enable_ha_node is None or enable_ha_node.text is None:
            return None

        return enable_ha_node.text.strip().lower() == 'true'

    def _get_vm_enable_ha(self, vm_uuid):
        r, metadata_xml, stderr = bash.bash_roe('timeout 5 virsh metadata %s --uri %s --key zstack' % (vm_uuid, ZS_XML_NAMESPACE))
        if r == 0:
            enable_ha = self._parse_enable_ha_from_xml(metadata_xml, vm_uuid)
            if enable_ha is not None:
                return enable_ha
        else:
            logger.debug('failed to read vm %s zstack metadata from virsh in network group fencer, %s' % (vm_uuid, stderr))

        file_name = '%s.xml' % vm_uuid
        xml = linux.read_file(os.path.join(LIVE_LIBVIRT_XML_DIR, file_name), encoding='utf-8')
        if not xml:
            xml = bash.bash_o('timeout 5 virsh dumpxml %s' % vm_uuid)

        enable_ha = self._parse_enable_ha_from_xml(xml, vm_uuid)
        if enable_ha is None:
            logger.debug('cannot find enableHa metadata for vm %s in network group fencer, default to false' % vm_uuid)
            return False

        return enable_ha

    def _get_down_monitors(self, monitors, max_attempts):
        down_monitors = set()
        if not monitors:
            return down_monitors

        with self.ha_network_group_lock:
            stale_monitors = [nic for nic in self.ha_network_group_monitor_failures if nic not in monitors]
            for nic in stale_monitors:
                self.ha_network_group_monitor_failures.pop(nic, None)

            for nic in monitors:
                failures = self.ha_network_group_monitor_failures.get(nic, 0)
                if self._query_interface_is_down(nic):
                    failures += 1
                else:
                    failures = 0

                self.ha_network_group_monitor_failures[nic] = failures
                if failures >= max_attempts:
                    down_monitors.add(nic)

        return down_monitors

    @staticmethod
    def _calculate_vm_group_score(group_cfg, down_monitors):
        score = 0
        for rule in group_cfg['rules']:
            if rule['resource'] not in down_monitors:
                score += rule['weight']

        return score

    def _get_failed_vm_network_groups(self, vm_cfg, down_monitors):
        failed_groups = []
        for group_uuid, group_cfg in sorted(vm_cfg.get('groups', {}).items()):
            min_score = group_cfg['minScore']
            score = self._calculate_vm_group_score(group_cfg, down_monitors)
            if score < min_score:
                failed_groups.append({
                    'groupUuid': group_uuid,
                    'score': score,
                    'minScore': min_score
                })

        return failed_groups

    def _collect_failed_vms_by_network_group_rule(self, vm_rules, down_monitors):
        if not vm_rules:
            return []

        failed_vms = set()
        down_str = ','.join(sorted(list(down_monitors))) if down_monitors else 'none'

        for vm_uuid in sorted(vm_rules.keys()):
            vm_cfg = vm_rules[vm_uuid]
            failed_groups = self._get_failed_vm_network_groups(vm_cfg, down_monitors)
            if not failed_groups:
                continue

            vm_pid = linux.get_vm_pid(vm_uuid)
            if not vm_pid:
                continue

            if not self._get_vm_enable_ha(vm_uuid):
                logger.debug('skip vm %s network group fencer, enableHa is false' % vm_uuid)
                continue

            failed_groups_str = ','.join([
                '%s:%s/%s' % (group['groupUuid'], group['score'], group['minScore'])
                for group in failed_groups
            ])
            failed_vms.add(vm_uuid)
            logger.debug('ha network group fencer detected failed vm[uuid:%s], failedGroups:%s, down:%s' % (
                vm_uuid, failed_groups_str, down_str
            ))

        return sorted(failed_vms)

    def _calculate_network_group_status(self, network_groups, down_monitors):
        if not network_groups:
            return {}

        status = {}
        for group_uuid, group_cfg in network_groups.items():
            rules = group_cfg['rules']
            min_required_score = group_cfg['minAvailableCount']

            total_score = 0
            current_score = 0
            for rule in rules:
                weight = rule['weight']
                total_score += weight
                resource = rule['resource']
                if resource not in down_monitors:
                    current_score += weight

            if current_score < min_required_score:
                status[group_uuid] = 'Down'
            elif current_score < total_score:
                status[group_uuid] = 'Degrade'
            else:
                status[group_uuid] = 'Available'

        return status

    def _dump_ha_network_group_debug(self, stage, down_monitors=None, network_group_status=None,
                                     failed_vm_uuids=None):
        try:
            with self.ha_network_group_lock:
                content = {
                    'stage': stage,
                    'timestamp': int(time.time()),
                    'configVersion': self.ha_network_group_config_version,
                    'monitors': list(self.ha_network_group_monitors),
                    'monitorFailures': dict(self.ha_network_group_monitor_failures),
                    'vms': self.ha_network_group_vm_rules,
                    'networkGroups': self.ha_network_groups,
                    'lastReportedStatus': self.ha_network_group_last_status,
                    'reportGeneration': self.ha_network_group_report_generation
                }

            if down_monitors is not None:
                content['downMonitors'] = sorted(list(down_monitors))
            if network_group_status is not None:
                content['networkGroupStatus'] = network_group_status
            if failed_vm_uuids is not None:
                content['failedVmUuids'] = sorted(list(failed_vm_uuids))

            with lock.NamedLock('ha-network-group-debug-dump'):
                dump_dir = os.path.dirname(self.NETWORK_GROUP_DEBUG_DUMP_PATH)
                if dump_dir and not os.path.isdir(dump_dir):
                    os.makedirs(dump_dir)

                tmp_path = '%s.tmp.%s.%s' % (
                    self.NETWORK_GROUP_DEBUG_DUMP_PATH,
                    os.getpid(),
                    threading.current_thread().ident
                )
                with open(tmp_path, 'w') as fd:
                    fd.write(json.dumps(content, sort_keys=True, indent=2))

                os.rename(tmp_path, self.NETWORK_GROUP_DEBUG_DUMP_PATH)
        except Exception as e:
            logger.debug('failed to dump ha network group debug file, %s' % e)

    def _do_report_ha_network_group_status(self, network_group_status, failed_vm_uuids, report_generation):
        try:
            url, host_uuid = self._get_report_url_and_host_uuid()
            if not url:
                logger.warn('cannot find SEND_COMMAND_URL, unable to report ha network group status')
                return

            if not host_uuid:
                logger.warn('cannot find HOST_UUID, unable to report ha network group status')
                return

            cmd = ReportHaNetworkGroupStatusCmd()
            cmd.hostUuid = host_uuid
            cmd.networkGroupStatus = network_group_status
            cmd.failedVmUuids = sorted(list(set(failed_vm_uuids or [])))
            http.json_dump_post(url, cmd, {'commandpath': self.REPORT_HA_NETWORK_GROUP_STATUS_PATH}, fail_soon=True)
            with self.ha_network_group_lock:
                if report_generation == self.ha_network_group_report_generation:
                    self.ha_network_group_last_status = dict(network_group_status)
            logger.debug('reported ha network group status for host[%s], status:%s, failedVmCount:%s' % (
                host_uuid, network_group_status, len(cmd.failedVmUuids)))
            self._dump_ha_network_group_debug('report-status', network_group_status=network_group_status,
                                              failed_vm_uuids=cmd.failedVmUuids)
        except Exception as e:
            logger.warn('failed to report ha network group status to management node, %s' % e)
        finally:
            with self.ha_network_group_lock:
                self.ha_network_group_reporting_in_flight = False

    @thread.AsyncThread
    def _async_report_ha_network_group_status(self, network_group_status, failed_vm_uuids, report_generation):
        self._do_report_ha_network_group_status(network_group_status, failed_vm_uuids, report_generation)

    def _report_ha_network_group_status(self, network_group_status, failed_vm_uuids=None):
        failed_to_report = sorted(list(set(failed_vm_uuids or [])))
        if not network_group_status and not failed_to_report:
            with self.ha_network_group_lock:
                self.ha_network_group_last_status = {}
                self.ha_network_group_report_generation += 1
            return

        status_to_report = dict(network_group_status or {})
        with self.ha_network_group_lock:
            if not failed_to_report and status_to_report == self.ha_network_group_last_status:
                return
            if self.ha_network_group_reporting_in_flight:
                return
            # Snapshot generation before releasing lock; if config resets between
            # here and the HTTP call, the bumped generation will prevent stale
            # status from overwriting last_status -- this is intentional.
            report_generation = self.ha_network_group_report_generation
            self.ha_network_group_reporting_in_flight = True

        self._async_report_ha_network_group_status(status_to_report, failed_to_report, report_generation)

    def _wait_ha_network_group_monitor(self, interval):
        return self.ha_network_group_monitor_stop_event.wait(max(interval, 0))

    def _ha_network_group_monitor_loop(self):
        while True:
            with self.ha_network_group_lock:
                if not self.ha_network_group_monitor_running:
                    break
                interval = self.ha_network_group_interval
                max_attempts = self.ha_network_group_max_attempts

            if interval is None or max_attempts is None:
                if self._wait_ha_network_group_monitor(1):
                    break
                continue

            try:
                snapshot = self._build_ha_network_group_snapshot()
                monitors = snapshot.get('monitors') or []
                vm_rules = snapshot.get('vmRules') or {}
                network_groups = snapshot.get('networkGroups') or {}

                if not monitors and not vm_rules and not network_groups:
                    if self._wait_ha_network_group_monitor(interval):
                        break
                    continue

                down_monitors = self._get_down_monitors(monitors, max_attempts)
                failed_vm_uuids = self._collect_failed_vms_by_network_group_rule(vm_rules, down_monitors)
                network_group_status = self._calculate_network_group_status(network_groups, down_monitors)
                self._report_ha_network_group_status(network_group_status, failed_vm_uuids)

                if failed_vm_uuids:
                    logger.debug('ha network group monitor reported failed vms: %s' % ','.join(failed_vm_uuids))
                    self._dump_ha_network_group_debug('failed-vm-report', down_monitors,
                                                      network_group_status, failed_vm_uuids)
            except Exception as e:
                logger.warn('ha network group monitor loop hit exception, %s' % e)
                logger.debug(traceback.format_exc())

            if self._wait_ha_network_group_monitor(interval):
                break

        with self.ha_network_group_lock:
            if self.ha_network_group_monitor_thread is threading.current_thread():
                self.ha_network_group_monitor_running = False
                self.ha_network_group_monitor_thread_started = False
                self.ha_network_group_monitor_thread = None

        logger.debug('ha network group monitor loop stopped')

    def _start_ha_network_group_monitor_thread(self):
        with self.ha_network_group_lock:
            if self.ha_network_group_monitor_thread_started:
                monitor_thread = self.ha_network_group_monitor_thread
                if monitor_thread is not None and monitor_thread.is_alive():
                    return

                self.ha_network_group_monitor_thread_started = False
                self.ha_network_group_monitor_thread = None

            self.ha_network_group_monitor_running = True
            self.ha_network_group_monitor_thread_started = True
            self.ha_network_group_monitor_stop_event.clear()

        try:
            monitor_thread = thread.ThreadFacade.run_in_thread(self._ha_network_group_monitor_loop)
        except Exception:
            with self.ha_network_group_lock:
                self.ha_network_group_monitor_running = False
                self.ha_network_group_monitor_thread_started = False
                self.ha_network_group_monitor_thread = None
            raise

        with self.ha_network_group_lock:
            self.ha_network_group_monitor_thread = monitor_thread

        logger.debug('ha network group monitor thread started')

    @kvmagent.replyerror
    def sync_ha_network_group_config(self, req):
        rsp = AgentRsp()
        raw = req.get(http.REQUEST_BODY, '{}')
        cmd = json.loads(raw)

        incoming_config_version = cmd.get('configVersion')
        if incoming_config_version is not None:
            try:
                incoming_config_version = int(incoming_config_version)
            except (TypeError, ValueError):
                incoming_config_version = None

        monitors = cmd.get('monitors') or []
        if not isinstance(monitors, list):
            monitors = []

        network_groups = self._normalize_ha_network_groups(cmd.get('networkGroups') or {})
        vm_rules = self._normalize_ha_network_group_vm_rules(cmd.get('vms') or {})
        try:
            interval = int(cmd.get('interval'))
        except (TypeError, ValueError):
            interval = 1
        try:
            max_attempts = int(cmd.get('maxAttempts'))
        except (TypeError, ValueError):
            max_attempts = 1
        interval = max(interval, 1)
        max_attempts = max(max_attempts, 1)

        with self.ha_network_group_lock:
            current_version = self.ha_network_group_config_version
            if incoming_config_version is not None and incoming_config_version <= current_version:
                logger.debug('ignore stale ha network group config, incoming:%s current:%s' % (
                    incoming_config_version, current_version
                ))
                return jsonobject.dumps(rsp)

            if incoming_config_version is not None:
                self.ha_network_group_config_version = incoming_config_version

            effective_version = self.ha_network_group_config_version
            self.ha_network_group_monitors = sorted(set([nic for nic in monitors if isinstance(nic, string_types) and nic]))
            self.ha_network_group_vm_rules = vm_rules
            self.ha_network_groups = network_groups
            self.ha_network_group_interval = interval
            self.ha_network_group_max_attempts = max_attempts
            self.ha_network_group_monitor_failures = {
                nic: self.ha_network_group_monitor_failures.get(nic, 0)
                for nic in self.ha_network_group_monitors
            }
            self.ha_network_group_last_status = {}
            self.ha_network_group_report_generation += 1
            set_ha_network_group_vm_uuids(vm_rules.keys())

        logger.info('received ha network group config, version:%s monitors:%s vmRules:%s groups:%s' % (
            effective_version,
            len(self.ha_network_group_monitors),
            len(vm_rules),
            len(network_groups)
        ))
        self._dump_ha_network_group_debug('sync-config')
        return jsonobject.dumps(rsp)

    def start(self):
        http_server = kvmagent.get_http_server()
        http_server.register_async_uri(self.SCAN_HOST_PATH, self.scan_host)
        http_server.register_async_uri(self.SANLOCK_SCAN_HOST_PATH, self.sanlock_scan_host)
        http_server.register_async_uri(self.SETUP_SELF_FENCER_PATH, self.setup_self_fencer)
        http_server.register_async_uri(self.CEPH_SELF_FENCER, self.setup_ceph_self_fencer)
        http_server.register_async_uri(self.CANCEL_SELF_FENCER_PATH, self.cancel_filesystem_self_fencer)
        http_server.register_async_uri(self.CANCEL_CEPH_SELF_FENCER, self.cancel_ceph_self_fencer)
        http_server.register_async_uri(self.SHAREDBLOCK_SELF_FENCER, self.setup_sharedblock_self_fencer)
        http_server.register_async_uri(self.CANCEL_SHAREDBLOCK_SELF_FENCER, self.cancel_sharedblock_self_fencer)
        http_server.register_async_uri(self.ALIYUN_NAS_SELF_FENCER, self.setup_aliyun_nas_self_fencer)
        http_server.register_async_uri(self.CANCEL_NAS_SELF_FENCER, self.cancel_aliyun_nas_self_fencer)
        http_server.register_async_uri(self.BLOCK_SELF_FENCER, self.setup_block_self_fencer)
        http_server.register_async_uri(self.CANCEL_BLOCK_SELF_FENCER, self.cancel_block_self_fencer)
        http_server.register_async_uri(self.ISCSI_SELF_FENCER, self.setup_iscsi_self_fencer)
        http_server.register_async_uri(self.CANCEL_ISCSI_SELF_FENCER, self.cancel_iscsi_self_fencer)
        http_server.register_async_uri(self.CEPH_HOST_HEARTBEAT_CHECK_PATH, self.ceph_host_heartbeat_check)
        http_server.register_async_uri(self.FILESYSTEM_CHECK_VMSTATE_PATH, self.file_system_check_vmstate)
        http_server.register_async_uri(self.SHAREDBLOCK_CHECK_VMSTATE_PATH, self.sharedblock_check_vmstate)
        http_server.register_async_uri(self.ISCSI_CHECK_VMSTATE_PATH, self.iscsi_check_vmstate)
        http_server.register_async_uri(self.CHECK_STORAGE_VM_USAGE_PATH, self.check_storage_vm_usage)
        http_server.register_async_uri(self.ADD_VM_FENCER_RULE_TO_HOST, self.add_vm_fencer_rule_to_host)
        http_server.register_async_uri(self.REMOVE_VM_FENCER_RULE_FROM_HOST, self.remove_vm_fencer_rule_from_host)
        http_server.register_async_uri(self.GET_VM_FENCER_RULE, self.get_vm_fencer_rule)
        http_server.register_async_uri(self.SETUP_CBD_SELF_FENCER_PATH, self.setup_cbd_self_fencer)
        http_server.register_async_uri(self.CANCEL_CBD_SELF_FENCER_PATH, self.cancel_cbd_self_fencer)
        http_server.register_async_uri(self.CBD_CHECK_VMSTATE_PATH, self.cbd_check_vmstate)
        http_server.register_async_uri(self.SYNC_HA_NETWORK_GROUP_CONFIG_PATH, self.sync_ha_network_group_config)
        http_server.register_async_uri(self.FENCE_VM_ON_SUSPECT_HOST_PATH, self.fence_vm_on_suspect_host,
                                       cmd=FenceVmOnSuspectHostCmd())


        http_server.register_async_uri(self.FENCER_STATE_PATH, self.get_fencer_state)
        self._start_ha_network_group_monitor_thread()

    def stop(self):
        monitor_thread = None
        join_timeout = 1

        with self.ha_network_group_lock:
            self.ha_network_group_monitor_running = False
            self.ha_network_group_monitor_stop_event.set()
            monitor_thread = self.ha_network_group_monitor_thread

            if isinstance(self.ha_network_group_interval, (int, float)) and self.ha_network_group_interval > 0:
                join_timeout = max(join_timeout, int(self.ha_network_group_interval) + 1)

        if monitor_thread is not None and monitor_thread is not threading.current_thread() and monitor_thread.is_alive():
            monitor_thread.join(join_timeout)

            if monitor_thread.is_alive():
                logger.warn('ha network group monitor thread is still running after stop timeout[%ss]' % join_timeout)

        with self.ha_network_group_lock:
            if self.ha_network_group_monitor_thread is monitor_thread:
                self.ha_network_group_monitor_thread = None
                self.ha_network_group_monitor_thread_started = False

        set_ha_network_group_vm_uuids([])
        reset_host_business_nic_route_snapshot()

    def configure(self, config=None):
        if config is None:
            config = {}
        self.config = config


    @thread.AsyncThread
    def report_self_fencer_triggered(self, ps_uuids, vm_uuids_string=None):
        url, host_uuid = self._get_report_url_and_host_uuid()
        if not url:
            logger.warn('cannot find SEND_COMMAND_URL, unable to report self fencer triggered on [psList:%s]' % ps_uuids)
            return

        if not host_uuid:
            logger.warn(
                'cannot find HOST_UUID, unable to report self fencer triggered on [psList:%s]' % ps_uuids)
            return

        def report_to_management_node():
            cmd = ReportSelfFencerCmd()
            cmd.psUuids = ps_uuids
            cmd.hostUuid = host_uuid
            cmd.vmUuidsString = vm_uuids_string
            cmd.fencerFailure = True
            cmd.reason = "primary storage[uuids:%s] on host[uuid:%s] heartbeat fail, self fencer has been triggered" % (ps_uuids, host_uuid)

            logger.debug(
                'host[uuid:%s] primary storage[psList:%s], triggered self fencer, report it to %s' % (
                    host_uuid, ps_uuids, url))
            http.json_dump_post(url, cmd, {'commandpath': '/kvm/reportselffencer'})

        report_to_management_node()


    @thread.AsyncThread
    def report_storage_status(self, ps_uuids, ps_status, reason="", retry_times=1, sleep_time=10):
        url, host_uuid = self._get_report_url_and_host_uuid()
        if not url:
            logger.warn('cannot find SEND_COMMAND_URL, unable to report storages status[psList:%s, status:%s]' % (
                ps_uuids, ps_status))
            return

        if not host_uuid:
            logger.warn(
                'cannot find HOST_UUID, unable to report storages status[psList:%s, status:%s]' % (ps_uuids, ps_status))
            return

        @linux.retry(times=retry_times, sleep_time=sleep_time)
        def report_to_management_node():
            if any(ps in self.storage_status and self.storage_status[ps] != ps_status for ps in ps_uuids):
                logger.debug("storage%s status changed, skip report %s" % (ps_uuids, ps_status))
                return

            cmd = ReportPsStatusCmd()
            cmd.psUuids = ps_uuids
            cmd.hostUuid = host_uuid
            cmd.psStatus = ps_status
            cmd.reason = reason

            logger.debug(
                'primary storage[psList:%s] has new connection status[%s], report it to %s' % (
                    ps_uuids, ps_status, url))
            http.json_dump_post(url, cmd, {'commandpath': '/kvm/reportstoragestatus'})

        report_to_management_node()

    def run_fencer(self, ps_uuid, created_time):
        with self.fencer_lock:
            if ps_uuid not in self.run_fencer_timestamp:
                logger.debug('ps %s not in run fencer dict, it may has been canceled' % ps_uuid)
                return False
            exists_time = self.run_fencer_timestamp[ps_uuid]
            if exists_time > created_time:
                logger.debug('exists fencer create time: %d, got create time: %d' % (exists_time, created_time))
                return False

            self.run_fencer_timestamp[ps_uuid] = created_time
            return True


    def setup_fencer(self, ps_uuid, created_time, origin_uuid=None):
        with self.fencer_lock:
            logger.debug('setup fencer for ps: %s, create time: %d' % (ps_uuid, created_time))
            self.run_fencer_timestamp[ps_uuid] = created_time

            if origin_uuid is not None:
                self.fencer_storage_list.add(origin_uuid)
            else:
                self.fencer_storage_list.add(ps_uuid)

    def cancel_fencer(self, ps_uuid):
        with self.fencer_lock:
            initialization = self.ceph_fencer_initializations.get(ps_uuid)
            if initialization is not None:
                initialization.abort('ceph fencer initialization was canceled')
            for key in list(self.run_fencer_timestamp.keys()):
                if ps_uuid in key:
                    logger.debug('cancel fencer for ps: %s, with fencer key: %s' % (ps_uuid, key))
                    self.run_fencer_timestamp.pop(key, None)
                    self.sblk_health_checker.delvg(ps_uuid)  # ugly ...
            if ps_uuid in self.fencer_storage_list:
                self.fencer_storage_list.remove(ps_uuid)
            self.storage_covering_paths.pop(ps_uuid, None)

    def cancel_partial_fencer(self, ps_uuid, fencer_key_matcher):
        with self.fencer_lock:
            for key in list(self.run_fencer_timestamp.keys()):
                if fencer_key_matcher(key):
                    logger.debug('cancel fencer for ps: %s, with fencer key: %s' % (ps_uuid, key))
                    self.run_fencer_timestamp.pop(key, None)
