from kvmagent.crypto.shared_block import operations


class LuksSharedBlockVolumeDriver(object):
    resize_image_before_lv_shrink = True

    def __init__(self, cmd):
        self.cmd = cmd

    def validate_create_request(self):
        return operations.validate_create_request(self.cmd)

    def required_allocation_size(self, volume_size):
        # Include the LUKS header in capacity; the storage plugin still performs LV mutations.
        return operations.allocation_size(self.cmd, volume_size)

    def validate_existing_target(self, target_path):
        raise FileExistsError(target_path)

    def create_empty(self, target_path, volume_size, backing_path=None, qcow2_options=''):
        return operations.create_empty(self.cmd, target_path, volume_size, backing_path, qcow2_options)

    def zero_fill_if_requested(self, target_path):
        # The plain zero-fill helper has no LUKS secret and cannot initialize this format.
        pass

    def plain_backing_info(self, backing_path):
        return operations.plain_backing_info(self.cmd, backing_path)

    def create_with_backing(self, backing_path, target_path, volume_size, qcow2_options,
                            plain_info=operations.BACKING_NOT_CHECKED):
        return operations.create_with_backing(self.cmd, backing_path, target_path, volume_size, qcow2_options, plain_info)

    def resize(self, target_path, volume_size):
        return operations.resize(self.cmd, target_path, volume_size)

    def image_end_offset(self, target_path):
        return operations.image_end_offset(self.cmd, target_path)
