def write_encryption_entry(encrypted_dek='wrapped', *, resource_type='VolumeVO', volume_format='qcow2'):
    return {'resourceType': resource_type, 'cipher': 'luks', 'format': volume_format,
            'keyProviderUuid': 'provider', 'keyVersion': 1, 'sealedForHostUuid': 'host',
            'encryptedDek': encrypted_dek}
