import json
import os
import time
import unittest
from datetime import date, datetime
from unittest import mock

import automation
from glorious_hid import MouseState
from via_hid import RGBState

from tests.helpers import GAMING, NIGHT_PROFILE, UNLIT, FakeKeyboard, FakeMouse, isolate_state

CFG = dict(automation.DEFAULT_CONFIG)


class SolarTest(unittest.TestCase):
    def assert_close(self, got: datetime, hhmm: str, tolerance_min: int = 4):
        h, m = map(int, hhmm.split(":"))
        diff = abs((got.hour * 60 + got.minute) - (h * 60 + m))
        self.assertLessEqual(diff, tolerance_min, f"{got:%H:%M} vs {hhmm} UTC")

    def test_sun_times_for_maia_match_reference_values(self):
        # Valores de referência (UTC) para a zona do Porto.
        reference = {
            date(2026, 12, 11): ("07:49", "17:05"),
            date(2026, 6, 21): ("05:01", "20:10"),
            date(2026, 3, 20): ("06:38", "18:46"),
        }
        for day, (sunrise, sunset) in reference.items():
            lat, lon = automation.MAIA_LAT, automation.MAIA_LON
            self.assert_close(automation._solar_event_utc(day, lat, lon, True), sunrise)
            self.assert_close(automation._solar_event_utc(day, lat, lon, False), sunset)


class ScheduleTest(unittest.TestCase):
    def at(self, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, 11, hour, minute).astimezone()

    def test_fixed_schedule_crossing_midnight(self):
        cfg = {"mode": "fixed", "start_time": "18:00", "end_time": "07:30"}
        self.assertTrue(automation.is_night_now(cfg, self.at(23))[0])
        self.assertTrue(automation.is_night_now(cfg, self.at(7, 29))[0])
        self.assertFalse(automation.is_night_now(cfg, self.at(7, 30))[0])
        self.assertFalse(automation.is_night_now(cfg, self.at(12))[0])

    def test_invalid_time_falls_back_to_that_fields_default(self):
        cfg = {"mode": "fixed", "start_time": "18:00", "end_time": "disparate"}
        night, label = automation.is_night_now(cfg, self.at(12))
        self.assertFalse(night)
        self.assertEqual(label, "Horário 18:00–07:30")
        cfg = {"mode": "fixed", "start_time": "25:99", "end_time": "07:30"}
        self.assertEqual(automation.is_night_now(cfg, self.at(12))[1], "Horário 18:00–07:30")


class LowBatterySettingsTest(unittest.TestCase):
    def test_defaults_config_and_invalid_values(self):
        self.assertEqual(automation.low_battery_alert_settings({}), (True, 20))
        cfg = {"low_battery_alert": False, "low_battery_threshold": 35}
        self.assertEqual(automation.low_battery_alert_settings(cfg), (False, 35))
        self.assertEqual(automation.low_battery_alert_settings({"low_battery_threshold": "x"}), (True, 20))


class KeyboardApplyTest(unittest.TestCase):
    def setUp(self):
        for target, value in (
            ("KeychronRGBDevice", FakeKeyboard),
            ("load_profile", lambda name: dict(NIGHT_PROFILE)),
            ("_kb_last_lit", None),
            ("_kb_pre_saver_bri", None),
        ):
            patcher = mock.patch.object(automation, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        FakeKeyboard.state, FakeKeyboard.calls, FakeKeyboard.mode = UNLIT, [], "2.4G Keychron Link"

    def test_night_profile_is_applied_without_override(self):
        FakeKeyboard.state = GAMING
        self.assertEqual(automation._apply_keyboard("on", CFG)[0], True)
        self.assertIn(("set_effect", (1,)), FakeKeyboard.calls)
        self.assertIn(("set_brightness", (178,)), FakeKeyboard.calls)

    def test_override_keeps_what_the_user_chose(self):
        FakeKeyboard.state = GAMING
        self.assertEqual(automation._apply_keyboard("on", CFG, keep_current=True)[0], True)
        self.assertEqual(FakeKeyboard.calls, [])

    def test_override_with_lights_off_and_no_memory_uses_night_profile(self):
        automation._apply_keyboard("on", CFG, keep_current=True)
        self.assertIn(("set_effect", (1,)), FakeKeyboard.calls)

    def test_override_restores_lights_as_they_were_after_screen_lock(self):
        FakeKeyboard.state = GAMING
        automation._apply_keyboard("off", CFG)  # bloqueio: apaga e memoriza o estado aceso
        self.assertEqual(FakeKeyboard.calls, [("set_effect", (0,))])
        FakeKeyboard.state, FakeKeyboard.calls = UNLIT, []
        automation._apply_keyboard("on", CFG, keep_current=True)  # desbloqueio com override
        self.assertEqual(
            FakeKeyboard.calls,
            [
                ("set_effect", (18,)),
                ("set_brightness", (215,)),
                ("set_speed", (150,)),
                ("set_color", (0, 255)),
            ],
        )

    def test_override_restores_saved_lights_when_the_service_has_no_memory(self):
        saved = {"effect": 7, "brightness": 90, "speed": 60, "hue": 120, "saturation": 200}
        automation._apply_keyboard(
            "on", CFG, keep_current=True, restore={"desired": "on", "ts": time.time(), "state": saved}
        )  # p. ex. depois de reiniciar o serviço com o teclado apagado
        self.assertEqual(
            FakeKeyboard.calls,
            [("set_effect", (7,)), ("set_brightness", (90,)), ("set_speed", (60,)), ("set_color", (120, 200))],
        )

    def test_override_restore_prefers_the_most_recent_record(self):
        saved = {"effect": 7, "brightness": 90, "speed": 60, "hue": 120, "saturation": 200}
        FakeKeyboard.state = GAMING
        automation._apply_keyboard("off", CFG)  # o serviço leu o estado aceso agora mesmo
        FakeKeyboard.state, FakeKeyboard.calls = UNLIT, []
        older = {"desired": "on", "ts": time.time() - 60, "state": saved}
        automation._apply_keyboard("on", CFG, keep_current=True, restore=older)
        self.assertIn(("set_effect", (18,)), FakeKeyboard.calls)
        FakeKeyboard.calls = []
        newer = {"desired": "on", "ts": time.time() + 60, "state": saved}
        automation._apply_keyboard("on", CFG, keep_current=True, restore=newer)
        self.assertIn(("set_effect", (7,)), FakeKeyboard.calls)

    def test_off_still_turns_lights_off_under_override(self):
        FakeKeyboard.state = GAMING
        automation._apply_keyboard("off", CFG, keep_current=True)
        self.assertEqual(FakeKeyboard.calls, [("set_effect", (0,))])

    def test_saver_limits_brightness_only_when_wireless(self):
        FakeKeyboard.state = GAMING
        automation._apply_keyboard("on", CFG, saver=True)
        self.assertIn(("set_brightness", (38,)), FakeKeyboard.calls)  # 15% de 255
        FakeKeyboard.calls, FakeKeyboard.mode = [], "USB-C"
        automation._apply_keyboard("on", CFG, saver=True)
        self.assertIn(("set_brightness", (178,)), FakeKeyboard.calls)


    def test_saver_also_limits_brightness_under_override_and_restores_it(self):
        FakeKeyboard.state = GAMING  # brilho 215
        automation._apply_keyboard("on", CFG, keep_current=True, saver=True)
        self.assertEqual(FakeKeyboard.calls, [("set_brightness", (38,))])
        FakeKeyboard.state = RGBState(12, 38, 18, 150, 0, 255)
        FakeKeyboard.calls = []
        automation._apply_keyboard("on", CFG, keep_current=True, saver=True)
        self.assertEqual(FakeKeyboard.calls, [])  # já limitado: nada a fazer
        automation._apply_keyboard("on", CFG, keep_current=True, saver=False)
        self.assertEqual(FakeKeyboard.calls, [("set_brightness", (215,))])

    def test_saver_limits_brightness_when_restoring_lights_under_override(self):
        FakeKeyboard.state = GAMING
        automation._apply_keyboard("off", CFG)
        FakeKeyboard.state, FakeKeyboard.calls = UNLIT, []
        automation._apply_keyboard("on", CFG, keep_current=True, saver=True)
        self.assertIn(("set_effect", (18,)), FakeKeyboard.calls)
        self.assertIn(("set_brightness", (38,)), FakeKeyboard.calls)


class MouseApplyTest(unittest.TestCase):
    def setUp(self):
        self.saved = []
        state = MouseState(effect=2, brightness=40, speed=30, color=(1, 2, 3), battery_pct=80)
        profile = {**NIGHT_PROFILE, "mouse": {"effect": 4, "brightness": 90, "speed": 50, "color": [9, 9, 9]}}
        for target, value in (
            ("GloriousMouseDevice", FakeMouse),
            ("load_mouse_state", lambda: state),
            ("save_mouse_state", self.saved.append),
            ("load_profile", lambda name: profile),
        ):
            patcher = mock.patch.object(automation, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        FakeMouse.sent, FakeMouse.conn = [], "receiver"

    def test_profile_mouse_section_is_used_without_override(self):
        self.assertEqual(automation._apply_mouse("on", CFG), (True, "receiver"))
        self.assertEqual(FakeMouse.sent, [(4, 90, 50, (9, 9, 9))])

    def test_override_uses_the_users_saved_state(self):
        automation._apply_mouse("on", CFG, use_profile=False)
        self.assertEqual(FakeMouse.sent, [(2, 40, 30, (1, 2, 3))])

    def test_saver_limits_brightness_but_keeps_the_saved_one(self):
        automation._apply_mouse("on", CFG, use_profile=False, saver=True)
        self.assertEqual(FakeMouse.sent, [(2, 15, 30, (1, 2, 3))])
        self.assertEqual(self.saved[-1].brightness, 40)

    def test_off_remembers_the_last_active_effect(self):
        automation._apply_mouse("off", CFG)
        self.assertEqual(FakeMouse.sent[0][:2], (0, 0))
        self.assertEqual((self.saved[-1].effect, self.saved[-1].last_active_effect), (0, 2))

    def test_failure_reports_the_reason(self):
        with mock.patch.object(FakeMouse, "connect", side_effect=FileNotFoundError("sem rato")):
            self.assertEqual(automation._apply_mouse("on", CFG), (False, "sem rato"))

    def test_desired_state_passes_override_and_saver_to_each_device(self):
        seen = {}
        with mock.patch.object(automation, "_apply_keyboard", lambda d, c, **kw: seen.update(kb=kw) or (True, "x")), \
             mock.patch.object(automation, "_apply_mouse", lambda d, c, **kw: seen.update(mouse=kw) or (True, "x")):
            automation._apply_desired_state(
                "on", CFG, manual_override=True, saver={"keyboard": True, "mouse": False}
            )
        self.assertTrue(seen["kb"]["keep_current"] and seen["kb"]["saver"])
        self.assertFalse(seen["mouse"]["use_profile"] or seen["mouse"]["saver"])


class StateFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = isolate_state(self)

    def write_kb(self, pct: int, age_hours: float | None):
        data = {"battery_pct": pct}
        if age_hours is not None:
            data["ts"] = time.time() - age_hours * 3600
        with open(automation.KB_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_keyboard_reading_is_ignored_when_old(self):
        self.assertIsNone(automation._fresh_kb_battery_pct())
        self.write_kb(15, 0.1)
        self.assertEqual(automation._fresh_kb_battery_pct(), 15)
        self.write_kb(15, 8)
        self.assertIsNone(automation._fresh_kb_battery_pct())
        self.write_kb(15, None)  # ficheiro de uma versão anterior: vale a data do ficheiro
        self.assertEqual(automation._fresh_kb_battery_pct(), 15)

    def test_saver_needs_a_recent_reading(self):
        cfg = {**CFG, "battery_saver_enabled": True, "battery_saver_threshold": 20}
        off = {"keyboard": False, "mouse": False}
        self.write_kb(15, 0.1)
        old = MouseState(battery_pct=10, battery_ts=time.time() - 8 * 3600)
        with mock.patch.object(automation, "load_mouse_state", lambda: old):
            self.assertEqual(automation._battery_saver_wanted(cfg, off), {"keyboard": True, "mouse": False})
        fresh = MouseState(battery_pct=10, battery_ts=time.time())
        with mock.patch.object(automation, "load_mouse_state", lambda: fresh):
            self.assertTrue(automation._battery_saver_wanted(cfg, off)["mouse"])
            disabled = {**cfg, "battery_saver_enabled": False}
            self.assertEqual(automation._battery_saver_wanted(disabled, off), off)

    def test_identical_override_is_not_rewritten(self):
        automation.set_manual_override("on", CFG)
        first = os.stat(automation.OVERRIDE_PATH).st_mtime_ns
        time.sleep(0.02)
        automation.set_manual_override("on", CFG)
        self.assertEqual(os.stat(automation.OVERRIDE_PATH).st_mtime_ns, first)
        automation.set_manual_override("off", CFG)
        devices = automation.load_manual_override()["devices"]
        self.assertEqual({name: entry["desired"] for name, entry in devices.items()},
                         {"keyboard": "off", "mouse": "off"})
        automation.set_manual_override(None)
        self.assertIsNone(automation.load_manual_override())

    def test_override_is_kept_per_device(self):
        lights = {"effect": 18, "brightness": 215, "speed": 150, "hue": 0, "saturation": 255}
        automation.set_manual_override("on", CFG, device="keyboard", state=lights)
        current = automation.load_manual_override()
        self.assertEqual(list(current["devices"]), ["keyboard"])
        self.assertEqual(current["devices"]["keyboard"]["state"], lights)
        automation.set_manual_override("off", CFG, device="mouse")
        first = os.stat(automation.OVERRIDE_PATH).st_mtime_ns
        time.sleep(0.02)
        automation.set_manual_override("on", CFG, device="keyboard", state=lights)  # igual: não reescreve
        self.assertEqual(os.stat(automation.OVERRIDE_PATH).st_mtime_ns, first)
        automation.set_manual_override("on", CFG, device="keyboard", state={**lights, "brightness": 90})
        current = automation.load_manual_override()
        self.assertEqual(current["devices"]["keyboard"]["state"]["brightness"], 90)
        self.assertEqual(current["devices"]["mouse"]["desired"], "off")
        automation.set_manual_override(None, device="keyboard")
        self.assertEqual(list(automation.load_manual_override()["devices"]), ["mouse"])
        automation.set_manual_override(None, device="mouse")
        self.assertFalse(os.path.exists(automation.OVERRIDE_PATH))

    def test_override_of_another_phase_is_not_reused(self):
        automation.atomic_write_json(
            automation.OVERRIDE_PATH,
            {"phase": "outra", "devices": {"mouse": {"desired": "off"}}},
        )
        automation.set_manual_override("on", CFG, device="keyboard")
        self.assertEqual(list(automation.load_manual_override()["devices"]), ["keyboard"])

    def test_old_override_file_counts_for_both_devices(self):
        automation.atomic_write_json(automation.OVERRIDE_PATH, {"desired": "on", "phase": "day", "ts": 1.0})
        current = automation.load_manual_override()
        self.assertEqual(current["phase"], "day")
        self.assertEqual({n: e["desired"] for n, e in current["devices"].items()},
                         {"keyboard": "on", "mouse": "on"})
        automation.atomic_write_json(automation.OVERRIDE_PATH, {"devices": {"keyboard": {"desired": "?"}}})
        self.assertIsNone(automation.load_manual_override())

    def test_plan_decides_each_device_separately(self):
        override = {"phase": "night", "devices": {"keyboard": {"desired": "off", "ts": 0.0}}}
        self.assertEqual(
            automation.plan_devices(CFG, locked=False, night=True, override=override),
            {"keyboard": ("off", "override"), "mouse": ("on", "auto")},
        )
        self.assertEqual(
            automation.plan_devices(CFG, locked=True, night=True, override=override),
            {"keyboard": ("off", "lock"), "mouse": ("off", "lock")},
        )
        day = {**CFG, "turn_off_during_day": False, "control_mouse": True}
        on = {"phase": "day", "devices": {"mouse": {"desired": "on", "ts": 0.0}}}
        self.assertEqual(automation.plan_devices(day, False, False, on), {"mouse": ("on", "override")})
        self.assertEqual(
            automation.plan_devices({**CFG, "control_mouse": False, "turn_off_during_day": True}, False, False, on),
            {"keyboard": ("off", "auto")},
        )
        # 'on' por override e 'on' do perfil noturno são aplicações diferentes; 'off' é sempre igual.
        self.assertNotEqual(automation._applied_key("on", "override"), automation._applied_key("on", "auto"))
        self.assertEqual(automation._applied_key("off", "lock"), automation._applied_key("off", "auto"))

    def test_identical_config_is_not_rewritten(self):
        automation.save_config(CFG)
        first = os.stat(automation.CONFIG_PATH).st_mtime_ns
        time.sleep(0.02)
        automation.save_config(dict(CFG))
        self.assertEqual(os.stat(automation.CONFIG_PATH).st_mtime_ns, first)
        updated = {**CFG, "low_battery_threshold": 35}
        automation.save_config(updated)
        self.assertNotEqual(os.stat(automation.CONFIG_PATH).st_mtime_ns, first)
        self.assertEqual(automation.load_config()["low_battery_threshold"], 35)

    def test_screen_lock_query_uses_gio_dbus_without_spawning_gdbus(self):
        class FakeVariant:
            def unpack(self):
                return (True,)

        class FakeBus:
            def call_sync(self, *args):
                return FakeVariant()

        fake_gio = mock.MagicMock()
        fake_glib = mock.MagicMock()
        with mock.patch.object(automation, "_get_session_bus", return_value=(FakeBus(), fake_gio, fake_glib)), \
             mock.patch.object(automation.subprocess, "run", side_effect=AssertionError("não deve chamar gdbus")):
            self.assertTrue(automation.query_screen_locked())


if __name__ == "__main__":
    unittest.main()
