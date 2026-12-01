import unittest
from unittest.mock import patch

from mcuops import openocd, windows_usb


PARENT = r"USB\VID_0D28&PID_0204\Probe_001"
HID = r"USB\VID_0D28&PID_0204&MI_02\child"
COLLECTION = r"HID\VID_0D28&PID_0204&MI_02\collection"
CDC = r"USB\VID_0D28&PID_0204&MI_00\cdc"
BULK = r"USB\VID_0D28&PID_0204&MI_03\bulk"
SERIAL = "Probe 001"
CONFIG = bytes.fromhex(
    "090239000301008032"            # configuration
    "09040000020a000000"            # CDC data, with a Bulk pair
    "07050102400000"
    "07058102400000"
    "090402000203000000"            # HID, with an interrupt pair
    "07050203400001"
    "07058203400001"
)
V2 = ((3, 0xff, (0, 0), 4, [(3, 2), (0x83, 2)]), "CMSIS-DAP v2")


def row(node, *, parent=None, service=None, name=None):
    return {"id": node, "Parent": parent, "Service": service, "status": "OK", "BusReportedDeviceDesc": name}


class WindowsUsbTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            row(PARENT, service="usbccgp", name="Probe CMSIS-DAP"),
            row(HID, parent=PARENT, service="HidUsb"),
            row(COLLECTION, parent=HID.lower()),
            row(CDC, parent=PARENT, service="usbser"),
        ]
        self.interfaces = [(item, None) for item in windows_usb.parse_interfaces(CONFIG)]

    def identify(self, serial=SERIAL, hid_serial=SERIAL):
        with (
            patch("mcuops.windows_usb._descriptors", return_value=(0x0d28, 0x0204, serial, self.interfaces)),
            patch("mcuops.windows_usb._hid_strings", return_value=(hid_serial, "Fixture CMSIS-DAP")),
        ):
            return windows_usb.identify(self.rows)

    def test_composite_probe_uses_hid_not_cdc_bulk(self):
        probe, = self.identify()
        self.assertEqual((probe["backend"], probe["interface_number"]), ("hid", 2))
        self.assertEqual((probe["pnp_instance_id"], probe["usb_serial"]), (PARENT, SERIAL))
        self.assertEqual(probe["interface_instance_id"], HID)

    def test_real_bulk_interface_requires_class_name_endpoints_and_driver(self):
        self.rows = [self.rows[0], row(BULK, parent=PARENT, service="WinUSB")]
        self.interfaces = [V2]
        probe, = self.identify()
        self.assertEqual((probe["backend"], probe["interface_number"]), ("usb_bulk", 3))
        script = openocd.make_session(probe)
        self.assertIn("cmsis_dap_backend usb_bulk", script)
        self.assertIn("cmsis_dap_usb interface 3", script)
        self.assertIn("cmsis_dap_vid_pid 0x0d28 0x0204", script)
        for invalid in (
            (V2[0], "generic product"), ((3, 0x0a, (0, 0), 4, [(3, 2), (0x83, 2)]), V2[1]),
            ((3, 0xff, (0, 0), 4, [(3, 3), (0x83, 3)]), V2[1]),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(OSError):
                self.interfaces = [invalid]
                self.identify()
        self.interfaces = [V2]
        self.rows[1]["Service"] = "usbser"
        with self.assertRaises(OSError):
            self.identify()

    def test_missing_raw_serial_or_wrong_hid_case_is_rejected(self):
        for raw, hid in ((None, SERIAL), ("", SERIAL), (SERIAL, "PROBE 001"), (SERIAL, "")):
            with self.subTest(raw=raw, hid=hid), self.assertRaises(OSError):
                self.identify(raw, hid)

    def test_parent_link_must_match_exact_instance(self):
        for index in (1, 2):
            with self.subTest(node=index):
                parent = self.rows[index]["Parent"]
                self.rows[index]["Parent"] += "_OTHER"
                with self.assertRaises(OSError):
                    self.identify()
                self.rows[index]["Parent"] = parent

    def test_duplicate_hid_collections_and_bulk_interfaces_are_rejected(self):
        self.rows.append(row(COLLECTION + "2", parent=HID))
        with self.assertRaises(OSError):
            self.identify()
        # An explicit OpenOCD VID/PID can also match a sibling HID collection.
        with (
            patch("mcuops.windows_usb._descriptors",
                  return_value=(0x0d28, 0x0204, SERIAL, self.interfaces)),
            patch("mcuops.windows_usb._hid_strings",
                  side_effect=[(SERIAL, "Fixture CMSIS-DAP"), (SERIAL, "Auxiliary HID")]),
            self.assertRaises(OSError),
        ):
            windows_usb.identify(self.rows)
        self.rows = [self.rows[0], row(BULK, parent=PARENT, service="WinUSB")]
        self.interfaces = [V2, V2]
        with self.assertRaises(OSError):
            self.identify()

    def test_malformed_configuration_does_not_produce_interfaces(self):
        for malformed in (b"\x00\xff", b"\x03\x04\x00", b"\x09"):
            with self.subTest(malformed=malformed), self.assertRaises(OSError):
                windows_usb.parse_interfaces(malformed)

    def test_unnamed_hid_collection_on_another_parent_is_in_backend_candidate_set(self):
        other_parent = PARENT + "2"
        other_node = HID + "2"
        self.rows.extend((row(other_parent), row(other_node, parent=other_parent),
                          row(COLLECTION + "2", parent=other_node)))
        with patch("mcuops.windows_usb._descriptors",
                   return_value=(0x0d28, 0x0204, SERIAL, self.interfaces)):
            with patch("mcuops.windows_usb._hid_strings",
                       side_effect=[(SERIAL, "Fixture CMSIS-DAP"), (SERIAL, "Unrelated HID")]):
                with self.assertRaisesRegex(OSError, "Ambiguous OpenOCD"):
                    windows_usb.identify(self.rows)
            with patch("mcuops.windows_usb._hid_strings",
                       side_effect=[(SERIAL, "Fixture CMSIS-DAP"), (SERIAL.lower(), "Unrelated HID")]):
                probe, = windows_usb.identify(self.rows)
                self.assertEqual((probe["hid_candidate_count"], probe["hid_collection_instance_id"]),
                                 (1, COLLECTION))
