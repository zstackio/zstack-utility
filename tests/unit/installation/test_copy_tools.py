import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize('root_name, rsync_rc', [
    ('zstack', 0), ('zstacktest', 0), ('custom root', 0), ('zstack', 3),
])
def test_installer_syncs_iso_and_ui_to_real_tomcat_directory(tmp_path, root_name, rsync_rc):
    root = tmp_path / root_name
    relative = 'webapps/zstack/WEB-INF/classes/tools'
    tools = root / 'apache-tomcat-9.0.123' / relative
    tools.mkdir(parents=True)
    (root / 'apache-tomcat').symlink_to('apache-tomcat-9.0.123')
    iso = tmp_path / 'dvd/x86_64/h84r/tools'
    iso.mkdir(parents=True)
    (iso / 'pushgateway').touch()

    source = (Path(__file__).resolve().parents[3] / 'installation/install.sh').read_text()
    copies = source[source.index('cp_virtio_drivers(){'):source.index('iz_install_zsphere_tools(){')]
    ui = next(line for line in source.splitlines() if 'zstack-ui/zstack_ui.bin' in line)
    script = copies.replace('/opt/zstack-dvd', str(tmp_path / 'dvd')) + r'''
traplogger() { :; }
echo_subtitle() { :; }
chown() { :; }
cp_virtio_drivers() { :; }
install_zstack_network() { :; }
pass() { :; }
fail() { exit 1; }
function /usr/bin/rsync() { printf '%s\n' "$@" >&3; return "$RSYNC_RC"; }
exec 3>&1
cp_third_party_tools
''' + ui
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True,
                            env=dict(ZSTACK_INSTALL_ROOT=str(root), CATALINA_ZSTACK_TOOLS='apache-tomcat/' + relative,
                                     BASEARCH='x86_64', ZSTACK_RELEASE='h84r', ZSTACK_INSTALL_LOG='/dev/null',
                                     RSYNC_RC=str(rsync_rc)))
    assert result.returncode == (1 if rsync_rc else 0), result.stderr
    expected = ['-a', '--ignore-existing', str(iso / 'pushgateway'), str(tools)]
    if not rsync_rc:
        expected += ['-a', '--ignore-existing', str(root / 'zstack-ui/zstack_ui.bin'), str(tools)]
    assert result.stdout.splitlines() == expected
