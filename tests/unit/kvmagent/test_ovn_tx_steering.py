# -*- coding: utf-8 -*-
"""Unit tests for OVS-DPDK vhost-user tx-steering persistence and self-heal (ZCF-7368)."""
import ast
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import types
from unittest.mock import MagicMock

import pytest

from zstacklib.network.ovs.dpdk import OvsDpdkCtl as ModernOvsDpdkCtl
from zstacklib.network.ovs.exceptions import OvsError
from zstacklib.utils import ovs as ovs_utils


@pytest.fixture
def isolated_ovn():
    stub_names = [
        'zstacklib.utils.bash',
        'zstacklib.utils.log',
        'zstacklib.utils.iproute',
        'zstacklib.utils.linux',
        'zstacklib.utils.pci',
    ]
    sentinel = object()
    saved = {name: sys.modules.get(name, sentinel) for name in stub_names}

    bash_mod = types.ModuleType('zstacklib.utils.bash')
    bash_mod.in_bash = lambda fn: fn
    bash_mod.bash_r = lambda cmd: 0
    bash_mod.bash_ro = lambda cmd: (0, '')
    bash_mod.bash_roe = lambda cmd: (0, '', '')
    sys.modules['zstacklib.utils.bash'] = bash_mod

    log_mod = types.ModuleType('zstacklib.utils.log')
    log_mod.get_logger = lambda name: MagicMock()
    sys.modules['zstacklib.utils.log'] = log_mod

    sys.modules['zstacklib.utils.iproute'] = types.ModuleType('zstacklib.utils.iproute')
    sys.modules['zstacklib.utils.linux'] = types.ModuleType('zstacklib.utils.linux')

    pci_mod = types.ModuleType('zstacklib.utils.pci')
    pci_mod.DPDK_DEVBIND = '/usr/share/dpdk/usertools/dpdk-devbind.py'
    pci_mod.getAllDpdkNic = lambda: []
    sys.modules['zstacklib.utils.pci'] = pci_mod

    ovn_path = Path(__file__).resolve().parents[3] / 'zstacklib/zstacklib/utils/ovn.py'
    spec = importlib.util.spec_from_file_location('_isolated_zstacklib_ovn', str(ovn_path))
    ovn_mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(ovn_mod)
        yield ovn_mod, bash_mod
    finally:
        for name, old in saved.items():
            if old is sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def test_ovn_vsctl_add_vnic_sets_default_tx_steering_hash(isolated_ovn):
    ovn_mod, bash_mod = isolated_ovn
    commands = []
    bash_mod.bash_r = commands.append

    ovn_mod.VsCtl().addVnic('vnic1.0', 'nic-uuid-1', 'vm-uuid-1')

    assert len(commands) == 1
    assert '--may-exist add-port br-int vnic1.0' in commands[0]
    assert 'other_config:tx-steering=hash' in commands[0]


def test_ovn_vsctl_add_vnic_supports_thread_and_reinstall(isolated_ovn):
    ovn_mod, bash_mod = isolated_ovn
    commands = []
    bash_mod.bash_r = commands.append

    ovn_mod.VsCtl().addVnic(
        'vnic1.0', 'nic-uuid-1', 'vm-uuid-1', reinstall=True, txSteering='thread'
    )

    assert len(commands) == 1
    assert 'del-port br-int vnic1.0;' in commands[0]
    assert 'other_config:tx-steering=thread' in commands[0]


def test_ovn_vsctl_add_vnic_rejects_invalid_tx_steering(isolated_ovn):
    ovn_mod, bash_mod = isolated_ovn
    commands = []
    bash_mod.bash_r = commands.append

    with pytest.raises(ValueError, match='invalid tx-steering mode'):
        ovn_mod.VsCtl().addVnic(
            'vnic1.0', 'nic-uuid-1', 'vm-uuid-1', txSteering='roundrobin'
        )
    assert commands == []


def test_ovn_vsctl_ensure_vnic_tx_steering_self_heals_only_when_drifted(isolated_ovn):
    ovn_mod, bash_mod = isolated_ovn
    commands = []
    state = {'type': '"dpdkvhostuserclient"\n', 'tx_steering': '[]\n'}

    def fake_roe(cmd):
        if 'get Interface vnic1.0 type' in cmd:
            return 0, state['type'], ''
        if 'get Interface vnic1.0 other_config:tx-steering' in cmd:
            return 0, state['tx_steering'], ''
        raise AssertionError(f'unexpected command: {cmd}')

    bash_mod.bash_roe = fake_roe
    bash_mod.bash_r = commands.append

    ovn_mod.VsCtl().ensureVnicTxSteering('vnic1.0', txSteering='hash')
    assert len(commands) == 1
    assert 'set Interface vnic1.0 other_config:tx-steering=hash' in commands[0]

    commands.clear()
    state['tx_steering'] = '"hash"\n'
    ovn_mod.VsCtl().ensureVnicTxSteering('vnic1.0', txSteering='hash')
    assert commands == []

    state['type'] = '"system"\n'
    state['tx_steering'] = '[]\n'
    ovn_mod.VsCtl().ensureVnicTxSteering('vnic1.0', txSteering='hash')
    assert commands == []


def _load_ovn_plugin_methods(ovn_mod):
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/ovn.py'
    tree = ast.parse(path.read_text())
    wanted = {
        'ovn_add_port',
        'ovn_sync_ports',
        '_get_iface_id',
        '_get_explicit_tx_steering',
        '_get_tx_steering',
        '_get_mtu',
    }
    methods = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == 'OvnNetworkPlugin':
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name in wanted:
                    item.decorator_list = []
                    methods.append(item)
    cls_def = ast.ClassDef(
        name='IsolatedOvnNetworkPlugin', bases=[], keywords=[], body=methods, decorator_list=[]
    )
    module = ast.Module(body=[cls_def], type_ignores=[])
    vsctl = MagicMock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic1.0']

    def _to_ns(obj):
        if isinstance(obj, dict):
            return SimpleNamespace(**{k: _to_ns(v) for k, v in obj.items()})
        return obj

    scope = dict(
        ovn=SimpleNamespace(
            VsCtl=lambda: vsctl,
            TX_STEERING_HASH=ovn_mod.TX_STEERING_HASH,
            normalizeInterfaceId=ovn_mod.normalizeInterfaceId,
            normalizeTxSteering=ovn_mod.normalizeTxSteering,
            normalizeMtu=ovn_mod.normalizeMtu,
        ),
        logger=MagicMock(),
        http=SimpleNamespace(REQUEST_BODY='body'),
        jsonobject=SimpleNamespace(
            loads=lambda raw: _to_ns(json.loads(raw)),
            dumps=lambda obj: json.dumps(vars(obj)),
        ),
        OvnAddPortResponse=lambda: SimpleNamespace(success=True, error=''),
        OvnSyncPortResponse=lambda: SimpleNamespace(success=True, error=''),
        VSWITCH_TYPE_ZNS='ZNS',
    )
    exec(compile(ast.fix_missing_locations(module), str(path), 'exec'), scope)
    return scope['IsolatedOvnNetworkPlugin'](), vsctl


def test_ovn_plugin_add_and_sync_ports_propagate_tx_steering(isolated_ovn):
    ovn_mod, _ = isolated_ovn
    plugin, vsctl = _load_ovn_plugin_methods(ovn_mod)

    add_payload = json.dumps({
        'sync': False,
        'reInstall': False,
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'nicVmInstanceUuidMap': {'vnic1.0': 'vm-1', 'vnic1.1': 'vm-1'},
        'ifaceIdMap': {'vnic1.0': 'lsp-1'},
        'txSteeringMap': {'vnic1.1': 'thread'},
    })
    plugin.ovn_add_port({'body': add_payload})
    vsctl.addVnic.assert_any_call(
        'vnic1.0', 'nic-uuid-1', 'vm-1', False, ifaceId='lsp-1', txSteering='hash', mtu=None
    )
    vsctl.addVnic.assert_any_call(
        'vnic1.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, txSteering='thread', mtu=None
    )

    vsctl.reset_mock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic1.0']
    sync_payload = json.dumps({
        'vmUuid': 'vm-1',
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'ifaceIdMap': {},
        'txSteeringMap': {'vnic1.0': 'hash', 'vnic1.1': 'thread'},
    })
    plugin.ovn_sync_ports({'body': sync_payload})
    vsctl.ensureVnicTxSteering.assert_called_once_with('vnic1.0', txSteering='hash')
    vsctl.ensureVnicMtu.assert_not_called()
    vsctl.addVnic.assert_called_once_with(
        'vnic1.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, txSteering='thread', mtu=None
    )

    # Gray upgrade / omitted txSteeringMap: do not overwrite existing port, still default new port to hash
    vsctl.reset_mock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic1.0']
    legacy_sync_payload = json.dumps({
        'vmUuid': 'vm-1',
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'ifaceIdMap': {},
    })
    plugin.ovn_sync_ports({'body': legacy_sync_payload})
    vsctl.ensureVnicTxSteering.assert_not_called()
    vsctl.ensureVnicMtu.assert_not_called()
    vsctl.addVnic.assert_called_once_with(
        'vnic1.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, txSteering='hash', mtu=None
    )


def test_ovn_vsctl_add_vnic_sets_mtu_request(isolated_ovn):
    ovn_mod, bash_mod = isolated_ovn
    commands = []
    bash_mod.bash_r = commands.append

    ovn_mod.VsCtl().addVnic('vnic63.0', 'nic-uuid-1', 'vm-uuid-1', mtu=1300)
    assert len(commands) == 1
    assert '--may-exist add-port br-int vnic63.0' in commands[0]
    assert 'set Interface vnic63.0 mtu_request=1300' in commands[0]

    commands.clear()
    ovn_mod.VsCtl().addVnic('vnic63.0', 'nic-uuid-1', 'vm-uuid-1', reinstall=True, mtu='1400')
    assert len(commands) == 1
    assert 'del-port br-int vnic63.0;' in commands[0]
    assert 'set Interface vnic63.0 mtu_request=1400' in commands[0]

    commands.clear()
    ovn_mod.VsCtl().addVnic('vnic63.0', 'nic-uuid-1', 'vm-uuid-1', mtu=None)
    assert len(commands) == 1
    assert 'mtu_request=' not in commands[0]

    commands.clear()
    for bad_mtu in (0, -1, True, 'invalid'):
        with pytest.raises(ValueError, match='invalid mtu'):
            ovn_mod.VsCtl().addVnic('vnic63.0', 'nic-uuid-1', 'vm-uuid-1', mtu=bad_mtu)
    assert commands == []


def test_ovn_vsctl_ensure_vnic_mtu_self_heals_only_when_drifted(isolated_ovn):
    ovn_mod, bash_mod = isolated_ovn
    commands = []
    state = {'type': '"dpdkvhostuserclient"\n', 'mtu_request': '[]\n'}

    def fake_roe(cmd):
        if 'get Interface vnic63.0 type' in cmd:
            return 0, state['type'], ''
        if 'get Interface vnic63.0 mtu_request' in cmd:
            return 0, state['mtu_request'], ''
        raise AssertionError(f'unexpected command: {cmd}')

    bash_mod.bash_roe = fake_roe
    bash_mod.bash_r = commands.append

    ovn_mod.VsCtl().ensureVnicMtu('vnic63.0', mtu=1300)
    assert len(commands) == 1
    assert 'set Interface vnic63.0 mtu_request=1300' in commands[0]

    commands.clear()
    state['mtu_request'] = '1300\n'
    ovn_mod.VsCtl().ensureVnicMtu('vnic63.0', mtu=1300)
    assert commands == []

    state['type'] = '"system"\n'
    state['mtu_request'] = '[]\n'
    ovn_mod.VsCtl().ensureVnicMtu('vnic63.0', mtu=1300)
    assert commands == []


def test_ovn_plugin_add_and_sync_ports_propagate_mtu(isolated_ovn):
    ovn_mod, _ = isolated_ovn
    plugin, vsctl = _load_ovn_plugin_methods(ovn_mod)

    add_payload = json.dumps({
        'sync': False,
        'reInstall': False,
        'nicMap': {'vnic63.0': 'nic-uuid-1', 'vnic63.1': 'nic-uuid-2'},
        'nicVmInstanceUuidMap': {'vnic63.0': 'vm-1', 'vnic63.1': 'vm-1'},
        'mtuMap': {'vnic63.0': 1300},
    })
    plugin.ovn_add_port({'body': add_payload})
    vsctl.addVnic.assert_any_call(
        'vnic63.0', 'nic-uuid-1', 'vm-1', False, ifaceId=None, txSteering='hash', mtu=1300
    )
    vsctl.addVnic.assert_any_call(
        'vnic63.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, txSteering='hash', mtu=None
    )

    vsctl.reset_mock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic63.0']
    sync_payload = json.dumps({
        'vmUuid': 'vm-1',
        'nicMap': {'vnic63.0': 'nic-uuid-1', 'vnic63.1': 'nic-uuid-2'},
        'mtuMap': {'vnic63.0': 1300, 'vnic63.1': 1400},
    })
    plugin.ovn_sync_ports({'body': sync_payload})
    vsctl.ensureVnicMtu.assert_called_once_with('vnic63.0', mtu=1300)
    vsctl.addVnic.assert_called_once_with(
        'vnic63.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, txSteering='hash', mtu=1400
    )


def test_ovn_plugin_zns_skips_missing_iface_id_without_fallback(isolated_ovn):
    ovn_mod, _ = isolated_ovn
    plugin, vsctl = _load_ovn_plugin_methods(ovn_mod)

    # Batch ZNS addport: valid NIC is added with its ifaceId; NIC missing ifaceId is NOT added/overwritten
    add_payload = json.dumps({
        'vSwitchType': 'ZNS',
        'sync': False,
        'reInstall': False,
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'nicVmInstanceUuidMap': {'vnic1.0': 'vm-1', 'vnic1.1': 'vm-1'},
        'ifaceIdMap': {'vnic1.0': 'ca5ef459-1d6c-45b6-9a98-fd56e1b4398b'},
        'txSteeringMap': {'vnic1.0': 'hash', 'vnic1.1': 'hash'},
    })
    raw_rsp = plugin.ovn_add_port({'body': add_payload})
    rsp = json.loads(raw_rsp)
    assert rsp['success'] is False
    assert 'vnic1.1' in rsp['error']
    vsctl.addVnic.assert_called_once_with(
        'vnic1.0', 'nic-uuid-1', 'vm-1', False,
        ifaceId='ca5ef459-1d6c-45b6-9a98-fd56e1b4398b', txSteering='hash', mtu=None
    )

    # ZNS syncports: existing local port is preserved, missing new port without ifaceId is skipped
    vsctl.reset_mock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic1.0']
    sync_payload = json.dumps({
        'vSwitchType': 'ZNS',
        'vmUuid': 'vm-1',
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'ifaceIdMap': {'vnic1.0': 'ca5ef459-1d6c-45b6-9a98-fd56e1b4398b'},
        'txSteeringMap': {'vnic1.0': 'hash', 'vnic1.1': 'hash'},
    })
    raw_sync_rsp = plugin.ovn_sync_ports({'body': sync_payload})
    sync_rsp = json.loads(raw_sync_rsp)
    assert sync_rsp['success'] is False
    assert 'vnic1.1' in sync_rsp['error']
    vsctl.delVnic.assert_not_called()
    vsctl.addVnic.assert_not_called()
    vsctl.ensureVnicTxSteering.assert_called_once_with('vnic1.0', txSteering='hash')

    # Non-ZNS (OVN_DPDK) continues allowing missing ifaceId fallback
    vsctl.reset_mock()
    ovn_payload = json.dumps({
        'vSwitchType': 'OvnDpdk',
        'sync': False,
        'reInstall': False,
        'nicMap': {'vnic2.0': 'nic-uuid-3'},
        'nicVmInstanceUuidMap': {'vnic2.0': 'vm-2'},
        'ifaceIdMap': {},
    })
    ovn_rsp = json.loads(plugin.ovn_add_port({'body': ovn_payload}))
    assert ovn_rsp['success'] is True
    vsctl.addVnic.assert_called_once_with(
        'vnic2.0', 'nic-uuid-3', 'vm-2', False, ifaceId=None, txSteering='hash', mtu=None
    )


def test_ovs_and_dpdk_controllers_set_tx_steering_on_vhostuser_client():
    legacy_ctl = object.__new__(ovs_utils.OvsDpdkCtl)
    legacy_ctl.addPort = MagicMock()
    legacy_ctl.setIfaces = MagicMock()
    legacy_ctl.delPort = MagicMock()
    nic = SimpleNamespace(bridgeName='br-int', nicInternalName='vnic2.0')
    legacy_ctl.createDpdkVhostUserClient(nic, '/var/run/openvswitch/vnic2.0')
    legacy_ctl.addPort.assert_called_once_with(
        'br-int', 'vnic2.0', 'dpdkvhostuserclient',
        'vhost-server-path=/var/run/openvswitch/vnic2.0'
    )
    legacy_ctl.setIfaces.assert_called_once_with('vnic2.0', 'other_config:tx-steering=hash')
    legacy_ctl.delPort.assert_not_called()

    modern_ctl = object.__new__(ModernOvsDpdkCtl)
    modern_ctl.add_port = MagicMock()
    modern_ctl.set_interface = MagicMock()
    modern_ctl.del_port = MagicMock()
    modern_nic = SimpleNamespace(bridge_name='br-int', nic_internal_name='vnic3.0', tx_steering='thread')
    modern_ctl.create_dpdk_vhostuser_client(modern_nic, '/var/run/openvswitch/vnic3.0')
    modern_ctl.set_interface.assert_called_once_with('vnic3.0', 'other_config:tx-steering=thread')
    modern_ctl.del_port.assert_not_called()

    bad_nic = SimpleNamespace(bridge_name='br-int', nic_internal_name='vnic3.0', tx_steering='bad')
    with pytest.raises(OvsError):
        modern_ctl.create_dpdk_vhostuser_client(bad_nic, '/var/run/openvswitch/vnic3.0')


def test_ovs_and_dpdk_controllers_rollback_port_when_tx_steering_write_fails():
    legacy_ctl = object.__new__(ovs_utils.OvsDpdkCtl)
    legacy_ctl.addPort = MagicMock()
    legacy_ctl.setIfaces = MagicMock(side_effect=ovs_utils.OvsError('set failed'))
    legacy_ctl.delPort = MagicMock()
    nic = SimpleNamespace(bridgeName='br-int', nicInternalName='vnic4.0')
    with pytest.raises(ovs_utils.OvsError, match='set failed'):
        legacy_ctl.createDpdkVhostUserClient(nic, '/var/run/openvswitch/vnic4.0')
    legacy_ctl.delPort.assert_called_once_with('br-int', 'vnic4.0')

    modern_ctl = object.__new__(ModernOvsDpdkCtl)
    modern_ctl.add_port = MagicMock()
    modern_ctl.set_interface = MagicMock(side_effect=OvsError('set_interface failed'))
    modern_ctl.del_port = MagicMock()
    modern_nic = SimpleNamespace(bridge_name='br-int', nic_internal_name='vnic5.0', tx_steering='hash')
    with pytest.raises(OvsError, match='set_interface failed'):
        modern_ctl.create_dpdk_vhostuser_client(modern_nic, '/var/run/openvswitch/vnic5.0')
    modern_ctl.del_port.assert_called_once_with('br-int', 'vnic5.0')
