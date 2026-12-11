__author__ = 'Xingwei Yu'

import os
import re
import time
from zstacklib.utils.version import NumericVersion

import zstacklib.utils.jsonobject as jsonobject

from zstacklib.utils.bash import *

logger = log.get_logger(__name__)

ZBSADM_BIN_PATH = "/usr/local/bin/zbsadm"
ZBS_BIN_PATH = "/usr/bin/zbs"
ZBS_CLIENT_CONF_PATH = "/etc/zbs/client.conf"
ZBS_USER_NAME = "zbs"
STRIPE_VOLUME_COUNT = 64
STRIPE_VOLUME_UINT = "64KiB"
CLONAL_FLAG = 5
CBD_PREFIX = "cbd"
CBD_VOLUME_PATH = CBD_PREFIX + ":{}/{}/{}"
CBD_SNAPSHOT_PATH = CBD_VOLUME_PATH + "@{}"
CLUSTER_UUID_SUPPORTED_VERSION = "1.5.1"
VHOST_SOCKET_DIR = "/var/zbsvhost/sockets"
VHOST_VOLUME_SUFFIX = "_zbs_"
VHOST_CHECK_READY_RETRIES = 40
VHOST_CHECK_READY_INTERVAL_SECONDS = 0.5
VHOST_CHECK_READY_TIMEOUT_SECONDS = 20
VHOST_STATUS_TIMEOUT_SECONDS = 15
VHOST_STATUS_KILL_AFTER_SECONDS = 5


class ClientInfo(object):
    def __init__(self, ip, port):
        self.ip = ip
        self.port = port


def is_clonal_type(file_type):
    return file_type == CLONAL_FLAG


def parse_cbd_path(path):
    parts = path.split(":")[1].split("/")
    physical_pool = parts[0]
    logical_pool = parts[1]
    volume_part = parts[2]
    if "@" in volume_part:
        volume, snapshot = volume_part.split("@")
    else:
        volume = volume_part
        snapshot = None
    return physical_pool, logical_pool, volume, snapshot


"""
ZBS Storage UUID Output Behavior:
--------------------------------
< v1.5.1        : UUID output NOT SUPPORTED
v1.5.1 ~ v1.6.0 : UUID output enabled but returns status code 1 (ERROR)
> v1.6.0        : Fixed to return status code 0 (SUCCESS)
c.f. http://jira.zstack.io/browse/ZBS-327
"""


@in_bash
def get_cluster_uuid(cluster_version):
    if cluster_version and NumericVersion(cluster_version) < NumericVersion(CLUSTER_UUID_SUPPORTED_VERSION):
        return None

    _, o, _ = bash_roe("%s cluster ls --format json" % ZBSADM_BIN_PATH)
    r = jsonobject.loads(o)
    if r.error.code != 0:
        raise ValueError("failed to get cluster info, error[%s]" % r.error.message)

    return r.clusters[0].UUId


def get_version():
    return shell.call("%s --version | awk '{print $2}'" % ZBS_BIN_PATH).strip()


def deploy_client(ip, port, username, password):
    return shell.call("%s client deploy --host %s --port %s -u %s -p %s --silent" % (
        ZBSADM_BIN_PATH, ip, port, username, linux.shellquote(password)))


def get_vhost_target_status(ip, timeout=VHOST_STATUS_TIMEOUT_SECONDS):
    if not ip:
        raise ValueError("hostIp is required to query vhost status")

    o = shell.call("timeout -k %s %s %s vhost status --host %s --silent" % (
        VHOST_STATUS_KILL_AFTER_SECONDS, timeout, ZBSADM_BIN_PATH, linux.shellquote(ip)))
    r = jsonobject.loads(o)
    if r.success is not True or r.error is None or r.error.code != 0:
        raise ValueError("failed to query vhost status on host[%s], error[%s]" % (ip, jsonobject.dumps(r.error)))
    if not isinstance(r.vhosts, list):
        raise ValueError("invalid vhost status response on host[%s]: vhosts must be a list" % ip)

    for vhost in r.vhosts:
        if not vhost.ip or 'status' not in vhost.__dict__:
            raise ValueError("invalid vhost status record on host[%s]: ip and status are required" % ip)
        if vhost.ip == ip:
            return vhost.status
    return None


def is_vhost_target_running(ip, timeout=VHOST_STATUS_TIMEOUT_SECONDS):
    return get_vhost_target_status(ip, timeout) == "running"


def wait_vhost_target_ready(ip, retries=VHOST_CHECK_READY_RETRIES, interval=VHOST_CHECK_READY_INTERVAL_SECONDS):
    deadline = time.time() + VHOST_CHECK_READY_TIMEOUT_SECONDS
    for attempt in range(retries):
        remaining = deadline - time.time() - VHOST_STATUS_KILL_AFTER_SECONDS
        if remaining <= 0:
            return False
        if is_vhost_target_running(ip, min(VHOST_STATUS_TIMEOUT_SECONDS, remaining)):
            return True
        if attempt + 1 < retries:
            remaining = deadline - time.time() - VHOST_STATUS_KILL_AFTER_SECONDS
            if remaining <= 0:
                return False
            time.sleep(min(interval, remaining))
    return False


def _query_vhost(command):
    result = jsonobject.loads(shell.call(command))
    if result.success is not True or result.error is None or result.error.code != 0:
        raise ValueError("%s failed: %s" % (command, jsonobject.dumps(result.error)))
    return result


def check_exclusive_vhost_bdev(target_host, logical_pool, volume, bdev_name):
    """Return True if the requested mapping already exists on the target alone."""
    nodes = _query_vhost("%s vhost status --silent" % ZBSADM_BIN_PATH).vhosts
    hosts = [node.ip for node in nodes]
    if not all(hosts) or target_host not in hosts:
        raise ValueError("cannot determine Vhost nodes for target host[%s]" % target_host)
    volume_path = "%s/%s%s" % (logical_pool, volume, VHOST_VOLUME_SUFFIX)
    local_mapping = False
    other_hosts = set()
    for host in hosts:
        # The global list-bdev command silently omits unreachable nodes.
        result = _query_vhost("%s vhost list-bdev --host %s --silent" % (
            ZBSADM_BIN_PATH, linux.shellquote(host)))
        for bdev in result.bdevs:
            if bdev.host != host or not bdev.volume or not bdev.bdev_name:
                raise ValueError("invalid vhost list-bdev record on host[%s]" % host)
            if bdev.volume == volume_path and host != target_host:
                other_hosts.add(host)
            if host == target_host and bdev.bdev_name == bdev_name:
                if bdev.volume != volume_path:
                    raise Exception("Vhost bdev[%s] on host[%s] maps to volume[%s], expected[%s]" %
                                    (bdev_name, host, bdev.volume, volume_path))
                local_mapping = True
    if other_hosts:
        raise Exception("volume[%s/%s] has a Vhost bdev on host(s)[%s], target host[%s]" %
                        (logical_pool, volume, ", ".join(sorted(other_hosts)), target_host))
    return local_mapping


def create_vhost_bdev(ip, logical_pool, volume, bdev_name):
    return shell.call(
        "%s vhost create-bdev --host %s --volume %s/%s%s --name %s --silent" % (
            ZBSADM_BIN_PATH, ip, logical_pool, volume, VHOST_VOLUME_SUFFIX, bdev_name))


def delete_vhost_bdev(ip, bdev_name):
    return shell.call("%s vhost delete-bdev --host %s --name %s --silent" % (ZBSADM_BIN_PATH, ip, bdev_name))


def vhost_socket_path(bdev_name):
    return VHOST_SOCKET_DIR + "/" + bdev_name


def query_mds_status_info():
    return shell.call("%s status mds --format json" % ZBS_BIN_PATH)


def query_logical_pool_info():
    return shell.call("%s list logical-pool --format json" % ZBS_BIN_PATH)


def query_volume_info(logical_pool, volume):
    return shell.call("%s query file --path %s/%s --format json" % (ZBS_BIN_PATH, logical_pool, volume))


def query_volumes_in_logical_pool(logical_pool_name):
    return shell.call("%s list file --pool %s --format json" % (ZBS_BIN_PATH, logical_pool_name))


def query_children_volume(logical_pool, volume, snapshot, is_snapshot=False):
    if is_snapshot:
        return shell.call("%s children --snappath %s/%s@%s --user %s --format json" % (
            ZBS_BIN_PATH, logical_pool, volume, snapshot, ZBS_USER_NAME))
    else:
        return shell.call(
            "%s children --path %s/%s --user %s --format json" % (ZBS_BIN_PATH, logical_pool, volume, ZBS_USER_NAME))


def is_support_get_volume_clients():
    return shell.run("%s list client --help | grep -E '\--path'" % ZBS_BIN_PATH) == 0

def is_volume_exist(logical_pool, volume):
    o = query_volume_info(logical_pool, volume)
    ret = jsonobject.loads(o)
    if ret.error.code != 0:
        match = re.search(r"status code:\s*(\w+)", ret.error.message)
        if match and match.group(1) == "kFileNotExists":
            return False
        raise Exception('failed to query volume[%s/%s] info, error[%s]' % (logical_pool, volume, ret.error.message))
    return True
        

def get_volume_clients(logical_pool, volume):
    o = shell.call("%s list client --path %s/%s --format json" % (ZBS_BIN_PATH, logical_pool, volume))
    r = jsonobject.loads(o)
    if r.error.code != 0:
        raise Exception('failed to get volume[%s/%s] clients, error[%s]' % (logical_pool, volume, r.error.message))

    clients = []
    for ret in r.result:
        clients.append(ClientInfo(ret.ip, ret.port))

    return clients


def query_snapshot_info(logical_pool, volume):
    return shell.call("%s list snapshot --path %s/%s --format json" % (ZBS_BIN_PATH, logical_pool, volume))


def get_physical_pool_name(logical_pool):
    o = query_logical_pool_info()
    r = jsonobject.loads(o)
    if r.error.code != 0:
        raise Exception('failed to get logical pool[%s] info, error[%s]' % (logical_pool, r.error.message))

    physical_pool_name = ""
    for ret in r.result:
        for lp in ret.logicalPoolInfos:
            if logical_pool in lp.logicalPoolName:
                physical_pool_name = lp.physicalPoolName
                break

    if physical_pool_name is None:
        raise Exception('cannot found logical pool[%s], you must create it manually' % logical_pool)

    return physical_pool_name


def create_volume(logical_pool, volume, size, unit):
    return shell.call(
        "%s create file --path %s/%s --size %s%s --stripecount %d --stripeunit %s --user %s --format json" % (
            ZBS_BIN_PATH, logical_pool, volume, size, unit, STRIPE_VOLUME_COUNT, STRIPE_VOLUME_UINT, ZBS_USER_NAME))


@linux.retry(times=30, sleep_time=5)
def delete_volume_and_snapshots(logical_pool, volume):
    o = query_volume_info(logical_pool, volume)
    r = jsonobject.loads(o)
    if r.error.code != 0:
        return

    o = query_snapshot_info(logical_pool, volume)
    r = jsonobject.loads(o)
    if r.error.code != 0:
        return
    if r.result and r.result.hasattr('fileInfo'):
        delete_snapshots(logical_pool, volume, r.result.fileInfo)

    shell.call("%s delete file --path %s/%s" % (ZBS_BIN_PATH, logical_pool, volume))


def clone_volume(logical_pool, volume, snapshot, dst_volume):
    return shell.call("%s clone --snappath %s/%s@%s --dstpath %s/%s --user %s --format json" % (
        ZBS_BIN_PATH, logical_pool, volume, snapshot, logical_pool, dst_volume, ZBS_USER_NAME))


def expand_volume(logical_pool, volume, size, unit):
    return shell.call("%s update file --path %s/%s --size %s%s --user %s --format json" % (
        ZBS_BIN_PATH, logical_pool, volume, size, unit, ZBS_USER_NAME))


def flatten_volume(logical_pool, volume):
    return shell.call("%s flatten --path %s/%s --format json" % (ZBS_BIN_PATH, logical_pool, volume))


def create_snapshot(logical_pool, volume, snapshot):
    return shell.call("%s create snapshot --snappath %s/%s@%s --user %s --format json" % (
        ZBS_BIN_PATH, logical_pool, volume, snapshot, ZBS_USER_NAME))


def delete_snapshots(logical_pool, volume, file_infos):
    for file_info in file_infos:
        o = query_children_volume(logical_pool, volume, file_info.fileName, True)
        r = jsonobject.loads(o)
        if r.error.code != 0:
            raise Exception('failed to list children of [%s/%s@%s], error[%s]' % (
                logical_pool, volume, file_info.fileName, r.error.message))
        if r.result.hasattr('fileNames'):
            raise Exception('the snapshot[%s/%s@%s] is still in used' % (logical_pool, volume, file_info.fileName))

        is_protected = file_info.isProtected if file_info.hasattr('isProtected') else False
        if is_protected:
            o = unprotect_snapshot(logical_pool, volume, file_info.fileName)
            r = jsonobject.loads(o)
            if r.error.code != 0:
                raise Exception('failed to unprotect snapshot[%s/%s@%s], error[%s]' % (
                    logical_pool, volume, file_info.fileName, r.error.message))

        shell.call("%s delete snapshot --snappath %s/%s@%s --format json" % (
            ZBS_BIN_PATH, logical_pool, volume, file_info.fileName))


def protect_snapshot(logical_pool, volume, snapshot):
    return shell.call("%s protect --snappath %s/%s@%s" % (ZBS_BIN_PATH, logical_pool, volume, snapshot))


def unprotect_snapshot(logical_pool, volume, snapshot):
    return shell.call("%s unprotect --snappath %s/%s@%s --format json" % (ZBS_BIN_PATH, logical_pool, volume, snapshot))


def rollback_snapshot(logical_pool, volume, snapshot):
    return shell.call("%s rollback --snappath %s/%s@%s --format json" % (ZBS_BIN_PATH, logical_pool, volume, snapshot))


def cbd_to_nbd(desc, port, install_path):
    cmd = "qemu-nbd -D %s -f raw -p %d --fork %s_%s_:%s" % (
        desc, port, install_path, ZBS_USER_NAME, ZBS_CLIENT_CONF_PATH)
    logger.debug(cmd)
    os.system(cmd)


def copy(src_path, dst_path, is_snapshot=False):
    if is_snapshot:
        return shell.call("%s copy --snappath %s --dstpath %s --user %s --format json" % (
            ZBS_BIN_PATH, src_path, dst_path, ZBS_USER_NAME))
    return shell.call(
        "%s copy --path %s --dstpath %s --user %s --format json" % (ZBS_BIN_PATH, src_path, dst_path, ZBS_USER_NAME))
