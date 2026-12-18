import importlib.util
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock, patch

import pytest

from zstacklib.utils import daemon


# The shared conftest mocks Daemon. Exercise the real stop/restart sequence here.
ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("kvm_under_test", ROOT / "kvmagent/kvmagent/kvmagent.py")
kvm = importlib.util.module_from_spec(spec)
with patch.object(daemon, "Daemon", run_path(str(ROOT / "zstacklib/zstacklib/utils/daemon.py"))["Daemon"]):
    spec.loader.exec_module(kvm)


@pytest.fixture
def agent(tmp_path, monkeypatch):
    pidfile = tmp_path / "kvmagent.pid"
    pidfile.write_text("42")
    agent = kvm.KvmDaemon(str(pidfile), "kvmagent")
    agent.start = Mock()
    process = Mock(pid=42)
    process.cmdline.return_value = ["python3", "-c", "from kvmagent import kdaemon; kdaemon.main()", "start"]
    process.status.side_effect = lambda: "zombie" if process.terminate.called else "running"
    process.threads.return_value = [Mock(id=42), Mock(id=43)]
    process.num_threads.return_value = 2
    psutil = Mock(STATUS_ZOMBIE="zombie", ZombieProcess=ChildProcessError, NoSuchProcess=ProcessLookupError)
    psutil.Process.return_value = process
    monkeypatch.setattr(kvm, "psutil", psutil)
    monkeypatch.setattr(kvm, "time", Mock())
    kvm.time.monotonic.side_effect = [0, 0.1, 30]
    return agent, process


@pytest.mark.parametrize("thread_ids", [(42, 43), (42,)])
def test_restart_waits_for_zombie_workers(agent, thread_ids):
    service, process = agent
    process.threads.return_value = [Mock(id=tid) for tid in thread_ids]

    def finish_exit(delay):
        service.start.assert_not_called()
        process.threads.return_value = [Mock(id=42)]
        process.num_threads.return_value = 1

    kvm.time.sleep.side_effect = finish_exit
    service.restart()

    process.terminate.assert_called_once_with()
    kvm.time.sleep.assert_called_once_with(0.1)
    process.kill.assert_not_called()
    service.start.assert_called_once_with()


def test_restart_times_out_if_zombie_workers_remain(agent):
    service, process = agent
    kvm.time.monotonic.side_effect = [0, 2, 3, 30]
    with pytest.raises(kvm.KvmError, match="Timed out after 30 seconds"):
        service.restart()
    process.kill.assert_called_once_with()
    service.start.assert_not_called()


def test_zombie_workers_before_stop_block_restart(agent):
    service, process = agent
    process.status.side_effect = None
    process.status.return_value = "zombie"
    with pytest.raises(kvm.KvmError, match="Cannot establish thread-group exit"):
        service.restart()
    process.terminate.assert_not_called()
    service.start.assert_not_called()


@pytest.mark.parametrize("threads", [[], [Mock(id=43)]])
def test_missing_zombie_leader_blocks_restart(agent, threads):
    service, process = agent
    process.threads.return_value = threads
    with pytest.raises(kvm.KvmError, match="Cannot establish thread-group exit"):
        service.restart()
    process.num_threads.assert_not_called()
    service.start.assert_not_called()
