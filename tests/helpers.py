"""Dispositivos falsos e utilitários partilhados pelos testes."""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from unittest import mock

import automation
import anker_uvc
import battery_log
import glorious_hid
import redmi_bt
from via_hid import RGBState

NIGHT_PROFILE = {"effect": 1, "brightness": 178, "speed": 127, "hue": 0, "saturation": 0}
GAMING = RGBState(protocol_version=12, brightness=215, effect=18, speed=150, hue=0, saturation=255)
UNLIT = RGBState(protocol_version=12, brightness=178, effect=0, speed=127, hue=0, saturation=0)


def isolate_state(case: unittest.TestCase) -> str:
    """Redireciona todos os ficheiros de estado para um diretório temporário e cala as notificações."""
    tmp = tempfile.mkdtemp(prefix="perifericos-rgb-state-")
    case.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    targets = [
        (automation, "CONFIG_PATH", "automation_config.json"),
        (automation, "PROFILES_PATH", "profiles.json"),
        (automation, "KB_STATE_PATH", "keyboard_state.json"),
        (automation, "OVERRIDE_PATH", "automation_override.json"),
        (glorious_hid, "MOUSE_STATE_PATH", "mouse_state.json"),
        (battery_log, "HISTORY_PATH", "battery_history.json"),
        (redmi_bt, "HEADPHONES_STATE_PATH", "headphones_state.json"),
        (anker_uvc, "WEBCAM_STATE_PATH", "webcam_state.json"),
    ]
    for module, attr, filename in targets:
        patcher = mock.patch.object(module, attr, f"{tmp}/{filename}")
        patcher.start()
        case.addCleanup(patcher.stop)
    notifier = mock.patch.object(automation, "_send_notification")
    case.notifications = notifier.start()
    case.addCleanup(notifier.stop)
    return tmp


class FakeKeyboard:
    """Substitui KeychronRGBDevice: devolve `state` e regista os comandos recebidos em `calls`."""

    state: RGBState = UNLIT
    calls: list[tuple] = []
    mode = "2.4G Keychron Link"

    def __init__(self) -> None:
        self.connection_mode = ""

    def connect(self) -> str:
        self.connection_mode = FakeKeyboard.mode
        return "/dev/fake"

    def get_state(self) -> RGBState:
        return FakeKeyboard.state

    def close(self) -> None:
        pass

    def __getattr__(self, name: str):
        def record(*args):
            FakeKeyboard.calls.append((name, args))

        return record


class FakeMouse:
    """Substitui GloriousMouseDevice: regista os envios de iluminação em `sent`."""

    sent: list[tuple] = []
    conn = "receiver"

    def __init__(self) -> None:
        self.conn_type = ""

    def connect(self) -> str:
        self.conn_type = FakeMouse.conn
        return "/dev/fake"

    def set_lighting(self, *args) -> None:
        FakeMouse.sent.append(args)

    def close(self) -> None:
        pass


def qt_app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def pump(condition, timeout: float = 3.0) -> bool:
    """Processa eventos Qt até `condition()` ser verdadeira (ou esgotar o tempo)."""
    app = qt_app()
    end = time.monotonic() + timeout
    while time.monotonic() < end and not condition():
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    return bool(condition())
