# -*- coding: utf-8 -*-
"""Unit tests for OVS-DPDK dpdkvhostuserclient port mtu_request propagation (ZCF-6990)."""
import ast
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import types
from unittest.mock import MagicMock

import pytest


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
    spec = importlib.util.spec_from_file_location('_isolated_zstacklib_ovn_mtu', str(ovn_path))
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


def _load_ovn_plugin_methods(ovn_mod):
    path = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/ovn.py'
    tree = ast.parse(path.read_text())
    wanted = {
        'ovn_add_port',
        'ovn_sync_ports',
        '_get_iface_id',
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
    vsctl.getVnicsByVmUuid.return_value = ['vnic63.0']

    def _to_ns(obj):
        if isinstance(obj, dict):
            return SimpleNamespace(**{k: _to_ns(v) for k, v in obj.items()})
        return obj

    scope = dict(
        ovn=SimpleNamespace(
            VsCtl=lambda: vsctl,
            normalizeInterfaceId=ovn_mod.normalizeInterfaceId,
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
        'vnic63.0', 'nic-uuid-1', 'vm-1', False, ifaceId=None, mtu=1300
    )
    vsctl.addVnic.assert_any_call(
        'vnic63.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, mtu=None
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
        'vnic63.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, mtu=1400
    )

    vsctl.reset_mock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic63.0']
    legacy_sync_payload = json.dumps({
        'vmUuid': 'vm-1',
        'nicMap': {'vnic63.0': 'nic-uuid-1', 'vnic63.1': 'nic-uuid-2'},
    })
    plugin.ovn_sync_ports({'body': legacy_sync_payload})
    vsctl.ensureVnicMtu.assert_not_called()
    vsctl.addVnic.assert_called_once_with(
        'vnic63.1', 'nic-uuid-2', 'vm-1', False, ifaceId=None, mtu=None
    )


def test_ovn_plugin_zns_skips_missing_iface_id_without_fallback(isolated_ovn):
    ovn_mod, _ = isolated_ovn
    plugin, vsctl = _load_ovn_plugin_methods(ovn_mod)

    add_payload = json.dumps({
        'vSwitchType': 'ZNS',
        'sync': False,
        'reInstall': False,
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'nicVmInstanceUuidMap': {'vnic1.0': 'vm-1', 'vnic1.1': 'vm-1'},
        'ifaceIdMap': {'vnic1.0': 'ca5ef459-1d6c-45b6-9a98-fd56e1b4398b'},
    })
    rsp = json.loads(plugin.ovn_add_port({'body': add_payload}))
    assert rsp['success'] is False
    assert 'vnic1.1' in rsp['error']
    vsctl.addVnic.assert_called_once_with(
        'vnic1.0', 'nic-uuid-1', 'vm-1', False,
        ifaceId='ca5ef459-1d6c-45b6-9a98-fd56e1b4398b', mtu=None
    )

    vsctl.reset_mock()
    vsctl.getVnicsByVmUuid.return_value = ['vnic1.0']
    sync_payload = json.dumps({
        'vSwitchType': 'ZNS',
        'vmUuid': 'vm-1',
        'nicMap': {'vnic1.0': 'nic-uuid-1', 'vnic1.1': 'nic-uuid-2'},
        'ifaceIdMap': {'vnic1.0': 'ca5ef459-1d6c-45b6-9a98-fd56e1b4398b'},
        'mtuMap': {'vnic1.0': 1400},
    })
    sync_rsp = json.loads(plugin.ovn_sync_ports({'body': sync_payload}))
    assert sync_rsp['success'] is False
    assert 'vnic1.1' in sync_rsp['error']
    vsctl.delVnic.assert_not_called()
    vsctl.addVnic.assert_not_called()
    vsctl.ensureVnicMtu.assert_called_once_with('vnic1.0', mtu=1400)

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
        'vnic2.0', 'nic-uuid-3', 'vm-2', False, ifaceId=None, mtu=None
    )
