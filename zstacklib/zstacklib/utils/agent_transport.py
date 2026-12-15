"""Mutually authenticated transport for managed Agent connections."""

import http.client
import json
import ssl
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from urllib3.connection import HTTPSConnection
from urllib3.exceptions import ConnectTimeoutError

PKI_DIR = "/etc/zstack/agent-pki"
MN_ROLE = "mn"
HOST_ROLE = "host"
CA_CERTIFICATE_FILE = "ca.crt"


class AgentAuthenticationError(ssl.SSLError):
    pass


class AgentConfigurationError(ValueError):
    pass


class AgentResponseError(http.client.HTTPException):
    pass


class AgentTransport:
    def __init__(self, role=HOST_ROLE):
        if role not in (HOST_ROLE, MN_ROLE):
            raise ValueError("invalid Agent role")
        self.role = role
        self.peer_role = HOST_ROLE if self.role == MN_ROLE else MN_ROLE
        with (Path(PKI_DIR) / "services" / (role + ".json")).open() as stream:
            profile = json.load(stream)
        self.directory = Path(profile.get("pki_dir", PKI_DIR))
        if not self.directory.is_absolute():
            raise ValueError("Agent PKI directory must be absolute")
        self.certificate = self.directory / (self.role + ".crt")
        self.private_key = self.directory / (self.role + ".key")
        if stat.S_IMODE(self.private_key.stat().st_mode) & 0o007:
            raise ValueError(
                "Agent private key must not be readable by other users"
            )
        subprocess.run([
            "openssl", "verify", "-CAfile",
            str(self.directory / CA_CERTIFICATE_FILE),
            str(self.certificate)
        ], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        certificate = x509.load_pem_x509_certificate(
            self.certificate.read_bytes()
        )
        roles = certificate.subject.get_attributes_for_oid(
            NameOID.ORGANIZATIONAL_UNIT_NAME
        )
        if len(roles) != 1 or roles[0].value != self.role:
            raise ValueError("local certificate has the wrong Agent role")
        self._client_context = self.client_context()

    def client_context(self):
        context = ssl.create_default_context(
            cafile=str(self.directory / CA_CERTIFICATE_FILE)
        )
        context.check_hostname = False
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(self.certificate), str(self.private_key))
        return context

    def server_context(self):
        context = ssl.create_default_context(
            ssl.Purpose.CLIENT_AUTH,
            cafile=str(self.directory / CA_CERTIFICATE_FILE)
        )
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_cert_chain(str(self.certificate), str(self.private_key))
        return context

    def validate_peer(self, encoded, pem=False):
        try:
            certificate = (x509.load_pem_x509_certificate(encoded) if pem else
                           x509.load_der_x509_certificate(encoded))
            roles = certificate.subject.get_attributes_for_oid(
                NameOID.ORGANIZATIONAL_UNIT_NAME
            )
            if len(roles) != 1 or roles[0].value != self.peer_role:
                raise AgentAuthenticationError("wrong peer certificate role")
            constraints = certificate.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
            if constraints.ca:
                raise AgentAuthenticationError("peer certificate is a CA")
            usages = certificate.extensions.get_extension_for_class(
                x509.ExtendedKeyUsage
            ).value
            if (ExtendedKeyUsageOID.CLIENT_AUTH not in usages
                    or ExtendedKeyUsageOID.SERVER_AUTH not in usages):
                raise AgentAuthenticationError(
                    "peer certificate requires clientAuth and serverAuth"
                )
        except (ValueError, x509.ExtensionNotFound) as error:
            raise AgentAuthenticationError(
                "invalid peer certificate"
            ) from error

    def authorize(self, environ):
        if environ.get("SSL_CLIENT_VERIFY") != "SUCCESS":
            raise AgentAuthenticationError("client certificate not verified")
        self.validate_peer(
            environ.get("SSL_CLIENT_CERT", "").encode("ascii"), pem=True
        )

    def validate_url(self, uri):
        parsed = urlsplit(uri)
        if parsed.scheme != "https" or not parsed.hostname:
            raise AgentConfigurationError(
                "mTLS management requests require an HTTPS URL"
            )
        if parsed.username or parsed.password or parsed.fragment:
            raise AgentConfigurationError("invalid management URL")
        return parsed

    def post(self, uri, body=None, headers=None, method="POST", retries=None):
        parsed = self.validate_url(uri)
        connection = HTTPSConnection(
            parsed.hostname, parsed.port or 443, timeout=120,
            ssl_context=self._client_context
        )
        connection.assert_hostname = False
        connection.cert_reqs = ssl.CERT_REQUIRED
        try:
            while True:
                try:
                    connection.connect()
                    break
                except ConnectTimeoutError as error:
                    connection.close()
                    if retries is None:
                        raise
                    retries = retries.increment(method, uri, error=error)
                    retries.sleep()
            self.validate_peer(connection.sock.getpeercert(binary_form=True))
            payload = body.encode("utf-8") if isinstance(body, str) else body
            request_headers = {
                "Content-Type": "application/json",
                "Connection": "close"
            }
            request_headers.update(headers or {})
            request_headers["Content-Length"] = str(len(payload or b""))
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request(method, target, payload, request_headers)
            response = connection.getresponse()
            data = response.read()
            if response.status in (401, 403):
                raise AgentAuthenticationError(
                    "management request returned HTTP %s" % response.status
                )
            if response.status == 400:
                raise AgentConfigurationError(
                    "management request returned HTTP 400"
                )
            if not 200 <= response.status < 300:
                raise AgentResponseError(
                    "management request returned HTTP %s" % response.status
                )
            return data.decode("utf-8")
        finally:
            connection.close()


def send_report(uri, body, command_path):
    transport = AgentTransport()
    return transport.post(uri, body, {'commandpath': command_path})


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(
        description='Send an Agent report using its configured transport.'
    )
    parser.add_argument('--url', required=True)
    parser.add_argument('--command-path', required=True)
    parser.add_argument('--body', required=True)
    args = parser.parse_args()
    send_report(args.url, args.body, args.command_path)
