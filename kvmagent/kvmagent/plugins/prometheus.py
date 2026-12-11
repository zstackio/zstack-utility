import functools
import calendar
import hashlib
import json
import math
import os.path
import re
import shlex
import tempfile
import socket
try:
    import http.client as stdlib_http
except ImportError:  # pragma: no cover
    import httplib as stdlib_http

import pyudev  # installed by ansible
import threading
import time
from collections import defaultdict
from contextlib import closing

import typing
import re
from prometheus_client import start_http_server
from prometheus_client.core import CollectorRegistry, GaugeMetricFamily, Sample, REGISTRY
from prometheus_client.exposition import generate_latest
import psutil

from kvmagent import kvmagent
from zstacklib.utils import http, debug
from zstacklib.utils import jsonobject
from zstacklib.utils import linux
from zstacklib.utils import lock
from zstacklib.utils import lvm
from zstacklib.utils import shell
from zstacklib.utils import misc
from zstacklib.utils import thread
from zstacklib.utils import gpu
from zstacklib.utils.bash import *
from zstacklib.utils.gpu import VmGpuStatus
from zstacklib.utils.ip import get_host_physicl_nics
from zstacklib.utils.ip import get_nic_supported_max_speed
from zstacklib.utils.linux import is_virtual_machine, is_support_bmc

logger = log.get_logger(__name__)

collector_dict = {}  # type: dict[str, threading.Thread]
collectd_dir = "/var/lib/zstack/collectd/"
latest_collect_result = {}
collectResultLock = threading.RLock()
asyncDataCollectorLock = threading.RLock()
ALARM_CONFIG = None
PAGE_SIZE = None
disk_list_record = None
hba_port_state_list_record_map = {}
nvme_serial_numbers_record = None

MEMORY_ACCOUNTING_SOCKET = '/run/zram-efficiency-admission/control.sock'
MEMORY_ACCOUNTING_TIMEOUT_SECONDS = 2
MEMORY_ACCOUNTING_RESPONSE_BYTES = 16 * 1024 * 1024
# The service builds its accounting report on request; an older one is not this scrape's.
MEMORY_ACCOUNTING_REPORT_MAX_AGE_SECONDS = 60


class _MemoryServiceUnixHTTPConnection(stdlib_http.HTTPConnection):
    def __init__(self, socket_path, timeout):
        stdlib_http.HTTPConnection.__init__(self, 'localhost', timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


@functools.lru_cache(maxsize=1)
def get_qemu_cmd():
    return os.path.basename(kvmagent.get_qemu_path())


@functools.lru_cache(maxsize=1)
def get_is_hygon():
    return 'hygon' in linux.get_cpu_model()[1].lower()
dump_stack_and_objects = True
kvmagent_physical_memory_usage_alarm_time = None

gpu_devices = {
    'NVIDIA': set(),
    'AMD': set(),
    'HY': set(),
    'HUAWEI': set(),
    'TIANSHU': set(),
    'VASTAI': set(),
    'ENFLAME': set(),
    'ALIBABA': set()
}

hw_status_abnormal_list_record = {
    'cpu': set(),
    'memory': set(),
    'fan': set(),
    'powerSupply': set(),
    'gpu': set(),
    'disk': set(),
    'raid': set()
}

cpu_status_consecutive_abnormal_count = {}
CPU_STATUS_ABNORMAL_ALARM_THRESHOLD = 3

# collect domain max memory
domain_max_memory = {}


def read_number(fname):
    res = linux.read_file(fname)
    return 0 if not res else int(res)


class PhysicalStatusAlarm:
    def __init__(self, host=None, alarm_type=None, **kwargs):
        self.host = host
        self.type = alarm_type
        self.additionalProperties = kwargs

    def to_dict(self):
        result = {
            "host": self.host,
            "type": self.type,
            "additionalProperties": self.additionalProperties
        }
        return result


def send_alarm_to_mn(alarm_type, unique_id, **kwargs):
    if ALARM_CONFIG is None:
        return

    url = ALARM_CONFIG.get(kvmagent.SEND_COMMAND_URL)
    if not url:
        logger.warn("Cannot find SEND_COMMAND_URL, unable to transmit {alarm_type} alarm info to management node"
                    .format(alarm_type=alarm_type))
        return

    global hw_status_abnormal_list_record
    record_list = hw_status_abnormal_list_record.get(alarm_type, set())
    if unique_id not in record_list:
        alarm = PhysicalStatusAlarm(
            host=ALARM_CONFIG.get(kvmagent.HOST_UUID),
            alarm_type=alarm_type,
            **kwargs
        )
        http.json_dump_post(url, alarm.to_dict(), {
                            'commandpath': '/host/physical/hardware/status/alarm'})
        record_list.add(unique_id)
        hw_status_abnormal_list_record[alarm_type] = record_list


def remove_abnormal_status(alarm_type, unique_id):
    global hw_status_abnormal_list_record
    record_list = hw_status_abnormal_list_record.get(alarm_type)
    if record_list is not None:
        record_list.discard(unique_id)
        hw_status_abnormal_list_record[alarm_type] = record_list


def is_abnormal_status(alarm_type, unique_id):
    global hw_status_abnormal_list_record
    record_list = hw_status_abnormal_list_record.get(alarm_type, set())
    return unique_id in record_list


def is_cpu_status_abnormal(unique_id):
    return is_abnormal_status('cpu', unique_id)


def remove_cpu_status_abnormal(unique_id):
    remove_abnormal_status('cpu', unique_id)


def remove_physical_volume_state_abnormal(unique_id):
    remove_abnormal_status('physical_volume', unique_id)


def is_memory_status_abnormal(unique_id):
    return is_abnormal_status('memory', unique_id)


def remove_memory_status_abnormal(unique_id):
    remove_abnormal_status('memory', unique_id)


def is_fan_status_abnormal(unique_id):
    return is_abnormal_status('fan', unique_id)


def remove_fan_status_abnormal(unique_id):
    remove_abnormal_status('fan', unique_id)


def is_power_supply_status_abnormal(unique_id):
    return is_abnormal_status('powerSupply', unique_id)


def remove_power_supply_status_abnormal(unique_id):
    remove_abnormal_status('powerSupply', unique_id)


def is_gpu_status_abnormal(unique_id):
    return is_abnormal_status('gpu', unique_id)


def remove_gpu_status_abnormal(unique_id):
    remove_abnormal_status('gpu', unique_id)


def is_disk_status_abnormal(unique_id):
    return is_abnormal_status('disk', unique_id)


def remove_disk_status_abnormal(unique_id):
    remove_abnormal_status('disk', unique_id)


def is_raid_status_abnormal(unique_id):
    return is_abnormal_status('raid', unique_id)


def remove_raid_status_abnormal(unique_id):
    remove_abnormal_status('raid', unique_id)


@thread.AsyncThread
def send_cpu_status_alarm_to_mn(cpu_id, status):
    send_alarm_to_mn('cpu', cpu_id, cpuName=cpu_id, status=status)


@thread.AsyncThread
def send_physical_gpu_status_alarm_to_mn(pcideviceAddress, status):
    send_alarm_to_mn('gpu', pcideviceAddress,
                     pcideviceAddress=pcideviceAddress, status=status)


@thread.AsyncThread
def send_gpu_xid_alarm_to_mn(pcideviceAddress, xidCode, message):
    # GPU XID errors are transient events — bypass hw_status_abnormal_list_record
    # dedup since collect_gpu_xid_errors() already handles cooldown
    if ALARM_CONFIG is None:
        return

    url = ALARM_CONFIG.get(kvmagent.SEND_COMMAND_URL)
    if not url:
        logger.warn("Cannot find SEND_COMMAND_URL, unable to transmit gpu_xid alarm info to management node")
        return

    alarm = PhysicalStatusAlarm(
        host=ALARM_CONFIG.get(kvmagent.HOST_UUID),
        alarm_type='gpu_xid',
        pcideviceAddress=pcideviceAddress,
        xidCode=str(xidCode),
        message=message
    )
    http.json_dump_post(url, alarm.to_dict(), {
                        'commandpath': '/host/physical/hardware/status/alarm'})


@thread.AsyncThread
def send_physical_memory_status_alarm_to_mn(locator, status):
    send_alarm_to_mn('memory', locator, locator=locator, status=status)


@thread.AsyncThread
def send_physical_power_supply_status_alarm_to_mn(name, status):
    send_alarm_to_mn('powerSupply', name, name=name, status=status)


@thread.AsyncThread
def send_physical_fan_status_alarm_to_mn(fan_name, status):
    send_alarm_to_mn('fan', fan_name, name=fan_name, status=status)


@thread.AsyncThread
def send_physical_disk_status_alarm_to_mn(serial_number, slot_number, enclosure_device_id, drive_state):
    send_alarm_to_mn('disk', serial_number, serial_number=serial_number, slot_number=slot_number,
                     enclosure_device_id=enclosure_device_id, drive_state=drive_state)


@thread.AsyncThread
def send_physical_volume_status_alarm_to_mn(disk_name, pv_identities, state, vg):
    send_alarm_to_mn('physical_volume', disk_name, name=disk_name,
                     diskUuids=pv_identities, state=state, volumeGroup=vg)


@thread.AsyncThread
def send_raid_state_alarm_to_mn(target_id, state):
    send_alarm_to_mn('raid', target_id, target_id=target_id, status=state)


def send_disk_insert_or_remove_alarm_to_mn(alarm_type, serial_number, slot):
    if ALARM_CONFIG is None:
        return

    url = ALARM_CONFIG.get(kvmagent.SEND_COMMAND_URL)
    if not url:
        logger.warn(
            "Cannot find SEND_COMMAND_URL, unable to transmit {alarm_type} alarm info to management node".format(
                alarm_type=alarm_type))
        return

    alarm = PhysicalStatusAlarm(
        host=ALARM_CONFIG.get(kvmagent.HOST_UUID),
        serial_number=serial_number,
        enclosure_device_id=slot.split("-")[0],
        slot_number=slot.split("-")[1]
    )
    http.json_dump_post(url, alarm,
                        {'commandpath': '/host/physical/disk/{alarm_type}/alarm'.format(alarm_type=alarm_type)})


@thread.AsyncThread
def send_hba_port_state_abnormal_alarm_to_mn(name, port_name, port_state):
    class HBAPortStateAbnormalAlarm(object):
        def __init__(self):
            self.portName = None
            self.portState = None
            self.host = None
            self.name = None

    if ALARM_CONFIG is None:
        return

    url = ALARM_CONFIG.get(kvmagent.SEND_COMMAND_URL)
    if not url:
        logger.warn(
            "cannot find SEND_COMMAND_URL, unable to transmit hba port state abnormal alarm info to management node")
        return

    if port_name in list(hba_port_state_list_record_map.keys()):
        hba_port_state_abnormal_alarm = HBAPortStateAbnormalAlarm()
        hba_port_state_abnormal_alarm.host = ALARM_CONFIG.get(
            kvmagent.HOST_UUID)
        hba_port_state_abnormal_alarm.portName = port_name
        hba_port_state_abnormal_alarm.portState = port_state
        hba_port_state_abnormal_alarm.name = name
        http.json_dump_post(url, hba_port_state_abnormal_alarm,
                            {'commandpath': '/storagedevice/hba/state/alarm'})


@thread.AsyncThread
def send_physical_disk_insert_alarm_to_mn(serial_number, slot):
    send_disk_insert_or_remove_alarm_to_mn('insert', serial_number, slot)


@thread.AsyncThread
def send_physical_disk_remove_alarm_to_mn(serial_number, slot):
    send_disk_insert_or_remove_alarm_to_mn('remove', serial_number, slot)


def collect_memory_locator():
    memory_locator_list = []
    r, infos = bash_ro(
        "dmidecode -q -t memory | grep -E 'Serial Number|Locator'")
    if r != 0:
        return memory_locator_list
    locator = "unknown"
    for line in infos.splitlines():
        k = line.split(":")[0].strip()
        v = ":".join(line.split(":")[1:]).strip()
        if "Locator" == k:
            locator = v
        elif "Serial Number" == k:
            if v.lower() == "no dimm" or v.lower() == "unknown" or v == "":
                continue
            memory_locator_list.append(locator)

    return memory_locator_list


@thread.AsyncThread
def check_disk_insert_and_remove(disk_list):
    global disk_list_record
    if disk_list_record is None:
        disk_list_record = disk_list
        return

    # TODO(py3) test
    if disk_list_record == disk_list:
        return

    # check disk insert
    for sn in list(disk_list.keys()):
        if sn not in list(disk_list_record.keys()):
            send_physical_disk_insert_alarm_to_mn(sn, disk_list[sn])

    # check disk remove
    for sn in list(disk_list_record.keys()):
        if sn not in list(disk_list.keys()):
            send_physical_disk_remove_alarm_to_mn(sn, disk_list_record[sn])

    disk_list_record = disk_list


# use lazy loading to avoid re-registering global configuration when other modules are initialized
host_network_interface_service_type_map = None


@lock.lock('serviceTypeMapLock')
def get_service_type_map():
    global host_network_interface_service_type_map
    if host_network_interface_service_type_map is None:
        host_network_interface_service_type_map = {}
    return host_network_interface_service_type_map


@lock.lock('serviceTypeMapLock')
def register_service_type(dev_name, service_type):
    host_network_interface_service_type_map = get_service_type_map()
    host_network_interface_service_type_map[dev_name] = service_type


def collect_host_network_statistics():
    all_eths = os.listdir("/sys/class/net/")
    virtual_eths = os.listdir("/sys/devices/virtual/net/")

    interfaces = []
    for eth in all_eths:
        eth = eth.strip()
        if eth in virtual_eths:
            continue
        elif eth == 'bonding_masters':
            continue
        elif not eth:
            continue
        else:
            interfaces.append(eth)

    all_in_bytes = 0
    all_in_packets = 0
    all_in_errors = 0
    all_out_bytes = 0
    all_out_packets = 0
    all_out_errors = 0
    for intf in interfaces:
        all_in_bytes += read_number(
            "/sys/class/net/{}/statistics/rx_bytes".format(intf))
        all_in_packets += read_number(
            "/sys/class/net/{}/statistics/rx_packets".format(intf))
        all_in_errors += read_number(
            "/sys/class/net/{}/statistics/rx_errors".format(intf))
        all_out_bytes += read_number(
            "/sys/class/net/{}/statistics/tx_bytes".format(intf))
        all_out_packets += read_number(
            "/sys/class/net/{}/statistics/tx_packets".format(intf))
        all_out_errors += read_number(
            "/sys/class/net/{}/statistics/tx_errors".format(intf))

    host_network_interface_service_type_map = get_service_type_map()
    service_types = set()
    for types in list(host_network_interface_service_type_map.values()):
        service_types.update(types)

    all_in_bytes_by_service_type = {
        service_type: 0 for service_type in service_types}
    all_in_packets_by_service_type = {
        service_type: 0 for service_type in service_types}
    all_in_errors_by_service_type = {
        service_type: 0 for service_type in service_types}
    all_out_bytes_by_service_type = {
        service_type: 0 for service_type in service_types}
    all_out_packets_by_service_type = {
        service_type: 0 for service_type in service_types}
    all_out_errors_by_service_type = {
        service_type: 0 for service_type in service_types}

    host_network_service_type_interface_map = defaultdict(list)
    for interface, types in list(host_network_interface_service_type_map.items()):
        for service_type in types:
            host_network_service_type_interface_map[service_type].append(
                interface)

    for service_type in service_types:
        eths = sorted(
            host_network_service_type_interface_map.get(service_type, []))
        eths_filter_subinterfaces = []
        eths_filter_bridges = []

        # Filter out the corresponding sub interface zsn0.10 of interface like zsn0
        for eth in eths:
            if '.' in eth:
                interface_name = eth.split('.')[0]
                if interface_name in eths_filter_subinterfaces:
                    continue
            eths_filter_subinterfaces.append(eth)

        # Filter out the corresponding bridge interface br_zsn0_1987 of interface like zsn0.1987
        for eth in eths_filter_subinterfaces:
            if eth.startswith('br_'):
                eth_interface = eth[3:].replace('_', '.')
                if eth_interface in eths_filter_subinterfaces:
                    continue
            eths_filter_bridges.append(eth)

        for eth in eths_filter_bridges:
            all_in_bytes_by_service_type[service_type] += read_number(
                "/sys/class/net/{}/statistics/rx_bytes".format(eth))
            all_in_packets_by_service_type[service_type] += read_number(
                "/sys/class/net/{}/statistics/rx_packets".format(eth))
            all_in_errors_by_service_type[service_type] += read_number(
                "/sys/class/net/{}/statistics/rx_errors".format(eth))
            all_out_bytes_by_service_type[service_type] += read_number(
                "/sys/class/net/{}/statistics/tx_bytes".format(eth))
            all_out_packets_by_service_type[service_type] += read_number(
                "/sys/class/net/{}/statistics/tx_packets".format(eth))
            all_out_errors_by_service_type[service_type] += read_number(
                "/sys/class/net/{}/statistics/tx_errors".format(eth))

    metrics = {
        'host_network_all_in_bytes': GaugeMetricFamily('host_network_all_in_bytes',
                                                       'Host all inbound traffic in bytes'),
        'host_network_all_in_packages': GaugeMetricFamily('host_network_all_in_packages',
                                                          'Host all inbound traffic in packages'),
        'host_network_all_in_errors': GaugeMetricFamily('host_network_all_in_errors',
                                                        'Host all inbound traffic errors'),
        'host_network_all_out_bytes': GaugeMetricFamily('host_network_all_out_bytes',
                                                        'Host all outbound traffic in bytes'),
        'host_network_all_out_packages': GaugeMetricFamily('host_network_all_out_packages',
                                                           'Host all outbound traffic in packages'),
        'host_network_all_out_errors': GaugeMetricFamily('host_network_all_out_errors',
                                                         'Host all outbound traffic errors'),
        'host_network_all_in_bytes_by_service_type': GaugeMetricFamily('host_network_all_in_bytes_by_service_type',
                                                                       'Host all inbound traffic in bytes by service type',
                                                                       None, ['service_type']),
        'host_network_all_in_packages_by_service_type': GaugeMetricFamily(
            'host_network_all_in_packages_by_service_type',
            'Host all inbound traffic in packages by service type',
            None, ['service_type']),
        'host_network_all_in_errors_by_service_type': GaugeMetricFamily('host_network_all_in_errors_by_service_type',
                                                                        'Host all inbound traffic errors by service type',
                                                                        None, ['service_type']),
        'host_network_all_out_bytes_by_service_type': GaugeMetricFamily('host_network_all_out_bytes_by_service_type',
                                                                        'Host all outbound traffic in bytes by service type',
                                                                        None, ['service_type']),
        'host_network_all_out_packages_by_service_type': GaugeMetricFamily(
            'host_network_all_out_packages_by_service_type',
            'Host all outbound traffic in packages by service type',
            None, ['service_type']),
        'host_network_all_out_errors_by_service_type': GaugeMetricFamily('host_network_all_out_errors_by_service_type',
                                                                         'Host all outbound traffic errors by service type',
                                                                         None, ['service_type']),
    }

    metrics['host_network_all_in_bytes'].add_metric([], float(all_in_bytes))
    metrics['host_network_all_in_packages'].add_metric(
        [], float(all_in_packets))
    metrics['host_network_all_in_errors'].add_metric([], float(all_in_errors))
    metrics['host_network_all_out_bytes'].add_metric([], float(all_out_bytes))
    metrics['host_network_all_out_packages'].add_metric(
        [], float(all_out_packets))
    metrics['host_network_all_out_errors'].add_metric(
        [], float(all_out_errors))
    for service_type in service_types:
        metrics['host_network_all_in_bytes_by_service_type'].add_metric([service_type], float(
            all_in_bytes_by_service_type[service_type]))
        metrics['host_network_all_in_packages_by_service_type'].add_metric([service_type], float(
            all_in_packets_by_service_type[service_type]))
        metrics['host_network_all_in_errors_by_service_type'].add_metric([service_type], float(
            all_in_errors_by_service_type[service_type]))
        metrics['host_network_all_out_bytes_by_service_type'].add_metric([service_type], float(
            all_out_bytes_by_service_type[service_type]))
        metrics['host_network_all_out_packages_by_service_type'].add_metric([service_type], float(
            all_out_packets_by_service_type[service_type]))
        metrics['host_network_all_out_errors_by_service_type'].add_metric([service_type], float(
            all_out_errors_by_service_type[service_type]))

    return list(metrics.values())


collect_node_disk_capacity_last_time = None
collect_node_disk_capacity_last_result = None


def collect_host_capacity_statistics():
    default_zstack_path = '/usr/local/zstack/apache-tomcat/webapps/zstack'

    zstack_env_path = os.environ.get('ZSTACK_HOME', None)
    if zstack_env_path and zstack_env_path != default_zstack_path:
        default_zstack_path = zstack_env_path

    zstack_dir = ['/var/lib/zstack', '%s/../../../' % default_zstack_path, '/opt/zstack-dvd/',
                  '/var/log/zstack', '/var/lib/mysql', '/var/lib/libvirt', '/tmp/zstack']

    metrics = {
        'zstack_used_capacity_in_bytes': GaugeMetricFamily('zstack_used_capacity_in_bytes',
                                                           'ZStack used capacity in bytes'),
        'block_device_used_capacity_in_bytes': GaugeMetricFamily('block_device_used_capacity_in_bytes',
                                                                 'block device used capacity in bytes', None, ['disk']),
        'block_device_used_capacity_in_percent': GaugeMetricFamily('block_device_used_capacity_in_percent',
                                                                   'block device used capacity in percent', None,
                                                                   ['disk'])
    }

    global collect_node_disk_capacity_last_time
    global collect_node_disk_capacity_last_result

    if collect_node_disk_capacity_last_time is None or (time.time() - collect_node_disk_capacity_last_time) >= 60:
        collect_node_disk_capacity_last_time = time.time()
    elif (
            time.time() - collect_node_disk_capacity_last_time) < 60 and collect_node_disk_capacity_last_result is not None:
        return collect_node_disk_capacity_last_result

    zstack_used_capacity = 0
    for d in zstack_dir:
        if not os.path.exists(d):
            continue
        res = bash_o("du -bs %s" % d)  # split()[0] is far cheaper than awk
        zstack_used_capacity += int(res.split()[0])

    metrics['zstack_used_capacity_in_bytes'].add_metric(
        [], float(zstack_used_capacity))

    r1, dfInfo = bash_ro("df | awk '{print $3,$6}' | tail -n +2")
    r2, lbkInfo = bash_ro("lsblk -e 43 -db -oname,size | tail -n +2")
    if r1 != 0 or r2 != 0:
        collect_node_disk_capacity_last_result = list(metrics.values())
        return collect_node_disk_capacity_last_result

    df_map = {}
    for df in dfInfo.splitlines():
        df_size = int(df.split()[0].strip()) * 1024
        df_name = df.split()[-1].strip()
        df_map[df_name] = df_size

    for lbk in lbkInfo.splitlines():
        lbk_name = lbk.split()[0].strip()
        lbk_size = int(lbk.split()[-1].strip())

        lbk_used_size = 0
        ds = bash_o("lsblk -lb /dev/%s -omountpoint |awk '{if(length($1)>0) print $1}' | tail -n +2" % lbk_name)
        for d in ds.splitlines():
            if df_map.get(d.strip(), None) != None:
                lbk_used_size += df_map.get(d.strip())

        metrics['block_device_used_capacity_in_bytes'].add_metric(
            [lbk_name], float(lbk_used_size))
        metrics['block_device_used_capacity_in_percent'].add_metric(
            [lbk_name], float(lbk_used_size * 100) / lbk_size)

    collect_node_disk_capacity_last_result = list(metrics.values())
    return collect_node_disk_capacity_last_result


def collect_lvm_capacity_statistics():
    metrics = {
        'vg_size': GaugeMetricFamily('vg_size',
                                     'volume group size', None, ['vg_name']),
        'vg_avail': GaugeMetricFamily('vg_avail',
                                      'volume group and thin pool free size', None, ['vg_name']),
    }

    if linux.file_has_config("/etc/multipath/wwids"):
        linux.set_fail_if_no_path()

    vg_sizes = lvm.get_all_vg_size()
    for name, tpl in list(vg_sizes.items()):
        metrics['vg_size'].add_metric([name], float(tpl[0]))
        metrics['vg_avail'].add_metric([name], float(tpl[1]))

    return list(metrics.values())


def convert_raid_state_to_int(state):
    """

    :type state: str
    """
    state = state.lower().strip()
    if "optimal" in state or "optl" == state:
        return 0
    # dgrd and pdgd
    elif "degraded" in state or "dgrd" == state or "pdgd" == state or "interim recovery" in state:
        return 5
    elif "ready for recovery" in state or "rebuilding" in state or "rec" == state:
        return 10
    else:
        return 100


def convert_disk_state_to_int(state):
    """

    :type state: str
    """
    state = state.lower().strip()
    # Match failures before the broad normal substrings ("ready"/"raw"/...) so a
    # compound State like "Offline - not ready" is not masked as Normal(0).
    if "failed" in state or "offline" in state or "offln" == state:
        return 10
    if "missing" in state:
        return 20
    if "rebuild" in state or "rbld" == state:
        return 5
    if "not ready" in state:
        return 100
    if "online" in state or "jbod" in state or "ready" in state or "optimal" in state or "hot-spare" in state \
            or "hot spare" in state or "raw" in state or "onln" == state or "ghs" == state or "dhs" == state \
            or "ugood" == state or "cpybck" == state:
        return 0
    return 100


def collect_raid_state():
    metrics = {
        'raid_state': GaugeMetricFamily('raid_state',
                                        'raid state', None, ['target_id']),
        'physical_disk_state': GaugeMetricFamily('physical_disk_state',
                                                 'physical disk state', None,
                                                 ['slot_number', 'disk_group']),
    }

    mega_metrics = collect_mega_raid_state(metrics)
    if mega_metrics is not None:
        return mega_metrics

    r, o = bash_ro(
        "arcconf list | grep -A 8 'Controller ID' | awk '{print $2}'")
    if r == 0 and o.strip() != "":
        return collect_arcconf_raid_state(metrics, o)

    r, o = bash_ro("sas3ircu list | grep -A 8 'Index' | awk '{print $1}'")
    if r == 0 and o.strip() != "":
        return collect_sas_raid_state(metrics, o)

    return list(metrics.values())


def handle_raid_state(target_id, state_int, origin_state):
    if state_int != 0:
        send_raid_state_alarm_to_mn(target_id, origin_state)
        return
    remove_raid_status_abnormal(target_id)


def collect_arcconf_raid_state(metrics, infos):
    disk_list = {}
    for line in infos.splitlines():
        if line.strip() == "":
            continue
        adapter = line.split(":")[0].strip()
        if not adapter.isdigit():
            continue

        r, device_info = bash_ro("arcconf getconfig %s AL" % adapter)
        if r != 0 or device_info.strip() == "":
            continue

        # Contain at least raid controller into and a hardDisk info
        device_arr = device_info.split("Device #")
        if len(device_arr) < 3:
            continue

        target_id = "unknown"
        for l in device_arr[0].splitlines():
            if l.strip() == "":
                continue
            if "Logical Device number" in l:
                target_id = l.strip().split(" ")[-1]
            elif "Status of Logical Device" in l and target_id != "unknown":
                state = l.strip().split(":")[-1].strip()
                state_int = convert_raid_state_to_int(state)
                metrics['raid_state'].add_metric([target_id], state_int)
                handle_raid_state(target_id, state_int, state)

        for infos in device_arr[1:]:
            drive_state = serial_number = slot_number = enclosure_device_id = "unknown"
            is_hard_drive = False
            for l in infos.splitlines():
                if l.strip() == "":
                    continue
                if l.strip().lower() == "device is a hard drive":
                    is_hard_drive = True
                    continue
                k = l.split(":")[0].strip().lower()
                v = ":".join(l.split(":")[1:]).strip()
                if "state" == k:
                    drive_state = v.strip()
                elif "serial number" in k:
                    serial_number = v
                elif "reported location" in k and "Enclosure" in v and "Slot" in v:
                    enclosure_device_id = v.split(",")[0].split(" ")[1].strip()
                    slot_number = v.split("Slot ")[1].split("(")[0].strip()

            if not is_hard_drive or serial_number.lower() == "unknown" or enclosure_device_id == "unknown" or slot_number == "unknown" or drive_state == "unknown":
                continue
            disk_status = convert_disk_state_to_int(drive_state)
            metrics['physical_disk_state'].add_metric(
                [slot_number, enclosure_device_id], disk_status)
            disk_list[serial_number] = "%s-%s" % (
                enclosure_device_id, slot_number)
            if is_disk_status_abnormal(serial_number):
                remove_disk_status_abnormal(serial_number)
            elif disk_status != 0:
                send_physical_disk_status_alarm_to_mn(
                    serial_number, slot_number, enclosure_device_id, drive_state)

    check_disk_insert_and_remove(disk_list)
    return list(metrics.values())


def collect_sas_raid_state(metrics, infos):
    disk_list = {}
    for line in infos.splitlines():
        if not line.strip().isdigit():
            continue
        raid_info = bash_o(
            "sas3ircu %s status | grep -E 'Volume ID|Volume state'" % line.strip())
        target_id = "unknown"
        for info in raid_info.splitlines():
            if "Volume ID" in info:
                target_id = info.strip().split(":")[-1].strip()
            else:
                state = info.strip().split(":")[-1].strip()
                if "Inactive" in state:
                    continue
                state_int = convert_raid_state_to_int(state)
                metrics['raid_state'].add_metric([target_id], state_int)
                handle_raid_state(target_id, state_int, state)

        disk_info = bash_o(
            "sas3ircu %s display | grep -E 'Enclosure #|Slot #|State|Serial No|Drive Type'" % line.strip())
        enclosure_device_id = slot_number = state = serial_number = "unknown"
        for info in disk_info.splitlines():
            k = info.split(":")[0].strip()
            v = info.split(":")[1].strip()
            if "Enclosure #" == k:
                enclosure_device_id = v
            elif "Slot #" == k:
                slot_number = v
            elif "State" == k:
                state = v.strip()
            elif "Serial No" == k:
                serial_number = v
            elif "Drive Type" == k:
                drive_status = convert_disk_state_to_int(state)
                metrics['physical_disk_state'].add_metric(
                    [slot_number, enclosure_device_id], drive_status)
                if drive_status != 20:
                    disk_list[serial_number] = "%s-%s" % (
                        enclosure_device_id, slot_number)
                if drive_status == 0 and is_disk_status_abnormal(serial_number):
                    remove_disk_status_abnormal(serial_number)
                elif drive_status != 0:
                    send_physical_disk_status_alarm_to_mn(
                        serial_number, slot_number, enclosure_device_id, state)

    check_disk_insert_and_remove(disk_list)
    return list(metrics.values())


class MegaRaidDiskInventory(object):
    def __init__(self):
        self.disks = None
        self.missing = {}
        self.controller_ids = set()
        self.lock = threading.Lock()

    def update(self, disks, controller_ids):
        with self.lock:
            # Both StorCLI queries can succeed while omitting the same controller.
            omitted = self.controller_ids - controller_ids
            if omitted:
                logger.debug("skipping disk insert/remove check: StorCLI omitted controllers %s", sorted(omitted))
                return
            self.controller_ids.update(controller_ids)
            if self.disks is None:
                self.disks = dict(disks)
                return

            for sn in set(self.disks).difference(disks):
                count = self.missing.get(sn, 0) + 1
                if count == 3:
                    send_physical_disk_remove_alarm_to_mn(sn, self.disks[sn])
                    del self.disks[sn]
                    del self.missing[sn]
                else:
                    self.missing[sn] = count

            for sn, slot in disks.items():
                self.missing.pop(sn, None)
                if sn not in self.disks:
                    send_physical_disk_insert_alarm_to_mn(sn, slot)
                self.disks[sn] = slot


mega_raid_inventory = MegaRaidDiskInventory()


def _storcli_controllers(output):
    try:
        controllers = json.loads(output)["Controllers"]
    except (ValueError, KeyError, TypeError):
        return []
    return controllers if isinstance(controllers, list) else []


def _storcli_controller_id(controller):
    status = controller.get("Command Status") if isinstance(controller, dict) else None
    if isinstance(status, dict) and status.get("Status") == "Success":
        controller_id = status.get("Controller")
        if isinstance(controller_id, int):
            controller_id = str(controller_id)
        if isinstance(controller_id, str) and controller_id.isdigit():
            return controller_id


def _collect_storcli_disks(metrics, controller_id, data, disks):
    if not isinstance(data, dict) or not data:
        return False
    inventory_complete = True
    drive_found = False
    for drive, rows in data.items():
        match = re.match(r"^Drive /c%s/e(\d+)/s(\d+)$" % controller_id, drive)
        if not match:
            if drive.endswith(" - Detailed Information") and drive.rsplit(" - ", 1)[0] not in data:
                inventory_complete = False
            continue
        drive_found = True
        enclosure_id, slot_id = match.groups()
        try:
            state = rows[0]["State"]
            if not isinstance(state, str) or not state.strip():
                inventory_complete = False
                continue
            converted = convert_disk_state_to_int(state)
            metrics['physical_disk_state'].add_metric([slot_id, enclosure_id], converted)
            details = data[drive + " - Detailed Information"]
            sn = details[drive + " Device attributes"]["SN"]
        except (IndexError, KeyError, TypeError):
            inventory_complete = False
            continue
        if not isinstance(sn, str) or not sn.strip():
            inventory_complete = False
            continue
        sn = sn.strip().replace(" ", "")
        if sn in disks:
            inventory_complete = False
        disks[sn] = "%s-%s" % (enclosure_id, slot_id)
        if converted == 0 and is_disk_status_abnormal(sn):
            remove_disk_status_abnormal(sn)
        elif converted != 0:
            send_physical_disk_status_alarm_to_mn(sn, slot_id, enclosure_id, converted)
    return drive_found and inventory_complete


def collect_mega_raid_state(metrics):
    vd_rc, output = bash_ro("/opt/MegaRAID/storcli/storcli64 /call/vall show all J")
    if vd_rc in (126, 127) and not output:
        return None

    inventory_complete = vd_rc == 0
    expected_ids = set()
    has_vd_state = False
    for controller in _storcli_controllers(output):
        controller_id = _storcli_controller_id(controller)
        if controller_id is None:
            inventory_complete = False
            continue
        if controller_id in expected_ids:
            inventory_complete = False
        expected_ids.add(controller_id)
        data = controller.get("Response Data")
        if not isinstance(data, dict):
            inventory_complete = False
            continue
        for attr, rows in data.items():
            if not re.match(r"/c%s/v(\d+)$" % controller_id, attr):
                continue
            try:
                row = rows[0]
                vd_state = row["State"]
                if not isinstance(vd_state, str) or not vd_state.strip():
                    inventory_complete = False
                    continue
                group = row.get("DG/VD")
                disk_group = group.split("/")[0] if group else row["VD"]
                if not isinstance(disk_group, (int, str)) or disk_group == "":
                    inventory_complete = False
                    continue
            except (KeyError, IndexError, TypeError, AttributeError):
                inventory_complete = False
                continue
            converted_vd_state = convert_raid_state_to_int(vd_state)
            metrics['raid_state'].add_metric([disk_group], converted_vd_state)
            handle_raid_state(disk_group, converted_vd_state, vd_state)
            has_vd_state = True

    # A partial StorCLI response still contains authoritative states for the drives it identifies.
    rc, output, error = bash_roe("/opt/MegaRAID/storcli/storcli64 /call/eall/sall show all J")
    disks = {}
    seen_ids = set()
    for controller in _storcli_controllers(output):
        controller_id = _storcli_controller_id(controller)
        if controller_id is None:
            inventory_complete = False
            continue
        if controller_id in seen_ids:
            inventory_complete = False
        seen_ids.add(controller_id)
        if not _collect_storcli_disks(metrics, controller_id, controller.get("Response Data"), disks):
            inventory_complete = False

    if not (has_vd_state or disks or (vd_rc == 0 and expected_ids)):
        return None
    if rc == 0 and inventory_complete and seen_ids == expected_ids and disks:
        mega_raid_inventory.update(disks, seen_ids)
    else:
        logger.warning("skipping disk insert/remove check on incomplete StorCLI query "
                       "(virtual rc=%s, physical rc=%s, stderr=%s)", vd_rc, rc, error)
    return list(metrics.values())


def collect_mini_raid_state():
    metrics = {
        'raid_state': GaugeMetricFamily('raid_state',
                                        'raid state', None, ['target_id']),
        'physical_disk_state': GaugeMetricFamily('physical_disk_state',
                                                 'physical disk state', None,
                                                 ['slot_number', 'disk_group']),
        'physical_disk_temperature': GaugeMetricFamily('physical_disk_temperature',
                                                       'physical disk temperature', None,
                                                       ['slot_number', 'disk_group']),
    }
    if bash_r("/opt/MegaRAID/MegaCli/MegaCli64 -LDInfo -LALL -aAll") != 0:
        return list(metrics.values())

    raid_info = bash_o(
        "/opt/MegaRAID/MegaCli/MegaCli64 -LDInfo -LALL -aAll | grep -E 'Target Id|State'").strip().splitlines()
    target_id = state = "unknown"
    for info in raid_info:
        if "Target Id" in info:
            target_id = info.strip().strip(")").split(" ")[-1]
        else:
            state = info.strip().split(" ")[-1]
            metrics['raid_state'].add_metric(
                [target_id], convert_raid_state_to_int(state))

    disk_info = bash_o(
        "/opt/MegaRAID/MegaCli/MegaCli64 -PDList -aAll | grep -E 'Slot Number|DiskGroup|Firmware state|Drive Temperature'").strip().splitlines()
    slot_number = state = disk_group = "unknown"
    for info in disk_info:
        if "Slot Number" in info:
            slot_number = info.strip().split(" ")[-1]
        elif "DiskGroup" in info:
            kvs = info.replace("Drive's position: ", "").split(",")
            disk_group = [x for x in kvs if "DiskGroup" in x][0]
            disk_group = disk_group.split(" ")[-1]
        elif "Drive Temperature" in info:
            temp = info.split(":")[1].split("C")[0]
            metrics['physical_disk_temperature'].add_metric(
                [slot_number, disk_group], int(temp))
        else:
            disk_group = "JBOD" if disk_group == "unknown" and info.count(
                "JBOD") > 0 else disk_group
            disk_group = "unknown" if disk_group is None else disk_group

            state = info.strip().split(":")[-1]
            metrics['physical_disk_state'].add_metric(
                [slot_number, disk_group], convert_disk_state_to_int(state))

    return list(metrics.values())


def collect_ssd_state():
    metrics = {
        'ssd_life_left': GaugeMetricFamily('ssd_life_left', 'ssd life left', None, ['disk', 'serial_number']),
        'ssd_temperature': GaugeMetricFamily('ssd_temperature', 'ssd temperature', None, ['disk', 'serial_number']),
    }

    nvme_serial_numbers = set()
    # type: (int, str)
    r, o = bash_ro(
        "lsblk -d -o name,type,rota | grep -w disk | awk '$3 == 0 {print $1}'")
    if r != 0 or o.strip() == "":
        return list(metrics.values())

    for line in o.splitlines():
        disk_name = line.strip()
        r, o = bash_ro(
            "smartctl -i /dev/%s | grep 'Serial Number' | awk '{print $3}'" % disk_name)
        if r != 0 or o.strip() == "":
            continue
        serial_number = o.strip()

        if disk_name.startswith('nvme'):
            nvme_serial_numbers.add(serial_number)
            r, o = bash_ro(
                "smartctl -A /dev/%s | grep -E '^Percentage Used:|^Temperature:'" % disk_name)
            if r != 0 or o.strip() == "":
                continue

            for info in o.splitlines():
                info = info.strip()
                if info.startswith("Percentage Used:") and info.split(":")[1].split("%")[0].strip().isdigit():
                    metrics['ssd_life_left'].add_metric([disk_name, serial_number], float(
                        float(100) - float(info.split(":")[1].split("%")[0].strip())))
                elif info.startswith("Temperature:") and info.split(":")[1].split()[0].strip().isdigit():
                    metrics['ssd_temperature'].add_metric([disk_name, serial_number],
                                                          float(info.split(":")[1].split()[0].strip()))
        else:
            r, o = bash_ro(
                "smartctl -A /dev/%s | grep -E 'Media_Wearout_Indicator|Temperature_Celsius'" % disk_name)
            if r != 0 or o.strip() == "":
                continue
            for info in o.splitlines():
                info = info.strip()
                if "Media_Wearout_Indicator" in info and info.split()[4].strip().isdigit():
                    metrics['ssd_life_left'].add_metric(
                        [disk_name, serial_number], float(info.split()[4].strip()))
                elif "Temperature_Celsius" in info and info.split()[9].strip().isdigit():
                    metrics['ssd_temperature'].add_metric(
                        [disk_name, serial_number], float(info.split()[9].strip()))
    check_nvme_disk_insert_and_remove(nvme_serial_numbers)
    return list(metrics.values())


def check_nvme_disk_insert_and_remove(nvme_serial_numbers):
    global nvme_serial_numbers_record
    if nvme_serial_numbers_record is None:
        nvme_serial_numbers_record = nvme_serial_numbers
        return

    if nvme_serial_numbers_record == nvme_serial_numbers:
        return

    for serial_number in nvme_serial_numbers:
        if serial_number not in nvme_serial_numbers_record:
            send_physical_disk_insert_alarm_to_mn(
                serial_number, "unknown-unknown")

    for serial_number in nvme_serial_numbers_record:
        if serial_number not in nvme_serial_numbers:
            send_physical_disk_remove_alarm_to_mn(
                serial_number, "unknown-unknown")

    nvme_serial_numbers_record = nvme_serial_numbers


HARDWARE_COLLECTION_TIMEOUT = 30


def _collect_hardware_command(command, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 124, ''
    return bash_ro("timeout -k 5s %.3fs %s" % (max(0.001, remaining), command), pipe_fail=True)


collect_equipment_state_last_time = None
collect_equipment_state_last_result = None


def collect_ipmi_state():
    deadline = time.monotonic() + HARDWARE_COLLECTION_TIMEOUT
    metrics = {
        'power_supply': GaugeMetricFamily('power_supply',
                                          'power supply', None, ['ps_id']),
        "power_supply_current_output_power": GaugeMetricFamily('power_supply_current_output_power',
                                                               'power supply current output power', None, ['ps_id']),
        'ipmi_status': GaugeMetricFamily('ipmi_status', 'ipmi status', None, []),
        "fan_speed_rpm": GaugeMetricFamily('fan_speed_rpm', 'fan speed rpm', None, ['fan_speed_name']),
        "fan_speed_state": GaugeMetricFamily('fan_speed_state', 'fan speed state', None, ['fan_speed_name']),
        "cpu_temperature": GaugeMetricFamily('cpu_temperature', 'cpu temperature', None, ['cpu']),
        "cpu_status": GaugeMetricFamily('cpu_status', 'cpu status', None, ['cpu']),
        "physical_memory_status": GaugeMetricFamily('physical_memory_status', 'physical memory status', None,
                                                    ['slot_number']),
    }

    global collect_equipment_state_last_time
    global collect_equipment_state_last_result

    if collect_equipment_state_last_time is None or (time.time() - collect_equipment_state_last_time) >= 25:
        collect_equipment_state_last_time = time.time()
    elif (time.time() - collect_equipment_state_last_time) < 25 and collect_equipment_state_last_result is not None:
        return collect_equipment_state_last_result

    # get ipmi status
    metrics['ipmi_status'].add_metric([], _collect_hardware_command("ipmitool mc info", deadline)[0])

    # get cpu info
    if not get_is_hygon():
        r, cpu_temps = _collect_hardware_command("sensors", deadline)
        if r == 0:
            count = 0
            for info in cpu_temps.splitlines():
                match = re.search(
                    r'^(Physical|Package) id[^+]*\+(\d*\.\d+)', info)
                if match:
                    cpu_id = "CPU" + str(count)
                    metrics['cpu_temperature'].add_metric(
                        [cpu_id], float(match.group(2).strip()))
                    count = count + 1

            if count == 0:
                for info in cpu_temps.splitlines():
                    match = re.search(r'^temp[^+]*\+(\d*\.\d+)', info)
                    if match:
                        cpu_id = "CPU" + str(count)
                        metrics['cpu_temperature'].add_metric(
                            [cpu_id], float(match.group(1).strip()))
                        count = count + 1

    # get cpu status
    r, cpu_infos = _collect_hardware_command("hd_ctl -c cpu", deadline)
    if r == 0:
        infos = jsonobject.loads(cpu_infos)
        for info in infos:
            cpu_id = "CPU" + info.Processor
            if "populated" in info.Status.lower() and "enabled" in info.Status.lower():
                metrics['cpu_status'].add_metric([cpu_id], 0)
                if is_cpu_status_abnormal(cpu_id):
                    remove_cpu_status_abnormal(cpu_id)
            elif "" == info.Status:
                metrics['cpu_status'].add_metric([cpu_id], 20)
                if is_cpu_status_abnormal(cpu_id):
                    remove_cpu_status_abnormal(cpu_id)
            else:
                metrics['cpu_status'].add_metric([cpu_id], 10)
                send_cpu_status_alarm_to_mn(cpu_id, info.Status)

    # get physical memory info
    r, memory_infos = _collect_hardware_command("hd_ctl -c memory", deadline)
    if r == 0:
        memory_locator_list = collect_memory_locator()
        infos = jsonobject.loads(memory_infos)
        for info in infos:
            slot_number = info.Locator
            if slot_number in memory_locator_list:
                memory_locator_list.remove(slot_number)
            if "ok" == info.State.lower():
                metrics['physical_memory_status'].add_metric([slot_number], 0)
                if is_memory_status_abnormal(slot_number):
                    remove_memory_status_abnormal(slot_number)
            elif "" == info.State:
                metrics['physical_memory_status'].add_metric([slot_number], 20)
                if is_memory_status_abnormal(slot_number):
                    remove_memory_status_abnormal(slot_number)
            else:
                metrics['physical_memory_status'].add_metric([slot_number], 10)
                send_physical_memory_status_alarm_to_mn(
                    slot_number, info.State)

        if len(memory_locator_list) != 0:
            for locator in memory_locator_list:
                metrics['physical_memory_status'].add_metric([locator], 10)
                send_physical_memory_status_alarm_to_mn(locator, "unknown")

    # get fan info
    origin_fan_flag = False
    r, fan_infos = _collect_hardware_command("hd_ctl -c fan", deadline)
    if r == 0:
        infos = jsonobject.loads(fan_infos)
        for info in infos.fan_list:
            fan_name = info.Name
            if fan_name == "":
                origin_fan_flag = True
                break
            if info.Status == "":
                origin_fan_flag = True
                break

            fan_rpm = "0" if info.SpeedRPM == "" else info.SpeedRPM
            metrics['fan_speed_rpm'].add_metric([fan_name], float(fan_rpm))

            if "ok" == info.Status.lower():
                metrics['fan_speed_state'].add_metric([fan_name], 0)
                if is_fan_status_abnormal(fan_name):
                    remove_fan_status_abnormal(fan_name)
            elif "" == info.Status:
                metrics['fan_speed_state'].add_metric([fan_name], 20)
                if is_fan_status_abnormal(fan_name):
                    remove_fan_status_abnormal(fan_name)
            else:
                metrics['fan_speed_state'].add_metric([fan_name], 10)
                send_physical_fan_status_alarm_to_mn(fan_name, info.Status)
    else:
        origin_fan_flag = True

    # get power info
    r, sdr_data = _collect_hardware_command("ipmitool sdr elist", deadline)
    if r == 0:
        power_list = []
        for line in sdr_data.splitlines():
            info = line.lower().strip()
            if re.match(r"^ps\w*(\ |_)status", info):
                ps_id = info.split("|")[0].strip().split(" ")[0].split("_")[0]
                ps_state = info.split("|")[4].strip()
                if "presence detected" == ps_state:
                    metrics['power_supply'].add_metric([ps_id], 0)
                elif "presence detected" in ps_state and "ac lost" in ps_state:
                    metrics['power_supply'].add_metric([ps_id], 10)
                else:
                    metrics['power_supply'].add_metric([ps_id], 20)
            elif re.match(r"^ps\w*(\ |_)(pin|pout)", info):
                ps_id = info.split("|")[0].strip().split(" ")[0].split("_")[0]
                if "pout" in info and ps_id in power_list:
                    continue
                ps_out_power = info.split("|")[4].strip().lower()
                ps_out_power = float(''.join(re.findall(r'\d+', ps_out_power))) if bool(
                    re.search(r'\d', ps_out_power)) else float(0)
                metrics['power_supply_current_output_power'].add_metric(
                    [ps_id], ps_out_power)
                power_list.append(ps_id)
            elif re.match(r"\w*fan(\w*(_|\ )speed|[a-z0-9]\ *\|)\w*", info):
                if not origin_fan_flag:
                    continue
                if "m2" in info:
                    continue
                fan_rpm = info.split("|")[4].strip()
                if fan_rpm == "" or fan_rpm == "no reading" or fan_rpm == "disabled":
                    continue
                fan_name = info.split("|")[0].strip()
                fan_state = 0 if info.split("|")[2].strip() == "ok" else 10

                fan_rpm = float(''.join(re.findall(r'\d+', fan_rpm))) if bool(re.search(r'\d', fan_rpm)) else float(0)
                metrics['fan_speed_state'].add_metric([fan_name], fan_state)
                metrics['fan_speed_rpm'].add_metric([fan_name], fan_rpm)
                if fan_state == 0 and is_fan_status_abnormal(fan_name):
                    remove_fan_status_abnormal(fan_name)
                elif fan_state == 10:
                    send_physical_fan_status_alarm_to_mn(
                        fan_name, info.split("|")[2].strip())
            elif re.match(r"^cpu\d+_core_temp", info):
                if not get_is_hygon():
                    continue
                pattern = r'cpu(\d+)_core_temp.*?(\d+) degrees c'
                match = re.search(pattern, info)
                if not match:
                    continue
                cpu_id = "CPU" + str(match.group(1))
                temp = float(match.group(2).strip())
                metrics['cpu_temperature'].add_metric([cpu_id], temp)

    collect_equipment_state_last_result = list(metrics.values())
    return collect_equipment_state_last_result


def collect_equipment_state_from_ipmi():
    deadline = time.monotonic() + HARDWARE_COLLECTION_TIMEOUT
    metrics = {
        "ipmi_status": GaugeMetricFamily('ipmi_status', 'ipmi status', None, []),
        "cpu_temperature": GaugeMetricFamily('cpu_temperature', 'cpu temperature', None, ['cpu']),
        "cpu_status": GaugeMetricFamily('cpu_status', 'cpu status', None, ['cpu']),
    }
    metrics['ipmi_status'].add_metric([], _collect_hardware_command("ipmitool mc info", deadline)[0])

    r, cpu_info = _collect_hardware_command(
        "ipmitool sdr elist | grep -i cpu", deadline)  # type: (int, str)
    if r != 0:
        return list(metrics.values())

    '''
        ================
        CPU TEMPERATURE
        ================
        CPU1_Temp        | 39h | ok  |  7.18 | 34 degrees C
        CPU1_Core_Temp   | 39h | ok  |  7.18 | 34 degrees C
        CPU_Temp_01      | 39h | ok  |  7.18 | 34 degrees C
        CPU1 Temp        | 39h | ok  |  7.18 | 34 degrees C
        CPU1 Core Rem    | 04h | ok  |  3.96 | 41 degrees C
        
        ================
        CPU STATUS
        ================
        CPU_STATUS_01    | 52h | ok  |  3.0 | Presence detected
        CPU1 Status      | 3Ch | ok  |  3.96 | Presence detected
        CPU1_Status      | 7Eh | ok  |  3.0 | Presence detected
    '''

    cpu_temperature_pattern = r'^(cpu\d+_temp|cpu\d+_core_temp|cpu_temp_\d+|cpu\d+ temp|cpu\d+ core rem)$'
    cpu_status_pattern = r'^(cpu_status_\d+|cpu\d+ status|cpu\d+_status)$'

    for line in cpu_info.lower().splitlines():
        sensor = line.split("|")
        if len(sensor) != 5:
            continue
        sensor_id = sensor[0].strip()
        sensor_value = sensor[4].strip()
        if re.match(cpu_temperature_pattern, sensor_id):
            cpu_id = int(re.sub(r'\D', '', sensor_id))
            cpu_temperature_match = re.search(r'(-?\d+(\.\d+)?)', sensor_value)
            cpu_temperature = float(cpu_temperature_match.group(
                1)) if cpu_temperature_match else 0
            metrics['cpu_temperature'].add_metric(
                ["CPU%d" % cpu_id], float(cpu_temperature))
        if re.match(cpu_status_pattern, sensor_id):
            cpu_id = int(re.sub(r'\D', '', sensor_id))
            is_normal = sensor_value in ("presence detected", "present")
            if is_normal:
                metrics['cpu_status'].add_metric(["CPU%d" % cpu_id], 0)
                cpu_status_consecutive_abnormal_count.pop(cpu_id, None)
                remove_cpu_status_abnormal(cpu_id)
            else:
                cnt = cpu_status_consecutive_abnormal_count.get(cpu_id, 0) + 1
                cpu_status_consecutive_abnormal_count[cpu_id] = cnt
                if cnt >= CPU_STATUS_ABNORMAL_ALARM_THRESHOLD:
                    metrics['cpu_status'].add_metric(["CPU%d" % cpu_id], 10)
                    send_cpu_status_alarm_to_mn(cpu_id, sensor_value)

    return list(metrics.values())


def collect_equipment_state():
    deadline = time.monotonic() + HARDWARE_COLLECTION_TIMEOUT
    metrics = {
        'power_supply': GaugeMetricFamily('power_supply',
                                          'power supply', None, ['ps_id']),
        'ipmi_status': GaugeMetricFamily('ipmi_status', 'ipmi status', None, []),
    }

    # type: (int, str)
    r, ps_info = _collect_hardware_command("ipmitool sdr type 'power supply'", deadline)
    if r == 0:
        for info in ps_info.splitlines():
            info = info.strip()
            ps_id = info.split("|")[0].strip().split(" ")[0]
            health = 10 if "fail" in info.lower() or "lost" in info.lower() else 0
            metrics['power_supply'].add_metric([ps_id], health)

    metrics['ipmi_status'].add_metric([], _collect_hardware_command("ipmitool mc info", deadline)[0])
    return list(metrics.values())


def fetch_vm_qemu_processes():
    processes = []
    for process in psutil.process_iter():
        try:
            if process.name() == get_qemu_cmd() or get_qemu_cmd() in process.cmdline():  # /usr/libexec/qemu-kvm
                processes.append(process)
        except psutil.NoSuchProcess:
            pass
    return processes


def find_vm_uuid_from_vm_qemu_process(process):
    prefix = 'guest='
    suffix = ',debug-threads=on'
    try:
        for word in process.cmdline():
            # word like 'guest=707e9d31751e499eb6110cce557b4168,debug-threads=on'
            if word.startswith(prefix) and word.endswith(suffix):
                return word[len(prefix): len(word) - len(suffix)]
        return None
    except psutil.NoSuchProcess:
        return None


def _parse_qemu_ioport(value):
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value, 0)
        except ValueError:
            return None
    return None


def _is_pvpanic_isa_device_arg(word):
    if word.startswith('pvpanic,'):
        for option in word.split(',')[1:]:
            key, separator, value = option.partition('=')
            if separator and key == 'ioport':
                return _parse_qemu_ioport(value) == 0x505
        return False

    if not word.startswith('{'):
        return False

    try:
        device = json.loads(word)
    except (TypeError, ValueError):
        return False

    return (
        isinstance(device, dict)
        and device.get('driver') == 'pvpanic'
        and _parse_qemu_ioport(device.get('ioport')) == 0x505
    )


def is_pvpanic_enabled_in_qemu_cmdline(cmdline):
    return any(
        word == '-device' and _is_pvpanic_isa_device_arg(cmdline[index + 1])
        for index, word in enumerate(cmdline[:-1])
    )


def collect_vm_statistics():
    metrics = {
        'cpu_occupied_by_vm': GaugeMetricFamily('cpu_occupied_by_vm',
                                                'Percentage of CPU used by vm', None, ['vmUuid'])
    }

    processes = fetch_vm_qemu_processes()
    if len(processes) == 0:
        return list(metrics.values())

    pid_vm_map = {}
    for process in processes:
        pid_vm_map[str(process.pid)] = find_vm_uuid_from_vm_qemu_process(
            process)

    def collect(vm_pid_arr):
        vm_pid_arr_str = ','.join(vm_pid_arr)

        r, pid_cpu_usages_str = bash_ro(
            "top -b -n 1 -p %s -w 512" % vm_pid_arr_str)
        if r != 0 or not pid_cpu_usages_str:
            return

        for pid_cpu_usage in pid_cpu_usages_str.splitlines():
            if get_qemu_cmd() not in pid_cpu_usage:
                continue
            arr = pid_cpu_usage.split()
            pid = arr[0]
            vm_uuid = pid_vm_map[pid]
            cpu_usage = arr[8]
            metrics['cpu_occupied_by_vm'].add_metric(
                [vm_uuid], float(cpu_usage))

    n = 16  # procps/top has '#define MONPIDMAX  20'
    for i in range(0, len(list(pid_vm_map.keys())), n):
        collect(list(pid_vm_map.keys())[i:i + n])

    return list(metrics.values())


# since Cloud 4.5.0, Because GetVmGuestToolsAction calls are too frequent,
# the information about whether pvpanic is configured for VM
# will flow to the management node through the monitoring data.
# @see ZSTAC-49036
def collect_vm_pvpanic_enable_in_domain_xml():
    KEY = 'pvpanic_enable_in_domain_xml'
    metrics = {
        KEY: GaugeMetricFamily(KEY,
                               'Whether the pvpanic attribute of the VM enabled in the domain XML', None, ['vmUuid'])
    }

    processes = fetch_vm_qemu_processes()
    if len(processes) == 0:
        return list(metrics.values())

    # If the QEMU command line contains an ISA pvpanic device, collect 1.
    # Otherwise, collect 0.
    for process in processes:
        vm_uuid = find_vm_uuid_from_vm_qemu_process(process)
        enable = 0
        try:
            enable = 1 if is_pvpanic_enabled_in_qemu_cmdline(process.cmdline()) else 0
        except psutil.NoSuchProcess:
            pass

        metrics[KEY].add_metric([vm_uuid], enable)

    return list(metrics.values())


collect_node_disk_wwid_last_time = None
collect_node_disk_wwid_last_result = None
sblk_pv_vg = {}
sblk_pv_identities = {}
sblk_pv_state_fail_last_report_time = {}


def collect_node_disk_wwid():
    def get_physical_devices(pvpath, is_mpath):
        if is_mpath:
            dm_name = os.path.basename(os.path.realpath(pvpath))
            disks = os.listdir("/sys/block/%s/slaves/" % dm_name)
        else:
            disks = [os.path.basename(pvpath)]

        return ["/dev/%s" % re.sub('[0-9]$', '', s) for s in disks]

    def get_device_from_path(ctx, devpath):
        try:
            return pyudev.Device.from_device_file(ctx, devpath)
        except Exception:
            logger.warning("failed to get device from path %s" % devpath)
            return {}

    def get_disk_wwids(b):
        links = b.get('DEVLINKS')
        if not links:
            return []

        return [os.path.basename(str(p)) for p in links.split() if "disk/by-id" in p and "lvm-pv" not in p]

    global collect_node_disk_wwid_last_time
    global collect_node_disk_wwid_last_result
    global sblk_pv_vg
    global sblk_pv_identities

    # NOTE(weiw): some storage can not afford frequent TUR. ref: ZSTAC-23416
    if collect_node_disk_wwid_last_time is None or (time.time() - collect_node_disk_wwid_last_time) >= 300:
        collect_node_disk_wwid_last_time = time.time()
    elif (time.time() - collect_node_disk_wwid_last_time) < 300 and collect_node_disk_wwid_last_result is not None:
        return collect_node_disk_wwid_last_result

    metrics = {
        'node_disk_wwid': GaugeMetricFamily('node_disk_wwid',
                                            'node disk wwid', None, ["disk", "wwid"])
    }

    collect_node_disk_wwid_last_result = list(metrics.values())

    o = bash_o(
        "pvs --nolocking -t --noheading -o pv_name,vg_name").strip().splitlines()
    context = pyudev.Context()

    sblk_pv_vg = {}
    sblk_pv_identities = {}
    for line in o:
        pv, vg = line.strip().split()
        dm_uuid = get_device_from_path(context, pv).get("DM_UUID", "")
        multipath_wwid = dm_uuid[6:] if dm_uuid.startswith("mpath-") else None

        for disk in get_physical_devices(pv, multipath_wwid):
            disk_name = os.path.basename(disk)
            wwids = get_disk_wwids(get_device_from_path(context, disk))
            if multipath_wwid is not None:
                wwids.append(multipath_wwid)
            if len(wwids) > 0:
                metrics['node_disk_wwid'].add_metric(
                    [disk_name, ";".join([w.strip() for w in sorted(wwids)])], 1)
                sblk_pv_identities[disk_name] = ";".join(
                    [w.strip() for w in wwids])

            sblk_pv_vg[disk_name] = vg

    collect_node_disk_wwid_last_result = list(metrics.values())
    return collect_node_disk_wwid_last_result


def collect_memory_overcommit_statistics():
    global PAGE_SIZE

    metrics = {
        'host_ksm_pages_shared_in_bytes': GaugeMetricFamily('host_ksm_pages_shared_in_bytes',
                                                            'host ksm shared pages', None, []),
        'host_ksm_pages_sharing_in_bytes': GaugeMetricFamily('host_ksm_pages_sharing_in_bytes',
                                                             'host ksm sharing pages', None, []),
        'host_ksm_pages_unshared_in_bytes': GaugeMetricFamily('host_ksm_pages_unshared_in_bytes',
                                                              'host ksm unshared pages', None, []),
        'host_ksm_pages_volatile': GaugeMetricFamily('host_ksm_pages_volatile',
                                                     'host ksm volatile pages', None, []),
        'host_ksm_full_scans': GaugeMetricFamily('host_ksm_full_scans',
                                                 'host ksm full scans', None, []),
        'collectd_virt_memory': GaugeMetricFamily('collectd_virt_memory',
                                                  'collectd_virt_memory gauge', None, ['instance', 'type', 'virt']),
    }

    if PAGE_SIZE is None:
        return list(metrics.values())

    # read metric from /sys/kernel/mm/ksm
    value = linux.read_file("/sys/kernel/mm/ksm/pages_shared")
    if value:
        metrics['host_ksm_pages_shared_in_bytes'].add_metric(
            [], float(value.strip()) * PAGE_SIZE)

    value = linux.read_file("/sys/kernel/mm/ksm/pages_sharing")
    if value:
        metrics['host_ksm_pages_sharing_in_bytes'].add_metric(
            [], float(value.strip()) * PAGE_SIZE)

    value = linux.read_file("/sys/kernel/mm/ksm/pages_unshared")
    if value:
        metrics['host_ksm_pages_unshared_in_bytes'].add_metric(
            [], float(value.strip()) * PAGE_SIZE)

    value = linux.read_file("/sys/kernel/mm/ksm/pages_volatile")
    if value:
        metrics['host_ksm_pages_volatile'].add_metric([], float(value.strip()))

    value = linux.read_file("/sys/kernel/mm/ksm/full_scans")
    if value:
        metrics['host_ksm_full_scans'].add_metric([], float(value.strip()))

    with asyncDataCollectorLock:
        for domain_name, maximum_memory in list(domain_max_memory.items()):
            metrics['collectd_virt_memory'].add_metric([domain_name, "max_balloon", domain_name],
                                                       1024 * float(maximum_memory.strip()))

    return list(metrics.values())


def _read_memory_optimization_int(path):
    """Read a nonnegative sysfs counter; absent/invalid data stays unknown."""
    try:
        value = linux.read_file(path)
        if value is None or not str(value).strip():
            return None
        value = int(str(value).strip())
        # A broken native KSM counter can underflow after fork/COW. It is
        # invalid even when adding other mechanisms would make a positive
        # total. This does not apply to the signed ZRAM savings difference.
        return value if value >= 0 else None
    except (TypeError, ValueError, IOError, OSError):
        return None


def _read_zram_saved_bytes(path):
    """Return orig_data_size - mem_used_total from zram mm_stat.

    A negative result is meaningful (metadata/allocator overhead); preserve it
    instead of clipping it to zero.  The source is a same-scrape estimate,
    not a cumulative counter.
    """
    try:
        value = linux.read_file(path)
        fields = str(value or '').split()
        if len(fields) < 3:
            return None
        return int(fields[0]) - int(fields[2])
    except (TypeError, ValueError, IOError, OSError):
        return None


def _read_swap_cached_bytes():
    """Swapped pages that are also back in memory; None when the kernel does not tell."""
    match = re.search(r'^SwapCached:\s+(\d+) kB$', str(linux.read_file('/proc/meminfo') or ''), re.M)
    return int(match.group(1)) * 1024 if match else None


def _read_machine_slice_swap():
    """Return machine.slice swap bytes excluding cached swap pages."""
    path = '/sys/fs/cgroup/machine.slice'
    if not os.path.isdir(path):
        # On cgroup v1, machine.slice has no unified memory controller files.
        # Keep that distinct from a cgroup-v2 host where the slice itself is
        # absent; in either case the QEMU footprint delta S is unavailable.
        if not os.path.exists('/sys/fs/cgroup/cgroup.controllers'):
            return {'cgroup_v1': True}
        return {'anon': 0, 'swap_current': 0, 'swapcached': 0,
                'machine_slice_absent': True}
    try:
        def read_memory_stat():
            with open(path + '/memory.stat', 'r') as stream:
                stat = dict(line.split() for line in stream if len(line.split()) == 2)
            return int(stat['anon']), int(stat['swapcached'])

        def read_swap_current():
            with open(path + '/memory.swap.current', 'r') as stream:
                return int(stream.read().strip())

        anon_before, swapcached_before = read_memory_stat()
        swap_current_before = read_swap_current()
        anon, swap_cached = read_memory_stat()
        swap_current = read_swap_current()
        swapcached_after = read_memory_stat()[1]
        if min(anon, swap_current, swap_cached) < 0 or swap_cached > swap_current:
            return None
        # Running VMs move these counters between any two reads. The larger footprint bounds
        # the QEMU difference from below: a change while reading never shows up as sharing.
        return {
            'anon': anon,
            'swap_current': swap_current,
            'swapcached': swap_cached,
            'footprint_max': max(anon_before + swap_current_before - swapcached_before,
                                 anon + swap_current - swap_cached),
            # A page entering or leaving swap cache around a swap.current read is not on disk.
            'disk_swap_min': max(0, min(swap_current_before, swap_current) -
                                 max(swapcached_before, swap_cached, swapcached_after)),
        }
    except (IOError, OSError, ValueError, KeyError, TypeError):
        return None


def _active_swap_devices():
    """Return the names of the active swap devices, or None when /proc/swaps cannot be read."""
    try:
        lines = str(linux.read_file('/proc/swaps') or '').splitlines()
        if not lines:
            return None
        entries = [line.split() for line in lines[1:]]
        return set(os.path.basename(entry[0]) for entry in entries
                   if len(entry) > 1 and entry[1] == 'partition' and entry[0].startswith('/dev/'))
    except (IOError, OSError, TypeError):
        return None


def _in_machine_slice(cgroups):
    """Whether a /proc/<pid>/cgroup text puts the process in the cgroup-v2 machine.slice that is read."""
    paths = [line[3:] for line in cgroups.splitlines() if line.startswith('0::')]
    return len(paths) == 1 and paths[0].startswith('/machine.slice/')


def _read_qemu_anon_and_swap():
    """Sum active QEMU RssAnon and VmSwap, rejecting unstable process identity."""
    try:
        import libvirt
        with closing(libvirt.openReadOnly(None)) as conn:
            domains = [domain for domain in conn.listAllDomains(0) if domain.isActive()]
            total = 0
            identities = set()
            for domain in domains:
                vm_uuid = domain.UUIDString()
                pid = linux.get_vm_pid(vm_uuid)
                start_before = _hot_memory_process_start_time(pid)
                if start_before is None:
                    return None
                with open('/proc/%s/cgroup' % pid, 'r') as stream:
                    if not _in_machine_slice(stream.read()):
                        # machine.slice does not count this QEMU; the difference would be its memory, not KSM's.
                        return None
                values = {}
                with open('/proc/%s/status' % pid, 'r') as stream:
                    for line in stream:
                        if line.startswith(('RssAnon:', 'VmSwap:')):
                            fields = line.split()
                            if len(fields) != 3 or fields[2] != 'kB':
                                return None
                            values[fields[0][:-1]] = int(fields[1]) * 1024
                if (set(values) != {'RssAnon', 'VmSwap'} or
                        min(values.values()) < 0 or
                        _hot_memory_process_start_time(pid) != start_before or
                        linux.get_vm_pid(vm_uuid) != pid):
                    return None
                identities.add((vm_uuid, pid, start_before))
                total += values['RssAnon'] + values['VmSwap']
            return total, frozenset(identities)
    except (IOError, OSError, ValueError, TypeError, AttributeError, socket.error):
        return None
    except Exception as exc:
        logger.debug('QEMU memory footprint unavailable: %s', exc)
        return None


def _read_active_qemu_processes():
    """Return active QEMU VM/PID/start-time identities for a scrape boundary."""
    try:
        import libvirt
        with closing(libvirt.openReadOnly(None)) as conn:
            identities = set()
            for domain in conn.listAllDomains(0):
                if not domain.isActive():
                    continue
                vm_uuid = domain.UUIDString()
                pid = linux.get_vm_pid(vm_uuid)
                start_time = _hot_memory_process_start_time(pid)
                if start_time is None or linux.get_vm_pid(vm_uuid) != pid:
                    return None
                identities.add((vm_uuid, pid, start_time))
            return frozenset(identities)
    except (IOError, OSError, ValueError, TypeError, AttributeError, socket.error):
        return None
    except Exception as exc:
        logger.debug('Active QEMU process set unavailable: %s', exc)
        return None


def _managed_swap_disk_active():
    """Whether the existing MemoryOptimizationPlugin owns an active swap disk."""
    try:
        plugin = kvmagent.new_rest_service().plugin_rgty.get_plugin('MemoryOptimizationPlugin')
        if not plugin:
            return None
        # The identity a later /host/connect gave the Agent, as its handlers read it. The check
        # itself reads only local state, so a Host not yet connected still reports no swap disk.
        return plugin._swap_disk_manager(plugin._load_host_uuid()).active_for_metrics()
    except Exception as exc:
        logger.debug('Managed swap disk state unavailable: %s', exc)
        return None


def _memory_optimization_epoch(devices):
    """Bounded gauge identity; scanning progress is NOT a pool generation.

    Read only existing ownership. An unowned/multi-pool device cannot acquire
    an invented epoch merely because its sysfs name looks familiar.
    """
    try:
        boot = (linux.read_file('/proc/sys/kernel/random/boot_id') or '').strip()
        if not boot:
            return None
        scope = [boot]
        active_devices = []
        for device in devices:
            size = _read_memory_optimization_int('/sys/block/%s/disksize' % device)
            if size is None:
                return None
            if size > 0:
                active_devices.append(device)
        # Loading the module creates a zero-capacity device before a pool is
        # initialized. It has no stock or ownership generation; use the boot
        # epoch just as when no device exists. Active pools still require proof
        # of ownership, and an unreadable size is never treated as disabled.
        devices = active_devices
        if devices:
            config = json.loads(linux.read_file('/etc/zram-memory/config.json') or '{}')
            state_dir = config.get('state_dir')
            if not state_dir or not os.path.isabs(state_dir):
                return None
            pool = json.loads(linux.read_file(os.path.join(state_dir, 'stock-pool.json')) or '{}')
            generation = pool.get('userspace_ownership_generation')
            identity = pool.get('identity') or {}
            # The service serializes Go's DeviceIdentity as "Device". Accept
            # the older lower-case spelling too, without changing ownership
            # records or silently accepting contradictory device identities.
            if ('Device' in identity and 'device' in identity and
                    identity['Device'] != identity['device']):
                return None
            device = identity.get('Device', identity.get('device'))
            if not generation or len(devices) != 1 or device != '/dev/' + devices[0]:
                return None
            scope.extend([device, generation])
        # 52 bits are exactly representable by Prometheus' float64 value.
        return int(hashlib.sha256(json.dumps(scope).encode('utf-8')).hexdigest()[:13], 16)
    except (IOError, OSError, ValueError, TypeError, AttributeError):
        return None


def _read_memory_accounting_report():
    """Read the service's committed report without issuing any operation."""
    with closing(_MemoryServiceUnixHTTPConnection(
            MEMORY_ACCOUNTING_SOCKET, MEMORY_ACCOUNTING_TIMEOUT_SECONDS)) as conn:
        conn.request('GET', '/v1/memory/accounting',
                     headers={'Host': 'localhost', 'Connection': 'close'})
        response = conn.getresponse()
        payload = response.read(MEMORY_ACCOUNTING_RESPONSE_BYTES + 1)
        if len(payload) > MEMORY_ACCOUNTING_RESPONSE_BYTES:
            raise IOError('memory accounting response too large')
        if response.status >= 300:
            raise IOError('memory accounting service status %s' % response.status)
        report = json.loads(payload.decode('utf-8'))
        if isinstance(report, dict) and isinstance(report.get('data'), dict):
            report = report['data']
        if not isinstance(report, dict):
            raise ValueError('memory accounting report is not an object')
        return report



def _read_hot_memory_report():
    with closing(_MemoryServiceUnixHTTPConnection(
            '/run/zstack-memory-observer/monitor.sock', MEMORY_ACCOUNTING_TIMEOUT_SECONDS)) as conn:
        conn.request('GET', '/v1/hot-memory', headers={'Host': 'localhost', 'Connection': 'close'})
        response = conn.getresponse()
        payload = response.read(MEMORY_ACCOUNTING_RESPONSE_BYTES + 1)
        if response.status >= 300 or len(payload) > MEMORY_ACCOUNTING_RESPONSE_BYTES:
            raise IOError('hot memory report unavailable or too large')
        report = json.loads(payload.decode('utf-8'))
        if not isinstance(report, dict):
            raise ValueError('hot memory report is not an object')
        return report


def _hot_memory_process_start_time(pid):
    if pid is None or not re.match(r'^[0-9]+\Z', str(pid)) or int(pid) <= 0:
        return None
    try:
        with open('/proc/%s/stat' % pid, 'r') as stream:
            stat = stream.read()
        close = stat.rfind(')')
        fields = stat[close + 2:].split() if close >= 0 else []
        start_time = int(fields[19])
        return start_time if start_time > 0 else None
    except (IOError, OSError, ValueError, IndexError):
        return None


def _hot_memory_vm_specs():
    # Libvirt normalizes the platform-created RAM, including hotplugged memory,
    # into memory. currentMemory follows the balloon target; maxMemory is the
    # hotplug ceiling. Neither is the VM memory specification.
    import libvirt
    from zstacklib.utils import linux, xmlobject
    result = {}
    with closing(libvirt.openReadOnly(None)) as conn:
        for domain in conn.listAllDomains(0):
            if not domain.isActive():
                continue
            xml = xmlobject.loads(domain.XMLDesc(0))
            memory = xml.memory
            if memory.unit_ not in ('KiB', 'k'):
                continue
            size = int(memory.text_) * 1024
            if size > 0:
                uuid = domain.UUIDString()
                start_time = _hot_memory_process_start_time(linux.get_vm_pid(uuid))
                if start_time is not None:
                    result[uuid.replace('-', '').lower()] = {
                        'memory_bytes': size, 'start_time': start_time}
    return result


def collect_hot_memory_statistics(report=None, vm_specs=None, now=None):
    labels = ['vm_uuid', 'host_boot_id', 'instance_generation', 'cgroup_inode', 'start_time', 'source']
    fields = {
        'bytes': 'hot_memory_bytes', '4k_bytes': 'hot_4k_bytes', 'thp_bytes': 'hot_thp_bytes',
        'observed_resident_bytes': 'observed_resident_bytes', 'unknown_bytes': 'unknown_bytes',
        'shared_bytes': 'shared_bytes', 'zero_bytes': 'zero_bytes',
        'nonresident_bytes': 'nonresident_bytes', 'changed_bytes': 'changed_bytes',
        'sample_timestamp_seconds': 'sampled_at', 'window_seconds': 'window_seconds',
    }
    metrics = dict((key, GaugeMetricFamily('host_vm_hot_memory_' + key,
                   'VM page_idle observation ' + key, labels=labels)) for key in fields)
    for key in ('ratio', 'interval_seconds', 'identity_info'):
        metrics[key] = GaugeMetricFamily('host_vm_hot_memory_' + key, 'VM hot-memory ' + key, labels=labels)
    metrics['quality'] = GaugeMetricFamily('host_vm_hot_memory_quality', 'VM hot-memory observation quality',
                                           labels=labels + ['quality'])
    families = list(metrics.values())
    try:
        if report is None:
            report = _read_hot_memory_report()
        if (not isinstance(report, dict) or report.get('schema_version') != 1 or
                report.get('source') != 'page_idle_thp_head_v1' or not isinstance(report.get('vms'), list)):
            return families
        interval = report.get('interval_seconds')
        if isinstance(interval, bool) or not isinstance(interval, int) or not 300 <= interval <= 86400:
            return families
        if vm_specs is None:
            vm_specs = _hot_memory_vm_specs()
        boot = (linux.read_file('/proc/sys/kernel/random/boot_id') or '').strip()
    except (IOError, OSError, ValueError, TypeError, AttributeError, socket.error, stdlib_http.HTTPException):
        return families
    except Exception as exc:
        logger.debug('hot-memory VM inventory unavailable: %s', exc)
        return families
    now = time.time() if now is None else now
    rows = report['vms']
    uuids = defaultdict(int)
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get('identity'), dict):
            uuids[str(row['identity'].get('uuid', '')).replace('-', '').lower()] += 1
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('identity'), dict):
            continue
        identity = row['identity']
        uuid = str(identity.get('uuid', '')).replace('-', '').lower()
        generation = identity.get('instance_generation')
        inode, start = identity.get('cgroup_inode'), identity.get('start_time')
        if (not re.match(r'^[0-9a-f]{32}$', uuid) or uuids[uuid] != 1 or
                not boot or identity.get('host_boot_id') != boot or
                not isinstance(generation, str) or not generation or
                not isinstance(inode, int) or isinstance(inode, bool) or inode <= 0 or
                not isinstance(start, int) or isinstance(start, bool) or start <= 0):
            continue
        values = [uuid, boot, generation, str(inode), str(start), report['source']]
        quality = row.get('quality', 'collector_error')
        sample = row.get('sampled_at')
        def numeric(value):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return False
            try:
                return not (math.isinf(value) or math.isnan(value))
            except (OverflowError, TypeError):
                return False

        if quality == 'native' and (not numeric(sample) or not -5 <= now - sample <= 2 * interval):
            quality = 'stale'
        spec = vm_specs.get(uuid)
        size = spec.get('memory_bytes') if isinstance(spec, dict) else None
        active_start_time = spec.get('start_time') if isinstance(spec, dict) else None
        if quality == 'native' and (not numeric(size) or size <= 0 or
                                    not isinstance(active_start_time, int) or isinstance(active_start_time, bool) or
                                    active_start_time != start):
            quality = 'identity_changed'
        if quality == 'native':
            if (any(not numeric(row.get(field)) or row[field] < 0 for field in fields.values()) or
                    row.get('window_seconds') != 60 or
                    not numeric(row.get('window_start')) or not numeric(row.get('window_end')) or
                    row['window_end'] - row['window_start'] < 60 or row['sampled_at'] != row['window_end'] or
                    row['hot_memory_bytes'] != row['hot_4k_bytes'] + row['hot_thp_bytes'] or
                    row['hot_memory_bytes'] > row['observed_resident_bytes'] or row['hot_memory_bytes'] > size):
                quality = 'collector_error'
        metrics['quality'].add_metric(values + [str(quality)], 1)
        # An invalid current sample keeps its quality, never a numeric zero or
        # an old cached value. PromQL aligns all series to this exact scrape.
        if quality != 'native':
            continue
        metrics['identity_info'].add_metric(values, 1)
        metrics['interval_seconds'].add_metric(values, interval)
        metrics['ratio'].add_metric(values, row['hot_memory_bytes'] / float(size))
        for key, field in fields.items():
            metrics[key].add_metric(values, row[field])
    return families

def collect_memory_optimization_vm_accounting(report, quality):
    """Export identity-qualified ABI-2 VM accounting supplied by the service.

    The Agent does not infer ownership from ``VmSwap`` or any other guest
    process counter.  ``report`` is the committed service ``vm_accounting
    Report`` JSON; absent/unsupported reports produce quality state only and
    never synthetic zero-valued VM samples.  ``quality`` is the quality this
    scrape gives the report (``_accounting_report_quality``); a ``stale``
    report is exported as such without any VM sample.
    """
    metrics = {
        'host_zram_vm_ram_original_bytes': GaugeMetricFamily(
            'host_zram_vm_ram_original_bytes', 'per-VM ZRAM logical original bytes',
            labels=['vm_uuid', 'host_boot_id', 'device', 'pool_generation',
                    'instance_generation', 'cgroup_inode', 'start_time']),
        'host_zram_vm_payload_bytes': GaugeMetricFamily(
            'host_zram_vm_payload_bytes', 'per-VM ZRAM compressed payload bytes',
            labels=['vm_uuid', 'host_boot_id', 'device', 'pool_generation',
                    'instance_generation', 'cgroup_inode', 'start_time']),
        'host_zram_vm_backend_original_bytes': GaugeMetricFamily(
            'host_zram_vm_backend_original_bytes', 'per-VM ZRAM backend original bytes',
            labels=['vm_uuid', 'host_boot_id', 'device', 'pool_generation',
                    'instance_generation', 'cgroup_inode', 'start_time']),
        'host_zram_vm_saved_bytes': GaugeMetricFamily(
            'host_zram_vm_saved_bytes',
            'per-VM ZRAM mechanism difference: original minus resident payload plus live backend bytes',
            labels=['vm_uuid', 'host_boot_id', 'device', 'pool_generation',
                    'instance_generation', 'cgroup_inode', 'start_time']),
        'host_zram_vm_accounting_quality': GaugeMetricFamily(
            'host_zram_vm_accounting_quality', 'per-VM ZRAM accounting quality',
            labels=['vm_uuid', 'quality', 'host_boot_id', 'device',
                    'pool_generation', 'instance_generation',
                    'cgroup_inode', 'start_time']),
        'host_zram_vm_identity_info': GaugeMetricFamily(
            'host_zram_vm_identity_info', 'identity-qualified VM ZRAM accounting snapshot',
            labels=['vm_uuid', 'host_boot_id', 'device', 'pool_generation',
                    'instance_generation', 'cgroup_inode', 'start_time']),
        'host_zram_vm_sample_timestamp_seconds': GaugeMetricFamily(
            'host_zram_vm_sample_timestamp_seconds', 'Service observation time, not scrape time',
            labels=['vm_uuid', 'host_boot_id', 'device', 'pool_generation',
                    'instance_generation', 'cgroup_inode', 'start_time']),
        'host_zram_tracking_metadata_bytes': GaugeMetricFamily(
            'host_zram_tracking_metadata_bytes', 'ZRAM VM tracking metadata bytes',
            labels=['kind']),
        'host_zram_accounting_sample_info': GaugeMetricFamily(
            'host_zram_accounting_sample_info', 'ZRAM accounting snapshot identity',
            labels=['schema_version', 'quality']),
        'host_zram_accounting_generation': GaugeMetricFamily(
            'host_zram_accounting_generation', 'ZRAM accounting pool generation'),
        'host_zram_accounting_sequence': GaugeMetricFamily(
            'host_zram_accounting_sequence', 'ZRAM accounting snapshot sequence'),
    }

    def quality_only(value):
        metrics['host_zram_accounting_sample_info'].add_metric(
            [str(value.get('schema_version', 'unknown')) if isinstance(value, dict) else 'unknown',
             str(quality)], 1)
        return list(metrics.values())

    if not isinstance(report, dict):
        return quality_only(None)
    inventory = report.get('inventory')
    # ABI-1 has a bounded owner table and is not the dynamic per-VM contract.
    if report.get('schema_version') != 2 or not isinstance(inventory, dict) or \
            inventory.get('schema_version') != 2:
        return quality_only(report)
    report_complete = quality in ('atomic_inventory_identity_checked',
                                  'partial_vm_attribution')
    metrics['host_zram_accounting_sample_info'].add_metric(
        ['2', str(quality)], 1)
    if quality == 'stale':
        # A report of an earlier boot or pool, or one made too long ago, accounts for none of the VMs now.
        return list(metrics.values())
    observed = _memory_observation_seconds(report.get('observed_at'))
    generation = inventory.get('pool_generation')
    sequence = inventory.get('sequence')
    if isinstance(generation, (int, float)) and not isinstance(generation, bool):
        metrics['host_zram_accounting_generation'].add_metric([], generation)
    if isinstance(sequence, (int, float)) and not isinstance(sequence, bool):
        metrics['host_zram_accounting_sequence'].add_metric([], sequence)
    host_boot_id = report.get('host_boot_id')
    device = report.get('device')
    if not isinstance(host_boot_id, str):
        host_boot_id = ''
    if not isinstance(device, str):
        device = ''
    pool_generation = str(generation) if isinstance(generation, (int, str)) else ''
    for vm_uuid, value in sorted((report.get('vms') or {}).items()):
        if not isinstance(vm_uuid, str) or not isinstance(value, dict):
            continue
        vm_quality = value.get('quality', 'unavailable')
        identity = value.get('identity')
        if not isinstance(identity, dict):
            continue
        instance_generation = identity.get('instance_generation')
        identity_boot_id = identity.get('host_boot_id')
        cgroup_inode = identity.get('cgroup_inode')
        start_time = identity.get('start_time')
        # These are identity strings, not numeric samples: large uint64 values
        # must not pass through float64 and lose precision.
        if (not report_complete or vm_quality not in
                ('source_memcg_inventory', 'partial_unattributed_present') or observed is None or
                not all(isinstance(v, str) and v for v in
                        (instance_generation, identity_boot_id, host_boot_id, device,
                         pool_generation)) or identity_boot_id != host_boot_id or
                not isinstance(cgroup_inode, (int, str)) or
                isinstance(cgroup_inode, bool) or str(cgroup_inode) in ('', '0') or
                not isinstance(start_time, (int, str)) or isinstance(start_time, bool) or
                str(start_time) in ('', '0')):
            continue
        labels = [vm_uuid, host_boot_id, device, pool_generation,
                  instance_generation, str(cgroup_inode), str(start_time)]
        vm_metrics = value.get('metrics')
        if not isinstance(vm_metrics, dict):
            continue
        required = ('ram_original_bytes', 'ram_payload_bytes',
                    'backend_committed_original_bytes')
        if not all(isinstance(vm_metrics.get(key), (int, float)) and
                   not isinstance(vm_metrics.get(key), bool) for key in required):
            continue
        metrics['host_zram_vm_identity_info'].add_metric(labels, 1)
        metrics['host_zram_vm_accounting_quality'].add_metric(
            [vm_uuid, str(vm_quality)] + labels[1:], 1)
        if observed is not None:
            metrics['host_zram_vm_sample_timestamp_seconds'].add_metric(labels, observed)
        metrics['host_zram_vm_ram_original_bytes'].add_metric(
            labels, vm_metrics['ram_original_bytes'])
        metrics['host_zram_vm_payload_bytes'].add_metric(
            labels, vm_metrics['ram_payload_bytes'])
        metrics['host_zram_vm_backend_original_bytes'].add_metric(
            labels, vm_metrics['backend_committed_original_bytes'])
        metrics['host_zram_vm_saved_bytes'].add_metric(
            labels, vm_metrics['ram_original_bytes']
            - vm_metrics['ram_payload_bytes']
            + vm_metrics['backend_committed_original_bytes'])

    # Tracking metadata is part of the host accounting contract, not a VM
    # payload and not an estimate derived from logical capacity.
    for key, label in (('persistent_metadata_bytes', 'persistent'),
                       ('dynamic_metadata_bytes', 'dynamic'),
                       ('tracking_requested_bytes', 'reported_total')):
        value = inventory.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            metrics['host_zram_tracking_metadata_bytes'].add_metric([label], value)
    return list(metrics.values())


def _accounting_report_quality(report, devices, now):
    """The quality this scrape gives the service report.

    A complete report counts only if it is of this boot's ZRAM device and pool
    and made now; otherwise it is ``stale``.  Any other report keeps its own.
    """
    if not isinstance(report, dict):
        return 'unavailable'
    quality = report.get('quality', 'unavailable')
    if quality not in ('atomic_inventory_identity_checked', 'partial_vm_attribution'):
        return quality
    boot = (linux.read_file('/proc/sys/kernel/random/boot_id') or '').strip()
    device = report.get('device')
    observed = _memory_observation_seconds(report.get('observed_at'))
    name = os.path.basename(device) if isinstance(device, str) else None
    inventory = report.get('inventory')
    generation = inventory.get('pool_generation') if isinstance(inventory, dict) else None
    # A device reset or a pool rebuilt on it since the report holds none of the bytes it counted.
    if (bool(boot) and report.get('host_boot_id') == boot and name in devices and
            (_read_memory_optimization_int('/sys/block/%s/disksize' % name) or 0) > 0 and
            isinstance(generation, int) and not isinstance(generation, bool) and
            generation == _zram_accounting_generation(name) and
            observed is not None and -5 <= now - observed <= MEMORY_ACCOUNTING_REPORT_MAX_AGE_SECONDS):
        return quality
    return 'stale'


def _zram_accounting_generation(name):
    """The pool generation in the kernel accounting header of a ZRAM device now, or None."""
    for line in (linux.read_file('/proc/%s_accounting' % name) or '').splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == 'generation' and fields[1].isdigit():
            return int(fields[1])
    return None


def _memory_observation_seconds(value):
    # Go time.Time is RFC3339Nano and may retain its local offset. Do not renew
    # an old observation at scrape; normalize a valid RFC3339 offset to UTC.
    if not isinstance(value, str):
        return None
    match = re.match(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$', value)
    if not match:
        return None
    # Go writes no leap second; strptime would read second 60 or 61 into the next minute.
    if int(match.group(1)[17:19]) > 59:
        return None
    try:
        epoch = calendar.timegm(time.strptime(match.group(1), '%Y-%m-%dT%H:%M:%S'))
        fraction = float('.' + match.group(2)) if match.group(2) else 0
        zone = match.group(3)
        if zone != 'Z':
            hours = int(zone[1:3])
            minutes = int(zone[4:6])
            if hours > 23 or minutes > 59:
                return None
            offset = hours * 3600 + minutes * 60
            if zone[0] == '+':
                epoch -= offset
            else:
                epoch += offset
        return epoch + fraction
    except (ValueError, OverflowError):
        return None


def collect_memory_optimization_statistics(vm_accounting_report=None,
                                           vm_memory_footprint=None,
                                           machine_slice_memory=None,
                                           managed_swap_disk_active=None):
    """Export one-scrape memory-saving estimates with explicit missing-data rules.

    ``pages_sharing`` and ``ksm_zero_pages`` are instantaneous page counts.
    Missing counters are omitted.  The values are mechanism estimates, not an
    A/B net-gain measurement.
    """
    metrics = {
        'host_memory_saved_estimate_bytes': GaugeMetricFamily(
            'host_memory_saved_estimate_bytes',
            'same-scrape memory saving estimate by mechanism',
            labels=['mechanism']),
        'host_memory_optimization_metric_quality': GaugeMetricFamily(
            'host_memory_optimization_metric_quality',
            'same-scrape metric quality (1 means observed)',
            labels=['metric', 'quality']),
        'host_memory_optimization_sample_info': GaugeMetricFamily(
            'host_memory_optimization_sample_info',
            'memory optimization metric schema and scrape marker',
            labels=['schema_version']),
        'host_memory_optimization_sample_timestamp_seconds': GaugeMetricFamily(
            'host_memory_optimization_sample_timestamp_seconds',
            'wall clock of the memory optimization scrape'),
        'host_memory_optimization_generation': GaugeMetricFamily(
            'host_memory_optimization_generation',
            'boot and owned pool generation fingerprint, not scan progress'),
        # Compatibility names make the raw values easy to consume by older
        # dashboards while the mechanism-labelled family is the new contract.
        'host_ksm_ordinary_saved_bytes': GaugeMetricFamily(
            'host_ksm_ordinary_saved_bytes', 'KSM ordinary sharing estimate'),
        'host_ksm_zero_saved_bytes': GaugeMetricFamily(
            'host_ksm_zero_saved_bytes', 'KSM zero-page estimate'),
        'host_zram_saved_estimate_bytes': GaugeMetricFamily(
            'host_zram_saved_estimate_bytes', 'ZRAM same-scrape estimate'),
        'host_zram_ordinary_saved_bytes': GaugeMetricFamily(
            'host_zram_ordinary_saved_bytes',
            'ZRAM resident (non-writeback) same-scrape estimate'),
        'host_zram_writeback_saved_bytes': GaugeMetricFamily(
            'host_zram_writeback_saved_bytes',
            'ZRAM live writeback original bytes from the committed inventory'),
        'host_disk_swap_saved_bytes': GaugeMetricFamily(
            'host_disk_swap_saved_bytes', 'managed disk swap bytes currently occupied by VM memory'),
    }
    page_size = PAGE_SIZE or 4096
    ordinary_pages = _read_memory_optimization_int(
        '/sys/kernel/mm/ksm/pages_sharing')
    zero_pages = _read_memory_optimization_int(
        '/sys/kernel/mm/ksm/ksm_zero_pages')

    if managed_swap_disk_active is None:
        managed_swap_disk_active_before = _managed_swap_disk_active()
    else:
        managed_swap_disk_active_before = managed_swap_disk_active

    qemu_processes_before = None
    if vm_memory_footprint is None:
        qemu_snapshot = _read_qemu_anon_and_swap()
        if (isinstance(qemu_snapshot, tuple) and len(qemu_snapshot) == 2):
            vm_memory_footprint, qemu_processes_before = qemu_snapshot
        else:
            vm_memory_footprint = qemu_snapshot
    if machine_slice_memory is None:
        machine_slice_memory = _read_machine_slice_swap()
    qemu_stable = True
    if qemu_processes_before is not None:
        # Read the QEMU footprint again around the slice: the smaller read counts, so memory
        # freed meanwhile is not shared memory. Another set of VMs leaves no comparable footprint.
        qemu_after = _read_qemu_anon_and_swap()
        if (isinstance(qemu_after, tuple) and len(qemu_after) == 2 and
                qemu_after[1] == qemu_processes_before and isinstance(qemu_after[0], int)):
            vm_memory_footprint = min(vm_memory_footprint, qemu_after[0])
        else:
            qemu_stable = False
            vm_memory_footprint = None
    if managed_swap_disk_active is None:
        managed_swap_disk_active_after = _managed_swap_disk_active()
    else:
        managed_swap_disk_active_after = managed_swap_disk_active
    managed_swap_disk_active = (managed_swap_disk_active_before
                                if managed_swap_disk_active_before is managed_swap_disk_active_after
                                else None)
    ksm_observed_extra = None
    if (isinstance(vm_memory_footprint, int) and not isinstance(vm_memory_footprint, bool) and
            isinstance(machine_slice_memory, dict) and
            not machine_slice_memory.get('machine_slice_absent')):
        try:
            host_footprint = machine_slice_memory.get('footprint_max', (
                machine_slice_memory['anon'] + machine_slice_memory['swap_current'] -
                machine_slice_memory['swapcached']))
            candidate = vm_memory_footprint - host_footprint
            if candidate >= 0 and candidate % (PAGE_SIZE or 4096) == 0:
                ksm_observed_extra = candidate
        except (KeyError, TypeError):
            pass

    disk_swap_saved = None
    disk_swap_quality = 'missing'
    slice_absent = isinstance(machine_slice_memory, dict) and machine_slice_memory.get('machine_slice_absent')
    running_qemu = None
    if slice_absent:
        if qemu_processes_before is None:
            running_qemu = _read_active_qemu_processes()
        elif qemu_stable:
            # A VM that started, or a read that failed, between the two snapshots is no proof that none runs.
            running_qemu = qemu_processes_before
    if slice_absent and running_qemu is not None and not running_qemu:
        # No VM runs, so none has swapped; a VM outside machine.slice is not counted as zero.
        disk_swap_saved = 0
        disk_swap_quality = 'observed'
    elif managed_swap_disk_active is False:
        disk_swap_saved = 0
        disk_swap_quality = 'disabled'
    elif (managed_swap_disk_active is True and isinstance(machine_slice_memory, dict) and
            not slice_absent and qemu_stable and
            isinstance(vm_memory_footprint, int) and not isinstance(vm_memory_footprint, bool)):
        # The QEMU footprint is read only when every running VM is in machine.slice: only then
        # is the slice's swap the VMs' swap.
        try:
            disk_swap_saved = machine_slice_memory.get('disk_swap_min', (
                machine_slice_memory['swap_current'] - machine_slice_memory['swapcached']))
            if disk_swap_saved >= 0 and disk_swap_saved % (PAGE_SIZE or 4096) == 0:
                disk_swap_quality = 'observed'
            else:
                disk_swap_saved = None
        except (KeyError, TypeError):
            pass

    zram_saved = None
    zram_quality = 'missing'
    zram_devices = []
    inventory_known = False
    try:
        zram_devices = sorted(name for name in os.listdir('/sys/block')
                               if re.match(r'^zram[0-9]+$', name))
        active_swaps = _active_swap_devices()
        if active_swaps is not None:
            # A device left over after switching backends is not ZRAM's pool.
            zram_devices = [name for name in zram_devices if name in active_swaps]
        inventory_known = True
    except (IOError, OSError):
        pass
    epoch_before = _memory_optimization_epoch(zram_devices) if inventory_known else None
    zram_values_before = []
    for device in zram_devices:
        value = _read_zram_saved_bytes('/sys/block/%s/mm_stat' % device)
        if value is not None:
            zram_values_before.append(value)
    if vm_accounting_report is None:
        try:
            vm_accounting_report = _read_memory_accounting_report()
        except (IOError, OSError, ValueError, TypeError, socket.error,
                stdlib_http.HTTPException):
            vm_accounting_report = None
    # Bracket the service accounting snapshot with native counter reads. A
    # changing pool must not be combined with an independently observed
    # accounting snapshot: it has no writeback split, while the native total
    # of the second read stands on its own.
    zram_values_after = []
    for device in zram_devices:
        value = _read_zram_saved_bytes('/sys/block/%s/mm_stat' % device)
        if value is not None:
            zram_values_after.append(value)
    zram_values = zram_values_after
    # A page read back keeps its compressed copy until it is written: it occupies memory and saves none.
    swap_cached = _read_swap_cached_bytes() if zram_devices else 0
    if inventory_known and not zram_devices:
        # No device is a verified disabled/no-stock state, therefore zero is
        # correct here rather than an unknown value.
        zram_saved = 0
        zram_quality = 'disabled'
    elif (inventory_known and zram_devices and
          len(zram_values_before) == len(zram_devices) and
          len(zram_values_after) == len(zram_devices) and swap_cached is not None):
        zram_saved = sum(zram_values) - swap_cached
        zram_quality = 'observed'
    elif zram_values:
        zram_quality = 'partial'

    if ordinary_pages is not None:
        value = ordinary_pages * page_size
        metrics['host_ksm_ordinary_saved_bytes'].add_metric([], value)
        metrics['host_memory_saved_estimate_bytes'].add_metric(
            ['ksm_ordinary'], value)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['ksm_ordinary', 'observed'], 1)
    if zero_pages is not None:
        value = zero_pages * page_size
        metrics['host_ksm_zero_saved_bytes'].add_metric([], value)
        metrics['host_memory_saved_estimate_bytes'].add_metric(
            ['ksm_zero'], value)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['ksm_zero', 'observed'], 1)
    # The native mm_stat difference less SwapCached is the complete ZRAM mechanism value.  A
    # writeback split is only qualified when the service supplied the same
    # committed ABI-2 inventory snapshot.  bd_stat/writeback_stat are slot
    # and cumulative-I/O counters and must never be used as a savings value.
    zram_writeback = None
    zram_normal = None
    report_quality = _accounting_report_quality(vm_accounting_report, zram_devices, time.time())
    epoch_after = _memory_optimization_epoch(zram_devices) if inventory_known else None
    if epoch_before is not None and epoch_after != epoch_before:
        # A service snapshot from the previous pool epoch cannot be attributed to this scrape.
        report_quality = 'stale'
    # The report counts one pool; a second active device's bytes are not split by it, and the
    # epoch exists only for a single active pool the service owns (or for none).
    if (zram_values_before == zram_values_after and epoch_after is not None and epoch_after == epoch_before and
            isinstance(vm_accounting_report, dict) and
            vm_accounting_report.get('schema_version') == 2 and
            isinstance(vm_accounting_report.get('inventory'), dict) and
            vm_accounting_report.get('inventory', {}).get('schema_version') == 2 and
            isinstance(vm_accounting_report.get('total'), dict) and
            report_quality in ('atomic_inventory_identity_checked', 'partial_vm_attribution')):
        candidate = vm_accounting_report['total'].get('backend_committed_original_bytes')
        if (isinstance(candidate, (int, float)) and not isinstance(candidate, bool)
                and candidate >= 0 and candidate <= 9223372036854775807):
            zram_writeback = int(candidate)
            if zram_saved is not None:
                zram_normal = zram_saved - zram_writeback

    if zram_saved is not None:
        metrics['host_zram_saved_estimate_bytes'].add_metric([], zram_saved)
        metrics['host_memory_saved_estimate_bytes'].add_metric(
            ['zram'], zram_saved)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['zram', zram_quality],
            1 if zram_quality in ('observed', 'disabled') else 0)
    else:
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['zram', zram_quality], 0)

    if zram_normal is not None and zram_writeback is not None:
        metrics['host_zram_ordinary_saved_bytes'].add_metric([], zram_normal)
        metrics['host_zram_writeback_saved_bytes'].add_metric([], zram_writeback)
        metrics['host_memory_saved_estimate_bytes'].add_metric(
            ['zram_ordinary'], zram_normal)
        metrics['host_memory_saved_estimate_bytes'].add_metric(
            ['zram_writeback'], zram_writeback)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['zram_ordinary', 'observed'], 1)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['zram_writeback', 'observed'], 1)
    else:
        for mechanism in ('zram_ordinary', 'zram_writeback'):
            metrics['host_memory_optimization_metric_quality'].add_metric(
                [mechanism, 'missing'], 0)

    if ordinary_pages is None:
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['ksm_ordinary', 'missing'], 0)
    if zero_pages is None:
        # A kernel without the counter still merges zero pages; it cannot
        # count them, which is not a failed scrape.
        zero_quality = 'missing' if os.path.exists(
            '/sys/kernel/mm/ksm/ksm_zero_pages') else 'unsupported'
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['ksm_zero', zero_quality], 0)

    # A separate KSM subtotal avoids making consumers infer it from two
    # mechanism labels.  It remains an instantaneous estimate, not history.
    if ordinary_pages is not None and zero_pages is not None:
        ordinary_bytes = ordinary_pages * page_size
        zero_bytes = zero_pages * page_size
        ksm_total = zero_bytes + max(ordinary_bytes, ksm_observed_extra or 0)
        metrics['host_memory_saved_estimate_bytes'].add_metric(
            ['ksm_total'], ksm_total)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['ksm_total', 'observed'], 1)
    else:
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['ksm_total', 'partial'], 0)

    # Do not manufacture a total when any constituent is absent.  This keeps
    # "unknown" distinct from zero and prevents a misleading dashboard value.
    if disk_swap_saved is not None:
        metrics['host_disk_swap_saved_bytes'].add_metric([], disk_swap_saved)
        metrics['host_memory_saved_estimate_bytes'].add_metric(['disk_swap'], disk_swap_saved)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['disk_swap', disk_swap_quality], 1 if disk_swap_quality in ('observed', 'disabled') else 0)
    else:
        metrics['host_memory_optimization_metric_quality'].add_metric(['disk_swap', 'missing'], 0)

    # KSM's native counters remain a complete estimate when the optional
    # QEMU/cgroup footprint delta S cannot be measured.  S only raises the
    # ordinary-sharing estimate when it is a valid non-negative sample.
    if (ordinary_pages is not None and zero_pages is not None and
            zram_saved is not None and zram_quality in ('observed', 'disabled') and
            disk_swap_saved is not None):
        total = ksm_total + zram_saved + disk_swap_saved
        metrics['host_memory_saved_estimate_bytes'].add_metric(['total'], total)
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['total', 'estimate'], 1)
    else:
        metrics['host_memory_optimization_metric_quality'].add_metric(
            ['total', 'partial'], 0)

    if epoch_before is not None and epoch_after == epoch_before:
        metrics['host_memory_optimization_generation'].add_metric([], epoch_after)
    elif epoch_before is not None and epoch_after != epoch_before:
        # A rebuild while reading is not one coherent mechanism sample.
        for name in ('host_memory_saved_estimate_bytes', 'host_ksm_ordinary_saved_bytes',
                     'host_ksm_zero_saved_bytes', 'host_zram_saved_estimate_bytes',
                     'host_zram_ordinary_saved_bytes', 'host_zram_writeback_saved_bytes',
                     'host_disk_swap_saved_bytes',
                     'host_memory_optimization_metric_quality'):
            metrics[name].samples = []
        for mechanism in ('ksm_ordinary', 'ksm_zero', 'ksm_total', 'zram',
                          'zram_ordinary', 'zram_writeback', 'disk_swap', 'total'):
            metrics['host_memory_optimization_metric_quality'].add_metric([mechanism, 'epoch_changed'], 0)
    metrics['host_memory_optimization_sample_info'].add_metric(['mechanism-estimate-v1'], 1)
    metrics['host_memory_optimization_sample_timestamp_seconds'].add_metric([], time.time())
    families = list(metrics.values())
    families.extend(collect_memory_optimization_vm_accounting(vm_accounting_report, report_quality))
    # zwatch selects memory series by this source label (the former textfile contract).
    for family in families:
        for sample in family.samples:
            sample.labels['memory_source'] = 'node_exporter'
    return families


def collect_physical_network_interface_state():
    metrics = {
        'physical_network_interface': GaugeMetricFamily('physical_network_interface',
                                                        'physical network interface', None,
                                                        ['interface_name', 'speed']),
    }

    nics = get_host_physicl_nics()
    if len(nics) != 0:
        for nic in nics:
            nic = nic.strip()
            try:
                # NOTE(weiw): sriov nic contains carrier file but can not read
                status = linux.read_nic_carrier(
                    "/sys/class/net/%s/carrier" % nic).strip() == "1"
            except Exception as e:
                status = False
            speed = str(get_nic_supported_max_speed(nic))
            metrics['physical_network_interface'].add_metric(
                [nic, speed], status)

    return list(metrics.values())


def collect_host_conntrack_statistics():
    metrics = {
        'zstack_conntrack_in_count': GaugeMetricFamily('zstack_conntrack_in_count',
                                                       'zstack conntrack in count'),
        'zstack_conntrack_in_percent': GaugeMetricFamily('zstack_conntrack_in_percent',
                                                         'zstack conntrack in percent')
    }
    conntrack_count = linux.read_file(
        "/proc/sys/net/netfilter/nf_conntrack_count")
    metrics['zstack_conntrack_in_count'].add_metric([], float(conntrack_count))

    conntrack_max = linux.read_file("/proc/sys/net/netfilter/nf_conntrack_max")
    percent = float(format(float(conntrack_count) /
                    float(conntrack_max) * 100, '.2f'))
    conntrack_percent = 1.0 if percent <= 1.0 else percent
    metrics['zstack_conntrack_in_percent'].add_metric([], conntrack_percent)

    return list(metrics.values())


def parse_nvidia_smi_output_to_list(data):
    lines = data.splitlines()
    vgpu_list = []
    current_vgpu = None
    for line in lines:
        indentation = len(line) - len(line.lstrip())
        line = line.strip()
        if "vGPU ID" in line:
            if current_vgpu is not None:
                vgpu_list.append(current_vgpu)
            current_vgpu = {}
        if ':' in line and current_vgpu is not None:
            key, value = list(map(str.strip, line.split(':', 1)))
            if value.isdigit():
                value = int(value)
            elif value.replace('.', '', 1).isdigit() and '%' in value:
                value = float(value.replace('%', ''))
            current_vgpu[key] = value
    if current_vgpu is not None:
        vgpu_list.append(current_vgpu)
    return vgpu_list


def handle_gpu_status(gpu_status, pci_device_address):
    if gpu_status == VmGpuStatus.CRITICAL_FAULT.value:
        send_physical_gpu_status_alarm_to_mn(pci_device_address, gpu_status)
    else:
        remove_gpu_status_abnormal(pci_device_address)


def get_gpu_metrics():
    return {
        "host_gpu_power_draw": GaugeMetricFamily('host_gpu_power_draw', 'gpu power draw', None,
                                                 ['pci_device_address', 'gpu_serial']),
        "host_gpu_temperature": GaugeMetricFamily('host_gpu_temperature', 'gpu temperature', None,
                                                  ['pci_device_address', 'gpu_serial']),
        "host_gpu_fan_speed": GaugeMetricFamily('host_gpu_fan_speed', 'current percentage of gpu fan speed', None,
                                                ['pci_device_address', 'gpu_serial']),
        "host_gpu_utilization": GaugeMetricFamily('host_gpu_utilization', 'gpu utilization', None, ['pci_device_address']),
        "host_gpu_memory_utilization": GaugeMetricFamily('host_gpu_memory_utilization', 'gpu memory utilization', None,
                                                         ['pci_device_address', 'gpu_serial']),
        "host_gpu_rxpci_in_bytes": GaugeMetricFamily('host_gpu_rxpci_in_bytes', 'gpu rxpci in bytes', None,
                                                     ['pci_device_address', 'gpu_serial']),
        "host_gpu_txpci_in_bytes": GaugeMetricFamily('host_gpu_txpci_in_bytes', 'gpu txpci in bytes', None,
                                                     ['pci_device_address', 'gpu_serial']),
        "host_gpu_status": GaugeMetricFamily('host_gpu_status', 'gpu status, 0 is critical, 1 is nominal', None,
                                             ['pci_device_address', 'gpuStatus', 'gpu_serial']),
        "vgpu_utilization": GaugeMetricFamily('vgpu_utilization', 'vgpu utilization', None, ['vm_uuid', 'mdev_uuid']),
        "vgpu_memory_utilization": GaugeMetricFamily('vgpu_memory_utilization', 'vgpu memory utilization', None,
                                                     ['vm_uuid', 'mdev_uuid']),
    }


def add_gpu_pci_device_address(type, pci_device_address, gpu_serial):
    pci_device_address_list = gpu_devices.get(type, set())
    pci_device_address_list.add((pci_device_address, gpu_serial))
    gpu_devices[type] = pci_device_address_list


def check_gpu_status_and_save_gpu_status(type, metrics):
    pci_device_address_list = gpu_devices.get(type, set())
    for pci_device_address, gpu_serial in pci_device_address_list:
        gpuStatus, gpu_status_int_value = convert_pci_status_to_int(
            pci_device_address)
        if gpu_status_int_value == 2:
            pci_device_address_list.discard((pci_device_address, gpu_serial))
            gpu_devices[type] = pci_device_address_list
            continue

        metrics['host_gpu_status'].add_metric(
            [pci_device_address, gpuStatus, gpu_serial], gpu_status_int_value)
        handle_gpu_status(gpuStatus, pci_device_address)


def calculate_percentage(part, total):
    if total == 0:
        return "0.0"
    percentage = (float(part) / float(total)) * 100
    return round(percentage, 1)


# --- GPU XID Error Detection via dmesg ---
_XID_STATE_FILE = '/var/run/zstack/gpu_xid_state'
_xid_last_seq = 0   # dmesg sequence watermark
_xid_cooldown = {}   # key=(pci_addr, xid_code) -> last_report_time
_xid_boot_id = None  # tracks current boot session for fallback dedup
_xid_seen_lines = set()  # fingerprints of already-processed lines (fallback mode)
_xid_state_loaded = False

_xid_raw_pattern = re.compile(
    r'(\d+),(\d+),(\d+),-;.*NVRM:\s*Xid\s*\(PCI:([0-9a-fA-F:\.]+)\):\s*(\d+),\s*(.*)'
)
_xid_fallback_pattern = re.compile(
    r'NVRM:\s*Xid\s*\(PCI:([0-9a-fA-F:\.]+)\):\s*(\d+),\s*(.*)'
)


def _get_boot_id():
    try:
        with open('/proc/sys/kernel/random/boot_id', 'r') as f:
            return f.read().strip()
    except Exception:
        return None


def _load_xid_state():
    """Load persisted XID state from disk."""
    global _xid_last_seq, _xid_boot_id, _xid_seen_lines, _xid_state_loaded
    if _xid_state_loaded:
        return
    _xid_state_loaded = True
    try:
        import json
        content = linux.read_file(_XID_STATE_FILE)
        if not content:
            return
        state = json.loads(content)
        saved_boot_id = state.get('boot_id', '')
        current_boot_id = _get_boot_id() or ''
        if saved_boot_id and saved_boot_id == current_boot_id:
            _xid_last_seq = state.get('last_seq', 0)
            _xid_boot_id = saved_boot_id
            _xid_seen_lines = set(state.get('seen_lines', []))
        else:
            # Different boot — state is stale, start fresh
            _xid_boot_id = current_boot_id
    except Exception as e:
        logger.debug("Failed to load XID state: %s" % str(e))


def _save_xid_state():
    """Persist XID state to disk."""
    try:
        import json
        state = {
            'last_seq': _xid_last_seq,
            'boot_id': _xid_boot_id or _get_boot_id() or '',
            'seen_lines': list(_xid_seen_lines)
        }
        d = os.path.dirname(_XID_STATE_FILE)
        os.makedirs(d, 0o755, exist_ok=True)
        linux.write_file(_XID_STATE_FILE, json.dumps(state), True)
    except Exception as e:
        logger.debug("Failed to save XID state: %s" % str(e))


def collect_gpu_xid_errors():
    """Parse dmesg for NVIDIA XID errors, with seq-based dedup + cooldown."""
    global _xid_last_seq, _xid_cooldown, _xid_boot_id, _xid_seen_lines

    _load_xid_state()

    r, output = bash_ro("dmesg --raw 2>/dev/null")
    use_raw = (r == 0 and output.strip())
    if not use_raw:
        r, output = bash_ro("dmesg 2>/dev/null")
        if r != 0:
            return []

    # For fallback mode: detect reboot and reset state
    if not use_raw:
        current_boot_id = _get_boot_id()
        if current_boot_id and current_boot_id != _xid_boot_id:
            _xid_cooldown = {}
            _xid_seen_lines = set()
            _xid_boot_id = current_boot_id

    events = []
    max_seq = _xid_last_seq
    now = time.time()
    cooldown_seconds = 600  # 10 minutes

    for line in output.splitlines():
        if 'NVRM' not in line or 'Xid' not in line:
            continue

        if use_raw:
            m = _xid_raw_pattern.search(line)
            if not m:
                continue
            seq = int(m.group(2))
            if seq <= _xid_last_seq:
                continue  # Layer 1: already processed
            pci_addr = m.group(4).lower()
            xid_code = int(m.group(5))
            message = m.group(6).strip()
            if seq > max_seq:
                max_seq = seq
        else:
            m = _xid_fallback_pattern.search(line)
            if not m:
                continue
            pci_addr = m.group(1).lower()
            xid_code = int(m.group(2))
            message = m.group(3).strip()
            # Fallback has no seq cursor — use line fingerprint to avoid re-processing
            fingerprint = '%s|%d|%s' % (pci_addr, xid_code, message)
            if fingerprint in _xid_seen_lines:
                continue
            _xid_seen_lines.add(fingerprint)

        cooldown_key = (pci_addr, xid_code)
        last_report = _xid_cooldown.get(cooldown_key, 0)
        if now - last_report < cooldown_seconds:
            continue  # Layer 2: cooldown

        _xid_cooldown[cooldown_key] = now
        events.append({
            'pciDeviceAddress': pci_addr,
            'xidCode': xid_code,
            'message': message
        })

    _xid_last_seq = max_seq

    # Clean expired cooldown entries (older than 30 minutes)
    expired = [k for k, t in _xid_cooldown.items() if now - t > 1800]
    for k in expired:
        del _xid_cooldown[k]

    _save_xid_state()

    return events


def collect_gpu_metrics_via_plugin():
    """
    Unified GPU metrics collector using the plugin system.
    """
    metrics = get_gpu_metrics()

    try:
        from zstacklib.gpu import get_all_gpu_vendors
    except Exception as e:
        logger.warn("Failed to import GPU plugin system: %s, returning empty metrics" % str(e))
        return metrics.values()

    for vendor_class in get_all_gpu_vendors():
        if not vendor_class.is_available():
            continue

        vendor_name = vendor_class.VENDOR_NAME
        try:
            # 1. Collect standard metrics
            gpu_metrics_list = vendor_class.collect_metrics()
            for m in gpu_metrics_list:
                pci_addr = m.pci_address
                serial = m.serial_number

                # Track device for status check
                add_gpu_pci_device_address(vendor_name, pci_addr, serial)

                # Add standard metrics
                if m.power_draw is not None:
                    add_metrics('host_gpu_power_draw', m.power_draw, [
                                pci_addr, serial], metrics)
                if m.temperature is not None:
                    add_metrics('host_gpu_temperature', m.temperature, [
                                pci_addr, serial], metrics)
                if m.fan_speed is not None:
                    add_metrics('host_gpu_fan_speed', m.fan_speed,
                                [pci_addr, serial], metrics)
                if m.utilization is not None:
                    add_metrics('host_gpu_utilization', m.utilization, [
                                pci_addr, serial], metrics)
                if m.memory_utilization is not None:
                    add_metrics('host_gpu_memory_utilization', m.memory_utilization, [
                                pci_addr, serial], metrics)
                if m.pcie_rx_bytes is not None:
                    add_metrics('host_gpu_rxpci_in_bytes', m.pcie_rx_bytes, [
                                pci_addr, serial], metrics)
                if m.pcie_tx_bytes is not None:
                    add_metrics('host_gpu_txpci_in_bytes', m.pcie_tx_bytes, [
                                pci_addr, serial], metrics)

                # Add custom metrics if any
                if m.extra:
                    for k, v in m.extra.items():
                        if k not in metrics:
                            # Try to get definition from vendor class
                            custom_defs = vendor_class.get_custom_prometheus_metrics()
                            if k in custom_defs:
                                help_text, m_type, labels = custom_defs[k]
                                metrics[k] = GaugeMetricFamily(
                                    k, help_text, None, labels)

                        if k in metrics:
                            add_metrics(k, v, [pci_addr, serial], metrics)

            # 2. Collect vGPU metrics
            vgpu_metrics_list = vendor_class.collect_vgpu_metrics()
            for vm in vgpu_metrics_list:
                vm_uuid = vm.vm_uuid
                mdev_uuid = vm.mdev_uuid.replace('-', '')
                if vm.utilization is not None:
                    add_metrics('vgpu_utilization', vm.utilization,
                                [vm_uuid, mdev_uuid], metrics)
                if vm.memory_utilization is not None:
                    add_metrics('vgpu_memory_utilization', vm.memory_utilization, [
                                vm_uuid, mdev_uuid], metrics)

            # 3. Run status check (alarms)
            check_gpu_status_and_save_gpu_status(vendor_name, metrics)

            # 4. Collect GPU XID errors from dmesg (NVIDIA only)
            if vendor_name == 'NVIDIA':
                for xid_event in collect_gpu_xid_errors():
                    send_gpu_xid_alarm_to_mn(
                        xid_event['pciDeviceAddress'],
                        xid_event['xidCode'],
                        xid_event['message']
                    )

        except Exception as e:
            logger.error("Failed to collect metrics for GPU vendor %s: %s" % (
                vendor_name, str(e)))
            import traceback
            logger.debug(traceback.format_exc())

    return metrics.values()


def collect_dgpu_worker_metrics():
    """Collect dGPU (TensorFusion) per-worker GPU metrics independently."""
    metrics = {
        "dgpu_worker_gpu_utilization": GaugeMetricFamily(
            'dgpu_worker_gpu_utilization',
            'dGPU worker per-process GPU SM utilization',
            None, ['device_uuid', 'vm_uuid', 'pci_device_address']),
        "dgpu_worker_memory_utilization": GaugeMetricFamily(
            'dgpu_worker_memory_utilization',
            'dGPU worker per-process GPU memory utilization',
            None, ['device_uuid', 'vm_uuid', 'pci_device_address']),
    }

    try:
        tf_service = kvmagent.get_tf_service()
        if not tf_service:
            return metrics.values()

        workers = tf_service.list_workers()
        if not workers:
            return metrics.values()

        from zstacklib.gpu.vendors.nvidia import NVIDIA
        if not NVIDIA.is_available():
            return metrics.values()

        dgpu_metrics_list = NVIDIA.collect_dgpu_worker_metrics(workers)
        for dm in dgpu_metrics_list:
            labels = [dm.device_uuid, dm.vm_uuid, dm.pci_address]
            add_metrics('dgpu_worker_gpu_utilization',
                        dm.utilization, labels, metrics)
            add_metrics('dgpu_worker_memory_utilization',
                        dm.memory_utilization, labels, metrics)
    except Exception as e:
        logger.warn("Failed to collect dGPU worker metrics: %s" % str(e))

    return metrics.values()


def collect_disk_stat():
    global sblk_pv_state_fail_last_report_time

    class BlockInfo(object):
        def __init__(self):
            self.dev_name = None
            self.state = None
            self.status = None

        def convert_status_to_int(self):
            return 1 if self.status == "active" else 0

        def convert_state_to_int(self):
            return 1 if self.state in ["running", "live"] else 0

    def report_disk_state_abnormal_if_need(b):
        if b.dev_name not in sblk_pv_vg:
            return
        elif b.state in ["running", "live"]:
            sblk_pv_state_fail_last_report_time[b.dev_name] = None
            return

        if sblk_pv_state_fail_last_report_time.get(b.dev_name) is not None \
                and linux.get_current_timestamp() - sblk_pv_state_fail_last_report_time.get(b.dev_name) < 3600:
            logger.debug("sblk pv %s for vg %s state is %s, skip reporting to mn because it has been reported in the past hour"
                         % (b.dev_name, sblk_pv_vg.get(b.dev_name), b.state))
            return

        remove_physical_volume_state_abnormal(b.dev_name)
        send_physical_volume_status_alarm_to_mn(b.dev_name, sblk_pv_identities.get(
            b.dev_name), b.state, sblk_pv_vg.get(b.dev_name))
        sblk_pv_state_fail_last_report_time[b.dev_name] = linux.get_current_timestamp(
        )

    class BlockInfoGenerator(object):
        def __init__(self):
            self.mpath_generated = False
            self.dev_multipath_stat = {}  # type: dict[str, BlockInfo]

        def _generate_block_mpath_basic_info(self):
            # collect multipath dm info, output example:
            # 0 13107200 multipath 2 0 0 0 3 1 A 0 1 2 8:16 A 0 0 1 E 0 1 2 8:128 A 0 0 1 E 0 1 2 8:224 A 0 0 1
            # 0 13107200 multipath 2 0 0 0 1 1 A 0 3 0 8:16 A 0 8:128 A 0 8:224 A 0
            # 0 88080384 multipath 2 0 0 0 2 1 A 0 1 2 259:0 A 0 0 1 E 0 1 2 259:1 F 1 0 1
            # 0 100663296000 multipath 2 0 0 0 2 1 A 0 2 0 8:224 A 0 8:64 A 0 E 0 2 0 65:144 A 0 65:80 A 0
            r, o = bash_ro("dmsetup status --target multipath")
            if r != 0:
                return
            for line in o.strip().splitlines():
                line = line.strip()
                path_groups = re.findall(
                    r'[ADE] [ 0-9]+(?:\d \d+:\d+ [AF]\s+)+', line)
                for match in path_groups:
                    status = match[0]
                    paths = re.findall(r' \d+:\d+ [AF]', match)
                    for p in paths:
                        dev, state = p.strip().split(" ")
                        blk = BlockInfo()
                        blk.status = "enabled" if status == 'E' else "active"
                        blk.state = "failed" if state == 'F' else "running"
                        self.dev_multipath_stat[dev] = blk

        def generate(self, dev_name):
            if not self.mpath_generated:
                self._generate_block_mpath_basic_info()
                self.mpath_generated = True
            block = BlockInfo()
            block.dev_name = dev_name
            dev = linux.read_file("/sys/block/%s/dev" % block.dev_name).strip()
            block.status = self.dev_multipath_stat[dev].status if dev in self.dev_multipath_stat else "active"
            block.state = self.dev_multipath_stat[dev].state if dev in self.dev_multipath_stat else \
                linux.read_file("/sys/block/%s/device/state" %
                                block.dev_name).strip()
            report_disk_state_abnormal_if_need(block)
            return block

    metrics = {
        'disk_device_status': GaugeMetricFamily('disk_device_status', 'disk device status', None, ['disk']),
        'disk_device_state': GaugeMetricFamily('disk_device_state', 'disk device state', None, ['disk'])
    }

    def collect_scsi_disk_stat():
        if not os.path.exists("/sys/class/scsi_disk"):
            return
        for disk in os.listdir("/sys/class/scsi_disk"):
            dev_name = os.listdir(
                "/sys/class/scsi_disk/%s/device/block" % disk)
            if not dev_name:
                continue

            dev_name = dev_name[0]
            block = generator.generate(dev_name)
            metrics['disk_device_status'].add_metric(
                [block.dev_name], float(block.convert_status_to_int()))
            metrics['disk_device_state'].add_metric(
                [block.dev_name], float(block.convert_state_to_int()))

    def collect_nvme_disk_stat():
        if not os.path.exists("/sys/class/nvme"):
            return
        for controller in [c for c in os.listdir("/sys/class/nvme") if os.path.isdir(os.path.join("/sys/class/nvme", c))]:
            for device in [d for d in os.listdir("/sys/class/nvme/%s" % controller) if d.startswith("nvme")]:
                wwid_path = os.path.join("/sys/class/nvme", controller, device, "wwid")
                if not os.path.exists(wwid_path):
                    continue

                block = generator.generate(device)
                metrics['disk_device_status'].add_metric(
                    [block.dev_name], float(block.convert_status_to_int()))
                metrics['disk_device_state'].add_metric(
                    [block.dev_name], float(block.convert_state_to_int()))

    generator = BlockInfoGenerator()
    collect_scsi_disk_stat()
    collect_nvme_disk_stat()
    return list(metrics.values())


def add_metrics(metric_name, value, labels, metrics):
    if value is None or value == "":
        return

    if isinstance(value, (int, float)):
        metrics[metric_name].add_metric(labels, float(value))
        return

    if isinstance(value, str) and value.replace('.', '', 1).isdigit():
        metrics[metric_name].add_metric(labels, float(value))
        return

    logger.info("value %s for metric %s labels:%s is not a valid number" %
                (value, metric_name, ",".join(labels)))


@in_bash
def convert_pci_status_to_int(pci_address):
    r, pci_status = bash_ro("lspci -s %s" % pci_address)
    if r != 0:
        return VmGpuStatus.NOT_EXIST.value, 2

    if 'rev ff' in pci_status:
        return VmGpuStatus.CRITICAL_FAULT.value, 0

    return VmGpuStatus.NOMINAL.value, 1


def collect_hba_port_device_state():
    metrics = {'hba_port_state': GaugeMetricFamily(
        'hba_port_state', 'hba device port state', None, ['port_name'])}

    r, o = bash_ro("systool -c fc_host -v")
    if r != 0:
        return list(metrics.values())
    port_name = None
    port_state = None
    name = None

    for line in o.strip().split("\n"):
        infos = line.split("=")
        if len(infos) != 2:
            continue
        k = infos[0].lower().strip()
        v = infos[1].strip().strip('"')
        if k == "class device":
            name = v
        if k == "port_name":
            port_name = v
        if k == "port_state":
            port_state = v
        if k == "device path":
            if port_name not in list(hba_port_state_list_record_map.keys()):
                hba_port_state_list_record_map[port_name] = port_state

            if hba_port_state_list_record_map[port_name] != port_state:
                hba_port_state_list_record_map[port_name] = port_state
                send_hba_port_state_abnormal_alarm_to_mn(
                    name, port_name, port_state)

            port_name = None
            port_state = None
            name = None
    return list(metrics.values())


def has_hy_smi():
    return shell.run_without_log("which hy-smi") == 0


def has_ix_smi():
    return shell.run_without_log("which ixsmi") == 0


def has_nvidia_smi():
    return shell.run_without_log("which nvidia-smi") == 0


def has_rocm_smi():
    if bash_r("lsmod | grep -q amdgpu") != 0:
        if bash_r("modprobe amdgpu") != 0:
            return False
    return shell.run_without_log("which rocm-smi") == 0


def has_npu_smi():
    return gpu.get_npu_smi_path() is not None


def has_vastai_smi():
    return shell.run_without_log("which vasmi") == 0


def has_efsmi():
    return shell.run_without_log("which efsmi") == 0

def has_xpu_smi():
    return shell.run_without_log("which xpu-smi") == 0


def is_number(s):
    try:
        float(s)
        return True
    except (ValueError, TypeError):
        return False


def extract_number(text):
    match = re.search(r"[-+]?\d*\.?\d+", text)
    if match:
        return match.group(0)
    return None


class ProcessPhysicalMemoryUsageAlarm(object):
    def __init__(self, pid, process_name, mem_usage, **kwargs):
        self.pid = pid
        self.process_name = process_name
        self.memory_usage = mem_usage
        self.additionalProperties = kwargs

    def to_dict(self):
        result = {
            "hostUuid": ALARM_CONFIG.get(kvmagent.HOST_UUID),
            "pid": self.pid,
            "processName": self.process_name,
            "memoryUsage": self.memory_usage,
            "additionalProperties": self.additionalProperties
        }
        return result

    @thread.AsyncThread
    def send_alarm_to_mn(self):
        if ALARM_CONFIG is None:
            logger.warn("Cannot find ALARM_CONFIG")
            return
        url = ALARM_CONFIG.get(kvmagent.SEND_COMMAND_URL)
        if not url:
            logger.warn(
                "Cannot find SEND_COMMAND_URL, unable to transmit alarm info to management node")
            return

        http.json_dump_post(url, self.to_dict(), {
                            'commandpath': '/host/process/physicalMemory/usage/alarm'})


def report_self_abnormal_memory_usage_if_need(usage):
    global kvmagent_physical_memory_usage_alarm_time
    if kvmagent_physical_memory_usage_alarm_time and linux.get_current_timestamp() - kvmagent_physical_memory_usage_alarm_time <= 1800:
        return

    ProcessPhysicalMemoryUsageAlarm(os.getpid(), "zstack-kvmagent", int(usage)).send_alarm_to_mn()
    kvmagent_physical_memory_usage_alarm_time = linux.get_current_timestamp()


@lock.lock('dump_debug')
def dump_debug_info_if_need():
    global dump_stack_and_objects
    if dump_stack_and_objects:
        debug.track_memory_growth()
    dump_stack_and_objects = False


def collect_kvmagent_memory_statistics():
    metrics = {
        'kvmagent_used_physical_memory': GaugeMetricFamily('kvmagent_used_physical_memory', 'kvmagent used physical memory', None, ['pid'])
    }

    used_physical_memory = float(psutil.Process().memory_info().rss)
    metrics['kvmagent_used_physical_memory'].add_metric(
        [str(os.getpid())], used_physical_memory)

    if not kvmagent.kvmagent_physical_memory_usage_hardlimit or not kvmagent.kvmagent_physical_memory_usage_alarm_threshold:
        return metrics.values()

    if used_physical_memory <= min(kvmagent.kvmagent_physical_memory_usage_hardlimit, kvmagent.kvmagent_physical_memory_usage_alarm_threshold):
        return metrics.values()

    logger.warn("kvmagent used physical memory abnormal, used: %s" %
                used_physical_memory)
    report_self_abnormal_memory_usage_if_need(used_physical_memory)
    if used_physical_memory <= 4 * 1024**3:  # 4GB
        dump_debug_info_if_need()

    return list(metrics.values())


kvmagent.register_prometheus_collector(collect_host_network_statistics)
kvmagent.register_prometheus_collector(collect_host_capacity_statistics)
kvmagent.register_prometheus_collector(collect_vm_statistics)
kvmagent.register_prometheus_collector(collect_vm_pvpanic_enable_in_domain_xml)
kvmagent.register_prometheus_collector(collect_node_disk_wwid)
kvmagent.register_prometheus_collector(collect_host_conntrack_statistics)
kvmagent.register_prometheus_collector(
    collect_physical_network_interface_state)
kvmagent.register_prometheus_collector(collect_memory_overcommit_statistics)
kvmagent.register_prometheus_collector(collect_memory_optimization_statistics)
kvmagent.register_prometheus_collector(collect_hot_memory_statistics)

if misc.isMiniHost():
    kvmagent.register_prometheus_collector(collect_lvm_capacity_statistics)
    kvmagent.register_prometheus_collector(collect_mini_raid_state)
    kvmagent.register_prometheus_collector(collect_equipment_state)

if misc.isHyperConvergedHost():
    kvmagent.register_prometheus_collector(collect_ipmi_state)
elif is_support_bmc():
    kvmagent.register_prometheus_collector(collect_equipment_state_from_ipmi)

kvmagent.register_prometheus_collector(collect_raid_state)
kvmagent.register_prometheus_collector(collect_ssd_state)

# GPU metrics collector (using plugin system)
kvmagent.register_prometheus_collector(collect_gpu_metrics_via_plugin)
kvmagent.register_prometheus_collector(collect_dgpu_worker_metrics)
kvmagent.register_prometheus_collector(collect_hba_port_device_state)
kvmagent.register_prometheus_collector(collect_disk_stat)
kvmagent.register_prometheus_collector(collect_kvmagent_memory_statistics)


class SetServiceTypeOnHostNetworkInterfaceRsp(kvmagent.AgentResponse):
    def __init__(self):
        super(SetServiceTypeOnHostNetworkInterfaceRsp, self).__init__()


class PrometheusPlugin(kvmagent.KvmAgent):
    COLLECTD_PATH = "/prometheus/collectdexporter/start"
    SET_SERVICE_TYPE_ON_HOST_NETWORK_INTERFACE = "/host/setservicetype/networkinterface"
    VM_EVENT_ALARM_PATH = "/host/vm/event/alarm"

    @kvmagent.replyerror
    @in_bash
    def start_prometheus_exporter(self, req):
        @in_bash
        def start_collectd(cmd):
            conf_path = os.path.join(os.path.dirname(
                cmd.binaryPath), 'collectd.conf')
            ingore_block_device = "/:sd[c-e]/" if kvmagent.host_arch in [
                "mips64el", "aarch64", "loongarch64"] else "//"

            conf = '''Interval {{INTERVAL}}
# version {{VERSION}}
FQDNLookup false

LoadPlugin syslog
LoadPlugin aggregation
LoadPlugin cpu
LoadPlugin disk
LoadPlugin interface
LoadPlugin memory
LoadPlugin network
LoadPlugin virt

<Plugin aggregation>
    <Aggregation>
        #Host "unspecified"
        Plugin "cpu"
        #PluginInstance "unspecified"
        Type "cpu"
        #TypeInstance "unspecified"

        GroupBy "Host"
        GroupBy "TypeInstance"

        CalculateNum false
        CalculateSum false
        CalculateAverage true
        CalculateMinimum false
        CalculateMaximum false
        CalculateStddev false
    </Aggregation>
</Plugin>

<Plugin cpu>
  ReportByCpu true
  ReportByState true
  ValuesPercentage true
</Plugin>

<Plugin disk>
  Disk "/^sd[a-z]{1,2}$/"
  Disk "/^hd[a-z]{1,2}$/"
  Disk "/^vd[a-z]{1,2}$/"
  Disk "/^nvme[0-9][a-z][0-9]$/"
  IgnoreSelected false
</Plugin>

<Plugin "interface">
{% for i in INTERFACES -%}
  Interface "{{i}}"
{% endfor -%}
  IgnoreSelected false
</Plugin>

<Plugin memory>
    ValuesAbsolute true
    ValuesPercentage false
</Plugin>

<Plugin virt>
    Connection "qemu:///system"
    RefreshInterval {{INTERVAL}}
    HostnameFormat name
    PluginInstanceFormat name
    BlockDevice "/:hd[c-e]/"
    BlockDevice "{{IGNORE}}"
    IgnoreSelected true
    ExtraStats "vcpu memory"
</Plugin>

<Plugin network>
    Server "localhost" "25826"
</Plugin>

'''

            tmpt = Template(conf)
            conf = tmpt.render({
                'INTERVAL': cmd.interval,
                'INTERFACES': interfaces,
                'VERSION': cmd.version,
                'IGNORE': ingore_block_device
            })

            need_restart_collectd = False
            if os.path.exists(conf_path):
                with open(conf_path, 'r') as fd:
                    old_conf = fd.read()

                if old_conf != conf:
                    with open(conf_path, 'w') as fd:
                        fd.write(conf)
                    need_restart_collectd = True
            else:
                with open(conf_path, 'w') as fd:
                    fd.write(conf)
                need_restart_collectd = True

            mpidList = linux.find_process_list_by_command(
                'collectdmon', [conf_path])
            cpidList = linux.find_process_list_by_command(
                'collectd', [conf_path])
            logger.info("need_restart_collectd: %s, mpidList: %s, cpidList: %s" % (
                need_restart_collectd, mpidList, cpidList))

            if need_restart_collectd:
                for pid in mpidList:
                    if bash_r('kill -TERM %s' % pid) != 0:
                        logger.warn(
                            "Failed to terminate collectdmon process %s" % pid)
                for pid in cpidList:
                    if bash_r('kill -TERM %s' % pid) != 0:
                        logger.warn(
                            "Failed to terminate collectd process %s" % pid)
                # Give the process time to terminate completely
                time.sleep(1)
                if bash_r('collectdmon -- -C %s' % conf_path) != 0:
                    logger.warn("Failed to start collectdmon %s" % pid)
            elif mpidList and len(mpidList) > 1:
                for pid in mpidList[1:]:
                    if bash_r('kill -TERM %s' % pid) != 0:
                        logger.warn(
                            "Failed to terminate collectdmon process %s" % pid)
                for pid in cpidList:
                    if bash_r('kill -TERM %s' % pid) != 0:
                        logger.warn(
                            "Failed to terminate collectd process %s" % pid)
            elif len(mpidList) == 0:
                for pid in cpidList:
                    if bash_r('kill -TERM %s' % pid) != 0:
                        logger.warn(
                            "Failed to terminate collectd process %s" % pid)
                # Give the process time to terminate completely
                time.sleep(1)
                if bash_r('collectdmon -- -C %s' % conf_path) != 0:
                    logger.warn("Failed to start collectdmon %s" % pid)

        def run_in_systemd(binPath, args, log):
            def get_env_config(path):
                keywords = ["node_exporter", "process_exporter",
                            "zstack_service_exporter"]
                if any(keyword in path for keyword in keywords):
                    return "GOMAXPROCS=1"
                else:
                    return ""

            def get_systemd_name(path):
                exporter_names = [
                    "collectd_exporter",
                    "node_exporter",
                    "pushgateway",
                    "process_exporter",
                    "zstack_service_exporter",
                    "ipmi_exporter"
                ]
                for name in exporter_names:
                    if name in path:
                        return name
                return None

            def reload_and_restart_service(service_name):
                bash_errorout(
                    "systemctl daemon-reload && systemctl restart %s.service" % service_name)

            service_env_config = get_env_config(binPath)
            service_name = get_systemd_name(binPath)
            if not service_name:
                logger.warn(
                    "cannot get service name from binPath: %s" % binPath)
                return

            service_path = '/etc/systemd/system/%s.service' % service_name
            memory_limit_config = ""
            if service_name == "ipmi_exporter":
                memory_limit_config = "MemoryLimit=64M"
            elif service_name == "process_exporter":
                memory_limit_config = "MemoryLimit=1G"
            elif service_name == "zstack_service_exporter":
                memory_limit_config = "MemoryLimit=1G"

            service_conf = '''
[Unit]
Description=prometheus %s
After=network.target

[Service]
Environment="%s"
ExecStart=/bin/sh -c '%s %s > %s 2>&1'
ExecStop=/bin/sh -c 'pkill -TERM -f %s'

%s
Restart=always
RestartSec=30s
[Install]
WantedBy=multi-user.target
''' % (service_name, service_env_config, binPath, args, '/dev/null' if log.endswith('/pushgateway.log') else log, binPath, memory_limit_config)

            if not os.path.exists(service_path):
                linux.write_file(service_path, service_conf, True)
                os.chmod(service_path, 0o644)
                reload_and_restart_service(service_name)
                return

            if linux.read_file(service_path) != service_conf:
                linux.write_file(service_path, service_conf, True)
                logger.info("%s.service conf changed" % service_name)

            os.chmod(service_path, 0o644)
            # restart service regardless of conf changes, for ZSTAC-23539
            reload_and_restart_service(service_name)

        @lock.file_lock("/run/collectd-conf.lock", locker=lock.Flock())
        def start_collectd_exporter(cmd):
            start_collectd(cmd)
            start_exporter(cmd)

        @in_bash
        def start_exporter(cmd):
            EXPORTER_PATH = cmd.binaryPath
            LOG_FILE = os.path.join(os.path.dirname(
                EXPORTER_PATH), cmd.binaryPath + '.log')
            ARGUMENTS = cmd.startupArguments
            if not ARGUMENTS:
                ARGUMENTS = ""
            os.chmod(EXPORTER_PATH, 0o755)
            run_in_systemd(EXPORTER_PATH, ARGUMENTS, LOG_FILE)

        def start_custom_exporter(cmd, config_filename, config_option):
            EXPORTER_PATH = cmd.binaryPath
            if not os.path.exists(EXPORTER_PATH):
                logger.info("binaryPath %s not found." % EXPORTER_PATH)
                return

            LOG_FILE = os.path.join(os.path.dirname(
                EXPORTER_PATH), os.path.basename(cmd.binaryPath) + '.log')
            conf_path = os.path.join(os.path.dirname(
                EXPORTER_PATH), config_filename)

            try:
                with open(conf_path, 'w') as file:
                    file.write(cmd.configYaml)
                logger.info("config file %s writing completed." % conf_path)
            except Exception as e:
                logger.warn(
                    "an error occurred while writing to the file: %s" % e)
                return

            run_in_systemd(EXPORTER_PATH, "%s=%s" %
                           (config_option, conf_path), LOG_FILE)

        def check_if_mn_node_and_start_exporter(cmd, config_file, config_option):
            if linux.find_process_by_cmdline('appName=zstack'):
                logger.info(
                    "%s is already running on mn. skipping startup on compute node." % cmd.binaryPath)
                return
            start_custom_exporter(cmd, config_file, config_option)

        @in_bash
        def start_zs_exporter(cmd):
            check_if_mn_node_and_start_exporter(
                cmd, "zs_host_exporter_config.yaml", "-config.file")

        @in_bash
        def start_process_exporter(cmd):
            check_if_mn_node_and_start_exporter(
                cmd, "process_exporter_config.yaml", "-config.path")

        @in_bash
        def start_ipmi_exporter(cmd):
            bash_errorout(
                "modprobe ipmi_msghandler; modprobe ipmi_devintf; modprobe ipmi_poweroff; modprobe ipmi_si; modprobe ipmi_watchdog")
            EXPORTER_PATH = cmd.binaryPath
            LOG_FILE = os.path.join(os.path.dirname(
                EXPORTER_PATH), cmd.binaryPath + '.log')
            ARGUMENTS = cmd.startupArguments

            conf_path = os.path.join(
                os.path.dirname(EXPORTER_PATH), 'ipmi.yml')

            conf = '''
# Configuration file for ipmi_exporter
modules:
  default:
    collectors:
      - bmc
      - ipmi
      - dcmi
      - chassis
    exclude_sensor_ids:
      - 2
      - 29
      - 32'''

            if not os.path.exists(conf_path) or open(conf_path, 'r').read() != conf:
                with open(conf_path, 'w') as fd:
                    fd.write(conf)

            os.chmod(EXPORTER_PATH, 0o755)
            if shell.run("pgrep %s" % EXPORTER_PATH) == 0:
                bash_errorout("pkill -TERM -f %s" % EXPORTER_PATH)
            if os.path.exists("/etc/systemd/system/None.service"):
                os.remove("/etc/systemd/system/None.service")
            run_in_systemd(EXPORTER_PATH, ARGUMENTS, LOG_FILE)

        para = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = kvmagent.AgentResponse()

        eths = os.listdir("/sys/class/net")
        interfaces = []
        for eth in eths:
            if eth in ['lo', 'bonding_masters']:
                continue
            elif eth.startswith(('br_', 'vnic', 'docker', 'gre', 'erspan', 'outer', 'ud_')):
                continue
            elif not eth:
                continue
            else:
                interfaces.append(eth)

        for cmd in para.cmds:
            if "collectd_exporter" in cmd.binaryPath:
                start_collectd_exporter(cmd)
            elif "ipmi_exporter" in cmd.binaryPath:
                if is_virtual_machine():
                    logger.info(
                        "Current environment is a virtualized environment, skipping ipmi_exporter startup")
                    continue
                if not is_support_bmc():
                    logger.info("BMC capability probe failed, skipping ipmi_exporter startup")
                    continue
                start_ipmi_exporter(cmd)
            elif "process_exporter" in cmd.binaryPath:
                start_process_exporter(cmd)
            elif "zstack_service_exporter" in cmd.binaryPath:
                start_zs_exporter(cmd)
            else:
                start_exporter(cmd)

        return jsonobject.dumps(rsp)

    def install_colletor(self):
        class Collector(object):
            __collector_cache = {}

            @classmethod
            def __get_cache__(cls):
                # type: () -> list
                keys = list(cls.__collector_cache.keys())
                if keys is None or len(keys) == 0:
                    return None
                if (time.time() - keys[0]) < 9:
                    return cls.__collector_cache.get(keys[0])
                return None

            @classmethod
            def __store_cache__(cls, collectStartTime, ret):
                # type: (float, list) -> None
                cls.__collector_cache.clear()
                cls.__collector_cache.update({collectStartTime: ret})

            @classmethod
            def check(cls, v):
                if v is None:
                    return False

                try:
                    if isinstance(v, GaugeMetricFamily):
                        return Collector.check(v.samples)
                    if isinstance(v, Sample):
                        return Collector.check(v.value) and Collector.check(v.labels)

                    if isinstance(v, list) or isinstance(v, tuple):
                        for vl in v:
                            if Collector.check(vl) is False:
                                return False
                    elif isinstance(v, dict):
                        for vk in v.keys():
                            if Collector.check(v[vk]) is False:
                                return False
                except Exception as e:
                    logger.warn("got exception in check value %s: %s" % (str(v), e))
                    return True
                return True

            def collect(self):
                global latest_collect_result
                ret = []

                def get_result_run(f, fname):
                    # type: (typing.Callable, str) -> None
                    global collectResultLock
                    global latest_collect_result

                    r = f()
                    if not Collector.check(r):
                        logger.warn(
                            "result from collector %s contains illegal character None, details: \n%s" % (fname, r))
                        return
                    with collectResultLock:
                        latest_collect_result[fname] = r

                collectStartTime = time.time()
                cache = Collector.__get_cache__()
                if cache is not None:
                    return cache

                for c in kvmagent.metric_collectors:
                    name = "%s.%s" % (c.__module__, c.__name__)
                    if collector_dict.get(name) is not None and collector_dict.get(name).is_alive():
                        continue
                    collector_dict[name] = thread.ThreadFacade.run_in_thread(
                        get_result_run, (c, name,))

                for i in range(7):
                    for t in list(collector_dict.values()):
                        if t.is_alive():
                            time.sleep(0.5)
                            break

                for k in collector_dict.keys():
                    if collector_dict[k].is_alive():
                        logger.warn("It seems that the collector [%s] has not been completed yet,"
                                    " temporarily use the last calculation result." % k)

                for v in latest_collect_result.values():
                    ret.extend(v)
                Collector.__store_cache__(collectStartTime, ret)
                return ret

        REGISTRY.register(Collector())

    @thread.AsyncThread
    def start_async_data_collectors(self):
        while True:
            self.collect_domain_maximum_memory()
            time.sleep(300)

    def collect_domain_maximum_memory(self):
        o = bash_o('virsh domstats --list-running --balloon')
        if not o:
            return

        # Domain: '8e5c8fb20a8a4276b6c17267105e7710'
        #   balloon.current=1048576
        #   balloon.maximum=1048576
        #   balloon.swap_in=0
        #   balloon.swap_out=0
        #   balloon.major_fault=336
        #   balloon.minor_fault=3514274
        #   balloon.unused=793852
        #   balloon.available=1017068
        #   balloon.last-update=1690513108
        #   balloon.rss=411420
        #
        # Domain: '3f512fc8c3e5430bbfddb45db5485f11'
        #   balloon.current=1048576
        #   balloon.maximum=1048576
        #   balloon.swap_in=0
        #   balloon.swap_out=0
        #   balloon.major_fault=336
        #   balloon.minor_fault=3511963
        #   balloon.unused=793576
        #   balloon.available=1017068
        #   balloon.last-update=1690513112
        #   balloon.rss=412900

        # collect balloon.maximum and domain name
        with asyncDataCollectorLock:
            domain_max_memory.clear()
            for line in o.splitlines():
                if line.startswith("Domain:"):
                    domain = line.split("'")[1]
                elif line.startswith("  balloon.maximum="):
                    if domain is None:
                        logger.warn(
                            "can not get domain name, skip this domain")
                        continue

                    domain_max_memory[domain] = line.split("=")[1]
                    domain = None

    def init_global_config(self):
        global PAGE_SIZE
        output = bash_o("getconf PAGESIZE")
        if output == "" or output is None:
            PAGE_SIZE = 4096
        else:
            PAGE_SIZE = int(output)

    @kvmagent.replyerror
    def set_service_type_on_host_network_interface(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        rsp = SetServiceTypeOnHostNetworkInterfaceRsp()
        rsp.success = False

        dev_name = cmd.interfaceName
        if cmd.vlanId is not None and cmd.vlanId is not 0:
            dev_name = '%s.%s' % (cmd.interfaceName, cmd.vlanId)

        serviceType = [] if cmd.serviceType is None else cmd.serviceType
        register_service_type(dev_name, serviceType)
        rsp.success = True

        return jsonobject.dumps(rsp)

    @kvmagent.replyerror
    def handle_vm_event_alarm(self, req):
        """Generic handler for VM-internal events pushed by zwatch-vm-agent.
        Attaches hostUuid and forwards to management node."""
        import json as _json
        body = req[http.REQUEST_BODY]
        try:
            evt = _json.loads(body)
        except Exception:
            logger.warn("handle_vm_event_alarm: invalid JSON body")
            rsp = kvmagent.AgentResponse()
            rsp.success = False
            rsp.error = "invalid JSON"
            return jsonobject.dumps(rsp)

        vm_uuid = evt.get('vmUuid', '')
        event_type = evt.get('eventType', '')
        if not vm_uuid or not event_type:
            logger.warn("handle_vm_event_alarm: missing vmUuid or eventType")
            rsp = kvmagent.AgentResponse()
            rsp.success = False
            rsp.error = "missing vmUuid or eventType"
            return jsonobject.dumps(rsp)

        if ALARM_CONFIG is None:
            logger.warn("handle_vm_event_alarm: ALARM_CONFIG not ready")
            rsp = kvmagent.AgentResponse()
            rsp.success = False
            rsp.error = "agent not configured"
            return jsonobject.dumps(rsp)

        url = ALARM_CONFIG.get(kvmagent.SEND_COMMAND_URL)
        if not url:
            logger.warn("handle_vm_event_alarm: no SEND_COMMAND_URL")
            rsp = kvmagent.AgentResponse()
            rsp.success = False
            rsp.error = "no SEND_COMMAND_URL"
            return jsonobject.dumps(rsp)

        payload = {
            'hostUuid': ALARM_CONFIG.get(kvmagent.HOST_UUID),
            'vmUuid': vm_uuid,
            'eventType': event_type,
            'properties': evt.get('properties', {})
        }
        http.json_dump_post(url, payload, {'commandpath': '/host/vm/event/alarm'})

        rsp = kvmagent.AgentResponse()
        rsp.success = True
        return jsonobject.dumps(rsp)

    def start(self):
        http_server = kvmagent.get_http_server()
        http_server.register_async_uri(
            self.COLLECTD_PATH, self.start_prometheus_exporter)
        http_server.register_async_uri(self.SET_SERVICE_TYPE_ON_HOST_NETWORK_INTERFACE,
                                       self.set_service_type_on_host_network_interface)
        http_server.register_async_uri(self.VM_EVENT_ALARM_PATH,
                                       self.handle_vm_event_alarm)

        self.init_global_config()
        self.install_colletor()
        self.start_async_data_collectors()
        start_http_server(7069)

    def stop(self):
        pass

    def configure(self, config=None):
        if config is None:
            config = {}
        global ALARM_CONFIG
        ALARM_CONFIG = config
        debug.CONFIG = config
        debug.SEND_COMMAND_URL = kvmagent.SEND_COMMAND_URL
        debug.HOST_UUID = kvmagent.HOST_UUID
