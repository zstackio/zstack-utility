import base64
import binascii
import io
import os
import re
import shutil
import tarfile
import uuid
import xml.etree.ElementTree as etree

from kvmagent.plugins.vms import vm_host_file

from zstacklib.utils import shell

SWTPM_BASE = '/var/lib/libvirt/swtpm'
TPM_PERMALL_RELATIVE_PATH = os.path.join('tpm2', 'tpm2-00.permall')
SNAPSHOT_BACKUP_SUFFIX = '.snapshot-backup'

def is_virsh_support_keep_tpm():
    return shell.run("virsh undefine --help | grep -q '\\-\\-keep-tpm'") == 0

VIRSH_SUPPORT_KEEP_TPM = is_virsh_support_keep_tpm()

class TpmStateHostFile(object):
    def __init__(self):
        pass

    def read_file(self, to):
        # type: (vm_host_file.VmHostFileTO) -> vm_host_file.VmHostFileTO
        result = vm_host_file.VmHostFileTO()
        result.path = to.path
        result.type = to.type

        if not check_tpm_state_vm_host_file_path_format(result.path):
            result.error = 'invalid TPM state vm host file path ' + result.path
            return result
        vm_host_file.read_vm_host_file_targz(result)
        if result.error is not None:
            return result

        state_member = os.path.join(os.path.basename(result.path.rstrip('/')), TPM_PERMALL_RELATIVE_PATH)
        try:
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(result.contentBase64)), mode='r:gz') as archive:
                state = archive.getmember(state_member)
                if not state.isfile() or state.size <= 0:
                    result.error = 'invalid TPM state file %s: expected a nonempty regular file' % state_member
        except KeyError:
            result.error = 'TPM state file %s does not exist in the state archive' % state_member
        except (IOError, ValueError, TypeError, binascii.Error, tarfile.TarError) as error:
            result.error = 'failed to validate TPM state archive %s: %s' % (result.path, str(error))

        if result.error is not None:
            result.contentBase64 = ''
            result.fileFormat = ''
        return result

    def write_file(self, to, new_paths=None):
        # type: (vm_host_file.VmHostFileTO, list) -> None
        if not check_tpm_state_vm_host_file_path_format(to.path):
            raise Exception('invalid TPM state vm host file path ' + to.path)
        vm_host_file.write_vm_host_file(to, new_paths)
        if to.operation == vm_host_file.VmHostFileOperation.DELETE:
            _remove_snapshot_backup_folder(to.path)

def _remove_snapshot_backup_folder(tpm_state_folder):
    # type: (str) -> None
    folder = tpm_state_folder.rstrip('/')
    if folder.endswith(SNAPSHOT_BACKUP_SUFFIX) or os.path.exists(folder):
        return
    backup_folder = folder + SNAPSHOT_BACKUP_SUFFIX
    if os.path.isdir(backup_folder):
        shutil.rmtree(backup_folder)

def _uuid_with_hyphens(vm_uuid):
    # type: (str) -> str
    return re.sub(
        r'^([a-fA-F0-9]{8})([a-fA-F0-9]{4})([a-fA-F0-9]{4})([a-fA-F0-9]{4})([a-fA-F0-9]{12})$',
        r'\1-\2-\3-\4-\5',
        vm_uuid
    )

def build_tpm_state_vm_host_folder_path(vm_uuid):
    # type: (str) -> str
    return "%s/%s/" % (SWTPM_BASE, _uuid_with_hyphens(vm_uuid))

def build_tpm_permall_path(vm_uuid):
    # type: (str) -> str
    return os.path.join(SWTPM_BASE, _uuid_with_hyphens(vm_uuid), TPM_PERMALL_RELATIVE_PATH)

def check_tpm_state_vm_host_file_path_format(path):
    # type: (str) -> bool
    if not path:
        return False

    path = path.rstrip('/')
    uuid_pattern = r'[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}'
    pattern = r'^%s/({0})(\.snapshot-backup)?$'.format(uuid_pattern) % re.escape(SWTPM_BASE)
    return bool(re.match(pattern, path))


def get_vtpm_libvirt_secret_uuid_from_domain_xml(domain_xml):
    # type: (str) -> tuple
    """
    Read libvirt secret UUID from domain XML only: devices/tpm/backend/encryption/@secret.
    Returns (secret_uuid, None) or (None, error_message).
    """
    err_missing = 'no devices/tpm/backend/encryption/@secret in domain XML'
    try:
        root = etree.fromstring(domain_xml)
    except Exception as e:
        return None, 'invalid domain XML: %s' % e
    encryption = root.find('./devices/tpm/backend/encryption')
    if encryption is None:
        return None, err_missing
    raw = encryption.attrib.get('secret')
    if not raw:
        return None, err_missing
    try:
        return str(uuid.UUID(str(raw).strip())), None
    except (ValueError, TypeError, AttributeError):
        return None, err_missing
