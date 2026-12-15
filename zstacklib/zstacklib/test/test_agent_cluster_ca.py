import importlib.util
import json
import os
import pwd
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[3]


@pytest.fixture
def provisioning(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        'agent_mtls', ROOT / 'zstackctl/zstackctl/agent_mtls.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    directory = tmp_path / 'pki'
    source = tmp_path / 'source.py'
    source.write_text(
        (ROOT / 'zstacklib/ansible/agent_pki.py').read_text().replace(
            'DEFAULT_DIRECTORY = "/etc/zstack/agent-pki"',
            'DEFAULT_DIRECTORY = ' + repr(str(directory))
        )
    )
    monkeypatch.setattr(module, 'DEFAULT_DIRECTORY', directory, raising=False)
    monkeypatch.setattr(module, 'PROFILE', directory / 'services/mn.json')
    monkeypatch.setattr(module, 'SCRIPT', tmp_path / 'libexec/agent_pki.py')
    monkeypatch.setattr(module.os, 'geteuid', lambda: 0)
    account = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(module.pwd, 'getpwnam', lambda name: account)
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    return module, source, directory


def test_start_prepares_and_reuses_local_identity_from_database(
    provisioning, monkeypatch
):
    module, source, directory = provisioning
    ca = source.parent / 'ca'
    subprocess.check_call([
        'python3', str(source), 'init-ca', '--directory',
        str(ca)
    ])
    record = (ca / 'ca.key').read_bytes(), (ca / 'ca.crt').read_bytes()
    monkeypatch.setattr(module, 'cluster_ca', lambda portal, directory: record)
    module.prepare(source, directory, ('localhost', 3306, 'zstack', 'unused'))
    original = {
        name: (directory / name).read_bytes()
        for name in ['ca.key', 'ca.crt', 'mn.key', 'mn.crt']
    }
    module.SCRIPT.write_text('obsolete script')
    module.prepare(source, directory, ('localhost', 3306, 'zstack', 'unused'))
    assert {
        name: (directory / name).read_bytes()
        for name in original
    } == original
    assert module.SCRIPT.read_text() == source.read_text()
    assert (directory / 'mn-truststore.p12').is_file()
    assert not (directory / 'server.xml').exists()
    (directory / 'ca.key').write_bytes(b'')
    (directory / 'ca.key').chmod(0o644)
    (directory / 'ca.crt').write_bytes(record[1][:100])
    module.prepare(source, directory, ('localhost', 3306, 'zstack', 'unused'))
    assert {
        name: (directory / name).read_bytes()
        for name in original
    } == original
    assert (directory / 'ca.key').stat().st_mode & 0o777 == 0o600
    assert ((ca / 'ca.key').read_bytes(),
            (ca / 'ca.crt').read_bytes()) == record
    (directory / 'mn.key').write_bytes(b'')
    module.prepare(source, directory, ('localhost', 3306, 'zstack', 'unused'))
    assert (directory / 'mn.key').read_bytes() != original['mn.key']
    assert (directory / 'ca.crt').read_bytes() == original['ca.crt']


@pytest.mark.parametrize('existing_directories', [False, True])
def test_prepare_preserves_existing_directories_and_manages_new_ones(
    provisioning, monkeypatch, existing_directories
):
    module, source, default_directory = provisioning
    directory = source.parent / 'custom/pki'
    directories = [
        directory, directory.parent, module.PROFILE.parent, default_directory
    ]
    if existing_directories:
        for path in (directory, module.PROFILE.parent):
            path.mkdir(parents=True)
            path.chmod(0o710)
    unrelated = (
        directory if existing_directories else source.parent
    ) / 'unrelated'
    unrelated.mkdir(mode=0o700)
    (unrelated / 'private').write_text('keep')
    preserved = [source.parent, unrelated, unrelated / 'private'] + (
        directories[:-1] if existing_directories else []
    )
    before = {
        path: (path.stat().st_uid, path.stat().st_gid, path.stat().st_mode)
        for path in preserved
    }
    chowned = []
    original_chown = os.chown

    def chown(path, uid, gid):
        chowned.append(Path(path))
        original_chown(path, uid, gid)

    monkeypatch.setattr(module.os, 'chown', chown)
    ca = source.parent / 'ca'
    subprocess.check_call([
        'python3', str(source), 'init-ca', '--directory',
        str(ca)
    ])
    record = (ca / 'ca.key').read_bytes(), (ca / 'ca.crt').read_bytes()
    monkeypatch.setattr(module, 'cluster_ca', lambda portal, directory: record)
    previous_umask = os.umask(0o077)
    try:
        module.prepare(
            source, directory, ('localhost', 3306, 'zstack', 'unused')
        )
    finally:
        os.umask(previous_umask)
    assert {
        path: (path.stat().st_uid, path.stat().st_gid, path.stat().st_mode)
        for path in preserved
    } == before
    assert not set(preserved).intersection(chowned)
    assert default_directory in chowned
    assert default_directory.stat().st_mode & 0o777 == 0o750
    if not existing_directories:
        assert set(directories).issubset(chowned)
        assert all(
            path.stat().st_mode & 0o777 == 0o750 for path in directories
        )
    assert (directory / 'ca.key').stat().st_mode & 0o777 == 0o600
    assert (directory / 'mn.key').stat().st_mode & 0o777 == 0o600
    original = {
        name: (directory / name).read_bytes()
        for name in ('ca.key', 'ca.crt', 'mn.key', 'mn.crt')
    }
    chowned.clear()
    module.prepare(source, directory, ('localhost', 3306, 'zstack', 'unused'))
    assert not set(directories[:-1]).intersection(chowned)
    assert default_directory in chowned
    assert {
        name: (directory / name).read_bytes()
        for name in original
    } == original
    subprocess.check_call([
        'python3',
        str(module.SCRIPT), 'validate', '--role', 'mn', '--directory',
        str(directory)
    ])
    host = source.parent / 'host'
    host.mkdir(mode=0o700)
    subprocess.check_call([
        'python3', str(module.SCRIPT), 'issue-host', '--directory',
        str(directory), '--stage', str(host)
    ])
    assert sorted(path.name for path in host.iterdir()) == [
        'host.crt', 'host.key'
    ]
    subprocess.check_call([
        'openssl', 'verify', '-CAfile', str(directory / 'ca.crt'),
        str(host / 'host.crt')
    ])


def test_prepare_propagates_directory_permission_error(
    provisioning, monkeypatch
):
    module, source, directory = provisioning
    original_mkdir = Path.mkdir

    def mkdir(path, *args, **kwargs):
        if path == directory:
            raise PermissionError('test denied')
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', mkdir)
    with pytest.raises(PermissionError, match='test denied'):
        module.prepare(
            source, directory, ('localhost', 3306, 'zstack', 'unused')
        )
    assert not directory.exists()


def test_concurrent_ca_insert_reads_the_committed_winner(
    provisioning, monkeypatch
):
    module, source, directory = provisioning
    directory.mkdir()
    module.SCRIPT.parent.mkdir()
    module.SCRIPT.write_text(source.read_text())
    calls = []
    winner = b'original cluster key', b'original cluster certificate'

    def mysql(arguments, input, **kwargs):
        assert arguments[0] == 'mysql'
        assert input not in [arg.encode() for arg in arguments]
        calls.append(input)
        if input.startswith(b'INSERT'):
            return SimpleNamespace(
                returncode=1, stdout=b'',
                stderr=b'ERROR 1062 (23000): Duplicate entry'
            )
        row = b'' if len(calls) == 1 else b'\t'.join(
            value.hex().encode() for value in winner
        )
        return SimpleNamespace(returncode=0, stdout=row, stderr=b'')

    original_run = subprocess.run
    monkeypatch.setattr(
        module.subprocess, 'run',
        lambda arguments, **kwargs: mysql(arguments, **kwargs)
        if arguments[0] == 'mysql' else original_run(arguments, **kwargs)
    )
    assert module.cluster_ca(('localhost', 3306, 'zstack', 'secret'),
                             directory) == winner
    assert len(calls) == 3


@pytest.mark.parametrize('failure_on', ['read', 'insert'])
def test_database_errors_do_not_create_an_alternate_ca_or_expose_sql(
    provisioning, monkeypatch, failure_on
):
    module, source, directory = provisioning
    directory.mkdir()
    module.SCRIPT.parent.mkdir()
    module.SCRIPT.write_text(source.read_text())
    calls = []

    def mysql(arguments, input, **kwargs):
        calls.append(input)
        if failure_on == 'insert' and input.startswith(b'SELECT'):
            return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
        return SimpleNamespace(
            returncode=1, stdout=b'',
            stderr=b'ERROR 1142 (42000): secret SQL and key'
        )

    original_run = subprocess.run
    monkeypatch.setattr(
        module.subprocess, 'run',
        lambda arguments, **kwargs: mysql(arguments, **kwargs)
        if arguments[0] == 'mysql' else original_run(arguments, **kwargs)
    )
    with pytest.raises(ValueError) as error:
        module.cluster_ca(('localhost', 3306, 'zstack', 'secret'), directory)
    assert '1142' in str(error.value) and 'secret' not in str(error.value)
    assert len(calls) == (1 if failure_on == 'read' else 2)
    assert not (directory / 'ca.key').exists()


def test_existing_custom_directory_is_used_without_rewriting_xml(provisioning):
    module, source, directory = provisioning
    module.PROFILE.parent.mkdir(parents=True)
    module.PROFILE.write_text('{"pki_dir":"/custom/agent-pki"}')
    assert module.settings() == '/custom/agent-pki'
    assert module.settings('/explicit/pki') == '/explicit/pki'
    module.PROFILE.write_text('{broken profile')
    assert module.settings('/explicit/pki') == '/explicit/pki'
    with pytest.raises(json.JSONDecodeError):
        module.settings()
    module.PROFILE.unlink()
    assert module.settings() == str(module.DEFAULT_DIRECTORY)
