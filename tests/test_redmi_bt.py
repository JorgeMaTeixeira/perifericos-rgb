import json
import unittest
from unittest import mock

import redmi_bt
from redmi_bt import (
    RedmiHeadphonesDevice,
    parse_bluez_battery_for_mac,
    parse_bluez_managed_objects,
    pick_headphones_mac,
)

HEADPHONES = ("AA:BB:CC:DD:EE:01", "REDMI Headphones Neo")
PHONE = ("AA:BB:CC:DD:EE:02", "Redmi Note 13")


class PickHeadphonesTest(unittest.TestCase):
    def test_other_redmi_devices_are_not_mistaken_for_the_headphones(self):
        self.assertIsNone(pick_headphones_mac([PHONE]))
        self.assertEqual(pick_headphones_mac([PHONE, HEADPHONES]), HEADPHONES[0])

    def test_known_mac_wins_when_connected(self):
        renamed = ("AA:BB:CC:DD:EE:03", "Os meus auscultadores")
        self.assertEqual(pick_headphones_mac([PHONE, renamed], "aa:bb:cc:dd:ee:03"), renamed[0])
        self.assertEqual(pick_headphones_mac([HEADPHONES], "AA:BB:CC:DD:EE:99"), HEADPHONES[0])
        self.assertIsNone(pick_headphones_mac([], HEADPHONES[0]))


class AudioProfilesTest(unittest.TestCase):
    CARD = "bluez_card.AA_BB_CC_DD_EE_01"

    def test_json_output(self):
        raw = json.dumps(
            [
                {"name": "alsa_card.pci", "active_profile": "x", "profiles": {"x": {}}},
                {
                    "name": self.CARD,
                    "active_profile": "a2dp-sink",
                    "profiles": {"off": {}, "a2dp-sink": {}, "headset-head-unit-msbc": {}, "novo-codec": {}},
                },
            ]
        )
        active, profiles = redmi_bt.parse_audio_profiles_json(raw, self.CARD)
        self.assertEqual(active, "a2dp-sink")
        self.assertEqual(
            profiles,
            [
                ("a2dp-sink", "Alta Fidelidade (A2DP SBC)"),
                ("headset-head-unit-msbc", "Chamada / Microfone (HFP mSBC)"),
                ("novo-codec", "novo-codec"),
            ],
        )
        self.assertEqual(redmi_bt.parse_audio_profiles_json(raw, "bluez_card.outro"), (None, []))
        self.assertIsNone(redmi_bt.parse_audio_profiles_json("Card #0\n", self.CARD))

    def test_text_output_in_english_and_portuguese(self):
        english = (
            f"Card #5\n\tName: {self.CARD}\n\tProfiles:\n"
            "\t\toff: Off (sinks: 0)\n\t\ta2dp-sink: High Fidelity (sinks: 1)\n"
            "\tActive Profile: a2dp-sink\n\tPorts:\n\t\theadset-output: Headset\n"
        )
        portuguese = (
            f"Placa #5\n\tNome: {self.CARD}\n\tPerfis:\n"
            "\t\toff: Desligado (destinos: 0)\n\t\ta2dp-sink: Alta Fidelidade (destinos: 1)\n"
            "\tPerfil Ativo: a2dp-sink\n\tPortas:\n\t\theadset-output: Auscultadores\n"
        )
        expected = ("a2dp-sink", [("a2dp-sink", "Alta Fidelidade (A2DP SBC)")])
        self.assertEqual(redmi_bt.parse_audio_profiles_text(english, self.CARD), expected)
        self.assertEqual(redmi_bt.parse_audio_profiles_text(portuguese, self.CARD), expected)


class RcspFramesTest(unittest.TestCase):
    def test_build_and_parse_round_trip(self):
        frame = RedmiHeadphonesDevice._build_frame(0xC4, 0x08, bytes([7, 0x02, 0x04, 1]))
        self.assertEqual(frame, bytes.fromhex("fedcba c4 08 0004 07020401 ef"))
        noise = b"\x00\x01" + frame + b"\xfe\xdc"
        self.assertEqual(RedmiHeadphonesDevice._parse_frames(noise), [(0xC4, 0x08, bytes([7, 2, 4, 1]))])

    def test_device_info_and_attribute_payloads(self):
        payload = bytes([0x00, 0x05]) + bytes([4, 0x00]) + b"Neo" + bytes([2, 0x02, 63])
        self.assertEqual(RedmiHeadphonesDevice._parse_device_info_payload(payload), ("Neo", 63))
        self.assertEqual(RedmiHeadphonesDevice._parse_device_info_payload(None), (None, None))
        attr = bytes([0x00, 0x05, 3, 0x00, 0x0B, 2])
        self.assertEqual(RedmiHeadphonesDevice._parse_attr_payload(attr), bytes([2]))
        self.assertIsNone(RedmiHeadphonesDevice._parse_attr_payload(bytes([0x01, 0x05, 3, 0, 0x0B, 2])))


class BluezDbusTest(unittest.TestCase):
    def test_parses_connected_headphones_and_battery_from_managed_objects(self):
        objects = {
            "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_02": {
                "org.bluez.Device1": {
                    "Address": "AA:BB:CC:DD:EE:02",
                    "Alias": "Redmi Note 13",
                    "Connected": True,
                },
                "org.bluez.Battery1": {"Percentage": 90},
            },
            "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01": {
                "org.bluez.Device1": {
                    "Address": "aa:bb:cc:dd:ee:01",
                    "Name": "REDMI Headphones Neo",
                    "Connected": False,
                },
                "org.bluez.Battery1": {"Percentage": 80},
            },
        }
        self.assertEqual(parse_bluez_managed_objects(objects), (None, None))

        objects["/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01"]["org.bluez.Device1"]["Connected"] = True
        self.assertEqual(parse_bluez_managed_objects(objects), ("AA:BB:CC:DD:EE:01", 80))
        self.assertEqual(parse_bluez_battery_for_mac(objects, "aa:bb:cc:dd:ee:01"), 80)
        self.assertIsNone(parse_bluez_battery_for_mac(objects, "AA:BB:CC:DD:EE:99"))

    def test_dbus_path_never_spawns_bluetoothctl_and_falls_back_when_unavailable(self):
        objects = {
            "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_01": {
                "org.bluez.Device1": {
                    "Address": "AA:BB:CC:DD:EE:01",
                    "Alias": "REDMI Headphones Neo",
                    "Connected": False,
                }
            }
        }
        with mock.patch.object(redmi_bt, "_bluez_managed_objects", return_value=objects), \
             mock.patch.object(redmi_bt.subprocess, "check_output", side_effect=AssertionError("não deve chamar bluetoothctl")):
            self.assertIsNone(redmi_bt.find_connected_redmi_mac())
            self.assertIsNone(redmi_bt.read_bluez_battery("AA:BB:CC:DD:EE:01"))

        cli_devices = "Device AA:BB:CC:DD:EE:01 REDMI Headphones Neo\n"
        cli_info = "\tBattery Percentage: 0x46 (70)\n"
        with mock.patch.object(redmi_bt, "_bluez_managed_objects", return_value=None), \
             mock.patch.object(redmi_bt.subprocess, "check_output", side_effect=[cli_devices, cli_info]):
            self.assertEqual(redmi_bt.find_connected_redmi_mac(), "AA:BB:CC:DD:EE:01")
            self.assertEqual(redmi_bt.read_bluez_battery("AA:BB:CC:DD:EE:01"), 70)

    def test_signal_filter_ignores_ble_rssi_noise(self):
        self.assertFalse(
            redmi_bt._is_relevant_bluez_signal(
                "PropertiesChanged", ("org.bluez.Device1", {"RSSI": -62}, [])
            )
        )
        self.assertTrue(
            redmi_bt._is_relevant_bluez_signal(
                "PropertiesChanged", ("org.bluez.Device1", {"Connected": True}, [])
            )
        )
        self.assertTrue(
            redmi_bt._is_relevant_bluez_signal(
                "PropertiesChanged", ("org.bluez.Battery1", {"Percentage": 65}, [])
            )
        )
        self.assertTrue(
            redmi_bt._is_relevant_bluez_signal(
                "InterfacesAdded", ("/org/bluez/hci0/dev_X", {"org.bluez.Battery1": {}})
            )
        )


if __name__ == "__main__":
    unittest.main()
