from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kvmagent.plugins import vm_plugin
from kvmagent.plugins.vms import vm_host_file_monitor


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    m = vm_host_file_monitor.VmHostFileMonitor()
    monkeypatch.setattr(vm_host_file_monitor, '_monitor', m)
    monkeypatch.setattr(vm_host_file_monitor.thread, 'AsyncThread', lambda f: f)
    monkeypatch.setattr(vm_host_file_monitor.http, 'json_dump_post', Mock(return_value='true'), raising=False)
    m.register_get_active_vms(lambda: [SimpleNamespace(uuid='vm')])
    m.add_monitor('vm', 'host', ['TpmState'], 'url')
    monkeypatch.setattr(m, '_resolve_path', lambda vm, kind: str(tmp_path / kind))
    (tmp_path / 'TpmState').write_bytes(b'A')
    m._check_once()
    (tmp_path / 'TpmState').write_bytes(b'B')
    return m


def test_inactive_skips_file_reads_but_keeps_registration(monitor, monkeypatch):
    read = Mock(return_value='changed')
    monkeypatch.setattr(vm_host_file_monitor, '_file_md5', read)
    monitor.register_get_active_vms(lambda: [])
    for _ in range(9):
        monitor._check_once()
    read.assert_not_called()
    assert 'vm' in monitor._entries
    monitor.register_get_active_vms(lambda: [SimpleNamespace(uuid='vm')])
    monitor._check_once()
    read.assert_called_once()
    monitor.register_get_active_vms(lambda: [])
    for _ in range(10):
        monitor._check_once()
    assert 'vm' not in monitor._entries


def test_only_advance_cache_after_commit(monitor):
    post = vm_host_file_monitor.http.json_dump_post
    post.side_effect = ['', 'false', 'true']
    for _ in range(4):
        monitor._check_once()
    assert post.call_count == 3


def test_late_reply_cannot_change_new_registration(monitor, tmp_path):
    post = vm_host_file_monitor.http.json_dump_post

    def restart(*args, **kwargs):
        monitor.add_monitor('vm', 'host', ['TpmState'], 'url')
        (tmp_path / 'TpmState').write_bytes(b'C')
        monitor._check_once()
        return 'true'

    post.side_effect = restart
    monitor._check_once()
    post.side_effect = None
    (tmp_path / 'TpmState').write_bytes(b'B')
    monitor._check_once()
    assert post.call_count == 2


@pytest.mark.parametrize('detail', ['SHUTDOWN', 'DESTROYED', 'CRASHED', 'FAILED', 'MIGRATED', 'SAVED', 'FROM_SNAPSHOT'])
def test_stop_reasons(monitor, monkeypatch, detail):
    plugin = vm_plugin.VmPlugin.__new__(vm_plugin.VmPlugin)
    plugin.config = {vm_plugin.kvmagent.HOST_UUID: 'host', vm_plugin.kvmagent.SEND_COMMAND_URL: 'url'}
    manager = vm_plugin.LibvirtEventManager
    monkeypatch.setattr(vm_plugin, 'http', vm_host_file_monitor.http)
    monkeypatch.setattr(vm_plugin, 'thread', vm_host_file_monitor.thread, raising=False)
    monkeypatch.setattr(manager, 'event_to_string', lambda e: e)
    dom = Mock()
    dom.name.return_value = 'vm'
    post = vm_host_file_monitor.http.json_dump_post
    plugin._vm_shutdown_event(None, dom, manager.EVENT_SHUTDOWN, 0, None)
    assert post.call_args[0][2]['commandpath'] == '/kvm/reportvmshutdown'
    post.reset_mock()
    plugin._vm_shutdown_event(None, dom, manager.EVENT_STOPPED,
                              getattr(vm_plugin.libvirt, 'VIR_DOMAIN_EVENT_STOPPED_' + detail), None)
    if detail in ('MIGRATED', 'SAVED', 'FROM_SNAPSHOT'):
        post.assert_not_called()
        return
    monitor._check_once()
    post.assert_called_once()
    _, cmd, headers = post.call_args[0]
    assert headers['commandpath'] == '/kvm/reporthostfilechanged'
    assert cmd.stopped and cmd.hostUuid == 'host' and cmd.vmUuid == 'vm'
    plugin._vm_start_event(None, dom, manager.EVENT_STARTED, 0, None)
    monitor._check_once()
    assert post.call_args[0][1].types == ['TpmState']


def test_stop_discards_queued_change_and_restart_cancels_pending_stop(monitor, monkeypatch):
    queued = []
    monkeypatch.setattr(vm_host_file_monitor.thread, 'AsyncThread', lambda f: lambda: queued.append(f))
    monitor._check_once()
    monitor.stop_vm('vm', 'host', 'url')
    assert len(queued) == 2
    queued.pop(0)()
    monitor.resume_vm('vm')
    queued.pop(0)()
    vm_host_file_monitor.http.json_dump_post.assert_not_called()


@pytest.mark.parametrize('platform_stop', [True, False])
def test_stop_waits_for_inflight_change_without_blocking_another_vm(monitor, monkeypatch, platform_stop):
    entry = monitor._entries['vm']
    post = vm_host_file_monitor.http.json_dump_post
    calls = []

    def wait(timeout):
        assert 0 < timeout <= 5
        monitor.add_monitor('other', 'host', ['NvRam'])
        calls.append('committed')
        return True

    def send(url, cmd, headers, **kwargs):
        if getattr(cmd, 'stopped', False):
            calls.append('final')
        else:
            assert not entry.report_done.is_set()
            calls.append('change')
            if platform_stop:
                monitor.stop_vm('vm')
            monitor.stop_vm('vm', 'host', 'url')
        return 'true'

    monkeypatch.setattr(entry.report_done, 'wait', wait)
    post.side_effect = send
    monitor._check_once()
    assert calls == (['change', 'committed'] if platform_stop else ['change', 'committed', 'final'])
    assert entry.report_done.is_set()


def test_unconfirmed_change_is_retried_and_stop_wait_is_bounded(monitor, monkeypatch):
    entry = monitor._entries['vm']
    post = vm_host_file_monitor.http.json_dump_post
    post.side_effect = IOError('connection lost')
    with pytest.raises(IOError):
        monitor._check_once()
    assert entry.report_done.is_set()
    post.side_effect = None
    monitor._check_once()
    assert post.call_count == 2

    wait = Mock(return_value=False)
    monkeypatch.setattr(entry.report_done, 'wait', wait)
    monitor.stop_vm('vm', 'host', 'url')
    wait.assert_called_once_with(5)
    assert post.call_args[0][1].stopped
