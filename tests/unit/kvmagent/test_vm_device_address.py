import ast
import os
import unittest
from xml.etree import ElementTree as etree


class AddressFields(object):
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __getattr__(self, name):
        return None


class VmDeviceAddressTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../..'))
        filename = os.path.join(root, 'kvmagent/kvmagent/plugins/vm_plugin.py')
        with open(filename) as source:
            tree = ast.parse(source.read(), filename=filename)
        vm = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'Vm')
        methods = [node for node in vm.body if isinstance(node, ast.FunctionDef)
                   and node.name in ('set_device_address', '_get_disk_address_type',
                                     'get_device_unit', 'check_device_exceed_limit')]
        element = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'e')
        vm.body = methods
        scope = {'etree': etree}
        eval(compile(ast.Module(body=[element, vm]), filename, 'exec'), scope)
        cls.vm = scope['Vm']
        cls.vm.DEVICE_LETTERS = 'abcdef'

    def write_address(self, disk_bus, saved=None):
        disk = etree.Element('disk')
        etree.SubElement(disk, 'target', bus=disk_bus)
        self.vm.set_device_address(disk, AddressFields(deviceAddress=saved, deviceId=1))
        return disk.find('address')

    def test_saved_ide_bus_is_preserved(self):
        saved = AddressFields(type='drive', controller='0', bus='1', target='0', unit='1')
        address = self.write_address('ide', saved)
        self.assertEqual(address.attrib,
                         {'type': 'drive', 'controller': '0', 'bus': '1', 'target': '0', 'unit': '1'})
        cdrom = {'controller': '0', 'bus': '0', 'target': '0', 'unit': '1'}
        self.assertNotEqual([address.get(field, '0') for field in sorted(cdrom)],
                            [cdrom[field] for field in sorted(cdrom)])

    def test_saved_ide_zero_fields_are_preserved(self):
        for zero in (0, '0'):
            saved = AddressFields(type='drive', controller='0', bus=zero, target=zero, unit='1')
            address = self.write_address('ide', saved)
            self.assertEqual(address.get('bus'), '0')
            self.assertEqual(address.get('target'), '0')

    def test_missing_and_empty_ide_fields_are_omitted(self):
        for fields in ({}, {'bus': '', 'target': ''}):
            saved = AddressFields(type='drive', controller='0', unit='1', **fields)
            self.assertEqual(self.write_address('ide', saved).attrib,
                             {'type': 'drive', 'controller': '0', 'unit': '1'})

    def test_new_ide_disk_leaves_address_to_existing_allocator(self):
        self.assertIsNone(self.write_address('ide'))

    def test_saved_sata_and_scsi_addresses_keep_legacy_fields(self):
        for bus in ('sata', 'scsi'):
            saved = AddressFields(type='drive', controller='0', bus='1', target='0', unit='1')
            self.assertEqual(self.write_address(bus, saved).attrib,
                             {'type': 'drive', 'controller': '0', 'unit': '1'})

    def test_new_scsi_disk_uses_existing_default_unit(self):
        self.assertEqual(self.write_address('scsi').attrib,
                         {'type': 'drive', 'controller': '0', 'unit': '1'})
