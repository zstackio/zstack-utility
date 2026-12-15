#!/usr/bin/env python3
"""MN certificate issuance and Agent identity installation."""

from __future__ import print_function

import argparse
import errno
import fcntl
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from os.path import join

DEFAULT_DIRECTORY = "/etc/zstack/agent-pki"


class InvalidCertificate(ValueError):
    pass


def openssl(*arguments, **kwargs):
    return subprocess.check_output(
        ['openssl'] + list(arguments), stderr=subprocess.PIPE, **kwargs
    ).decode('utf-8').strip()


def mkdir(path):
    try:
        os.makedirs(path, 0o750)
    except OSError as error:
        if error.errno != errno.EEXIST or not os.path.isdir(path):
            raise


@contextmanager
def locked(directory):
    mkdir(directory)
    with open(join(directory, '.lock'), 'a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def read_optional(path):
    try:
        with open(path, 'rb') as stream:
            return stream.read()
    except IOError as error:
        if error.errno != errno.ENOENT:
            raise
        return None


def profile(directory, role, profile_directory=None):
    profiles = join(profile_directory or DEFAULT_DIRECTORY, 'services')
    mkdir(profiles)
    path = join(profiles, role + '.json')
    descriptor, temporary = tempfile.mkstemp(prefix='.' + role, dir=profiles)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump({'pki_dir': str(directory)}, stream)
            stream.write('\n')
        os.chmod(temporary, 0o644)
        os.rename(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_ca(certificate, key=None):
    openssl('verify', '-CAfile', certificate, certificate)
    if 'CA:TRUE' not in openssl('x509', '-in', certificate, '-noout', '-text'):
        raise ValueError('cluster trust anchor is not a CA')
    if key and not key_matches(key, certificate):
        raise ValueError('cluster CA certificate and private key do not match')


def key_matches(key, certificate):
    pubkey = openssl('pkey', '-in', key, '-pubout')
    return pubkey == openssl('x509', '-in', certificate, '-pubkey', '-noout')


def valid_key(key):
    content = read_optional(key)
    if content is None:
        return False
    if os.stat(key).st_mode & 0o007:
        raise ValueError('private key must not be readable by other users')
    process = subprocess.Popen(['openssl', 'pkey', '-check', '-noout'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
    process.communicate(content)
    return process.returncode == 0


def validate(directory, role, certificate=None, ca_certificate=None):
    certificate = certificate or join(directory, role + '.crt')
    key = join(directory, role + '.key')
    ca = ca_certificate or join(directory, 'ca.crt')
    if read_optional(ca) is None:
        raise ValueError('missing cluster CA')
    missing_certificate = read_optional(certificate) is None
    if not valid_key(key):
        raise InvalidCertificate('node private key is missing or invalid')
    if missing_certificate:
        raise InvalidCertificate('node certificate is missing')
    try:
        subject = openssl(
            'x509', '-in', certificate, '-noout', '-subject', '-nameopt',
            'RFC2253'
        ).split('=', 1)[1]
        fields = subject.split(',')
        if len(fields) != 2:
            raise InvalidCertificate('invalid certificate subject')
        attributes = dict(item.strip().split('=', 1) for item in fields)
        if attributes.get('OU') != role or not attributes.get('CN'):
            raise InvalidCertificate(
                'certificate has the wrong role or no name'
            )
        text = openssl('x509', '-in', certificate, '-noout', '-text')
        required = ('CA:FALSE', 'TLS Web Server Authentication',
                    'TLS Web Client Authentication')
        if any(value not in text for value in required):
            raise InvalidCertificate(
                'invalid node certificate constraints or usages'
            )
        for purpose in ('sslserver', 'sslclient'):
            openssl('verify', '-CAfile', ca, '-purpose', purpose, certificate)
    except subprocess.CalledProcessError:
        raise InvalidCertificate('node certificate is invalid')
    if not key_matches(key, certificate):
        raise InvalidCertificate(
            'certificate does not match the local private key'
        )


def install_host(directory, stage):
    ca = join(directory, 'ca.crt')
    candidate_ca = join(stage, 'ca.crt')
    validate_ca(candidate_ca)
    with locked(directory):
        update_ca = read_optional(ca) != read_optional(candidate_ca)
        # Another Agent may have installed this Host's identity during signing.
        try:
            validate(directory, 'host', ca_certificate=candidate_ca)
        except InvalidCertificate:
            renew = True
        else:
            renew = need_renewal(join(directory, 'host.crt'), candidate_ca)
        if renew:
            if read_optional(join(stage, 'host.crt')) is None:
                return 'renew'
            validate(stage, 'host')
            for name in ('host.key', 'host.crt'):
                os.rename(join(stage, name), join(directory, name))
        if update_ca:
            os.rename(candidate_ca, ca)
        profile(directory, 'host')
        return 'valid'


def generate_key(key):
    openssl('genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:3072',
            '-out', key)
    os.chmod(key, 0o600)


def initialize_ca(directory):
    with locked(directory):
        certificate, key = join(directory, 'ca.crt'), join(directory, 'ca.key')
        if os.path.exists(certificate) or os.path.exists(key):
            if not os.path.exists(certificate) or not os.path.exists(key):
                raise ValueError(
                    'incomplete CA, restore the original signing identity'
                )
            validate_ca(certificate, key)
            return
        with tempfile.TemporaryDirectory(
            prefix='.ca-', dir=directory
        ) as stage:
            generate_key(join(stage, 'ca.key'))
            config = join(stage, 'ca.cnf')
            with open(config, 'w') as stream:
                stream.write(
                    '[req]\ndistinguished_name=dn\nx509_extensions=ca\n'
                    '[dn]\n[ca]\nbasicConstraints=critical,CA:TRUE\n'
                    'keyUsage=critical,keyCertSign,cRLSign\n'
                )
            openssl(
                'req', '-x509', '-new', '-sha256', '-days', '3650', '-key',
                join(stage, 'ca.key'), '-out', join(stage, 'ca.crt'), '-subj',
                '/CN=ZStack Agent CA', '-config', config
            )
            os.replace(join(stage, 'ca.key'), key)
            os.replace(join(stage, 'ca.crt'), certificate)


def remaining_days(certificate):
    expiry = openssl('x509', '-in', certificate, '-noout', '-enddate')
    remaining = ssl.cert_time_to_seconds(expiry.split('=', 1)[1]) - time.time()
    return int(remaining // 86400)


def need_renewal(certificate, ca):
    return (remaining_days(certificate) < 365
            and remaining_days(ca) >= 365)


def issue(directory, role, target):
    ca, ca_key = join(directory, 'ca.crt'), join(directory, 'ca.key')
    validate_ca(ca, ca_key)
    days = min(1825, remaining_days(ca))
    if days < 1:
        raise ValueError('CA expires too soon to issue a node certificate')
    key = join(target, role + '.key')
    if role == 'host' or not valid_key(key):
        generate_key(key)
    with tempfile.TemporaryDirectory(prefix='.sign-', dir=target) as stage:
        certificate = join(stage, 'node.crt')
        extensions = join(stage, 'extensions.cnf')
        with open(extensions, 'w') as stream:
            stream.write(
                'basicConstraints=critical,CA:FALSE\n'
                'keyUsage=critical,digitalSignature,keyEncipherment\n'
                'extendedKeyUsage=serverAuth,clientAuth\n'
            )
        request = openssl(
            'req', '-new', '-sha256', '-key', key, '-subj',
            '/CN=%s/OU=%s' % (uuid.uuid4().hex, role)
        )
        openssl(
            'x509', '-req', '-sha256', '-CA', ca, '-CAkey', ca_key,
            '-set_serial', '0x' + uuid.uuid4().hex, '-days', str(days),
            '-extfile', extensions, '-out', certificate,
            input=(request + '\n').encode('ascii')
        )
        validate(target, role, certificate, ca)
        os.replace(certificate, join(target, role + '.crt'))


def enroll_mn(directory):
    with locked(directory):
        ca = join(directory, 'ca.crt')
        try:
            validate(directory, 'mn')
        except InvalidCertificate:
            renew = True
        else:
            renew = need_renewal(join(directory, 'mn.crt'), ca)
        if renew:
            issue(directory, 'mn', directory)
        else:
            validate_ca(ca, join(directory, 'ca.key'))
        profile(directory, 'mn')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=[
        'init-ca', 'init-mn', 'issue-host', 'install-host', 'validate'
    ])
    parser.add_argument('--directory', default=DEFAULT_DIRECTORY)
    parser.add_argument('--role', choices=['mn', 'host'], default='host')
    parser.add_argument('--certificate')
    parser.add_argument('--stage')
    args = parser.parse_args()
    if args.operation == 'init-ca':
        initialize_ca(args.directory)
    elif args.operation == 'init-mn':
        enroll_mn(args.directory)
    elif args.operation == 'validate':
        validate(args.directory, args.role, args.certificate)
    elif not args.stage:
        parser.error('Host deployment requires --stage')
    elif args.operation == 'issue-host':
        issue(args.directory, 'host', args.stage)
    else:
        print(install_host(args.directory, args.stage))


if __name__ == '__main__':
    try:
        main()
    except InvalidCertificate as error:
        sys.stderr.write(str(error) + '\n')
        sys.exit(3)
