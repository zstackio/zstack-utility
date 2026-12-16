import json
import os
import re
import textwrap
import types
try:
    from unittest.mock import MagicMock
except ImportError:
    from mock import MagicMock


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../..'))
NETWORK_PLUGIN_PATH = os.path.join(ROOT, 'kvmagent/kvmagent/plugins/network_plugin.py')


class SimpleNamespace(object):
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _extract_method(path, name):
    with open(path, 'r') as f:
        source = f.read()
    pattern = r'^    def %s\(.*?(?=^    (?:def |@)|\Z)' % name
    match = re.search(pattern, source, re.MULTILINE | re.DOTALL)
    assert match, 'missing method %s in %s' % (name, path)
    return textwrap.dedent(match.group(0))


def _load_update_bonding(shell_mock, read_map):
    class UpdateBondingResponse(object):
        def __init__(self):
            self.success = True
            self.error = None

    def _loads(raw):
        data = json.loads(raw)
        return SimpleNamespace(
            bondName=data['bondName'],
            mode=data.get('mode'),
            xmitHashPolicy=data.get('xmitHashPolicy'),
            oldSlaves=[SimpleNamespace(**s) for s in data.get('oldSlaves', [])],
            slaves=[SimpleNamespace(**s) for s in data.get('slaves', [])],
        )

    ns = {
        'http': SimpleNamespace(REQUEST_BODY='body'),
        'jsonobject': SimpleNamespace(
            loads=_loads,
            dumps=lambda rsp: json.dumps({'success': rsp.success, 'error': rsp.error}),
        ),
        'UpdateBondingResponse': UpdateBondingResponse,
        'linux': SimpleNamespace(read_file=lambda path: read_map[path]),
        'shell': shell_mock,
        'logger': MagicMock(),
        'traceback': SimpleNamespace(format_exc=lambda: 'trace'),
    }
    exec(_extract_method(NETWORK_PLUGIN_PATH, 'update_bonding'), ns)
    plugin = SimpleNamespace(_has_vlan_or_bridge=lambda iface: False)
    return types.MethodType(ns['update_bonding'], plugin)


def test_update_bonding_uses_xmit_hash_policy_cli_flag():
    shell_mock = SimpleNamespace(call=MagicMock())
    update_bonding = _load_update_bonding(
        shell_mock,
        {
            '/sys/class/net/bond0/bonding/mode': '802.3ad 4',
            '/sys/class/net/bond0/bonding/xmit_hash_policy': 'layer2+3 2',
        },
    )
    req = {
        'body': json.dumps({
            'bondName': 'bond0',
            'mode': '802.3ad',
            'xmitHashPolicy': 'layer3+4',
            'oldSlaves': [{'interfaceName': 'eth0'}, {'interfaceName': 'eth1'}],
            'slaves': [{'interfaceName': 'eth0'}, {'interfaceName': 'eth1'}],
        })
    }

    rsp = json.loads(update_bonding(req))
    assert rsp['success'] is True
    shell_mock.call.assert_called_once_with(
        '/usr/local/bin/zs-bond -u bond0 mode 802.3ad xmit_hash_policy layer3+4'
    )


def test_update_bonding_without_xmit_hash_policy_omits_flag():
    shell_mock = SimpleNamespace(call=MagicMock())
    update_bonding = _load_update_bonding(
        shell_mock,
        {
            '/sys/class/net/bond0/bonding/mode': 'active-backup 1',
            '/sys/class/net/bond0/bonding/xmit_hash_policy': 'layer2 0',
        },
    )
    req = {
        'body': json.dumps({
            'bondName': 'bond0',
            'mode': '802.3ad',
            'xmitHashPolicy': None,
            'oldSlaves': [{'interfaceName': 'eth0'}],
            'slaves': [{'interfaceName': 'eth0'}],
        })
    }

    rsp = json.loads(update_bonding(req))
    assert rsp['success'] is True
    shell_mock.call.assert_called_once_with('/usr/local/bin/zs-bond -u bond0 mode 802.3ad')
