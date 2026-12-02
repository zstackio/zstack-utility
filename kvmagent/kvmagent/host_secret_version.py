def normalize_key_version(key_version):
    if type(key_version) is float and key_version.is_integer():
        key_version = int(key_version)
    if type(key_version) is not int or key_version < 0:
        raise ValueError('invalid keyVersion (must be non-negative int)')
    return key_version
