import json
import shutil
import subprocess
import sys
import tempfile
from importlib import import_module
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / 'ansible'))
agent_pki = import_module('agent_pki')


@pytest.fixture
def authority(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_pki, 'DEFAULT_DIRECTORY', str(tmp_path))
    directory = tmp_path / 'signer'
    agent_pki.initialize_ca(directory)
    return directory


def enroll(authority, directory):
    with tempfile.TemporaryDirectory(dir=authority.parent) as temporary:
        stage = Path(temporary)
        shutil.copyfile(authority / 'ca.crt', stage / 'ca.crt')
        if agent_pki.install_host(directory, stage) == 'renew':
            agent_pki.issue(authority, 'host', stage)
            assert agent_pki.install_host(directory, stage) == 'valid'


@pytest.mark.parametrize('role', ['mn', 'host'])
@pytest.mark.parametrize('node_days, ca_days, renew', [
    (365, 365, False),
    (364, 365, True),
    (363, 364, False),
])
def test_node_renewal_boundary(
    authority, tmp_path, monkeypatch, role, node_days, ca_days, renew
):
    directory = authority if role == 'mn' else tmp_path / 'host'

    def prepare():
        if role == 'mn':
            agent_pki.enroll_mn(directory)
        else:
            enroll(authority, directory)

    prepare()
    key = directory / (role + '.key')
    cert = directory / (role + '.crt')
    old_key, old_cert = key.read_bytes(), cert.read_bytes()

    def days(path):
        return ca_days if Path(path).name == 'ca.crt' else node_days

    monkeypatch.setattr(agent_pki, 'remaining_days', days)
    agent_pki.validate(directory, role)
    prepare()
    agent_pki.validate(directory, role)
    assert (cert.read_bytes() != old_cert) == renew
    assert (key.read_bytes() != old_key) == (renew and role == 'host')


def test_enrollment_preserves_identity_without_address_or_revocation_files(
    authority, tmp_path
):
    host = tmp_path / 'host'
    enroll(authority, host)
    key, certificate = (
        (host / 'host.key').read_bytes(),
        (host / 'host.crt').read_bytes(),
    )
    assert not (host / 'ca.key').exists()
    assert not (host / 'revoked.json').exists()
    assert 'Subject Alternative Name' not in agent_pki.openssl(
        'x509', '-in', str(host / 'host.crt'), '-noout', '-text'
    )
    (host / 'ca.crt').unlink()
    enroll(authority, host)
    ca = (authority / 'ca.crt').read_bytes()
    assert (host / 'ca.crt').read_bytes() == ca
    assert not (host / 'host.csr').exists()
    assert not (host / 'node-id').exists()
    agent_pki.validate(host, 'host')
    assert (host / 'host.key').read_bytes() == key
    assert (host / 'host.crt').read_bytes() == certificate


def test_different_hosts_use_different_keys_and_roles_cannot_be_forged(
    authority, tmp_path
):
    first, second = tmp_path / 'first', tmp_path / 'second'
    enroll(authority, first)
    enroll(authority, second)
    assert (
        (first / 'host.key').read_bytes()
        != (second / 'host.key').read_bytes()
    )
    shutil.copy(second / 'host.key', second / 'mn.key')
    with pytest.raises(agent_pki.InvalidCertificate, match='role'):
        agent_pki.validate(second, 'mn', second / 'host.crt')
    assert not (second / 'ca.key').exists()


@pytest.mark.parametrize(
    'damage', [
        'missing_key', 'empty_key', 'bad_key', 'missing_certificate',
        'bad_certificate', 'mismatch'
    ]
)
def test_mn_preparation_recovers_damage_with_same_ca(
    authority, monkeypatch, damage
):
    monkeypatch.setattr(agent_pki, 'DEFAULT_DIRECTORY', str(authority))
    agent_pki.enroll_mn(authority)
    ca = (authority / 'ca.crt').read_bytes()
    old_key = (authority / 'mn.key').read_bytes()
    key, certificate = authority / 'mn.key', authority / 'mn.crt'
    if damage == 'missing_key':
        key.unlink()
    elif damage == 'empty_key':
        key.write_bytes(b'')
    elif damage == 'bad_key':
        key.write_bytes(b'broken key')
    elif damage == 'missing_certificate':
        certificate.unlink()
    elif damage == 'bad_certificate':
        certificate.write_bytes(b'broken certificate')
    else:
        agent_pki.openssl(
            'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048',
            '-out', str(key)
        )
        old_key = key.read_bytes()
    agent_pki.enroll_mn(authority)
    agent_pki.validate(authority, 'mn')
    assert (authority / 'ca.crt').read_bytes() == ca
    assert (key.read_bytes() == old_key) == (
        damage not in ('missing_key', 'empty_key', 'bad_key')
    )
    current = (key.read_bytes(), certificate.read_bytes())
    agent_pki.enroll_mn(authority)
    assert current == (key.read_bytes(), certificate.read_bytes())


def test_candidate_is_validated_before_installing_first_ca(
    authority, tmp_path
):
    host = tmp_path / 'host'
    stage = tmp_path / 'stage'
    stage.mkdir()
    shutil.copyfile(authority / 'ca.crt', stage / 'ca.crt')
    agent_pki.issue(authority, 'host', stage)
    (stage / 'host.crt').write_text('broken certificate')
    with pytest.raises(agent_pki.InvalidCertificate):
        agent_pki.install_host(host, stage)
    assert not (host / 'ca.crt').exists()
    assert not (host / 'host.crt').exists()
    assert not (host / 'host.key').exists()
    enroll(authority, host)
    before = (host / 'ca.crt').stat().st_mtime_ns
    assert agent_pki.install_host(host, stage) == 'valid'
    assert (host / 'ca.crt').stat().st_mtime_ns == before


def test_new_cluster_ca_replaces_host_pair_only_after_validation(
    authority, tmp_path
):
    host = tmp_path / 'host'
    enroll(authority, host)
    original = {p: p.read_bytes() for p in host.iterdir()}
    other = tmp_path / 'other-ca'
    agent_pki.initialize_ca(other)
    stage = tmp_path / 'stage'
    stage.mkdir()
    shutil.copyfile(other / 'ca.crt', stage / 'ca.crt')
    assert agent_pki.install_host(host, stage) == 'renew'
    assert {p: p.read_bytes() for p in host.iterdir()} == original
    agent_pki.issue(authority, 'host', stage)
    with pytest.raises(agent_pki.InvalidCertificate):
        agent_pki.install_host(host, stage)
    assert {p: p.read_bytes() for p in host.iterdir()} == original
    enroll(other, host)
    agent_pki.validate(host, 'host')
    assert (host / 'ca.crt').read_bytes() == (other / 'ca.crt').read_bytes()
    assert not (host / 'ca.key').exists()
    for name in ('host.key', 'host.crt'):
        assert (host / name).read_bytes() != original[host / name]


def test_stale_ca_file_does_not_replace_a_valid_pair(authority, tmp_path):
    host = tmp_path / 'host'
    enroll(authority, host)
    pair = [host / 'host.key', host / 'host.crt']
    before = [path.read_bytes() for path in pair]
    (host / 'ca.crt').write_text('stale')
    enroll(authority, host)
    assert [path.read_bytes() for path in pair] == before
    ca = (authority / 'ca.crt').read_bytes()
    assert (host / 'ca.crt').read_bytes() == ca


def test_remote_validation_checks_selected_certificate_without_installing(
    authority, tmp_path
):
    host = tmp_path / 'host'
    enroll(authority, host)
    command = [
        sys.executable, agent_pki.__file__, 'validate', '--directory',
        str(host)
    ]
    subprocess.check_call(command)
    candidate = tmp_path / 'candidate.crt'
    candidate.write_bytes((host / 'host.crt').read_bytes())
    (host / 'host.crt').write_text('broken')
    before = {
        name: ((host / name).read_bytes(), (host / name).stat().st_mtime_ns)
        for name in ('host.key', 'host.crt', 'ca.crt')
    }
    subprocess.check_call(command + ['--certificate', str(candidate)])
    assert subprocess.run(command, capture_output=True).returncode == 3
    candidate.write_text('invalid candidate')
    assert subprocess.run(
        command + ['--certificate', str(candidate)], capture_output=True
    ).returncode == 3
    assert {
        name: ((host / name).read_bytes(), (host / name).stat().st_mtime_ns)
        for name in before
    } == before
    (host / 'host.key').chmod(0o604)
    assert subprocess.run(
        command, capture_output=True
    ).returncode not in (0, 3)
    assert subprocess.run(
        command + ['--certificate', str(candidate)], capture_output=True
    ).returncode not in (0, 3)


@pytest.mark.parametrize(
    'damage', ['missing_key', 'empty_key', 'bad_key', 'missing_certificate',
               'bad_certificate', 'mismatch']
)
def test_invalid_host_pair_is_replaced_together(authority, tmp_path, damage):
    host = tmp_path / 'host'
    enroll(authority, host)
    key, cert = host / 'host.key', host / 'host.crt'
    old_key, old_cert = key.read_bytes(), cert.read_bytes()
    if damage == 'missing_key':
        key.unlink()
    elif damage == 'empty_key':
        key.write_bytes(b'')
    elif damage == 'bad_key':
        key.write_bytes(b'\xff\xfeinvalid key')
    elif damage == 'missing_certificate':
        cert.unlink()
    elif damage == 'bad_certificate':
        cert.write_text('broken')
    else:
        agent_pki.generate_key(key)
        other_key = key.read_bytes()
    enroll(authority, host)
    agent_pki.validate(host, 'host')
    assert key.read_bytes() != old_key
    if damage == 'mismatch':
        assert key.read_bytes() != other_key
    assert cert.read_bytes() != old_cert
    ca = (authority / 'ca.crt').read_bytes()
    assert (host / 'ca.crt').read_bytes() == ca


def test_python2_host_enrollment_and_key_recovery(authority, tmp_path):
    interpreter = shutil.which('python2.7')
    if interpreter is None:
        pytest.skip('Python 2.7 is not available')
    host, stage = tmp_path / 'host', tmp_path / 'stage'
    stage.mkdir()
    script = stage / 'agent_pki.py'
    script.write_text(Path(agent_pki.__file__).read_text().replace(
        'DEFAULT_DIRECTORY = "/etc/zstack/agent-pki"',
        'DEFAULT_DIRECTORY = ' + repr(str(tmp_path))
    ))

    def run(operation):
        return subprocess.check_output([
            interpreter, str(script), operation, '--directory', str(host),
            '--stage', str(stage)
        ]).decode().strip()

    for attempt in range(2):
        if attempt:
            (host / 'host.key').write_bytes(b'')
        shutil.copyfile(authority / 'ca.crt', stage / 'ca.crt')
        assert run('install-host') == 'renew'
        assert not (stage / 'host.key').exists()
        agent_pki.issue(authority, 'host', stage)
        assert run('install-host') == 'valid'
        run('validate')
        shutil.copyfile(authority / 'ca.crt', stage / 'ca.crt')
        assert run('install-host') == 'valid'


@pytest.mark.parametrize('role', ['mn', 'host'])
def test_permission_errors_do_not_regenerate_keys(
    authority, tmp_path, monkeypatch, role
):
    directory = authority if role == 'mn' else tmp_path / 'host'
    key = directory / (role + '.key')

    def prepare():
        if role == 'mn':
            agent_pki.enroll_mn(directory)
        else:
            enroll(authority, directory)

    prepare()
    before = key.read_bytes()
    original = agent_pki.read_optional

    def denied(path):
        if Path(path) == key:
            raise PermissionError('test denied')
        return original(path)

    monkeypatch.setattr(agent_pki, 'read_optional', denied)
    with pytest.raises(PermissionError):
        prepare()
    assert key.read_bytes() == before


def test_host_and_mn_profiles_keep_separate_directories(tmp_path):
    for role in ('mn', 'host'):
        agent_pki.profile(
            tmp_path / role, role, profile_directory=tmp_path
        )
    for role in ('mn', 'host'):
        profile = tmp_path / 'services' / (role + '.json')
        assert json.loads(profile.read_text()) == {
            'pki_dir': str(tmp_path / role)
        }
