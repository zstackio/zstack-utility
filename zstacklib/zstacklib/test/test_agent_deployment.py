import ast
import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
sys.path.insert(0, str(ROOT / 'zstacklib/ansible'))


def load_agent_mtls():
    spec = importlib.util.spec_from_file_location(
        'agent_mtls', ROOT / 'zstackctl/zstackctl/agent_mtls.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_start_checks_ha_before_certificate_preparation():
    tree = ast.parse((ROOT / 'zstackctl/zstackctl/ctl.py').read_text())
    command = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == 'StartCmd'
    )
    run = next(
        node for node in command.body
        if isinstance(node, ast.FunctionDef) and node.name == '_start_local'
    )
    calls = [
        ast.unparse(node.value) for node in run.body
        if isinstance(node, ast.Expr)
    ]
    assert calls.index('check_ha_start_guard()') < calls.index(
        "ctl.internal_run('prepare_agent_mtls')"
    )
    assert calls.index(
        "ctl.internal_run('prepare_agent_mtls')"
    ) < calls.index('start_mgmt_node()')


@pytest.mark.parametrize(
    'existing_profile, explicit_directory',
    [
        (False, 'absolute'), (True, 'absolute'),
        (True, None), (True, 'relative'),
    ],
)
def test_connector_directory_is_used_by_later_preparation(
    tmp_path, monkeypatch, existing_profile, explicit_directory
):
    import os
    import pwd
    from types import SimpleNamespace
    module = load_agent_mtls()
    profile_directory = tmp_path / 'default-pki'
    monkeypatch.setattr(module, 'DEFAULT_DIRECTORY', profile_directory)
    monkeypatch.setattr(
        module, 'PROFILE', profile_directory / 'services/mn.json'
    )
    if existing_profile:
        module.PROFILE.parent.mkdir(parents=True)
        module.PROFILE.parent.chmod(0o710)
        module.PROFILE.write_text(
            json.dumps({
                'pki_dir': str(tmp_path / 'previous-pki'),
                'mode': 'mtls'
            })
        )
    account = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: account)
    chowned = []
    original_chown = os.chown

    def chown(path, uid, gid):
        chowned.append((Path(path), uid, gid))
        original_chown(path, uid, gid)

    monkeypatch.setattr(os, 'chown', chown)
    previous_profile = module.PROFILE.read_bytes(
    ) if existing_profile else None
    source = tmp_path / 'WEB-INF/classes/ansible/zstacklib/agent_pki.py'
    source.parent.mkdir(parents=True)
    source.write_text(
        (ROOT / 'zstacklib/ansible/agent_pki.py').read_text().replace(
            'DEFAULT_DIRECTORY = "/etc/zstack/agent-pki"',
            'DEFAULT_DIRECTORY = ' + repr(str(profile_directory))
        )
    )
    server = tmp_path / 'server.xml'
    server.write_text(
        '<Server><Service><Connector port="8080" /></Service></Server>'
    )
    module.configure_connector(server, profile_directory)
    selected = str(
        tmp_path / ('custom-pki' if explicit_directory else 'previous-pki')
    )
    tree = ast.parse((ROOT / 'zstackctl/zstackctl/ctl.py').read_text())
    command = next(
        node for node in tree.body if isinstance(node, ast.ClassDef)
        and node.name == 'PrepareAgentMtlsCmd'
    )
    run = next(
        node for node in command.body
        if isinstance(node, ast.FunctionDef) and node.name == 'run'
    )
    namespace = {
        'agent_mtls': module,
        'os': os,
        'pwd': pwd,
        'info': lambda message: None,
        'ctl': SimpleNamespace(
            zstack_home=str(tmp_path),
            tomcat_xml_file_path=str(server),
            read_property={'RESTFacade.agentMtlsPort': '10443'}.get,
            get_live_mysql_portal=lambda: (
                'localhost', 3306, 'zstack', 'unused'
            ),
        ),
    }
    exec(
        compile(
            ast.Module(body=[run], type_ignores=[]), '<prepare-agent-mtls>',
            'exec'
        ), namespace
    )
    monkeypatch.chdir(tmp_path)
    directory = selected if explicit_directory else None
    if explicit_directory == 'relative':
        directory = os.path.relpath(selected)
    namespace['run'](
        None, SimpleNamespace(pki_dir=directory, configure_connector=True)
    )
    monkeypatch.chdir(tmp_path.parent)
    connectors = module.ET.parse(server).findall('./Service/Connector')
    assert [item.get('port') for item in connectors] == ['8080', '10443']
    connector = connectors[1].find('SSLHostConfig')
    assert connector.get('truststoreFile') == str(
        Path(selected) / 'mn-truststore.p12'
    )
    assert connector.find('Certificate').get('certificateKeyFile') == str(
        Path(selected) / 'mn.key'
    )
    assert module.settings() == selected
    assert not Path(selected).exists()
    if not existing_profile:
        assert (
            module.PROFILE.parent, account.pw_uid, account.pw_gid
        ) in chowned
        assert module.PROFILE.parent.stat().st_mode & 0o777 == 0o750
    if existing_profile:
        assert module.PROFILE.parent.stat().st_mode & 0o777 == 0o710
        assert all(path != module.PROFILE.parent for path, _, _ in chowned)
    if not explicit_directory:
        assert module.PROFILE.read_bytes() == previous_profile
    prepared = []
    monkeypatch.setattr(
        module, 'prepare',
        lambda source, directory, portal: prepared.append(directory)
    )
    xml = server.read_bytes()
    namespace['run'](
        None, SimpleNamespace(pki_dir=None, configure_connector=False)
    )
    assert prepared == [selected]
    assert server.read_bytes() == xml


def test_tomcat_connector_requires_client_cert_and_preserves_existing_http(
    tmp_path, monkeypatch
):
    import shutil
    java = Path(shutil.which('java')).resolve()
    keytool = str(java.with_name('keytool'))
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    (binaries / 'java').symlink_to(java)
    (binaries / 'openssl').symlink_to(shutil.which('openssl'))
    monkeypatch.setenv('PATH', str(binaries))
    module = load_agent_mtls()
    subprocess.check_output([
        'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days',
        '2', '-keyout',
        str(tmp_path / 'ca.key'), '-out',
        str(tmp_path / 'ca.crt'), '-subj', '/CN=test-ca'
    ], stderr=subprocess.PIPE)
    server = tmp_path / 'server.xml'
    server.write_text(
        '<Server><!--keep--><Service name="Catalina">'
        '<Executor name="tomcatThreadPool" maxThreads="1000" '
        'minSpareThreads="10" />'
        '<Connector executor="tomcatThreadPool" port="8080" />'
        '</Service></Server>'
    )
    module.prepare_truststore(tmp_path)
    module.configure_connector(server, tmp_path)
    module.configure_connector(server, tmp_path)
    tree = module.ET.parse(str(server))
    http, mtls = tree.findall('./Service/Connector')
    assert http.attrib == {'executor': 'tomcatThreadPool', 'port': '8080'}
    assert mtls.attrib == {
        'name': 'zstack-agent-mtls',
        'port': '9443',
        'executor': 'tomcatThreadPool',
        'protocol': 'HTTP/1.1',
        'connectionTimeout': '120000',
        'maxHttpHeaderSize': '65536',
        'sslImplementationName': (
            'org.apache.tomcat.util.net.jsse.JSSEImplementation'
        ),
        'SSLEnabled': 'true',
        'scheme': 'https',
        'secure': 'true',
    }
    assert tree.find('./Service/Executor').attrib == {
        'name': 'tomcatThreadPool',
        'maxThreads': '1000',
        'minSpareThreads': '10'
    }
    ssl_config = mtls.find('SSLHostConfig')
    assert ssl_config.get('certificateVerification') == 'required'
    assert ssl_config.get('truststoreType') == 'PKCS12'
    assert ssl_config.get('protocols') is None
    assert 'keep' in server.read_text()
    listing = subprocess.check_output([
        keytool, '-list', '-keystore',
        str(tmp_path / 'mn-truststore.p12'), '-storetype', 'PKCS12',
        '-storepass', 'changeit'
    ]).decode()
    assert 'trustedCertEntry' in listing and 'PrivateKeyEntry' not in listing
    server.write_text(
        '<Server><Service><Connector port="9443" /></Service></Server>'
    )
    with pytest.raises(ValueError, match='already assigned'):
        module.configure_connector(server, tmp_path)


@pytest.mark.parametrize('port', [9443, 10443])
def test_online_install_keeps_connectors(tmp_path, port, monkeypatch):
    server = tmp_path / 'apache-tomcat/conf/server.xml'
    server.parent.mkdir(parents=True)
    server.write_text(
        '<Server><Service>\n'
        '<Executor name="tomcatThreadPool" maxThreads="1000" '
        'minSpareThreads="10" />\n'
        '<Connector connectionTimeout="20000" port="8080" '
        'executor="tomcatThreadPool" />\n'
        '</Service></Server>'
    )
    module = load_agent_mtls()
    module.configure_connector(server, tmp_path, port)
    script = (ROOT / 'installation/online_install.sh').read_text()
    start = script.index('set_tomcat_config() {')
    function = script[start:script.index('\n}', start) + 2]
    monkeypatch.setenv('ZSTACK_INSTALL_ROOT', str(tmp_path))
    subprocess.check_call(['bash', '-c', function + '\nset_tomcat_config'])
    module.configure_connector(server, tmp_path, port)

    tree = module.ET.parse(str(server))
    executor = tree.find('./Service/Executor')
    assert executor.get('maxThreads') == '400'
    assert executor.get('minSpareThreads') == '10'
    http, mtls = tree.findall('./Service/Connector')
    assert http.attrib == {
        'connectionTimeout': '120000', 'port': '8080',
        'executor': 'tomcatThreadPool'
    }
    assert mtls.get('name') == module.CONNECTOR_NAME
    assert mtls.get('port') == str(port)
    ssl_config = mtls.find('SSLHostConfig')
    assert ssl_config.get('certificateVerification') == 'required'


def test_change_server_ports_keeps_http_and_agent_mtls_separate(tmp_path):
    import argparse
    import os
    from types import SimpleNamespace

    module = load_agent_mtls()
    server = tmp_path / 'server.xml'
    server.write_text('<Server port="8005"><Service /></Server>')
    module.configure_connector(server, tmp_path / 'pki & agent')
    tree = module.ET.parse(server)
    tree.find('Service').append(module.ET.fromstring(
        '<Connector executor="tomcatThreadPool" port="8080" />'
    ))
    tree.write(server)

    properties, ui = {}, {}
    ctl = SimpleNamespace(
        properties_file_path=tmp_path / 'zstack.properties',
        ui_properties_file_path=tmp_path / 'zstack.ui.properties',
        tomcat_xml_file_path=server,
        register_command=lambda command: None,
        write_property=properties.__setitem__,
        write_ui_property=ui.__setitem__,
    )
    ctl.properties_file_path.touch()
    source = ast.parse((ROOT / 'zstackctl/zstackctl/ctl.py').read_text())
    command = next(
        node for node in source.body if isinstance(node, ast.ClassDef)
        and node.name == 'MNServerPortChange'
    )
    namespace = dict(
        Command=object, CtlError=RuntimeError, ctl=ctl, agent_mtls=module,
        ET=module.ET, os=os, info=lambda message: None,
    )
    exec(compile(ast.Module(body=[command], type_ignores=[]),
                 '<change-server-ports>', 'exec'), namespace)
    change = namespace['MNServerPortChange']()
    parser = argparse.ArgumentParser()
    change.install_argparse_arguments(parser)
    change.run(parser.parse_args(['--agent-mtls', '--update_value', '10443']))
    assert properties == {'RESTFacade.agentMtlsPort': '10443'}
    assert not ui

    ctl.ui_properties_file_path.touch()
    change.run(parser.parse_args(['--update_value', '18080']))
    assert properties == {
        'RESTFacade.port': '18080', 'RESTFacade.agentMtlsPort': '10443'
    }
    assert ui == {'mn_port': '18080'}
    tls, http = module.ET.parse(server).findall('./Service/Connector')
    assert (tls.get('port'), http.get('port')) == ('10443', '18080')
    assert tls.find('SSLHostConfig/Certificate').get('certificateFile') == (
        str(tmp_path / 'pki & agent/mn.crt')
    )

    before = server.read_bytes(), properties.copy(), ui.copy()
    for args in [
        ['--agent-mtls', '--update_value', '18080'],
        ['--update_value', '10443'],
        ['--agent-mtls', '--update_value', '8005'],
        ['--agent-mtls', '--update_value', '65536'],
    ]:
        with pytest.raises(RuntimeError, match='port'):
            change.run(parser.parse_args(args))
        assert (server.read_bytes(), properties, ui) == before


@pytest.fixture
def host_deployment(tmp_path, monkeypatch):
    import os
    import shutil
    import tempfile

    from zstacklib.utils import agent_transport
    spec = importlib.util.spec_from_file_location(
        'agent_pki', ROOT / 'zstacklib/ansible/agent_pki.py'
    )
    issuer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(issuer)
    signer = tmp_path / 'signer' / "Agent's PKI.v1"
    host = tmp_path / 'host' / signer.name
    config = tmp_path / 'config'
    issuer.initialize_ca(signer)
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(agent_transport, 'PKI_DIR', str(config))
    transferred = []

    def on_host(value):
        return value.replace(str(signer.parent), str(host.parent))

    def remote(command, target, return_output=False):
        result = subprocess.run(
            on_host(command), shell=True, check=True,
            stdout=subprocess.PIPE, text=True
        )
        return (True, result.stdout) if return_output else True

    def remove(path, args, target):
        stage = Path(on_host(json.loads(path)))
        assert args == 'state=absent'
        assert stage.parent == host and stage.name.startswith('.host-')
        shutil.rmtree(stage)
        return True

    def copy(src, dest, mode, target):
        source = Path(json.loads(src))
        destination = Path(on_host(json.loads(dest)))
        assert source.name in (
            'agent_pki.py', 'ca.crt', 'host.key', 'host.crt'
        )
        transferred.append(source.name)
        if source.name == 'agent_pki.py':
            destination.write_text(source.read_text().replace(
                'DEFAULT_DIRECTORY = "/etc/zstack/agent-pki"',
                'DEFAULT_DIRECTORY = ' + repr(str(config))
            ))
        else:
            if source.name == 'host.key':
                assert source.parent.parent == tmp_path
                assert source.parent.stat().st_mode & 0o777 == 0o700
                assert source.stat().st_mode & 0o777 == 0o600
                assert destination.parent.stat().st_mode & 0o777 == 0o700
                assert mode == 'mode=0600'
            shutil.copyfile(source, destination)
        destination.chmod(int(mode.split('=')[1], 8))

    source = ROOT / 'zstacklib/ansible/zstacklib.py'
    function = next(
        node for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef)
        and node.name == 'deploy_agent_mtls'
    )
    namespace = dict(
        os=os, sys=sys, json=json, subprocess=subprocess, __file__=str(source),
        shell_quote=shlex.quote, file_operation=remove,
        run_remote_command=remote, copy_to_remote=copy,
    )
    exec(compile(ast.Module(body=[function], type_ignores=[]),
                 str(source), 'exec'), namespace)

    def deploy():
        args = {'agent_pki_dir': str(signer)}
        namespace['deploy_agent_mtls'](object(), args)
        return agent_transport.AgentTransport()

    return deploy, host, transferred, namespace


def test_deployment_reuses_host_pair_and_cleans_staging(
    tmp_path, host_deployment
):
    deploy, host, transferred, _ = host_deployment
    first = deploy()
    assert transferred == ['agent_pki.py', 'ca.crt', 'host.key', 'host.crt']
    key = (host / 'host.key').read_bytes()
    cert = (host / 'host.crt').read_bytes()
    transferred.clear()
    second = deploy()
    assert transferred == ['agent_pki.py', 'ca.crt']
    assert (host / 'host.key').read_bytes() == key
    assert (host / 'host.crt').read_bytes() == cert
    assert not (host / 'ca.key').exists()
    assert not (host / 'host.csr').exists()
    assert not (host / 'node-id').exists()
    assert not list(host.glob('.host-*'))
    assert not list(tmp_path.glob('host-*'))
    assert list(tmp_path.rglob('host.key')) == [host / 'host.key']
    profiles = tmp_path / 'config/services'
    assert list(profiles.iterdir()) == [profiles / 'host.json']
    assert json.loads((profiles / 'host.json').read_text()) == {
        'pki_dir': str(host)
    }
    assert first.certificate == second.certificate == host / 'host.crt'
    assert first.private_key == second.private_key == host / 'host.key'


def test_deployment_discards_partial_transfer(tmp_path, host_deployment):
    deploy, host, transferred, namespace = host_deployment
    copy = namespace['copy_to_remote']

    def interrupted(src, dest, mode, target):
        if json.loads(src).endswith('host.crt'):
            raise ConnectionError('transfer failed')
        copy(src, dest, mode, target)

    namespace['copy_to_remote'] = interrupted
    with pytest.raises(ConnectionError, match='transfer failed'):
        deploy()
    assert 'host.key' in transferred
    assert not list(tmp_path.rglob('host.key'))
    assert not list(host.glob('.host-*'))
    assert not list(tmp_path.glob('host-*'))
    assert not (tmp_path / 'config/services/host.json').exists()


def test_deployment_rejects_relative_path(host_deployment):
    _, host, _, namespace = host_deployment
    with pytest.raises(ValueError, match='absolute path'):
        namespace['deploy_agent_mtls'](object(), {'agent_pki_dir': 'pki'})
    assert not host.exists()


def test_deployment_reports_cleanup_failure(host_deployment):
    deploy, _, _, namespace = host_deployment
    namespace['file_operation'] = lambda *args: False
    with pytest.raises(RuntimeError, match='staging directory'):
        deploy()


def test_concurrent_agent_deployments_keep_the_first_valid_pair(
    tmp_path, host_deployment
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    deploy, host, transferred, namespace = host_deployment
    copy = namespace['copy_to_remote']
    ready = Barrier(2, timeout=30)
    pairs = []

    def concurrent_copy(src, dest, mode, target):
        copy(src, dest, mode, target)
        certificate = Path(json.loads(src))
        if certificate.name == 'host.crt':
            key = certificate.with_suffix('.key')
            pairs.append((key.read_bytes(), certificate.read_bytes()))
            ready.wait()

    namespace['copy_to_remote'] = concurrent_copy

    def run():
        transport = deploy()
        return (transport.private_key.read_bytes(),
                transport.certificate.read_bytes())

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(run) for _ in range(2)]
        first, second = [task.result() for task in tasks]
    assert transferred.count('host.key') == 2
    assert pairs[0] != pairs[1]
    assert first == second and first in pairs
    assert not list(host.glob('.host-*'))
    assert not list(tmp_path.glob('host-*'))


def test_shutdown_hook_renders_authenticated_sender_without_sed_url_escaping(
    tmp_path
):
    import shutil
    import sys
    from types import SimpleNamespace
    source = ROOT / 'kvmagent/ansible/shutdown_vm'
    target = tmp_path / 'shutdown_vm'

    class Command:
        return_code, stdout, stderr = 0, '', ''

        def __init__(self, command, *args):
            self.command = command

        def __call__(self, *args):
            if self.command.startswith('/bin/cp '):
                shutil.copyfile(source, target)

    tree = ast.parse(
        (ROOT / 'kvmagent/kvmagent/plugins/host_plugin.py').read_text()
    )
    function = next(
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        and node.name == 'install_shutdown_hook'
    )
    namespace = {
        'shell': SimpleNamespace(ShellCmd=Command),
        'shell_quote': shlex.quote,
        'sys': sys,
        'KVMAGENT_SHUTDOWN_PATH': str(source),
        'KVMAGENT_SHUTDOWN_INIT_PATH': str(target)
    }
    exec(
        compile(
            ast.Module(body=[function], type_ignores=[]), '<shutdown-hook>',
            'exec'
        ), namespace
    )
    url = 'https://[2001:db8::10]:9443/zstack/asyncrest/sendcommand'
    namespace['install_shutdown_hook'](
        None,
        SimpleNamespace(
            isInstallHostShutdownHook=True, sendCommandUrl=url,
            hostUuid='1' * 32
        )
    )
    script = target.read_text()
    assert url in script and sys.executable in script
    assert (
        '__MN_CALLBACK_URL__' not in script
        and '__HOST_UUID__' not in script
        and '__AGENT_PYTHON__' not in script
    )
    assert '-m zstacklib.utils.agent_transport --url' in script
    subprocess.check_call(['bash', '-n', str(target)])
