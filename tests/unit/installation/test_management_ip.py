import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize('failure', ['none', 'configure', 'get_configuration'])
def test_installer_checks_management_ip_after_cleanup(tmp_path, failure):
    source = (Path(__file__).resolve().parents[3] / 'installation/install.sh').read_text()
    step = source.split('\nsetup_install_param\n', 1)[1].split('\nconfigure_management_ip6\n', 1)[0]
    # Omit the process and data cleanup between stop_node and the end of the -D block.
    step = step[:step.index('  ZSTACK_PID=')] + step[step.index('\nfi\n'):]
    script = r'''
zstack-ctl() {
    case "$1" in
        stop_node) echo 'WARNING: management.server.ip not configured'; return 1 ;;
        configure) [[ "$2" == "management.server.ip=$MANAGEMENT_IP" && "$FAILURE" != configure ]] ;;
        get_configuration)
            [[ "$2" == management.server.ip && "$FAILURE" != get_configuration ]] && echo "$MANAGEMENT_IP" ;;
    esac
}
fail2() { echo "$*" >&2; exit 1; }
''' + step + '\necho next'
    log = tmp_path / 'install.log'
    result = subprocess.run(
        ['/bin/bash', '-c', script], text=True, capture_output=True,
        env=dict(PATH=str(tmp_path), NEED_DROP_DB='y', MANAGEMENT_IP='192.0.2.10',
                 ZSTACK_INSTALL_LOG=str(log), FAILURE=failure),
    )
    if failure == 'none':
        assert result.returncode == 0, result.stderr
        assert result.stdout == 'next\n'
    else:
        assert result.returncode == 1
        assert 'Failed to configure management.server.ip' in result.stderr
        assert result.stdout == ''
    assert 'WARNING: management.server.ip not configured' in log.read_text()
