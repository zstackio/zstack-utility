import subprocess
from pathlib import Path


def test_stop_probe_matches_java_without_exposing_mn_marker(tmp_path):
    source = (Path(__file__).resolve().parents[3] / 'installation/install.sh').read_text()
    stop = source[source.index('uz_stop_zstack(){'):source.index('uz_stop_zstack_ui(){')]
    probe = next(line for line in stop.splitlines() if 'ps axu' in line)
    # Legacy zstack-ctl status searches process arguments for this literal.
    assert 'appName=zstack' not in probe

    log = tmp_path / 'install.log'
    script = 'ps() { echo "java -DappName=other"; echo "java -DappName=zstack"; }\n' + probe
    subprocess.run(['bash', '-c', script], env={'ZSTACK_INSTALL_LOG': str(log)}, check=True)
    assert log.read_text().splitlines() == ['java -DappName=zstack']
