"""Testes da interface com dispositivos falsos (Qt em modo offscreen)."""

import ctypes
import errno
import os
import socket
import time
import types
import unittest
from unittest import mock

try:
    from PySide6.QtCore import QTime
except ImportError:  # pragma: no cover
    raise unittest.SkipTest("PySide6 não está instalado")

import anker_uvc
import app as appmod
import automation
import battery_log
import glorious_hid
import headphones_tab
import mouse_tab
import webcam_tab
from battery_logic import BatteryAlerts
from task_queue import TaskQueue
from via_hid import RGBState

from tests.helpers import isolate_state, pump, qt_app


class SlowKeyboard:
    """Teclado falso em que cada comando demora `delay` segundos; regista o que recebeu."""

    delay = 0.05

    def __init__(self) -> None:
        self.fd: int | None = 1
        self.path = "/dev/fake"
        self.connection_mode = "2.4G Keychron Link"
        self.log: list[tuple] = []
        self.fail: Exception | None = None

    @property
    def is_connected(self) -> bool:
        return self.fd is not None

    def connect(self) -> str:
        return self.path

    def close(self) -> None:
        pass

    def get_state(self) -> RGBState:
        return RGBState(12, 100, 1, 127, 10, 200)

    def get_battery(self) -> int:
        return 77

    def _command(self, name: str, *args) -> None:
        time.sleep(self.delay)
        if self.fail:
            raise self.fail
        self.log.append((name, args))

    def set_brightness(self, value):
        self._command("brightness", value)

    def set_speed(self, value):
        self._command("speed", value)

    def set_color(self, hue, sat):
        self._command("color", hue, sat)

    def set_effect(self, effect):
        self._command("effect", effect)

    def apply_and_save_rgb(self, *args):
        self._command("save", *args)


class AbsentMouse:
    fd = None
    conn_type = ""
    is_connected = False
    connection_label = "Desligado"

    def connect(self):
        raise FileNotFoundError("sem rato (teste)")

    def close(self):
        pass

    def poll_battery_frame(self):
        return None


class AbsentWebcam:
    path = None
    connected = False

    def connect(self):
        raise FileNotFoundError("sem webcam (teste)")

    def close(self):
        pass

    def read_all(self):
        raise FileNotFoundError("sem webcam (teste)")


class FakeWebcam:
    """Webcam Anker C200 falsa para testar sincronização, perfis e confirmações."""

    def __init__(self) -> None:
        self.path = "/dev/video0"
        self.connected = True
        self.fov = 78
        self.mic_pickup = 90
        self.horizontal_flip = False
        self.hdr = True
        self.calls: list[tuple] = []
        self.exposure_auto = 0  # arranca em Auto (não listado)
        self.brightness = 128
        self.video_modes = [
            anker_uvc.VideoMode(2560, 1440, "MJPG", 30),
            anker_uvc.VideoMode(1920, 1080, "MJPG", 30),
            anker_uvc.VideoMode(1280, 720, "MJPG", 30),
            anker_uvc.VideoMode(1920, 1080, "H264", 60),
            anker_uvc.VideoMode(1280, 720, "H264", 60),
            anker_uvc.VideoMode(2560, 1440, "H264", 30),
            anker_uvc.VideoMode(640, 480, "YUYV", 30),
        ]
        self.current_video_mode = anker_uvc.VideoMode(1280, 720, "MJPG", 30)
        self.busy_on_video_mode = False
        self.read_all_count = 0
        self.read_vendor_count = 0
        self.refresh_v4l2_count = 0

    def connect(self) -> str:
        self.connected = True
        return self.path

    def close(self) -> None:
        self.connected = False

    def _build_controls(self) -> list[anker_uvc.V4L2ControlInfo]:
        exp_flags = anker_uvc.V4L2_CTRL_FLAG_INACTIVE if self.exposure_auto == 0 else 0
        return [
            anker_uvc.V4L2ControlInfo(
                ctrl_id=anker_uvc.V4L2_CID_BRIGHTNESS,
                ctrl_type=anker_uvc.V4L2_CTRL_TYPE_INTEGER,
                name="Brightness",
                minimum=0,
                maximum=255,
                step=1,
                default_value=128,
                flags=0,
                value=self.brightness,
            ),
            anker_uvc.V4L2ControlInfo(
                ctrl_id=anker_uvc.V4L2_CID_EXPOSURE_AUTO,
                ctrl_type=anker_uvc.V4L2_CTRL_TYPE_MENU,
                name="Auto Exposure",
                minimum=1,
                maximum=1,
                step=1,
                default_value=1,
                flags=0,
                value=self.exposure_auto,
                menu_items=[(1, "Manual Mode")],
            ),
            anker_uvc.V4L2ControlInfo(
                ctrl_id=anker_uvc.V4L2_CID_EXPOSURE_ABSOLUTE,
                ctrl_type=anker_uvc.V4L2_CTRL_TYPE_INTEGER,
                name="Exposure Time, Absolute",
                minimum=1,
                maximum=5000,
                step=1,
                default_value=156,
                flags=exp_flags,
                value=156,
            ),
        ]

    def read_vendor(self) -> dict[str, object]:
        self.read_vendor_count += 1
        return {
            "path": self.path,
            "fov": self.fov,
            "mic_pickup": self.mic_pickup,
            "horizontal_flip": self.horizontal_flip,
        }

    def refresh_v4l2_controls(self, _known) -> list[anker_uvc.V4L2ControlInfo]:
        self.refresh_v4l2_count += 1
        return self._build_controls()

    def read_all(self) -> dict[str, object]:
        self.read_all_count += 1
        return {
            "path": self.path,
            "fov": self.fov,
            "mic_pickup": self.mic_pickup,
            "horizontal_flip": self.horizontal_flip,
            "v4l2_controls": self._build_controls(),
            "video_modes": list(self.video_modes),
            "current_video_mode": self.current_video_mode,
        }

    def set_video_mode(self, mode: anker_uvc.VideoMode) -> anker_uvc.VideoMode:
        if self.busy_on_video_mode:
            raise OSError(errno.EBUSY, "dispositivo ocupado")
        self.current_video_mode = mode
        self.calls.append(("video_mode", mode))
        return mode

    def set_fov(self, fov: int) -> None:
        self.fov = fov
        self.calls.append(("fov", fov))

    def set_mic_pickup(self, deg: int) -> None:
        self.mic_pickup = deg
        self.calls.append(("mic", deg))

    def set_horizontal_flip(self, enabled: bool) -> None:
        self.horizontal_flip = enabled
        self.calls.append(("flip", enabled))

    def set_hdr(self, enabled: bool) -> None:
        self.hdr = enabled
        self.calls.append(("hdr", enabled))

    def set_v4l2_control(self, ctrl_id: int, value: int) -> None:
        self.calls.append(("v4l2", ctrl_id, value))
        if ctrl_id == anker_uvc.V4L2_CID_EXPOSURE_AUTO:
            self.exposure_auto = value
        elif ctrl_id == anker_uvc.V4L2_CID_BRIGHTNESS:
            self.brightness = value

    def apply_quick_profile(self, fov: int, mic_pickup: int, hdr: bool | None, horizontal_flip: bool) -> None:
        self.fov = fov
        self.mic_pickup = mic_pickup
        self.horizontal_flip = horizontal_flip
        if hdr is not None:
            self.hdr = hdr
        self.calls.append(("profile", fov, mic_pickup, hdr, horizontal_flip))

    def factory_reset(self) -> None:
        self.calls.append(("factory_reset",))
        self.connected = False


class FakeHeadphones:
    """Auscultadores falsos: cada operação demora `delay` e regista a ordem e a concorrência."""

    delay = 0.05

    def __init__(self) -> None:
        self.connected = True
        self.mac = "AA:BB:CC:DD:EE:01"
        self.rfcomm_busy = False
        self.ok = True
        self.order: list[str] = []
        self.active = 0
        self.max_active = 0

    def _operation(self, name: str) -> bool:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        time.sleep(self.delay)
        self.order.append(name)
        self.active -= 1
        return self.ok

    def set_anc_mode(self, mode):
        return self._operation(f"anc{mode}")

    def set_eq_preset(self, preset):
        return self._operation(f"eq{preset}")

    def set_dual_connection(self, enabled):
        return self._operation(f"dual{enabled}")

    def apply_anc_and_eq(self, anc, eq):
        ok = self._operation("quick")
        return ok, ok

    def sync_all(self):
        self._operation("sync")
        return {"name": "X", "battery": 55, "anc_mode": 2, "eq_preset": 0x05, "dual_connection": True}


def patch(case: unittest.TestCase, target, name: str, value) -> None:
    patcher = mock.patch.object(target, name, value)
    patcher.start()
    case.addCleanup(patcher.stop)


def isolate_gui(case: unittest.TestCase) -> None:
    """Sem ficheiros reais, sem dispositivos, sem systemd, sem Bluetooth."""
    tmp = isolate_state(case)
    patch(case, appmod, "PROFILES_PATH", os.path.join(tmp, "profiles.json"))
    patch(case, appmod, "KB_STATE_PATH", os.path.join(tmp, "keyboard_state.json"))
    patch(case, mouse_tab, "MOUSE_STATE_PATH", os.path.join(tmp, "mouse_state.json"))
    patch(case, appmod, "KeychronRGBDevice", SlowKeyboard)
    patch(case, mouse_tab, "GloriousMouseDevice", AbsentMouse)
    patch(case, mouse_tab.MouseTab, "_setup_udev_monitor", lambda self: None)
    patch(case, appmod, "is_service_active", lambda: False)
    patch(case, appmod, "set_service_enabled", lambda enabled: (True, ""))
    patch(case, appmod.KeychronRGBWindow, "_monitor_kb_activity", lambda self: None)
    patch(case, appmod.KeychronRGBWindow, "_is_autostart_enabled", lambda self: False)
    patch(case, headphones_tab, "find_connected_redmi_mac", lambda known_mac="": None)
    patch(case, headphones_tab, "read_bluez_battery", lambda mac: None)
    patch(case, headphones_tab, "subscribe_bluez_changes", lambda cb: None)
    patch(case, headphones_tab, "get_audio_profiles", lambda mac: (None, []))
    patch(case, headphones_tab, "set_audio_profile", lambda mac, pid: True)
    patch(case, webcam_tab, "AnkerC200Device", AbsentWebcam)
    patch(case, webcam_tab.WebcamTab, "_setup_udev_monitor", lambda self: None)


class TaskQueueTest(unittest.TestCase):
    def test_runs_in_order_off_the_ui_thread_and_reports_errors(self):
        qt_app()
        tasks = TaskQueue()
        self.addCleanup(tasks.stop)
        done: list[tuple] = []

        def slow():
            time.sleep(0.1)
            return "a"

        def boom():
            raise ValueError("falhou")

        start = time.monotonic()
        tasks.submit(slow, lambda result, exc: done.append((result, exc)))
        tasks.submit(boom, lambda result, exc: done.append((result, type(exc))))
        tasks.submit(lambda: "c")
        self.assertLess(time.monotonic() - start, 0.05)
        self.assertEqual(done, [])
        self.assertTrue(pump(lambda: len(done) == 2))
        self.assertEqual(done, [("a", None), (None, ValueError)])

    def test_stop_can_wait_for_queued_work(self):
        qt_app()
        tasks = TaskQueue()
        ran: list[int] = []
        tasks.submit(lambda: (time.sleep(0.1), ran.append(1)))
        tasks.stop(wait=2.0)
        self.assertEqual(ran, [1])
        self.assertFalse(tasks._thread.is_alive())


class MouseAlertTest(unittest.TestCase):
    def notified(self, settings: tuple[bool, int], readings: list[int]) -> list[int]:
        seen: list[int] = []
        fake = types.SimpleNamespace(device=types.SimpleNamespace(conn_type="receiver"), _alerts=BatteryAlerts())
        with mock.patch.object(mouse_tab, "low_battery_alert_settings", lambda: settings), \
             mock.patch.object(mouse_tab, "notify_battery_event",
                               lambda event, name, pct: seen.append(pct) if event == "low" else None):
            for pct in readings:
                mouse_tab.MouseTab._check_low_battery_alert(fake, pct)
        return seen

    def test_threshold_and_switch_come_from_the_settings(self):
        self.assertEqual(self.notified((True, 35), [50, 34, 33, 41, 30]), [34, 30])
        self.assertEqual(self.notified((False, 20), [15, 10]), [])
        self.assertEqual(self.notified((True, 20), [21, 20, 24, 19, 25, 18]), [20, 18])

    def test_unchanged_mouse_battery_frames_do_not_rewrite_disk(self):
        qt_app()
        isolate_gui(self)

        class ConnectedMouse(AbsentMouse):
            is_connected = True
            conn_type = "receiver"
            connection_label = "2.4G Wireless"
            next_pct = 82

            def connect(self):
                return "/dev/fake"

            def poll_battery_frame(self):
                return self.next_pct

        patch(self, mouse_tab, "GloriousMouseDevice", ConnectedMouse)
        tab = mouse_tab.MouseTab()
        tab._battery_timer.stop()
        self.addCleanup(tab.close_device)

        tab._poll_battery()
        state_mtime = os.stat(mouse_tab.MOUSE_STATE_PATH).st_mtime_ns
        time.sleep(0.02)
        tab._poll_battery()
        self.assertEqual(os.stat(mouse_tab.MOUSE_STATE_PATH).st_mtime_ns, state_mtime)

        ConnectedMouse.next_pct = 81
        tab._poll_battery()
        self.assertNotEqual(os.stat(mouse_tab.MOUSE_STATE_PATH).st_mtime_ns, state_mtime)


class MouseCableTransitionTest(unittest.TestCase):
    def test_unplugging_cable_updates_status_and_battery_immediately_without_timer(self):
        qt_app()
        isolate_gui(self)

        rec_local, rec_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        usb_local, usb_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(rec_local.close)
        self.addCleanup(rec_peer.close)
        self.addCleanup(usb_local.close)
        self.addCleanup(usb_peer.close)

        available: dict[str, str] = {"receiver": "/dev/fake-rec"}
        fd_sources = {
            "/dev/fake-rec": rec_local.fileno(),
            "/dev/fake-usb": usb_local.fileno(),
        }

        real_open = os.open

        def fake_open(path: str, *args) -> int:
            if path not in fd_sources:
                return real_open(path, *args)
            fd = os.dup(fd_sources[path])
            os.set_blocking(fd, False)
            return fd

        patch(self, mouse_tab, "GloriousMouseDevice", glorious_hid.GloriousMouseDevice)
        patch(self, glorious_hid, "find_glorious_hidraw_paths", lambda: dict(available))
        patch(self, glorious_hid.os, "open", fake_open)

        tab = mouse_tab.MouseTab()
        # Paramos o QTimer periódico: toda a reação tem de vir de QSocketNotifier / hotplug.
        tab._battery_timer.stop()
        self.addCleanup(tab.close_device)

        updates: list[tuple[int | None, str]] = []
        tab.batteryUpdated.connect(
            lambda: updates.append((tab.state.battery_pct, tab.device.conn_type))
        )

        # 1. Leitura passiva inicial em 2.4G (39%)
        rec_peer.send(bytes([0x06, 0xFB, 39, 0, 0, 0, 0, 0]))
        self.assertTrue(pump(lambda: tab.state.battery_pct == 39))
        self.assertEqual(tab.battery_pct_lbl.text(), "39%")
        self.assertEqual(tab.charging_lbl.text(), "Sem fios (2.4G)")

        # 2. Ligar o cabo USB-C: entra logo em modo de carga e regista charging=True no histórico
        available["usb"] = "/dev/fake-usb"
        tab._refresh_connections()
        self.assertEqual(tab.device.conn_type, "usb")
        self.assertIn("A carregar", tab.charging_lbl.text())
        hist = battery_log.get_device_history("mouse")
        self.assertTrue(hist["samples"][-1]["charging"])

        # 3. Desligar o cabo USB-C: QSocketNotifier deteta o fecho sem depender do timer de 1,5 s
        available.pop("usb")
        usb_peer.close()
        self.assertTrue(pump(lambda: tab.device.conn_type == "receiver"))
        self.assertIn("A aguardar leitura", tab.charging_lbl.text())

        # 4. Primeiro frame 2.4G após desligar o cabo: atualiza a % no próprio instante
        rec_peer.send(bytes([0x06, 0xFB, 95, 1, 0, 0, 0, 0]))
        self.assertTrue(pump(lambda: tab.state.battery_pct == 95))
        self.assertEqual(tab.battery_pct_lbl.text(), "95%")
        self.assertEqual(tab.charging_lbl.text(), "Sem fios (2.4G)")
        self.assertEqual(glorious_hid.load_mouse_state().battery_pct, 95)

        hist = battery_log.get_device_history("mouse")
        self.assertEqual(hist["samples"][-1]["pct"], 95)
        self.assertFalse(hist["samples"][-1]["charging"])
        self.assertIn((95, "receiver"), updates)


class HeadphonesTabTest(unittest.TestCase):
    def setUp(self):
        qt_app()
        isolate_gui(self)
        self.tab = headphones_tab.HeadphonesTab()
        self.tab._battery_timer.stop()
        self.addCleanup(self.tab.close_device)
        pump(lambda: not self.tab._sync_busy)
        self.device = FakeHeadphones()
        self.tab.device = self.device
        self.tab._set_rfcomm_controls_enabled(True)

    def test_reconnecting_triggers_a_sync(self):
        self.tab._on_passive_poll_completed(None, None)
        self.assertFalse(self.tab.eq_combo.isEnabled())
        with mock.patch.object(headphones_tab, "find_connected_redmi_mac", lambda known_mac="": self.device.mac):
            self.tab._on_passive_poll_completed(self.device.mac, 70)
            self.assertTrue(pump(lambda: self.tab.status_lbl.text().startswith("Ligado")))
        self.assertTrue(self.tab.eq_combo.isEnabled())
        self.assertEqual(self.tab.state.battery_pct, 55)
        self.device.order.clear()
        self.tab._on_passive_poll_completed(self.device.mac, 54)
        pump(lambda: False, timeout=0.2)
        self.assertEqual(self.device.order, [])  # já ligados: não volta a sincronizar

    def test_actions_do_not_block_and_run_one_at_a_time_in_order(self):
        self.device.delay = 0.15
        start = time.monotonic()
        self.tab.eq_combo.setCurrentIndex(self.tab.eq_combo.findData(0x05))
        self.tab.set_anc_mode(1)
        self.tab.dual_cb.setChecked(True)
        self.assertLess(time.monotonic() - start, 0.1)
        self.assertTrue(pump(lambda: self.tab.state.dual_connection is True))
        self.assertEqual(self.device.order, ["eq5", "anc1", "dualTrue"])
        self.assertEqual(self.device.max_active, 1)
        self.assertEqual((self.tab.state.eq_preset, self.tab.state.anc_mode), (0x05, 1))

    def test_failure_restores_the_controls_and_explains_why(self):
        self.tab.set_anc_mode(1)
        pump(lambda: self.tab.state.anc_mode == 1)
        self.device.ok, self.device.rfcomm_busy = False, True
        self.tab.set_anc_mode(0)
        self.assertTrue(pump(lambda: "ocupado" in self.tab.feedback_lbl.text()))
        self.assertTrue(self.tab._anc_buttons[1].isChecked())
        self.assertEqual(self.tab.state.anc_mode, 1)
        saved = self.tab.state.eq_preset
        other = next(k for k in headphones_tab.EQ_PRESETS if k != saved)
        self.tab.eq_combo.setCurrentIndex(self.tab.eq_combo.findData(other))
        self.assertTrue(pump(lambda: self.tab.eq_combo.currentData() == saved))


    def test_failed_audio_profile_change_restores_the_list(self):
        profiles = [("a2dp-sink", "A2DP"), ("headset-head-unit", "HFP")]
        self.tab.state.mac = self.device.mac
        with mock.patch.object(headphones_tab, "get_audio_profiles", lambda mac: ("a2dp-sink", profiles)), \
             mock.patch.object(headphones_tab, "set_audio_profile", lambda mac, pid: False):
            self.tab._refresh_audio_profiles(self.device.mac)
            self.tab.audio_combo.setCurrentIndex(1)
            self.assertTrue(pump(lambda: "Erro" in self.tab.feedback_lbl.text()))
        self.assertEqual(self.tab.audio_combo.currentData(), "a2dp-sink")


class MainWindowTest(unittest.TestCase):
    def setUp(self):
        qt_app()
        isolate_gui(self)
        patch(self, appmod.KeychronRGBWindow, "_setup_tray",
              lambda window: (setattr(window, "_tray", None), setattr(window, "_force_quit", False)))
        self.win = appmod.KeychronRGBWindow()
        self.win.mouse_tab._battery_timer.stop()
        self.win.headphones_tab._battery_timer.stop()
        self.addCleanup(self.close_window)
        self.kb = self.win.device
        self.assertTrue(pump(lambda: self.win._kb_battery_pct == 77))

    def close_window(self):
        self.kb.fail = None
        pump(lambda: False, timeout=0.3)
        self.win._force_quit = True
        self.win.close()

    def override(self, device="keyboard"):
        current = automation.load_manual_override()
        entry = current["devices"].get(device) if current else None
        return entry["desired"] if entry else None

    def test_tray_command_switches_every_connected_device(self):
        self.assertTrue(self.win.power_btn.isChecked())
        self.win._set_all_lights(False)
        self.assertTrue(pump(lambda: self.override() == "off"))
        self.assertFalse(self.win.power_btn.isChecked())
        self.assertIsNone(self.override("mouse"))  # rato ausente: fica como estava
        self.win._set_all_lights(False)  # repetir não volta a ligar
        self.assertFalse(self.win.power_btn.isChecked())
        self.win._set_all_lights(True)
        self.assertTrue(pump(lambda: self.override() == "on"))

    def test_keyboard_changes_only_override_the_keyboard_and_record_its_lights(self):
        self.win.brightness_slider.setValue(140)
        self.assertTrue(pump(lambda: self.override() == "on"))
        entry = automation.load_manual_override()["devices"]["keyboard"]
        self.assertEqual(entry["state"]["brightness"], 140)
        self.assertEqual(entry["state"]["effect"], self.win.effect_combo.currentData())
        self.assertIsNone(self.override("mouse"))

    def test_startup_sync_and_battery_arrive_through_the_queue(self):
        self.assertTrue(self.win.status_lbl.text().startswith("Ligado via"))
        self.assertEqual(self.win.brightness_slider.value(), 100)
        with open(appmod.KB_STATE_PATH, encoding="utf-8") as f:
            self.assertIn('"ts"', f.read())  # leitura guardada com data, para o serviço

    def test_dragging_a_slider_never_blocks_and_only_the_latest_value_is_sent(self):
        self.kb.delay = 0.2
        start = time.monotonic()
        for value in (110, 120, 130, 140, 150):
            self.win.brightness_slider.setValue(value)
            self.win._flush_brightness()
        self.assertLess(time.monotonic() - start, 0.1)
        self.assertTrue(pump(lambda: not self.win._kb_latest and self.kb.log[-1:] == [("brightness", (150,))]))
        pump(lambda: False, timeout=0.3)
        sent = [args[0] for name, args in self.kb.log if name == "brightness"]
        self.assertLessEqual(len(sent), 2)
        self.assertEqual(sent[-1], 150)

    def test_manual_adjustment_with_lights_on_is_protected_by_an_override(self):
        self.win._flush_brightness()
        self.assertTrue(pump(lambda: self.override() == "on"))

    def test_adjustment_with_lights_off_does_not_create_an_override(self):
        self.win.power_btn.click()
        self.assertTrue(pump(lambda: self.override() == "off"))
        self.assertEqual(self.kb.log, [("effect", (0,))])
        self.win._flush_brightness()
        pump(lambda: any(name == "brightness" for name, _ in self.kb.log))
        pump(lambda: False, timeout=0.1)
        self.assertEqual(self.override(), "off")

    def test_commands_keep_the_order_in_which_they_were_requested(self):
        self.win.effect_combo.setCurrentIndex(self.win.effect_combo.findData(8))
        self.win._flush_speed()
        self.assertTrue(pump(lambda: len(self.kb.log) == 2))
        self.assertEqual([name for name, _ in self.kb.log], ["effect", "speed"])

    def test_applying_a_profile_updates_the_controls_and_the_override(self):
        self.win._apply_profile_by_name("Arco-íris")
        self.assertTrue(pump(lambda: "aplicado" in self.win.feedback_lbl.text()))
        self.assertEqual(self.kb.log, [("save", (8, 178, 127, 16, 255))])
        self.assertEqual((self.win.brightness_slider.value(), self.win.effect_combo.currentData()), (178, 8))
        self.assertEqual(self.override(), "on")

    def test_sleeping_keyboard_shows_a_message_instead_of_freezing(self):
        self.kb.fail = TimeoutError("teste")
        start = time.monotonic()
        self.win.effect_combo.setCurrentIndex(self.win.effect_combo.findData(2))
        self.assertLess(time.monotonic() - start, 0.05)
        self.assertTrue(pump(lambda: self.win.status_lbl.text().startswith("Em repouso")))

    def test_battery_limits_and_times_are_saved_from_the_automation_tab(self):
        win = self.win
        self.assertEqual(win.auto_low_threshold_spin.value(), 20)  # valores por omissão
        win.auto_low_threshold_spin.setValue(30)
        win.auto_saver_threshold_spin.setValue(25)
        win.auto_saver_brightness_spin.setValue(10)
        win.auto_low_alert_chk.setChecked(False)
        win.auto_battery_saver_chk.setChecked(True)
        win.auto_end_edit.setTime(QTime(6, 45))
        win._on_auto_settings_changed()
        cfg = automation.load_config()
        self.assertEqual(
            (cfg["low_battery_threshold"], cfg["battery_saver_threshold"], cfg["battery_saver_brightness_pct"]),
            (30, 25, 10),
        )
        self.assertEqual((cfg["low_battery_alert"], cfg["battery_saver_enabled"]), (False, True))
        self.assertEqual((cfg["start_time"], cfg["end_time"]), ("18:00", "06:45"))
        self.assertEqual(automation.low_battery_alert_settings(), (False, 30))

    def test_battery_settings_keep_the_override_but_lighting_settings_clear_it(self):
        self.win._on_auto_settings_changed()  # alinha o ficheiro com o que a janela mostra
        automation.set_manual_override("on")
        self.win.auto_low_threshold_spin.setValue(33)
        self.assertEqual(self.override(), "on")
        self.win.auto_day_off_chk.setChecked(not self.win.auto_day_off_chk.isChecked())
        self.assertIsNone(self.override())

    def test_closing_lets_a_running_command_finish_before_closing_the_device(self):
        events: list[str] = []
        self.kb.delay = 0.2
        self.kb.close = lambda: events.append("close")
        self.kb._command = lambda name, *a: (time.sleep(0.2), events.append(name))
        self.win._flush_speed()
        self.win._force_quit = True
        self.win.close()
        self.assertEqual(events, ["speed", "close"])

    def test_invalid_times_in_the_config_fall_back_to_defaults(self):
        self.assertEqual(appmod.hhmm_to_qtime("7:05", "18:00"), QTime(7, 5))
        self.assertEqual(appmod.hhmm_to_qtime("disparate", "18:00"), QTime(18, 0))
        self.assertEqual(appmod.hhmm_to_qtime(None, "07:30"), QTime(7, 30))


class WebcamTabTest(unittest.TestCase):
    def _make_tab(self, device_cls):
        qt_app()
        isolate_gui(self)
        patch(self, webcam_tab, "AnkerC200Device", device_cls)
        tab = webcam_tab.WebcamTab()
        self.addCleanup(tab.close_device)
        self.assertTrue(pump(lambda: not tab._sync_busy))
        return tab

    def test_disconnected_state_disables_controls_without_errors(self):
        tab = self._make_tab(AbsentWebcam)
        self.assertIn("não detetada", tab.status_lbl.text())
        self.assertFalse(tab.vendor_card.isEnabled())
        self.assertFalse(tab.quick_card.isEnabled())
        self.assertFalse(tab.reset_btn.isEnabled())
        self.assertEqual(tab.feedback_lbl.text(), "")

    def test_sync_populates_controls_and_inactive_v4l2_shows_auto(self):
        tab = self._make_tab(FakeWebcam)
        self.assertEqual(tab.status_lbl.text(), "Ligada · /dev/video0")
        self.assertTrue(tab.vendor_card.isEnabled())
        self.assertTrue(tab._fov_buttons[78].isChecked())
        self.assertTrue(tab._mic_buttons[90].isChecked())
        self.assertFalse(tab.mirror_cb.isChecked())

        exp_entry = tab._v4l2_widgets[anker_uvc.V4L2_CID_EXPOSURE_ABSOLUTE]
        self.assertFalse(exp_entry["widget"].isEnabled())
        self.assertEqual(exp_entry["value_lbl"].text(), "auto")

        bri_entry = tab._v4l2_widgets[anker_uvc.V4L2_CID_BRIGHTNESS]
        self.assertTrue(bri_entry["widget"].isEnabled())
        self.assertEqual(bri_entry["widget"].value(), 128)

    def test_fov_mic_and_quick_profile_buttons_run_via_queue(self):
        tab = self._make_tab(FakeWebcam)
        initial_read_all = tab.device.read_all_count

        tab._fov_buttons[65].click()
        self.assertTrue(pump(lambda: ("fov", 65) in tab.device.calls))
        self.assertEqual(tab.state.fov, 65)
        # Alterar FOV usa read_vendor() em vez de read_all()
        self.assertGreaterEqual(tab.device.read_vendor_count, 1)
        self.assertEqual(tab.device.read_all_count, initial_read_all)

        tab._mic_buttons[0].click()
        self.assertTrue(pump(lambda: ("mic", 0) in tab.device.calls))
        self.assertEqual(tab.state.mic_pickup, 0)

        tab.apply_quick_profile("Espelho (78° · Mirror)")
        self.assertTrue(pump(lambda: ("profile", 78, 90, True, True) in tab.device.calls))
        self.assertTrue(tab.mirror_cb.isChecked())
        self.assertTrue(tab.hdr_cb.isChecked())
        self.assertTrue(tab._fov_buttons[78].isChecked())
        self.assertEqual(tab.device.read_all_count, initial_read_all)

    def test_resolution_combo_changes_mode_and_reverts_on_ebusy(self):
        tab = self._make_tab(FakeWebcam)
        self.assertEqual(tab.resolution_combo.count(), 5)
        self.assertEqual(tab._find_video_mode_index(anker_uvc.VideoMode(640, 480, "YUYV", 30)), -1)
        self.assertEqual(tab._find_video_mode_index(anker_uvc.VideoMode(2560, 1440, "H264", 30)), -1)
        self.assertEqual(
            tab.resolution_combo.currentData(),
            anker_uvc.VideoMode(1280, 720, "MJPG", 30),
        )

        target_2k = anker_uvc.VideoMode(2560, 1440, "MJPG", 30)
        idx_2k = tab._find_video_mode_index(target_2k)
        self.assertGreaterEqual(idx_2k, 0)
        tab.resolution_combo.setCurrentIndex(idx_2k)
        self.assertTrue(pump(lambda: ("video_mode", target_2k) in tab.device.calls))
        self.assertEqual(tab._current_video_mode, target_2k)
        self.assertIn("2560×1440 (2K)", tab.feedback_lbl.text())

        # Quando a câmara está ocupada noutra app (EBUSY), reverte e explica
        tab.device.busy_on_video_mode = True
        h264_mode = anker_uvc.VideoMode(1920, 1080, "H264", 60)
        idx_h264 = tab._find_video_mode_index(h264_mode)
        tab.resolution_combo.setCurrentIndex(idx_h264)
        self.assertTrue(pump(lambda: "ocupada" in tab.feedback_lbl.text()))
        self.assertEqual(tab.resolution_combo.currentData(), target_2k)
        self.assertEqual(tab._current_video_mode, target_2k)

    def test_leaving_unlisted_auto_exposure_prompts_and_respects_cancel_or_confirm(self):
        tab = self._make_tab(FakeWebcam)
        exp_combo = tab._v4l2_widgets[anker_uvc.V4L2_CID_EXPOSURE_AUTO]["widget"]
        self.assertEqual(exp_combo.currentData(), 0)
        self.assertEqual(exp_combo.currentText(), "Automático")

        manual_idx = exp_combo.findData(1)
        self.assertGreaterEqual(manual_idx, 0)

        with mock.patch.object(
            webcam_tab.QMessageBox,
            "question",
            return_value=webcam_tab.QMessageBox.StandardButton.No,
        ):
            exp_combo.setCurrentIndex(manual_idx)
        pump(lambda: False, timeout=0.1)
        self.assertEqual(exp_combo.currentData(), 0)
        self.assertNotIn(("v4l2", anker_uvc.V4L2_CID_EXPOSURE_AUTO, 1), tab.device.calls)

        with mock.patch.object(
            webcam_tab.QMessageBox,
            "question",
            return_value=webcam_tab.QMessageBox.StandardButton.Yes,
        ):
            exp_combo.setCurrentIndex(manual_idx)
        self.assertTrue(pump(lambda: ("v4l2", anker_uvc.V4L2_CID_EXPOSURE_AUTO, 1) in tab.device.calls))
        self.assertTrue(
            pump(lambda: tab._v4l2_widgets[anker_uvc.V4L2_CID_EXPOSURE_ABSOLUTE]["widget"].isEnabled())
        )

    def test_factory_reset_requires_confirmation_and_clears_saved_hdr(self):
        tab = self._make_tab(FakeWebcam)
        tab.set_hdr(False)
        self.assertTrue(pump(lambda: ("hdr", False) in tab.device.calls))
        self.assertFalse(anker_uvc.load_webcam_state().hdr)

        with mock.patch.object(
            webcam_tab.QMessageBox,
            "question",
            return_value=webcam_tab.QMessageBox.StandardButton.No,
        ):
            tab.reset_btn.click()
        pump(lambda: False, timeout=0.1)
        self.assertNotIn(("factory_reset",), tab.device.calls)

        with mock.patch.object(
            webcam_tab.QMessageBox,
            "question",
            return_value=webcam_tab.QMessageBox.StandardButton.Yes,
        ):
            tab.reset_btn.click()
        self.assertTrue(pump(lambda: ("factory_reset",) in tab.device.calls))
        tab._reset_reconnect_timer.stop()
        self.assertIsNone(anker_uvc.load_webcam_state().hdr)


class SingleInstanceTest(unittest.TestCase):
    def test_second_instance_asks_the_first_to_show_its_window(self):
        qt_app()
        shown: list[int] = []
        first = appmod.SingleInstance()
        self.assertTrue(first.acquire())
        self.addCleanup(first.close)
        first.listen(lambda: shown.append(1))

        second = appmod.SingleInstance()
        self.assertFalse(second.acquire())
        self.assertTrue(second.ask_running_instance_to_show())
        self.assertTrue(pump(lambda: shown == [1]))

        first.close()
        self.assertFalse(os.path.exists(first.sock_path))
        third = appmod.SingleInstance()
        self.assertTrue(third.acquire())  # bloqueio libertado
        third.close()


if __name__ == "__main__":
    unittest.main()
