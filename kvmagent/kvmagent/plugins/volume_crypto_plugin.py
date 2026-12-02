from kvmagent import kvmagent
from kvmagent.crypto import vm_xml, volume_http, volume_request
from kvmagent.crypto.file_volume.driver import LuksFileVolumeDriver
from kvmagent.crypto.file_volume.operations import verify_download
from kvmagent.crypto.imagestore_extension import ImageStoreEncryptionExtension
from kvmagent.crypto.shared_block.driver import LuksSharedBlockVolumeDriver
from kvmagent.plugins.imagestore import ImageStoreClient
from kvmagent.volume import disk_xml, download_verifier, driver_registry, imagestore_commands


def _verify_luks_download(cmd, source_image_uuid, install_path):
    encryption = volume_request.get_volume_encryption(cmd, source_image_uuid)
    if encryption is None:
        return None
    return verify_download(install_path, encryption)


class VolumeCryptoPlugin(kvmagent.KvmAgent):
    def configure(self, config=None):
        super(VolumeCryptoPlugin, self).configure(config)
        # Agent configures every plugin before starting HTTP request handling.
        driver_registry.register_driver(
            'file', 'luks', should_use_driver=volume_request.should_use_luks_driver,
            driver_class=LuksFileVolumeDriver)
        driver_registry.register_driver(
            'sharedblock', 'luks', should_use_driver=volume_request.should_use_luks_driver,
            driver_class=LuksSharedBlockVolumeDriver)
        disk_xml.register_extension('luks', vm_xml.apply_volume_encryption)
        download_verifier.register_verifier('luks', _verify_luks_download)
        imagestore_commands.register_extension('luks', ImageStoreEncryptionExtension)
        imagestore_commands.register_client_factory(ImageStoreClient)
        imagestore_commands.register_pull_encryption_resolver(volume_request.get_volume_encryption)

    def start(self):
        http_server = kvmagent.get_http_server()
        volume_http.register_http_handlers(http_server)

    def stop(self):
        pass
