"""Management-node certificate provisioning and dedicated Agent
callback connector.
"""

import json
import os
import pwd
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_DIRECTORY = Path('/etc/zstack/agent-pki')
PROFILE = DEFAULT_DIRECTORY / 'services/mn.json'
SCRIPT = Path('/usr/local/libexec/zstack-agent-pki.py')
PORT_PROPERTY = 'RESTFacade.agentMtlsPort'
CONNECTOR_NAME = 'zstack-agent-mtls'


def settings(directory=None):
    if directory is not None:
        return os.path.abspath(directory)
    try:
        with PROFILE.open() as stream:
            profile = json.load(stream)
    except FileNotFoundError:
        profile = {}
    return profile.get('pki_dir', str(DEFAULT_DIRECTORY))


def cluster_ca(portal, directory):
    host, port, user, password = portal

    def query(sql, allow_duplicate=False):
        result = subprocess.run(
            [
                'mysql', '--host=' + host, '--port=' + str(port),
                '--user=' + user, '--batch', '--raw', '--skip-column-names',
                'zstack',
            ],
            input=sql.encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(os.environ, MYSQL_PWD=password),
        )
        if result.returncode:
            code = re.search(rb'^ERROR (\d+)', result.stderr, re.MULTILINE)
            if allow_duplicate and code and code.group(1) == b'1062':
                return ''
            # SQL and server diagnostics may contain the private key.
            raise ValueError(
                'cannot access cluster CA database (MySQL error %s)' %
                (code.group(1).decode() if code else result.returncode)
            )
        return result.stdout.decode().strip()

    select = 'SELECT HEX(caKey), HEX(caCert) FROM AgentClusterCaVO WHERE id=1;'
    record = query(select)
    if not record:
        with tempfile.TemporaryDirectory(
            prefix='.cluster-ca-', dir=str(directory)
        ) as candidate:
            subprocess.check_call([
                'python3', str(SCRIPT), 'init-ca', '--directory', candidate
            ])
            key = (Path(candidate) / 'ca.key').read_bytes().hex()
            certificate = (Path(candidate) / 'ca.crt').read_bytes().hex()
            query(
                "INSERT INTO AgentClusterCaVO (id, caKey, caCert) "
                "VALUES (1, X'%s', X'%s');" % (key, certificate),
                allow_duplicate=True,
            )
        # Only the committed winner may sign node certificates.
        record = query(select)
    if not record or len(record.split('\t')) != 2:
        raise ValueError('cluster CA database record is missing or invalid')
    try:
        return tuple(bytes.fromhex(value) for value in record.split('\t'))
    except ValueError:
        raise ValueError('cluster CA database record is invalid') from None


def prepare(source_script, directory, portal):
    if os.geteuid() != 0:
        raise ValueError('Agent certificate provisioning requires root')
    account = pwd.getpwnam('zstack')
    directory = Path(directory)
    SCRIPT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_script, SCRIPT)
    SCRIPT.chmod(0o755)
    prepare_directories((directory, PROFILE.parent), account)
    key, certificate = cluster_ca(portal, directory)
    for name, content, mode in [('ca.key', key, 0o600),
                                ('ca.crt', certificate, 0o644)]:
        path = directory / name
        descriptor = os.open(
            str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode
        )
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
    subprocess.check_call([
        'python3', str(SCRIPT), 'init-mn', '--directory', str(directory)
    ])
    # Change ownership only for files used by zstack deployment.
    for path in [directory / '.lock', PROFILE] + [
        directory / name for name in ('ca.key', 'ca.crt', 'mn.key', 'mn.crt')
    ]:
        os.chown(path, account.pw_uid, account.pw_gid)
    prepare_truststore(directory)


def prepare_directories(targets, account):
    # Only the default PKI directory is dedicated to this feature.
    for target in targets:
        for path in reversed([target] + list(target.parents)):
            if not path.exists():
                path.mkdir(mode=0o750)
            elif path != DEFAULT_DIRECTORY:
                continue
            path.chmod(0o750)
            os.chown(path, account.pw_uid, account.pw_gid)


def prepare_truststore(directory):
    directory = Path(directory)
    keytool = Path(shutil.which('java')).resolve().with_name('keytool')
    # The truststore contains only the public cluster CA.
    with tempfile.TemporaryDirectory(
        prefix='.tomcat-', dir=str(directory)
    ) as temporary:
        truststore = Path(temporary) / 'mn-truststore.p12'
        subprocess.check_call([
            str(keytool), '-importcert', '-noprompt', '-alias',
            'zstack-agent-ca', '-file',
            str(directory / 'ca.crt'), '-keystore',
            str(truststore), '-storetype', 'PKCS12', '-storepass', 'changeit'
        ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        truststore.chmod(0o644)
        os.replace(truststore, directory / 'mn-truststore.p12')


def set_connector_port(tree, connector, port):
    port = str(port)
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError('Invalid Tomcat port: %s' % port)
    port = str(int(port))
    if tree.getroot().get('port') == port:
        raise ValueError('Tomcat uses port %s for shutdown' % port)
    for other in tree.iter('Connector'):
        if other is not connector and other.get('port') == port:
            raise ValueError(
                'Tomcat port %s is already assigned to another connector'
                % port
            )
    connector.set('port', port)


def configure_connector(server_xml, directory, port=None):
    path = Path(server_xml)
    tree = ET.parse(
        str(path),
        parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    )
    service = tree.getroot().find('Service')
    if service is None:
        raise ValueError('Tomcat server.xml has no Service')
    for item in service.findall('Connector'):
        if item.get('name') == CONNECTOR_NAME:
            service.remove(item)

    connector = ET.fromstring("""
<Connector executor="tomcatThreadPool"
    protocol="HTTP/1.1"
    connectionTimeout="120000"
    maxHttpHeaderSize="65536"
    sslImplementationName="org.apache.tomcat.util.net.jsse.JSSEImplementation"
    SSLEnabled="true" scheme="https" secure="true">
    <SSLHostConfig certificateVerification="required"
                   truststorePassword="changeit" truststoreType="PKCS12">
        <Certificate type="RSA" />
    </SSLHostConfig>
</Connector>
""")
    connector.set('name', CONNECTOR_NAME)
    set_connector_port(tree, connector, 9443 if port is None else port)
    directory = Path(directory)
    ssl_config = connector.find('SSLHostConfig')
    ssl_config.set('truststoreFile', str(directory / 'mn-truststore.p12'))
    certificate = ssl_config.find('Certificate')
    certificate.set('certificateFile', str(directory / 'mn.crt'))
    certificate.set('certificateKeyFile', str(directory / 'mn.key'))
    service.append(connector)

    descriptor, temporary = tempfile.mkstemp(
        prefix='.server-', dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            tree.write(stream, encoding='utf-8', xml_declaration=True)
        os.chmod(temporary, path.stat().st_mode & 0o777)
        os.chown(temporary, path.stat().st_uid, path.stat().st_gid)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
