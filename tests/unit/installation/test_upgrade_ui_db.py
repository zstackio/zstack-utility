import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize('scenario', ['greatdb', 'force', 'mariadb', 'keep', 'dry_run_error', 'upgrade_error'])
def test_ui_upgrade_passes_root_password_only_to_greatdb_migration(tmp_path, scenario):
    source = (Path(__file__).resolve().parents[3] / 'installation/install.sh').read_text()
    upgrade = source[source.index('uz_upgrade_zstack_ui_db(){'):source.index('iz_unzip_tomcat(){')]
    script = r'''
traplogger() { :; }
echo_subtitle() { :; }
upgrade_mysql_configuration() { :; }
pass() { [[ ! -v ZSTACK_UI_DB_ROOT_PASSWORD ]]; }
fail() { exit 1; }
if [[ "$scenario" != mariadb ]]; then
    greatdb() { exit 2; }
fi
zstack-ctl() {
    echo "$*" >&3
    if [[ "$2" == --dry-run ]]; then
        [[ ! -v ZSTACK_UI_DB_ROOT_PASSWORD && "$scenario" != dry_run_error ]]
        return
    fi
    if [[ "$scenario" == mariadb ]]; then
        [[ ! -v ZSTACK_UI_DB_ROOT_PASSWORD ]]
        return
    fi
    [[ "$ZSTACK_UI_DB_ROOT_PASSWORD" == "$MYSQL_NEW_ROOT_PASSWORD" && "$scenario" != upgrade_error ]]
}
exec 3>&1
''' + upgrade + '\nuz_upgrade_zstack_ui_db'
    result = subprocess.run(
        ['/bin/bash', '-x', '-c', script], text=True, capture_output=True,
        env=dict(PATH=str(tmp_path), DEBUG='' if scenario == 'force' else 'y', scenario=scenario,
                 NEED_KEEP_DB='y' if scenario == 'keep' else '', ZSTACK_INSTALL_LOG='/dev/null',
                 FORCE='y' if scenario == 'force' else 'n', MYSQL_NEW_ROOT_PASSWORD='fixture $with spaces&quotes"\n'),
    )
    assert 'fixture' not in result.stderr
    assert result.returncode == int(scenario.endswith('_error')), result.stderr
    flag = ' --force' if scenario == 'force' else ''
    commands = ['upgrade_ui_db --dry-run' + flag, 'upgrade_ui_db' + flag]
    if scenario == 'dry_run_error':
        commands.pop()
    assert result.stdout.splitlines() == ([] if scenario == 'keep' else commands)
