_verifiers = {}


def register_verifier(name, verify_fn):
    _verifiers[name] = verify_fn


def verify_downloaded_volume(cmd, source_image_uuid, install_path):
    results = [verify_fn(cmd, source_image_uuid, install_path) for verify_fn in _verifiers.values()]
    return next((result for result in results if result is not None), None)
