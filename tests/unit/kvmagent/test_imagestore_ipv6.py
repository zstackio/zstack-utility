import importlib.util
import json
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kvmagent.crypto import imagestore_nbd


def _load_imagestore_module():
    bash_module = sys.modules.get('zstacklib.utils.bash')
    if bash_module is not None and not hasattr(bash_module, 'bash_progress_1'):
        bash_module.bash_progress_1 = lambda *args, **kwargs: (0, '', None)

    repo_root = Path(__file__).resolve().parents[3]
    module_path = repo_root / 'kvmagent' / 'kvmagent' / 'plugins' / 'imagestore.py'
    spec = importlib.util.spec_from_file_location('imagestore_under_test', str(module_path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


imagestore = _load_imagestore_module()
ImageStoreClient = imagestore.ImageStoreClient


TEST_IPV6_ADDRESS = '2001:db8::10'
TEST_IPV4_ADDRESS = '192.168.10.10'
TEST_IMAGE_PATH = 'zstore://image-name/image-id'
TEST_PRIMARY_PATH = '/zstack_ps/rootVolumes/volume.qcow2'


def test_imagestore_client_registry_url_wraps_ipv6_only_once():
    client = ImageStoreClient()

    assert client._build_registry_url(TEST_IPV4_ADDRESS) == '192.168.10.10:8000'
    assert client._build_registry_url(TEST_IPV6_ADDRESS) == '[2001:db8::10]:8000'
    assert client._build_registry_url('[2001:db8::10]') == '[2001:db8::10]:8000'


@pytest.mark.parametrize('trace', [False, True])
def test_download_from_imagestore_uses_bracketed_ipv6_registry_url(monkeypatch, configured_volume_extensions, trace):
    client = ImageStoreClient()
    commands = []
    task_spec = SimpleNamespace() if trace else None
    monkeypatch.setattr(client, '_check_zstore_cli', lambda: None)
    if trace:
        def get_shell(spec):
            assert spec is task_spec
            return SimpleNamespace(call=commands.append)

        monkeypatch.setattr(imagestore.traceable_shell, 'get_shell', get_shell)
    else:
        monkeypatch.setattr(imagestore.shell, 'call', commands.append)

    client.download_from_imagestore(
        None,
        TEST_IPV6_ADDRESS,
        TEST_IMAGE_PATH,
        TEST_PRIMARY_PATH,
        task_spec=task_spec,
    )

    assert len(commands) == 1
    command = shlex.split(commands[0])
    assert command[command.index('-url') + 1] == '[2001:db8::10]:8000'


@pytest.mark.parametrize("hostname", [TEST_IPV6_ADDRESS, f"[{TEST_IPV6_ADDRESS}]"])
def test_encrypted_pull_nbd_source_passes_ipv6_as_an_inet_host(monkeypatch, hostname):
    source = SimpleNamespace(backupStorageHostname=hostname, backupStorageNbdPort=10809,
                             backupStorageNbdExportNames=['leaf'])
    commands = []
    process = SimpleNamespace(poll=lambda: 0)

    def launch(command, **kwargs):
        commands.append(command)
        Path(command[command.index('--pidfile') + 1]).write_text('12345\n')
        return process

    monkeypatch.setattr(imagestore_nbd.subprocess, 'Popen', launch)
    with imagestore_nbd.imagestore_nbd_source(source, None):
        command, = commands
        node = json.loads(command[command.index('--blockdev') + 1])
        assert node['server'] == {'type': 'inet', 'host': TEST_IPV6_ADDRESS, 'port': '10809'}
        assert node['export'] == 'leaf'
        assert command.count('--blockdev') == 2


@pytest.mark.parametrize('exports', ['leaf', {'leaf': True}, [''], [1]])
def test_encrypted_pull_nbd_source_rejects_invalid_export_names(exports):
    source = SimpleNamespace(backupStorageHostname='imagestore', backupStorageNbdPort=10809,
                             backupStorageNbdExportNames=exports)
    with pytest.raises(ValueError, match='backupStorageNbdExportNames'):
        imagestore_nbd.imagestore_nbd_source(source, None)
