"""Keep extension resources alive until the caller finishes the prepared command."""

from contextlib import ExitStack, contextmanager


_command_extensions = {}
_client_factory = None
_pull_encryption_resolver = None


def register_client_factory(factory):
    global _client_factory
    _client_factory = factory


def new_client():
    if _client_factory is None:
        raise RuntimeError('ImageStore client factory is not configured')
    return _client_factory()


def register_pull_encryption_resolver(resolver):
    global _pull_encryption_resolver
    _pull_encryption_resolver = resolver


def resolve_pull_encryption(cmd, source_image_uuid):
    if _pull_encryption_resolver is None:
        raise RuntimeError('ImageStore pull encryption resolver is not configured')
    return _pull_encryption_resolver(cmd, source_image_uuid)


def register_extension(extension_name, command_extension):
    registered_extension = _command_extensions.get(extension_name)
    if registered_extension is not None and registered_extension is not command_extension:
        raise ValueError('ImageStore extension is already registered: %s' % extension_name)
    _command_extensions[extension_name] = command_extension


@contextmanager
def prepare_image_add_command(command_line, addons=None, device_id=None):
    if not _command_extensions:
        raise RuntimeError('ImageStore extensions are not configured')
    with ExitStack() as stack:
        for command_extension in _command_extensions.values():
            command_line = stack.enter_context(command_extension.prepare_image_add_command(command_line, addons, device_id))
        yield command_line


@contextmanager
def prepare_image_pull_command(command_line, encryption=None):
    if not _command_extensions:
        raise RuntimeError('ImageStore extensions are not configured')
    with ExitStack() as stack:
        for command_extension in _command_extensions.values():
            command_line = stack.enter_context(command_extension.prepare_image_pull_command(command_line, encryption))
        yield command_line


@contextmanager
def prepare_volume_backup_command(command_line, addons, device_id):
    if not _command_extensions:
        raise RuntimeError('ImageStore extensions are not configured')
    with ExitStack() as stack:
        for command_extension in _command_extensions.values():
            command_line = stack.enter_context(command_extension.prepare_volume_backup_command(command_line, addons, device_id))
        yield command_line


@contextmanager
def prepare_batch_backup_command(command_line, addons, backup_args, device_ids):
    if not _command_extensions:
        raise RuntimeError('ImageStore extensions are not configured')
    with ExitStack() as stack:
        for command_extension in _command_extensions.values():
            command_line = stack.enter_context(command_extension.prepare_batch_backup_command(command_line, addons, backup_args, device_ids))
        yield command_line
