# -*- coding: utf-8 -*-
from pathlib import Path
import re
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

VM_PLUGIN = Path(__file__).resolve().parents[3] / 'kvmagent/kvmagent/plugins/vm_plugin.py'
VM_UUID = '05607bedecba455383b15721cc145c44'
COPY_JOB = {'type': 2, 'cur': 31457280, 'end': 1073741824}


def _wait_until(callback, callback_data=None, timeout=60, interval=1, ignore_exception_in_callback=False):
    for _ in range(3):
        if callback(callback_data):
            return True
    return False


class TestBlockCopyFailureCleanup:
    class _ShellCmd(object):
        return_code = -15
        stderr = ''

        def __init__(self, cmd):
            self.cmd = cmd

        def __call__(self, is_exception=True):
            return ''

    @pytest.fixture
    def env(self, tmp_path):
        class TaskDaemon:
            def __init__(self, *args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        vm_plugin = SimpleNamespace(
            logger=MagicMock(), thread=SimpleNamespace(AsyncThread=lambda function: function),
            libvirt=SimpleNamespace(VIR_DOMAIN_BLOCK_JOB_TYPE_COPY=2),
            linux=SimpleNamespace(retry=lambda **kwargs: lambda function: function,
                                  wait_callback_success=_wait_until),
            plugin=SimpleNamespace(TaskDaemon=TaskDaemon), kvmagent=SimpleNamespace(KvmError=RuntimeError),
            shell=SimpleNamespace(ShellCmd=self._ShellCmd),
            check_install_path_by_qmp=MagicMock(return_value=False))
        domain = MagicMock()
        domain.blockJobInfo.return_value = {}
        vm = MagicMock(domain=domain)
        vm._get_target_disk_by_path.return_value = (MagicMock(), 'vdb')
        vm_plugin.get_vm_by_uuid = MagicMock(return_value=vm)
        # Load the method without starting the agent or importing its Python 2 dependencies.
        method = re.search(r'^    def _do_block_copy\(.*?(?=^    def )',
                           VM_PLUGIN.read_text(), re.MULTILINE | re.DOTALL)
        assert method is not None
        scope = vars(vm_plugin)
        exec(compile(dedent(method.group()), str(VM_PLUGIN), 'exec'), scope)
        task_spec = SimpleNamespace(bandwidth=16, newVolume=SimpleNamespace(installPath='/local/vdb.qcow2'))

        def copy():
            return scope['_do_block_copy'](None, VM_UUID, 'vdb', str(tmp_path / 'vdb.xml'), task_spec)

        return SimpleNamespace(domain=domain, copy=copy, vm_plugin=vm_plugin)

    def test_unfinished_copy_job_is_aborted_without_pivot(self, env):
        jobs = [COPY_JOB, COPY_JOB, {}]
        env.domain.blockJobInfo.side_effect = lambda disk, flags: jobs.pop(0) if jobs else {}

        success, error = env.copy()

        assert success is False
        env.domain.blockJobAbort.assert_called_once_with('vdb', 0)
        assert 'signal 15' in error

    def test_copy_job_left_after_abort_is_reported(self, env):
        env.domain.blockJobInfo.return_value = COPY_JOB

        success, error = env.copy()

        assert success is False
        assert 'signal 15' in error
        assert 'still exists after abort' in error

    def test_other_block_job_is_not_aborted(self, env):
        env.domain.blockJobInfo.return_value = {'type': 3, 'cur': 1, 'end': 2}

        success, _ = env.copy()

        assert success is False
        env.domain.blockJobAbort.assert_not_called()

    def test_pivoted_disk_is_treated_as_success(self, env):
        env.vm_plugin.check_install_path_by_qmp.return_value = True

        success, error = env.copy()

        assert success is True
        assert error is None
        env.domain.blockJobAbort.assert_not_called()

    def test_target_on_another_disk_does_not_confirm_pivot(self, env):
        vm = env.vm_plugin.get_vm_by_uuid.return_value
        vm._get_target_disk_by_path.return_value = (MagicMock(), 'vdc')
        env.vm_plugin.check_install_path_by_qmp.return_value = True

        success, error = env.copy()

        assert success is False
        assert 'signal 15' in error
        env.vm_plugin.check_install_path_by_qmp.assert_not_called()

    def test_failure_without_job_or_pivot_reports_return_code(self, env, monkeypatch):
        monkeypatch.setattr(self._ShellCmd, 'return_code', 1)

        success, error = env.copy()

        assert success is False
        assert 'return code 1' in error
        env.domain.blockJobAbort.assert_not_called()

    def test_abort_error_after_completed_pivot_is_success(self, env):
        env.domain.blockJobInfo.side_effect = [COPY_JOB, {}]
        env.domain.blockJobAbort.side_effect = RuntimeError('no active block job')
        env.vm_plugin.check_install_path_by_qmp.return_value = True
        assert env.copy() == (True, None)
        env.domain.blockJobAbort.assert_called_once_with('vdb', 0)

    def test_abort_error_without_pivot_preserves_failure(self, env):
        env.domain.blockJobInfo.side_effect = [COPY_JOB, {}]
        env.domain.blockJobAbort.side_effect = RuntimeError('abort failed')
        success, error = env.copy()
        assert success is False
        assert 'signal 15' in error and 'abort failed' in error

    def test_abort_error_with_copy_remaining_does_not_accept_target(self, env):
        env.domain.blockJobInfo.return_value = COPY_JOB
        env.domain.blockJobAbort.side_effect = RuntimeError('abort failed')
        env.vm_plugin.check_install_path_by_qmp.return_value = True
        success, error = env.copy()
        assert success is False
        assert 'abort failed' in error
        env.vm_plugin.check_install_path_by_qmp.assert_not_called()

    def test_abort_error_with_job_query_error_is_not_success(self, env):
        env.domain.blockJobInfo.side_effect = [COPY_JOB, RuntimeError('query unavailable')]
        env.domain.blockJobAbort.side_effect = RuntimeError('abort failed')
        success, error = env.copy()
        assert success is False
        assert 'signal 15' in error and 'abort failed' in error
        assert 'query unavailable' in error
        env.vm_plugin.check_install_path_by_qmp.assert_not_called()

    def test_abort_error_with_qmp_error_is_not_success(self, env):
        env.domain.blockJobInfo.side_effect = [COPY_JOB, {}]
        env.domain.blockJobAbort.side_effect = RuntimeError('abort failed')
        env.vm_plugin.check_install_path_by_qmp.side_effect = RuntimeError('QMP unavailable')
        success, error = env.copy()
        assert success is False
        assert 'signal 15' in error and 'abort failed' in error

    def test_existing_non_copy_job_with_target_keeps_source_success(self, env):
        env.domain.blockJobInfo.return_value = {'type': 3, 'cur': 1, 'end': 2}
        env.vm_plugin.check_install_path_by_qmp.return_value = True
        assert env.copy() == (True, None)
        env.domain.blockJobAbort.assert_not_called()

    def test_abort_error_without_target_in_xml_is_not_success(self, env):
        env.domain.blockJobInfo.side_effect = [COPY_JOB, {}]
        env.domain.blockJobAbort.side_effect = RuntimeError('abort failed')
        env.vm_plugin.get_vm_by_uuid.return_value._get_target_disk_by_path.return_value = (None, None)
        env.vm_plugin.check_install_path_by_qmp.return_value = True

        success, error = env.copy()

        assert success is False
        assert 'signal 15' in error and 'abort failed' in error
        env.vm_plugin.check_install_path_by_qmp.assert_not_called()
