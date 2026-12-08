import ast
from contextlib import nullcontext
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest


def _endpoint(
    tmp_path,
    cleanup_storage=True,
    fail_revoke=False,
    volumes=None,
):
    source = (
        Path(__file__).resolve().parents[3]
        / 'kvmagent/kvmagent/plugins/baremetal_v2_gateway_agent.py'
    )
    plugin = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.ClassDef)
        and node.name == 'BaremetalV2GatewayAgentPlugin'
    )
    methods = [
        node
        for node in plugin.body
        if isinstance(node, ast.FunctionDef)
        and node.name in ('retire_provision_ip', '_dnsmasq_lease_has_ip')
    ]
    next(
        method for method in methods if method.name == 'retire_provision_ip'
    ).decorator_list = []

    clients = [
        SimpleNamespace(provision_ip='10.99.0.3'),
        SimpleNamespace(provision_ip='10.99.0.4'),
    ]
    instance = SimpleNamespace(
        uuid='instance-a',
        provision_ip='10.99.0.5',
        extra_provision_nic_infos=clients,
    )
    command = SimpleNamespace(
        retiredIp='10.99.0.3', cleanupStorage=cleanup_storage
    )
    calls = []
    hosts = tmp_path / 'hosts'
    leases = tmp_path / 'leases'
    hosts.write_text('primary,10.99.0.5\nslave,10.99.0.3\nother,10.99.0.4\n')
    leases.write_text('1 slave 10.99.0.3 * *\n2 other 10.99.0.4 * *\n')

    class Storage:
        def __init__(self, *args):
            pass

        def revoke_client_ip(self, ip, paths):
            calls.append(('revoke', ip, paths))
            if fail_revoke:
                raise RuntimeError('XSKY unavailable')

    namespace = {
        'RbdDeviceOperator': Storage,
        'BmInstanceObj': SimpleNamespace(from_json=lambda req: instance),
        'VolumeObj': SimpleNamespace(
            from_json_list=lambda req: volumes
            if volumes is not None
            else [
                SimpleNamespace(
                    monIp='10.0.0.1',
                    token='token',
                    tpTimeout='30',
                    path='ceph://pool/volume-a',
                )
            ]
        ),
        'jsonobject': SimpleNamespace(
            loads=lambda body: command, dumps=lambda response: response
        ),
        'http': SimpleNamespace(REQUEST_BODY='body'),
        'kvmagent': SimpleNamespace(
            AgentResponse=lambda: SimpleNamespace(success=True)
        ),
        'lock': SimpleNamespace(NamedLock=lambda name: nullcontext()),
        'os': __import__('os'),
    }
    exec(
        compile(
            ast.Module(body=methods, type_ignores=[]), str(source), 'exec'
        ),
        namespace,
    )

    def remove_host(uuid, ip):
        calls.append(('host', uuid, ip))
        hosts.write_text('primary,10.99.0.5\nother,10.99.0.4\n')

    def remove_lease(ip):
        calls.append(('lease', ip))
        leases.write_text('2 other 10.99.0.4 * *\n')

    gateway = SimpleNamespace(
        DNSMASQ_HOSTS_PATH=str(hosts),
        DNSMASQ_LEASE_PATH=str(leases),
        _remove_dnsmasq_host=remove_host,
        _remove_dnsmasq_lease=remove_lease,
        _reload_dnsmasq=lambda: calls.append(('reload',)),
    )
    gateway._dnsmasq_lease_has_ip = MethodType(
        namespace['_dnsmasq_lease_has_ip'], gateway
    )
    gateway.retire = MethodType(namespace['retire_provision_ip'], gateway)
    return gateway, calls, hosts, leases


def test_storage_failure_leaves_all_dhcp_reservations(tmp_path):
    gateway, calls, hosts, leases = _endpoint(
        tmp_path, fail_revoke=True
    )
    with pytest.raises(RuntimeError, match='XSKY unavailable'):
        gateway.retire({'body': 'ignored'})
    assert calls == [('revoke', '10.99.0.3', {'ceph://pool/volume-a'})]
    assert '10.99.0.3' in hosts.read_text()
    assert '10.99.0.3' in leases.read_text()


def test_non_storage_gateway_only_clears_retired_dhcp_ip(tmp_path):
    gateway, calls, hosts, leases = _endpoint(
        tmp_path, cleanup_storage=False
    )
    assert gateway.retire({'body': 'ignored'}).success
    assert calls == [
        ('host', 'instance-a', '10.99.0.3'),
        ('lease', '10.99.0.3'),
        ('reload',),
    ]
    assert hosts.read_text() == 'primary,10.99.0.5\nother,10.99.0.4\n'
    assert leases.read_text() == '2 other 10.99.0.4 * *\n'


def test_recreated_retired_lease_fails_cleanup(tmp_path):
    gateway, calls, _, leases = _endpoint(
        tmp_path, cleanup_storage=False
    )

    def reload_dnsmasq():
        calls.append(('reload',))
        with leases.open('a') as f:
            f.write('3 slave 10.99.0.3 * *\n')

    gateway._reload_dnsmasq = reload_dnsmasq
    with pytest.raises(ValueError, match='retired IP remains in dnsmasq leases'):
        gateway.retire({'body': 'ignored'})


def test_storage_gateway_retires_all_instance_volumes_before_dhcp(tmp_path):
    volumes = [
        SimpleNamespace(
            monIp='10.0.0.1',
            token='token',
            tpTimeout='30',
            path='ceph://pool/volume-a',
        ),
        SimpleNamespace(
            monIp='10.0.0.1',
            token='token',
            tpTimeout='30',
            path='ceph://pool/volume-b',
        ),
    ]
    gateway, calls, _, _ = _endpoint(tmp_path, volumes=volumes)
    assert gateway.retire({'body': 'ignored'}).success
    assert calls == [
        (
            'revoke',
            '10.99.0.3',
            {'ceph://pool/volume-a', 'ceph://pool/volume-b'},
        ),
        ('host', 'instance-a', '10.99.0.3'),
        ('lease', '10.99.0.3'),
        ('reload',),
    ]


def test_xsky_root_with_rbd_data_only_revokes_root_authorization(tmp_path):
    volumes = [
        SimpleNamespace(
            monIp='10.0.0.1',
            token='token',
            tpTimeout='30',
            path='ceph://pool/root',
        ),
        SimpleNamespace(
            monIp=None,
            token=None,
            tpTimeout=None,
            path='ceph://pool/data',
        ),
    ]
    gateway, calls, hosts, leases = _endpoint(
        tmp_path, volumes=volumes
    )

    assert gateway.retire({'body': 'ignored'}).success
    assert calls == [
        ('revoke', '10.99.0.3', {'ceph://pool/root'}),
        ('host', 'instance-a', '10.99.0.3'),
        ('lease', '10.99.0.3'),
        ('reload',),
    ]
    assert '10.99.0.3' not in hosts.read_text()
    assert '10.99.0.3' not in leases.read_text()
