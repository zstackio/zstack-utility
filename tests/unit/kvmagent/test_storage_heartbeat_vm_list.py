import ast
import json
from unittest.mock import Mock

import pytest

from kvmagent.plugins import ha_plugin
from tests.unit.zstacklib.real_linux import load_real_linux


VM = 'e4bdef313db54d0f9bc6bc85af6f5214'
OTHER_VM = '3dcb6217ea4849faabd310a78dcdfe34'


@pytest.fixture
def live_vms(tmp_path, monkeypatch):
    linux = load_real_linux()
    monkeypatch.setattr(ha_plugin, 'linux', linux)
    monkeypatch.setattr(ha_plugin, 'LIVE_LIBVIRT_XML_DIR', str(tmp_path))
    monkeypatch.setattr(linux, 'get_vm_pid', lambda vm: '42')
    monkeypatch.setattr(linux, 'process_exists', lambda pid: pid == '42')
    monkeypatch.setattr(ha_plugin, 'find_vm_uuid_list_by_virsh', Mock(side_effect=AssertionError))

    def write(vm, disks):
        xml = ('<domstatus state="paused" pid="42"><domain><memoryBacking><source type="memfd"/></memoryBacking>'
               '<devices>%s</devices></domain></domstatus>' % disks)
        (tmp_path / (vm + '.xml')).write_text(xml)

    return write


def test_utf8_live_xml_with_ascii_default(live_vms, tmp_path, monkeypatch):
    def ascii_open(path, mode, encoding=None):
        return open(path, mode, encoding=encoding or 'ascii')

    monkeypatch.setattr(ha_plugin.linux, 'open', ascii_open, raising=False)
    (tmp_path / (VM + '.xml')).write_text(
        '<domstatus><domain><description>\u4e91\u4e3b\u673a-\u7532</description><devices>'
        '<interface><source bridge="br_bond0"/></interface>'
        '<disk><source dev="/dev/healthy/root"/><boot order="1"/></disk>'
        '</devices></domain></domstatus>', encoding='utf-8')
    live_vms(OTHER_VM, '<disk><source dev="/dev/failed/root"/><boot order="1"/></disk>')

    assert ha_plugin.find_ps_running_vm('/dev/failed/') == [OTHER_VM]
    assert ha_plugin.find_ps_running_vm('/dev/healthy/') == [VM]
    monkeypatch.setattr(ha_plugin.AbstractHaFencer, '_ha_fencers', {})
    fencer = ha_plugin.PhysicalNicFencer(1, 3, 'ps', [])
    assert fencer._vm_may_use_faulted_nic_by_xml(VM, ['bond0'])
    assert not fencer._vm_may_use_faulted_nic_by_xml(VM, ['bond1'])


def test_heartbeat_tracks_only_the_boot_disk_after_memfd(live_vms):
    live_vms(VM, '<disk device="disk"><source protocol="cbd" name="physical/pool-a/root_zbs_:/etc/zbs/client.conf"/>'
                 '<boot order="2"/></disk>'
                 '<disk device="disk"><source type="unix" path="/var/zbsvhost/sockets/zbs-bdev-data"/></disk>'
                 '<disk device="cdrom"><source file="/iso/image.iso"/><boot order="1"/></disk>')
    assert ha_plugin.find_ps_running_vm('pool-a') == [VM]
    assert ha_plugin.find_ps_running_vm('pool-b') == []
    assert ha_plugin.find_ps_running_vm('cbd:physical/pool-a') == []
    assert ha_plugin.find_ps_running_vm('/var/zbsvhost/sockets/') == []
    assert ha_plugin.find_ps_running_vm('/iso') == []


@pytest.mark.parametrize('source,storage', [
    ('file="/mnt/nfs/root"', '/mnt/nfs'),
    ('file="/mnt/a&amp;b/root"', '/mnt/a&b'),
    ('dev="/dev/disk/by-id/root"', '/dev/disk/by-id/'),
    ('protocol="rbd" name="ceph-pool/root"', 'ceph-pool'),
    ('protocol="nbd" name="export/root"', 'export/root'),
    ('name="physical/logical/root"', 'logical'),
    ('type="unix" path="/var/run/bdc-cluster/volume-root"', '/var/run/bdc-cluster/'),
])
def test_boot_disk_source_identifies_its_storage(live_vms, source, storage):
    live_vms(VM, '<disk device="disk"><source %s/><boot order="1"/></disk>' % source)
    assert ha_plugin.find_ps_running_vm(storage) == [VM]


def test_heartbeat_and_cbd_fencing_use_the_supplied_pool_names(live_vms, monkeypatch):
    live_vms(VM, '<disk device="disk"><source protocol="cbd" name="physical/pool-a/root"/><boot order="1"/></disk>')
    live_vms(OTHER_VM, '<disk device="disk"><source protocol="rbd" name="pool-b/root"/><boot order="1"/></disk>')
    monkeypatch.setattr(ha_plugin.AbstractHaFencer, '_ha_fencers', {})
    monkeypatch.setattr(ha_plugin.thread, 'AsyncThread', lambda fn: fn)
    monkeypatch.setattr(ha_plugin.linux, 'kill_process', Mock())
    plugin = ha_plugin.HaPlugin()
    plugin.run_fencer = Mock(return_value=False)
    cmd = {'uuid': 'ps', 'interval': 1, 'maxAttempts': 3, 'fencers': [],
           'heartbeatPathByCoveringPaths': {'pool-a': 'cbd:physical/pool-a/heartbeat'}}
    response = json.loads(plugin.setup_cbd_self_fencer({'body': json.dumps(cmd)}))
    assert response['success'], response
    cbd = ha_plugin.AbstractHaFencer._ha_fencers['cbd']
    assert cbd.covering_paths == ['pool-a']
    cbd._heartbeat_io_check = Mock(return_value=True)
    cbd._fill_heartbeat_file = Mock(return_value=True)
    assert cbd.write_fencer_heartbeat()
    cbd._fill_heartbeat_file.assert_called_once_with([VM])
    assert cbd._kill_vm() == {VM: '42'}

    ceph = ha_plugin.CephHeartbeatController(1, 3, 'ceph', [])
    ceph.pool_name = 'pool-b'
    ioctx = Mock()
    ceph.update_heartbeat_timestamp(ioctx, 'heartbeat', 1)
    assert ast.literal_eval(ioctx.aio_write_full.call_args[0][1])['vm_uuids'] == OTHER_VM


@pytest.mark.parametrize('target', ['vda', 'sda', 'hda'])
def test_iso_install_uses_the_root_disk_target_without_a_hard_disk_boot_order(live_vms, target):
    live_vms(VM, '<disk device="cdrom"><source file="/iso/install.iso"/><target dev="hdc"/><boot order="1"/></disk>'
                 '<disk device="disk"><source file="/data/volume"/><target dev="vdb"/></disk>'
                 '<disk device="disk"><source file="/root/volume"/><target dev="%s"/></disk>' % target)
    assert ha_plugin.find_ps_running_vm('/root') == [VM]
    assert ha_plugin.find_ps_running_vm('/iso') == []
    assert ha_plugin.find_ps_running_vm('/data') == []


def test_explicit_boot_disk_takes_precedence_over_the_default_target(live_vms):
    live_vms(VM, '<disk device="disk"><source file="/data/volume"/><target dev="vda"/></disk>'
                 '<disk device="disk"><source file="/root/volume"/><target dev="vdb"/><boot order="1"/></disk>')
    assert ha_plugin.find_ps_running_vm('/root') == [VM]
    assert ha_plugin.find_ps_running_vm('/data') == []


def test_ambiguous_targets_cannot_select_a_vm_for_fencing(live_vms):
    live_vms(VM, '<disk device="disk"><source file="/ps1/volume"/><target dev="vda"/></disk>'
                 '<disk device="disk"><source file="/ps2/volume"/><target dev="sda"/></disk>')
    assert ha_plugin.find_ps_running_vm('/ps1') == []
    assert ha_plugin.find_ps_running_vm('/ps2') == []


def test_permissive_fencing_keeps_the_boot_iso_mount_in_use(live_vms, monkeypatch):
    live_vms(VM, '<disk device="disk"><source file="/root/volume"/><target dev="vda"/></disk>'
                 '<disk device="cdrom"><source file="/mnt/nfs/install.iso"/><boot order="1"/></disk>')
    controller = ha_plugin.FileSystemHeartbeatController(1, 3, 'ps', [])
    controller.mounted_by_zstack = True
    controller.mount_path = '/mnt/nfs'
    controller.strategy = 'Permissive'
    monkeypatch.setattr(ha_plugin, 'is_allow_fencer', lambda name, vm: False)
    monkeypatch.setattr(ha_plugin, 'mount_path_is_nfs', lambda path: True)
    umount = Mock()
    monkeypatch.setattr(ha_plugin, 'kill_and_umount', umount)

    killed, occupied = ha_plugin.get_runnning_vm_root_volume_on_ps(3, controller.strategy, controller.mount_path)
    controller.after_kill_vm(killed, occupied)
    assert killed == {}
    assert occupied == [VM]
    umount.assert_not_called()


def test_unrelated_or_stale_xml_cannot_select_a_vm_for_fencing(live_vms, monkeypatch):
    live_vms(VM, '<disk device="disk"><source file="/mnt/ps/root"/><boot order="1"/></disk>')
    live_vms(OTHER_VM, '<disk device="disk"><source file="/mnt/ps/data"/></disk>')
    live_vms('unmanaged', '<disk device="disk"><source file="/mnt/ps/root"/><boot order="1"/></disk>')
    monkeypatch.setattr(ha_plugin.linux, 'get_vm_pid', lambda vm: '43' if vm == VM else '42')
    assert ha_plugin.find_ps_running_vm('/mnt/ps') == []


def test_invalid_xml_does_not_hide_other_running_vms(live_vms, tmp_path):
    (tmp_path / (VM + '.xml')).write_text('<domstatus>/mnt/ps')
    live_vms(OTHER_VM, '<disk device="disk"><source file="/mnt/ps/root"/><boot order="1"/></disk>')
    assert ha_plugin.find_ps_running_vm('/mnt/ps') == [OTHER_VM]
