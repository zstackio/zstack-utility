import ast
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest


def _operator(groups, mappings):
    source = (
        Path(__file__).resolve().parents[3]
        / 'zstacklib/zstacklib/utils/thirdparty_ceph.py'
    )
    klass = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.ClassDef) and node.name == 'RbdDeviceOperator'
    )
    methods = [
        node
        for node in klass.body
        if isinstance(node, ast.FunctionDef)
        and node.name in ('revoke_client_ip', '_list_all')
    ]
    namespace = {}
    exec(
        compile(
            ast.Module(body=methods, type_ignores=[]), str(source), 'exec'
        ),
        namespace,
    )
    calls = []

    def update(body, group_id):
        calls.append(('update', body, group_id))
        next(group for group in groups if group.id == group_id).clients = body[
            'client_group'
        ]['clients']

    def delete_group(group_id):
        calls.append(('delete_group', group_id))
        groups[:] = [group for group in groups if group.id != group_id]

    def list_groups(**kwargs):
        filtered = [
            group
            for group in groups
            if 'block_volume_id' not in kwargs
            or kwargs['block_volume_id']
            in getattr(group, 'block_volume_ids', [11])
        ]
        return SimpleNamespace(
            client_groups=filtered[
                kwargs['offset'] : kwargs['offset'] + kwargs['limit']
            ]
        )

    operator = SimpleNamespace(
        client_group_api=SimpleNamespace(
            list_client_groups=list_groups,
            get_client_group=lambda group_id: SimpleNamespace(
                client_group=next(
                    group for group in groups if group.id == group_id
                )
            ),
            update_client_group=update,
        ),
        mapping_groups_api=SimpleNamespace(
            list_mapping_groups=lambda **kwargs: SimpleNamespace(
                mapping_groups=mappings[
                    kwargs['offset'] : kwargs['offset'] + kwargs['limit']
                ]
            )
        ),
        delete_mapping_group=lambda group_id: calls.append(
            ('delete_mapping', group_id)
        ),
        delete_client_group=delete_group,
        _retry_until=lambda check, *args: None,
        _normalize_install_path=lambda path: path.replace('ceph://', ''),
        get_volume_by_name=lambda name: SimpleNamespace(
            id=11, name='zstack-volume-uuid', volume_name=name
        ),
    )
    operator.revoke = MethodType(namespace['revoke_client_ip'], operator)
    operator._list_all = MethodType(namespace['_list_all'], operator)
    return operator, calls


def test_shared_group_keeps_primary_access_path():
    group = SimpleNamespace(
        id=7,
        clients=[
            SimpleNamespace(code='10.99.0.3'),
            SimpleNamespace(code='10.99.0.5'),
        ],
    )
    primary_client = group.clients[1]
    mapping = SimpleNamespace(id=9, access_path=SimpleNamespace(id=4))
    operator, calls = _operator([group], [mapping])
    operator.revoke('10.99.0.3', ['ceph://pool/volume-a'])
    assert calls == [
        ('update', {'client_group': {'clients': [primary_client]}}, 7)
    ]


def test_exclusive_group_removes_its_mapping_on_a_shared_access_path():
    group = SimpleNamespace(id=7, clients=[SimpleNamespace(code='10.99.0.3')])
    mapping = SimpleNamespace(id=9, access_path=SimpleNamespace(id=4))
    operator, calls = _operator([group], [mapping])
    operator.revoke('10.99.0.3', ['ceph://pool/volume-a'])
    assert calls == [('delete_mapping', 9), ('delete_group', 7)]


def test_retry_after_authorization_removed_does_not_delete_mappings():
    group = SimpleNamespace(id=7, clients=[SimpleNamespace(code='10.99.0.5')])
    mapping = SimpleNamespace(id=9, access_path=SimpleNamespace(id=4))
    operator, calls = _operator([group], [mapping])
    operator.revoke('10.99.0.3', ['ceph://pool/volume-a'])
    assert calls == []


def test_revoke_finds_client_after_first_page():
    groups = [
        SimpleNamespace(id=i, clients=[SimpleNamespace(code='other')])
        for i in range(100)
    ]
    groups.append(
        SimpleNamespace(
            id=101,
            clients=[
                SimpleNamespace(code='10.99.0.3'),
                SimpleNamespace(code='10.99.0.5'),
            ],
        )
    )
    operator, calls = _operator(groups, [])
    operator.revoke('10.99.0.3', ['ceph://pool/volume-a'])
    assert calls[0][0] == 'update'


def test_unrelated_volume_authorization_blocks_cleanup_without_changes():
    target = SimpleNamespace(id=7, clients=[SimpleNamespace(code='10.99.0.3')])
    unrelated = SimpleNamespace(
        id=8,
        block_volume_ids=[12],
        clients=[SimpleNamespace(code='10.99.0.3')],
    )
    operator, calls = _operator([target, unrelated], [])
    with pytest.raises(ValueError, match='group outside this instance'):
        operator.revoke('10.99.0.3', ['ceph://pool/volume-a'])
    assert calls == []
    assert target.clients[0].code == unrelated.clients[0].code == '10.99.0.3'


def test_fuzzy_volume_search_cannot_revoke_another_volume():
    group = SimpleNamespace(id=7, clients=[SimpleNamespace(code='10.99.0.3')])
    operator, calls = _operator([group], [])
    operator.get_volume_by_name = lambda name: SimpleNamespace(
        id=11, name='zstack-volume-uuid', volume_name='volume-a-copy'
    )
    with pytest.raises(ValueError, match='does not match volume-a'):
        operator.revoke('10.99.0.3', ['ceph://pool/volume-a'])
    assert calls == []
