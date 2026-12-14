import os
import socket
import subprocess
import sys
import threading
import time
import unittest

from unittest import mock

import glorious_hid
import shared_utils
import via_hid
from glorious_hid import (
    GloriousMouseDevice,
    MouseState,
    build_lighting_reports,
    build_performance_reports,
)
from shared_utils import hid_lock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def packet(values: list[int]) -> bytes:
    return bytes(values + [0] * (32 - len(values)))


class ViaTransferTest(unittest.TestCase):
    """O hidraw é substituído por um socketpair que preserva os limites dos pacotes."""

    def setUp(self):
        self.ours, self.keyboard = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(self.ours.close)
        self.addCleanup(self.keyboard.close)
        self.device = via_hid.KeychronRGBDevice()
        self.device.fd = self.ours.fileno()
        self.addCleanup(setattr, self.device, "fd", None)

    def answer_with(self, *packets: bytes) -> threading.Thread:
        def run():
            self.keyboard.recv(64)
            for item in packets:
                self.keyboard.send(item)

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join)
        return thread

    def test_late_answer_to_another_read_is_ignored(self):
        self.answer_with(packet([8, 3, 1, 200]), packet([8, 3, 2, 7]))
        self.assertEqual(self.device._xfer([8, 3, 2], timeout=1.0)[:4], [8, 3, 2, 7])

    def test_commands_without_echo_still_work(self):
        self.answer_with(packet([1, 0, 12]))
        self.assertEqual(self.device._xfer([1], timeout=1.0)[:3], [1, 0, 12])

    def test_only_a_wrong_answer_times_out(self):
        self.answer_with(packet([8, 3, 1, 200]))
        with self.assertRaises(TimeoutError):
            self.device._xfer([8, 3, 2], timeout=0.2)


class HidLockTest(unittest.TestCase):
    @staticmethod
    def time_to_lock(device: str) -> float:
        start = time.monotonic()
        with hid_lock(device):
            with hid_lock(device):  # reentrante na mesma thread
                pass
        return time.monotonic() - start

    def test_devices_do_not_block_each_other_between_threads(self):
        started = threading.Event()

        def hold():
            with hid_lock("keyboard"):
                started.set()
                time.sleep(0.4)

        thread = threading.Thread(target=hold)
        thread.start()
        started.wait()
        mouse, keyboard = self.time_to_lock("mouse"), self.time_to_lock("keyboard")
        thread.join()
        self.assertLess(mouse, 0.1)
        self.assertGreater(keyboard, 0.25)

    def test_devices_do_not_block_each_other_between_processes(self):
        code = (
            "import sys, time; sys.path.insert(0, sys.argv[1]); from shared_utils import hid_lock\n"
            "with hid_lock('keyboard'):\n    print('held', flush=True); time.sleep(0.5)"
        )
        child = subprocess.Popen([sys.executable, "-c", code, PROJECT_ROOT], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        child.stdout.readline()
        mouse, keyboard = self.time_to_lock("mouse"), self.time_to_lock("keyboard")
        child.wait()
        self.assertLess(mouse, 0.1)
        self.assertGreater(keyboard, 0.25)


class AtomicWriteTest(unittest.TestCase):
    def test_writes_json_and_leaves_no_temp_files(self):
        folder = os.environ["XDG_RUNTIME_DIR"]
        path = os.path.join(folder, "atomic.json")
        shared_utils.atomic_write_json(path, {"a": 1})
        shared_utils.atomic_write_json(path, {"a": 2})
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read().replace(" ", "").replace("\n", ""), '{"a":2}')
        self.assertEqual([n for n in os.listdir(folder) if n.startswith(".tmp_")], [])

    def test_write_json_if_changed_suppresses_identical_writes(self):
        folder = os.environ["XDG_RUNTIME_DIR"]
        path = os.path.join(folder, "if_changed.json")
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.assertTrue(shared_utils.write_json_if_changed(path, {"a": 1, "b": [2, 3]}))
        first_mtime = os.stat(path).st_mtime_ns
        time.sleep(0.02)
        # Cache quente: não reescreve
        self.assertFalse(shared_utils.write_json_if_changed(path, {"a": 1, "b": [2, 3]}))
        self.assertEqual(os.stat(path).st_mtime_ns, first_mtime)
        # Cache fria (outro processo / arranque): lê e confirma que já é igual sem reescrever
        shared_utils._JSON_CACHE.clear()
        self.assertFalse(shared_utils.write_json_if_changed(path, {"a": 1, "b": [2, 3]}))
        self.assertEqual(os.stat(path).st_mtime_ns, first_mtime)
        # Conteúdo diferente: grava
        self.assertTrue(shared_utils.write_json_if_changed(path, {"a": 2, "b": [2, 3]}))
        self.assertNotEqual(os.stat(path).st_mtime_ns, first_mtime)


class MouseReportsTest(unittest.TestCase):
    def test_lighting_reports_per_connection(self):
        usb = build_lighting_reports(4, 50, 50, (255, 0, 10), "usb")
        self.assertEqual(len(usb), 1)
        self.assertEqual(usb[0][:5], bytes([0x03, 0x02, 0xFA, 1, 4]))
        self.assertEqual(usb[0][16:19], bytes([255, 0, 10]))  # cor no offset 11 dos dados
        wireless = build_lighting_reports(4, 50, 50, (255, 0, 10), "receiver")
        self.assertEqual([r[3] for r in wireless], [0, 1, 2])
        self.assertTrue(all(len(r) == 64 and r[2] == 0xFB for r in wireless))
        self.assertEqual(wireless[0][11:14], bytes([255, 0, 10]))  # cor no offset 5 dos dados

    def test_zero_brightness_turns_leds_off(self):
        self.assertEqual(build_lighting_reports(0, 0, 50, (0, 0, 0), "usb")[0][6], 0)
        self.assertEqual(build_lighting_reports(4, 3, 50, (0, 0, 0), "usb")[0][6], 1)
        self.assertEqual(build_lighting_reports(4, 100, 50, (0, 0, 0), "usb")[0][6], 20)

    def test_performance_reports_validate_input(self):
        stages = [(800, (1, 2, 3)), (1600, (4, 5, 6))]
        usb = build_performance_reports(stages, 1, 1000, "usb")
        self.assertEqual(usb[0][4:9], bytes([1, 2, 1, 2, 4]))  # nível ativo, n.º níveis, LOD, debounce, polling
        self.assertEqual(usb[0][16:21], bytes([16, 0, 1, 2, 3]))  # 800 DPI / 50 = 16
        self.assertEqual(len(build_performance_reports(stages, 0, 500, "receiver")), 4)
        with self.assertRaises(ValueError):
            build_performance_reports(stages, 0, 333, "usb")
        with self.assertRaises(ValueError):
            build_performance_reports([], 0, 1000, "usb")

    def test_state_round_trip_keeps_battery_timestamp(self):
        state = MouseState(effect=0, last_active_effect=6, battery_pct=40, battery_ts=123.5)
        loaded = MouseState.from_dict(state.to_dict())
        self.assertEqual((loaded.effect, loaded.last_active_effect, loaded.battery_ts), (0, 6, 123.5))
        self.assertIsNone(MouseState.from_dict({"battery_ts": "x"}).battery_ts)


class GloriousDualConnectionTest(unittest.TestCase):
    def test_keeps_receiver_open_while_cabled_and_reads_first_frame_on_unplug(self):
        rec_local, rec_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        usb_local, usb_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.addCleanup(rec_local.close)
        self.addCleanup(rec_peer.close)
        self.addCleanup(usb_local.close)
        self.addCleanup(usb_peer.close)
        rec_local.setblocking(False)
        usb_local.setblocking(False)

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

        dev = GloriousMouseDevice()
        self.addCleanup(dev.close)
        with mock.patch.object(glorious_hid, "find_glorious_hidraw_paths", lambda: dict(available)), \
             mock.patch.object(glorious_hid.os, "open", fake_open):
            dev.connect()
            self.assertEqual(dev.conn_type, "receiver")
            initial_rec_fd = dev.receiver_fd
            self.assertIsNotNone(initial_rec_fd)

            # Ligar o cabo USB-C não fecha o descritor do receiver 2.4G
            available["usb"] = "/dev/fake-usb"
            self.assertTrue(dev.sync_connections())
            self.assertEqual(dev.conn_type, "usb")
            self.assertEqual(dev.fd, dev.usb_fd)
            self.assertEqual(dev.receiver_fd, initial_rec_fd)

            # Desligar o cabo + frame imediato de bateria emitido no receiver 2.4G
            available.pop("usb")
            usb_peer.close()
            rec_peer.send(bytes([0x06, 0xFB, 96, 1, 0, 0, 0, 0]))

            pct = dev.poll_battery_frame()
            self.assertEqual(pct, 96)
            self.assertEqual(dev.conn_type, "receiver")
            self.assertIsNone(dev.usb_fd)
            self.assertEqual(dev.fd, initial_rec_fd)


if __name__ == "__main__":
    unittest.main()
