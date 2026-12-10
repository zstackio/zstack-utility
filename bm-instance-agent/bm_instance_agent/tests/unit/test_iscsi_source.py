import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


def _check_source(output):
    source = Path(__file__).resolve().parents[2] / 'manager.py'
    method = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef)
        and node.name == '_has_iscsi_session_from_ip'
    )
    execute = lambda *args: (output, '')
    namespace = {'processutils': SimpleNamespace(execute=execute)}
    exec(
        compile(
            ast.Module(body=[method], type_ignores=[]), str(source), 'exec'
        ),
        namespace,
    )
    return namespace['_has_iscsi_session_from_ip']


def test_retired_ip_must_not_source_iscsi_session():
    sessions = (
        '0 0 10.99.0.5:50300 10.99.2.94:3260\n'
        '0 0 10.99.0.3:50301 10.99.5.95:3260\n'
    )
    assert _check_source(sessions)('10.99.0.3') is True
    assert _check_source(sessions)('10.99.0.4') is False


def test_failed_session_query_never_claims_ip_is_idle():
    source = Path(__file__).resolve().parents[2] / 'manager.py'
    method = next(
        node
        for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef)
        and node.name == '_has_iscsi_session_from_ip'
    )

    def fail(*args):
        raise RuntimeError('ss failed')

    namespace = {'processutils': SimpleNamespace(execute=fail)}
    exec(
        compile(
            ast.Module(body=[method], type_ignores=[]), str(source), 'exec'
        ),
        namespace,
    )
    with pytest.raises(RuntimeError, match='ss failed'):
        namespace['_has_iscsi_session_from_ip']('10.99.0.3')


def test_unrecognized_socket_output_never_claims_ip_is_idle():
    with pytest.raises(ValueError, match='cannot read'):
        _check_source('ESTAB 0 0 10.99.0.3:50301 10.99.5.95:3260')('10.99.0.3')


def test_missing_iscsi_session_never_claims_ip_is_idle():
    with pytest.raises(ValueError, match='no established iSCSI'):
        _check_source('')('10.99.0.3')
