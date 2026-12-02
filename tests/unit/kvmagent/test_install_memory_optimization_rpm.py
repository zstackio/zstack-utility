"""The ZRAM RPM installer's recovery record, and an upgrade retried after its RPM transaction failed."""
import errno
import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / 'kvmagent/scripts/install_memory_optimization_rpm.py'
BOOT_ID = '0f0e0d0c-0b0a-4908-8706-050403020100'


@pytest.fixture
def installer():
    spec = importlib.util.spec_from_file_location('install_memory_optimization_rpm_under_test', str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def root(tmp_path):
    (tmp_path / 'proc/sys/kernel/random').mkdir(parents=True)
    (tmp_path / 'proc/sys/kernel/random/boot_id').write_text(BOOT_ID + '\n')
    return tmp_path


def record(root):
    return root / 'var/lib/zstack-zram/rpm-upgrade-recovery.json'


def test_the_recovery_record_is_written_in_place(installer, root):
    data = installer._write_recovery(str(root), {'sha256': 'a' * 64}, {'pid': 1}, 'b' * 64)
    assert data['bootId'] == BOOT_ID
    assert json.loads(record(root).read_text()) == data
    assert [path.name for path in record(root).parent.iterdir()] == [record(root).name]


def test_a_failed_write_leaves_no_temporary_file_and_keeps_the_last_record(installer, root, monkeypatch):
    installer._write_recovery(str(root), {'sha256': 'a' * 64}, {'pid': 1}, 'b' * 64)
    before = record(root).read_text()

    def refuse(*args, **kwargs):
        raise ValueError('record not serializable')
    monkeypatch.setattr(installer.json, 'dump', refuse)
    with pytest.raises(ValueError):
        installer._write_recovery(str(root), {'sha256': 'c' * 64}, {'pid': 2}, 'd' * 64)
    assert record(root).read_text() == before
    assert [path.name for path in record(root).parent.iterdir()] == [record(root).name]


def test_the_recovery_record_reads_back_with_the_old_controller_identity(installer, root):
    controller = {'pid': 4242, 'startTime': '123456789', 'sha256': 'c' * 64}
    written = installer._write_recovery(str(root), {'sha256': 'a' * 64}, controller, 'b' * 64)
    assert installer._read_recovery(str(root), {'sha256': 'a' * 64}) == written
    assert written['previousController'] == controller
    with pytest.raises(installer.InstallError, match='UPGRADE_RECOVERY_TARGET_MISMATCH'):
        installer._read_recovery(str(root), {'sha256': 'd' * 64})


UNIT = ('[Service]\nKillMode=process\nRestart=no\n'
        'ExecStartPre=/usr/local/libexec/zstack/memory-optimization-bundle/bin/load-zram-module\n'
        'ExecStart=/usr/local/libexec/zram-efficiency --config /etc/zram-memory/config.json\n')
VERSIONS = {b'old controller': '1.0-1', b'new controller': '2.0-1', b'old ctl': '1.0-1', b'new ctl': '2.0-1'}


class Host(object):
    """A fake root with the old controller running, and systemd, rpm and the package manager it answers to."""

    def __init__(self, installer, root):
        self.installer, self.root = installer, root
        self.write('usr/lib/systemd/system/zram-memory.service', UNIT.encode())
        self.write('etc/zram-memory/config.json', b'{"managed": true, "mode": "reclaim"}\n')
        self.deliver(b'old controller', b'old ctl')
        self.installed, self.pid, self.next_pid, self.signals = '1.0-1', 0, 4242, []
        self.start()
        self.rpm = root / 'zstack-zram.rpm'
        self.rpm.write_bytes(b'rpm payload')
        self.inventory = root / 'inventory.json'
        binary = lambda data: {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        self.inventory.write_text(json.dumps({
            'schemaVersion': 3, 'trustModel': 'content-hash-pinned-not-signed',
            'package': dict(binary(b'rpm payload'), name='zstack-zram', architecture='x86_64',
                            version='2.0', release='1'),
            'kernelOrModuleIncluded': False, 'configNoreplace': True, 'scriptletsEmpty': True,
            'systemdUnitSha256': hashlib.sha256(UNIT.encode()).hexdigest(),
            'runtimeBinaries': {installer.EXECUTABLE_PATH: binary(b'new controller'),
                                '/usr/local/bin/zram-efficiencyctl': binary(b'new ctl')}}))

    def write(self, path, data):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def deliver(self, controller, ctl):
        self.write('usr/local/libexec/zram-efficiency', controller)
        self.write('usr/local/bin/zram-efficiencyctl', ctl)

    def start(self):
        self.pid, self.next_pid = self.next_pid, self.next_pid + 1
        self.write('proc/%d/stat' % self.pid, ('%d (zram-efficiency) S %s 777\n' % (self.pid, ' 0' * 18)).encode())
        self.write('proc/%d/exe' % self.pid, (self.root / 'usr/local/libexec/zram-efficiency').read_bytes())

    def digest(self, path):
        return hashlib.sha256((self.root / path.lstrip('/')).read_bytes()).hexdigest()

    def run(self, argv, stderr=None, universal_newlines=True):
        if argv[1:] == ['--version']:
            return json.dumps({'version': VERSIONS[open(argv[0], 'rb').read()]})
        if argv[:2] == ['systemctl', 'is-active']:
            if self.pid:
                return 'active'
            raise subprocess.CalledProcessError(3, argv, output='inactive')
        if argv[:2] == ['systemctl', 'show']:
            return ('FragmentPath=%s\nMainPID=%d\nDropInPaths=\nActiveState=%s\nKillMode=process\nRestart=no\n'
                    'ExecStop=\nExecStopPost=\n' % (self.installer.UNIT_PATH, self.pid,
                                                    'active' if self.pid else 'inactive'))
        if argv[:2] == ['systemctl', 'kill']:
            # The controller's own shutdown; its workers and the pool stay.
            self.signals.append(argv)
            shutil.rmtree(str(self.root / ('proc/%d' % self.pid)))
            self.pid = 0
            return ''
        if argv[:2] == ['systemctl', 'start']:
            self.started_with_recovery = record(self.root).exists()
            self.start()
            return ''
        if argv[:2] == ['rpm', '-q'] and argv[3] == '%{VERSION}-%{RELEASE}':
            return self.installed
        if argv[:2] == ['rpm', '-q']:
            return ''.join('%s\t%s\n' % (path, self.digest(path))
                           for path in (self.installer.UNIT_PATH, self.installer.EXECUTABLE_PATH))
        raise AssertionError('unexpected command %r' % argv)

    def install(self, transaction):
        return self.installer.install(str(self.root), str(self.inventory), str(self.rpm), runner=self.run,
                                      installer=lambda root, rpm: transaction())

    def upgrade(self):
        self.deliver(b'new controller', b'new ctl')
        self.installed = '2.0-1'


def test_a_failed_rpm_transaction_after_the_old_controller_exits_is_completed_by_the_next_install(installer, root):
    host = Host(installer, root)
    config = (root / 'etc/zram-memory/config.json').read_bytes()

    def fail():
        raise RuntimeError('RPM transaction failed')
    with pytest.raises(RuntimeError, match='RPM transaction failed'):
        host.install(fail)
    # The old controller has exited; what the retry needs is on disk.
    assert host.pid == 0 and len(host.signals) == 1
    assert json.loads(record(root).read_text())['previousController']['pid'] == 4242
    assert (root / 'etc/zram-memory/config.json').read_bytes() == config

    result = host.install(host.upgrade)
    assert result['status'] == 'UPGRADED_ACTIVE' and result['previousController']['pid'] == 4242
    # Only the controller ever got a signal, once; the new one is verified before the record goes.
    assert len(host.signals) == 1 and host.signals[0][2] == '--kill-who=main'
    assert host.pid == 4243 and host.started_with_recovery and not record(root).exists()
    assert (root / 'etc/zram-memory/config.json').read_bytes() == config


def test_an_interrupted_config_archive_does_not_block_the_retry(installer, root, monkeypatch):
    host = Host(installer, root)
    copy = installer.shutil.copy2

    def interrupted(source, target):
        with open(target, 'w') as stream:
            stream.write('{"man')
        raise OSError(errno.ENOSPC, 'No space left on device', target)
    monkeypatch.setattr(installer.shutil, 'copy2', interrupted)
    with pytest.raises(OSError):
        host.install(host.upgrade)
    archive = root / 'var/lib/zstack-zram/upgrade-config-archive'
    assert list(archive.iterdir()) == [] and host.signals == [] and host.pid == 4242

    monkeypatch.setattr(installer.shutil, 'copy2', copy)
    assert host.install(host.upgrade)['status'] == 'UPGRADED_ACTIVE'
    assert [path.read_bytes() for path in archive.iterdir()] == [b'{"managed": true, "mode": "reclaim"}\n']


def test_an_interrupted_config_restore_does_not_block_the_retry(installer, root, monkeypatch):
    host = Host(installer, root)
    config = (root / 'etc/zram-memory/config.json').read_bytes()
    copy = installer.shutil.copy2

    def interrupted(source, target):
        with open(target, 'w') as stream:
            stream.write('{"man')
        raise OSError(errno.ENOSPC, 'No space left on device', target)

    def fail():
        # The restore after the failed transaction runs out of space half way.
        monkeypatch.setattr(installer.shutil, 'copy2', interrupted)
        raise RuntimeError('RPM transaction failed')
    with pytest.raises(installer.InstallError, match='UPGRADE_ROLLBACK_INCOMPLETE'):
        host.install(fail)
    assert host.pid == 0 and record(root).exists()
    assert (root / 'etc/zram-memory/config.json').read_bytes() == config
    assert [path.name for path in (root / 'etc/zram-memory').iterdir()] == ['config.json']

    monkeypatch.setattr(installer.shutil, 'copy2', copy)
    result = host.install(host.upgrade)
    assert result['status'] == 'UPGRADED_ACTIVE' and result['previousController']['pid'] == 4242
    assert host.started_with_recovery and not record(root).exists()
    assert (root / 'etc/zram-memory/config.json').read_bytes() == config
