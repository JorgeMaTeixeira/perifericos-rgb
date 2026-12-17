#!/usr/bin/env python3
"""Aplicação desktop em tema escuro para controlar o RGB do Keychron V6 Max."""

from __future__ import annotations

from collections import deque
import colorsys
import fcntl
import json
import os
import select
import socket
import sys
import threading
import time
from typing import Callable

from PySide6.QtCore import QRect, QSocketNotifier, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QSystemTrayIcon,
    QTabWidget,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from anker_uvc import FOV_PRESETS, MIC_MODES, QUICK_PROFILES
from automation import (
    get_sun_times,
    is_service_active,
    load_config as load_auto_config,
    low_battery_alert_settings,
    notify_battery_event,
    save_config as save_auto_config,
    set_manual_override,
    set_service_enabled,
)
from battery_dialog import BatteryHistoryDialog
from battery_log import format_battery_summary, record_battery
from battery_logic import BatteryAlerts, saver_should_be_active
from headphones_tab import HeadphonesTab
from mouse_tab import MouseTab
from shared_utils import atomic_write_json, find_input_events, write_json_if_changed
from task_queue import TaskQueue
from webcam_tab import WebcamTab
from via_hid import (
    DONGLE_PRODUCT_ID as KB_DONGLE_PID,
    EFFECTS,
    PRODUCT_ID as KB_USB_PID,
    VENDOR_ID as KB_VID,
    KeychronRGBDevice,
)

PROFILES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "profiles.json")
KB_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keyboard_state.json")
KB_BATTERY_TS_REFRESH_SEC = 1800.0
DEFAULT_WINDOW_WIDTH = 767
DEFAULT_WINDOW_HEIGHT = 846

DEFAULT_PROFILES: dict[str, dict[str, int]] = {
    "Trabalho (Branco 60%)": {"effect": 1, "brightness": 153, "speed": 127, "hue": 0, "saturation": 0},
    "Noite (Âmbar 20%)": {"effect": 1, "brightness": 51, "speed": 127, "hue": 21, "saturation": 255},
    "Arco-íris": {"effect": 8, "brightness": 178, "speed": 127, "hue": 16, "saturation": 255},
    "Gaming (Reativo Vermelho)": {"effect": 18, "brightness": 215, "speed": 150, "hue": 0, "saturation": 255},
}

COLOR_PRESETS: list[tuple[str, int, int, str]] = [
    ("Branco", 0, 0, "#ffffff"),
    ("Vermelho", 0, 255, "#ff3b30"),
    ("Laranja", 21, 255, "#ff7b00"),
    ("Amarelo", 42, 255, "#ffd60a"),
    ("Verde", 85, 255, "#30d158"),
    ("Ciano", 128, 255, "#32d4de"),
    ("Azul", 170, 255, "#0a84ff"),
    ("Roxo", 191, 255, "#bf5af2"),
    ("Rosa", 224, 255, "#ff375f"),
]

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #121418;
    color: #e6e9ef;
    font-family: "Inter", "Ubuntu", "Cantarell", sans-serif;
    font-size: 13px;
}
QFrame#card {
    background-color: #1b1e25;
    border: 1px solid #2b303b;
    border-radius: 12px;
}
QLabel#title {
    font-size: 18px;
    font-weight: 700;
    color: #ffffff;
}
QLabel#subtitle {
    font-size: 12px;
    color: #9aa3b2;
}
QLabel#sectionTitle {
    font-size: 12px;
    font-weight: 600;
    color: #9aa3b2;
    text-transform: uppercase;
    letter-spacing: 0.5px;
}
QSpinBox#valueBadge {
    background-color: #252933;
    border: 1px solid #343a47;
    border-radius: 6px;
    padding: 3px 6px;
    font-weight: 600;
    color: #f0f3f8;
    min-width: 48px;
}
QSpinBox#valueBadge:focus {
    border-color: #4f8cff;
}
QSpinBox#valueBadge:disabled {
    color: #636b7a;
    border-color: #282c36;
}
QComboBox {
    background-color: #252933;
    border: 1px solid #343a47;
    border-radius: 8px;
    padding: 8px 12px;
    color: #f0f3f8;
    font-size: 13px;
}
QComboBox:hover {
    border-color: #4f8cff;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: #1b1e25;
    border: 1px solid #343a47;
    selection-background-color: #365999;
    color: #f0f3f8;
    outline: 0;
}
QSlider::groove:horizontal {
    height: 6px;
    background: #2b303b;
    border-radius: 3px;
}
QSlider::sub-page:horizontal {
    background: #4f8cff;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #ffffff;
    border: 2px solid #4f8cff;
    width: 16px;
    height: 16px;
    margin: -6px 0;
    border-radius: 9px;
}
QSlider::handle:horizontal:hover {
    background: #e8f0ff;
}
QSlider#hueSlider::groove:horizontal {
    height: 8px;
    border-radius: 4px;
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.00 #ff0000,
        stop: 0.17 #ffff00,
        stop: 0.33 #00ff00,
        stop: 0.50 #00ffff,
        stop: 0.67 #0000ff,
        stop: 0.83 #ff00ff,
        stop: 1.00 #ff0000
    );
}
QSlider#hueSlider::sub-page:horizontal {
    background: transparent;
}
QPushButton {
    background-color: #252933;
    border: 1px solid #343a47;
    border-radius: 8px;
    padding: 8px 14px;
    color: #e6e9ef;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #2f3441;
    border-color: #4b5263;
}
QPushButton:pressed {
    background-color: #1f232c;
}
QPushButton#primaryBtn {
    background-color: #3b76f6;
    border-color: #4f8cff;
    color: #ffffff;
}
QPushButton#primaryBtn:hover {
    background-color: #4f8cff;
}
QPushButton#primaryBtn:disabled, QPushButton:disabled {
    background-color: #1f222a;
    border-color: #282c36;
    color: #636b7a;
}
QPushButton#powerBtn {
    background-color: #2a2124;
    border-color: #5c333a;
    color: #ff8a8a;
}
QPushButton#powerBtn:checked {
    background-color: #1e3528;
    border-color: #2f7a4d;
    color: #6ce596;
}
QPushButton#powerBtn:hover {
    border-color: #7c8598;
}
QPushButton#dangerBtn {
    background-color: #2a2124;
    border-color: #5c333a;
    color: #ff8a8a;
}
QPushButton#dangerBtn:hover {
    background-color: #3a272c;
    border-color: #ff5e66;
    color: #ffb0b3;
}
QCheckBox {
    spacing: 8px;
    color: #d6dbe4;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid #3a4150;
    background-color: #252933;
}
QCheckBox::indicator:checked {
    background-color: #3b76f6;
    border-color: #4f8cff;
}
QTimeEdit {
    background-color: #252933;
    border: 1px solid #343a47;
    border-radius: 6px;
    padding: 5px 8px;
    color: #f0f3f8;
    max-width: 68px;
}
QTimeEdit:focus {
    border-color: #4f8cff;
}
QTabWidget::pane {
    border: none;
    background: transparent;
}
QTabBar::tab {
    background-color: #1b1e25;
    border: 1px solid #2b303b;
    border-radius: 8px;
    padding: 8px 12px;
    margin-right: 4px;
    color: #9aa3b2;
    font-weight: 600;
}
QTabBar::tab:selected {
    background-color: #252933;
    border-color: #4f8cff;
    color: #ffffff;
}
QTabBar::tab:hover:!selected {
    color: #e6e9ef;
}
QScrollArea {
    background: transparent;
    border: none;
}
QScrollArea > QWidget > QWidget {
    background: transparent;
}
QScrollBar:vertical {
    background: #121418;
    width: 8px;
    margin: 2px 0;
}
QScrollBar::handle:vertical {
    background: #2b303b;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #3f4656;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    background: transparent;
}
"""


def effect_uses_color(effect_id: int) -> bool:
    """Reproduz a regra showIf do JSON oficial do Keychron V6 Max."""
    return effect_id != 0 and (
        effect_id < 4 or effect_id == 18 or (effect_id > 17 and effect_id != 21)
    )


def qmk_hs_to_qcolor(hue: int, sat: int) -> QColor:
    r, g, b = colorsys.hsv_to_rgb(hue / 255.0, sat / 255.0, 1.0)
    return QColor(int(r * 255), int(g * 255), int(b * 255))


def qcolor_to_qmk_hs(color: QColor) -> tuple[int, int]:
    h, s, _ = colorsys.rgb_to_hsv(color.redF(), color.greenF(), color.blueF())
    return round(h * 255), round(s * 255)


def hhmm_to_qtime(value: object, fallback: str) -> QTime:
    """Converte "HH:MM" da configuração em QTime; um valor inválido cai para `fallback`."""
    text = str(value).strip()
    for fmt in ("HH:mm", "H:mm"):
        parsed = QTime.fromString(text, fmt)
        if parsed.isValid():
            return parsed
    return QTime.fromString(fallback, "HH:mm")


def _runtime_path(name: str) -> str:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isdir(runtime_dir):
        return os.path.join(runtime_dir, name)
    return f"/tmp/{os.getuid()}-{name}"


class SingleInstance:
    """Garante uma só app aberta; uma segunda instância pede à primeira para mostrar a janela.

    Duas apps ao mesmo tempo criariam dois ícones na bandeja a disputar os mesmos dispositivos.
    """

    def __init__(self) -> None:
        self.lock_path = _runtime_path("perifericos-rgb-app.lock")
        self.sock_path = _runtime_path("perifericos-rgb-app.sock")
        self._lock_fd: int | None = None
        self._server: socket.socket | None = None
        self._notifier: QSocketNotifier | None = None

    def acquire(self) -> bool:
        """Devolve False se já existir outra instância a correr."""
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._lock_fd = fd
        return True

    def ask_running_instance_to_show(self) -> bool:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(1.0)
                client.connect(self.sock_path)
                client.sendall(b"show")
            return True
        except OSError:
            return False

    def listen(self, on_show: Callable[[], None]) -> None:
        """Fica à escuta de pedidos de outras instâncias (requer o QApplication já criado)."""
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass
        try:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(self.sock_path)
            server.listen(4)
            server.setblocking(False)
        except OSError:
            return
        self._server = server
        self._notifier = QSocketNotifier(server.fileno(), QSocketNotifier.Type.Read)
        self._notifier.activated.connect(lambda *_args: self._accept(on_show))

    def close(self) -> None:
        """Deixa de escutar, apaga o socket e liberta o bloqueio."""
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier = None
        if self._server is not None:
            self._server.close()
            self._server = None
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _accept(self, on_show: Callable[[], None]) -> None:
        if self._server is None:
            return
        try:
            conn, _addr = self._server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(0.5)
            try:
                message = conn.recv(16)
            except OSError:
                message = b""
        if message == b"show":
            on_show()


class KeychronRGBWindow(QMainWindow):
    _kbActivityDetected = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.device = KeychronRGBDevice()
        self._syncing = False
        self._kb_sync_busy = False
        self._kb_bat_busy = False
        self._kb_needs_sync = True
        # Comandos do teclado correm em série fora da thread da interface.
        self._kb_queue = TaskQueue(self)
        self._kb_latest: dict[str, tuple] = {}
        self._kb_latest_lock = threading.Lock()
        self._last_kb_activity_ts = 0.0
        self._last_kb_bat_ts = 0.0
        self._stop_monitors = threading.Event()
        self._last_active_effect = 1
        self._kb_battery_pct: int | None = self._load_kb_battery()
        self._last_kb_saved: tuple[int | None, float] = (None, 0.0)
        self._kb_bat_window: deque[int] = deque(maxlen=5)
        self._kb_last_conn_mode: str = ""
        self._kb_alerts = BatteryAlerts()
        self._kb_saver_active = False
        self._kb_pre_saver_brightness: int | None = None
        self._last_tray_icon_key: tuple | None = None
        self._profiles: dict[str, dict] = self._load_profiles()

        self.setWindowTitle("Periféricos RGB")

        # Timers para evitar envio excessivo ao arrastar sliders
        self._brightness_timer = QTimer(self)
        self._brightness_timer.setSingleShot(True)
        self._brightness_timer.setInterval(25)
        self._brightness_timer.timeout.connect(self._flush_brightness)

        self._speed_timer = QTimer(self)
        self._speed_timer.setSingleShot(True)
        self._speed_timer.setInterval(25)
        self._speed_timer.timeout.connect(self._flush_speed)

        self._color_timer = QTimer(self)
        self._color_timer.setSingleShot(True)
        self._color_timer.setInterval(25)
        self._color_timer.timeout.connect(self._flush_color)

        self._kbActivityDetected.connect(self._on_kb_activity_detected)

        self._kb_bat_timer = QTimer(self)
        self._kb_bat_timer.setInterval(300000)  # 5 minutos para não impedir sleep 2.4G
        self._kb_bat_timer.timeout.connect(self._periodic_kb_check)

        self._build_ui()
        self.ensurePolished()
        min_w = max(DEFAULT_WINDOW_WIDTH, self.minimumSizeHint().width())
        min_h = self.minimumSizeHint().height()
        self.setMinimumWidth(min_w)
        self.setMaximumWidth(max(860, min_w + 60))
        self.resize(min_w, max(DEFAULT_WINDOW_HEIGHT, min_h))
        if self._kb_battery_pct is not None:
            self._render_kb_battery(self._kb_battery_pct)
        self._setup_tray()
        self.connect_and_sync()
        self._kb_bat_timer.start()
        threading.Thread(target=self._monitor_kb_activity, daemon=True).start()

    @staticmethod
    def _make_value_spinbox(min_val: int, max_val: int, suffix: str = "") -> QSpinBox:
        spin = QSpinBox()
        spin.setObjectName("valueBadge")
        spin.setRange(min_val, max_val)
        spin.setSuffix(suffix)
        spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        spin.setKeyboardTracking(False)
        return spin

    @staticmethod
    def _make_time_edit(hhmm: str) -> QTimeEdit:
        edit = QTimeEdit()
        edit.setDisplayFormat("HH:mm")
        edit.setButtonSymbols(QTimeEdit.ButtonSymbols.NoButtons)
        edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        edit.setKeyboardTracking(False)
        edit.setTime(hhmm_to_qtime(hhmm, hhmm))
        return edit

    @staticmethod
    def _cfg_int(cfg: dict, key: str, default: int) -> int:
        try:
            return int(cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        outer_layout = QVBoxLayout(root)
        outer_layout.setContentsMargins(18, 16, 18, 16)
        outer_layout.setSpacing(12)

        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(False)
        kb_tab = QWidget()
        main_layout = QVBoxLayout(kb_tab)
        main_layout.setContentsMargins(0, 8, 0, 0)
        main_layout.setSpacing(12)

        # Cabeçalho
        header_row = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("Keychron V6 Max RGB")
        title_lbl.setObjectName("title")
        self.status_lbl = QLabel("A procurar teclado...")
        self.status_lbl.setObjectName("subtitle")
        self.status_lbl.setWordWrap(True)
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.status_lbl)

        self.power_btn = QPushButton("Luzes: ON")
        self.power_btn.setObjectName("powerBtn")
        self.power_btn.setCheckable(True)
        self.power_btn.setChecked(True)
        self.power_btn.clicked.connect(self._on_power_toggled)

        self.reconnect_btn = QPushButton("Reconectar")
        self.reconnect_btn.clicked.connect(self.connect_and_sync)
        header_row.addLayout(title_box, 1)
        header_row.addWidget(self.power_btn)
        header_row.addWidget(self.reconnect_btn)
        main_layout.addLayout(header_row)

        # Card: Bateria do teclado (uniforme com o separador do rato)
        kb_bat_card = QFrame()
        kb_bat_card.setObjectName("card")
        kb_bat_layout = QVBoxLayout(kb_bat_card)
        kb_bat_layout.setContentsMargins(16, 12, 16, 14)
        kb_bat_layout.setSpacing(8)

        kb_bat_top = QHBoxLayout()
        kb_bat_lbl = QLabel("Bateria")
        kb_bat_lbl.setObjectName("sectionTitle")
        self.kb_charging_lbl = QLabel("")
        self.kb_charging_lbl.setObjectName("subtitle")
        self.kb_history_btn = QPushButton("Histórico")
        self.kb_history_btn.setStyleSheet("padding: 3px 9px; font-size: 11px;")
        self.kb_history_btn.setToolTip("Ver gráfico e registo de bateria do teclado")
        self.kb_history_btn.clicked.connect(self._open_kb_battery_history)
        kb_bat_top.addWidget(kb_bat_lbl)
        kb_bat_top.addStretch()
        kb_bat_top.addWidget(self.kb_charging_lbl)
        kb_bat_top.addWidget(self.kb_history_btn)
        kb_bat_layout.addLayout(kb_bat_top)

        kb_bat_row = QHBoxLayout()
        kb_bat_row.setSpacing(10)
        self.kb_battery_bar = QProgressBar()
        self.kb_battery_bar.setRange(0, 100)
        self.kb_battery_bar.setValue(0)
        self.kb_battery_bar.setTextVisible(False)
        self.kb_battery_bar.setFixedHeight(10)
        self.kb_battery_bar.setStyleSheet(
            "QProgressBar { background-color: #252933; border: 1px solid #343a47; border-radius: 5px; }"
            "QProgressBar::chunk { background-color: #4cd964; border-radius: 4px; }"
        )
        self.kb_battery_pct_lbl = QLabel("--%")
        self.kb_battery_pct_lbl.setObjectName("subtitle")
        self.kb_battery_pct_lbl.setStyleSheet(
            "font-size: 14px; font-weight: 700; color: #f0f3f8; min-width: 46px;"
        )
        self.kb_battery_pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        kb_bat_row.addWidget(self.kb_battery_bar, 1)
        kb_bat_row.addWidget(self.kb_battery_pct_lbl)
        kb_bat_layout.addLayout(kb_bat_row)

        self.kb_battery_note_lbl = QLabel("")
        self.kb_battery_note_lbl.setObjectName("subtitle")
        kb_bat_layout.addWidget(self.kb_battery_note_lbl)
        main_layout.addWidget(kb_bat_card)

        # Card: Perfis rápidos
        self.profiles_card = QFrame()
        self.profiles_card.setObjectName("card")
        prof_layout = QVBoxLayout(self.profiles_card)
        prof_layout.setContentsMargins(16, 12, 16, 14)
        prof_layout.setSpacing(10)

        prof_header = QLabel("Perfis Rápidos")
        prof_header.setObjectName("sectionTitle")
        prof_layout.addWidget(prof_header)

        prof_row = QHBoxLayout()
        prof_row.setSpacing(8)
        self.profile_combo = QComboBox()
        self._refresh_profile_combo()
        self.apply_profile_btn = QPushButton("Aplicar")
        self.apply_profile_btn.clicked.connect(self._apply_selected_profile)
        self.save_profile_btn = QPushButton("Guardar...")
        self.save_profile_btn.setToolTip("Guardar configuração atual (Teclado + Rato) como perfil")
        self.save_profile_btn.clicked.connect(self._save_current_profile)
        self.del_profile_btn = QPushButton("Apagar")
        self.del_profile_btn.clicked.connect(self._delete_selected_profile)

        prof_row.addWidget(self.profile_combo, 1)
        prof_row.addWidget(self.apply_profile_btn)
        prof_row.addWidget(self.save_profile_btn)
        prof_row.addWidget(self.del_profile_btn)
        prof_layout.addLayout(prof_row)
        main_layout.addWidget(self.profiles_card)

        # Card: Automação Silenciosa (partilhada)
        self.auto_card = QFrame()
        self.auto_card.setObjectName("card")
        auto_layout = QVBoxLayout(self.auto_card)
        auto_layout.setContentsMargins(16, 12, 16, 14)
        auto_layout.setSpacing(10)

        auto_top = QHBoxLayout()
        auto_header = QLabel("Automação Silenciosa (Maia)")
        auto_header.setObjectName("sectionTitle")
        self.auto_toggle_btn = QPushButton("Automação: ON")
        self.auto_toggle_btn.setObjectName("powerBtn")
        self.auto_toggle_btn.setCheckable(True)
        self.auto_toggle_btn.clicked.connect(self._on_auto_toggled)
        auto_top.addWidget(auto_header)
        auto_top.addStretch()
        auto_top.addWidget(self.auto_toggle_btn)
        auto_layout.addLayout(auto_top)

        auto_row1 = QHBoxLayout()
        auto_row1.setSpacing(8)
        mode_lbl = QLabel("Ativar")
        mode_lbl.setFixedWidth(85)
        self.auto_mode_combo = QComboBox()
        self.auto_mode_combo.addItem("Pôr do sol (Maia)", "sunset")
        self.auto_mode_combo.addItem("Horário fixo", "fixed")
        self.auto_mode_combo.currentIndexChanged.connect(self._on_auto_settings_changed)

        self.auto_start_edit = self._make_time_edit("18:00")
        self.auto_start_edit.editingFinished.connect(self._on_auto_settings_changed)
        self.auto_dash_lbl = QLabel("–")
        self.auto_end_edit = self._make_time_edit("07:30")
        self.auto_end_edit.editingFinished.connect(self._on_auto_settings_changed)

        auto_row1.addWidget(mode_lbl)
        auto_row1.addWidget(self.auto_mode_combo, 1)
        auto_row1.addWidget(self.auto_start_edit)
        auto_row1.addWidget(self.auto_dash_lbl)
        auto_row1.addWidget(self.auto_end_edit)
        auto_layout.addLayout(auto_row1)

        auto_row2 = QHBoxLayout()
        auto_row2.setSpacing(8)
        np_lbl = QLabel("Perfil noite")
        np_lbl.setFixedWidth(85)
        self.auto_profile_combo = QComboBox()
        self.auto_profile_combo.currentIndexChanged.connect(self._on_auto_settings_changed)
        auto_row2.addWidget(np_lbl)
        auto_row2.addWidget(self.auto_profile_combo, 1)
        auto_layout.addLayout(auto_row2)

        checks_row = QHBoxLayout()
        self.auto_day_off_chk = QCheckBox("Desligar de dia")
        self.auto_day_off_chk.stateChanged.connect(self._on_auto_settings_changed)
        self.auto_lock_off_chk = QCheckBox("Desligar ao bloquear")
        self.auto_lock_off_chk.stateChanged.connect(self._on_auto_settings_changed)
        self.auto_keyboard_chk = QCheckBox("Teclado")
        self.auto_keyboard_chk.stateChanged.connect(self._on_auto_settings_changed)
        self.auto_mouse_chk = QCheckBox("Rato")
        self.auto_mouse_chk.stateChanged.connect(self._on_auto_settings_changed)
        checks_row.addWidget(self.auto_day_off_chk)
        checks_row.addWidget(self.auto_lock_off_chk)
        checks_row.addWidget(self.auto_keyboard_chk)
        checks_row.addWidget(self.auto_mouse_chk)
        checks_row.addStretch()
        auto_layout.addLayout(checks_row)

        self.auto_info_lbl = QLabel("")
        self.auto_info_lbl.setObjectName("subtitle")
        auto_layout.addWidget(self.auto_info_lbl)

        # Bateria: poupança RGB e aviso de bateria fraca (limites configuráveis)
        saver_row = QHBoxLayout()
        saver_row.setSpacing(8)
        self.auto_battery_saver_chk = QCheckBox("Poupança RGB com bateria até")
        self.auto_battery_saver_chk.setToolTip(
            "Em 2.4G, reduz o brilho RGB do teclado e do rato quando a bateria desce até este valor."
        )
        self.auto_battery_saver_chk.stateChanged.connect(self._on_auto_settings_changed)
        self.auto_saver_threshold_spin = self._make_value_spinbox(5, 50, "%")
        self.auto_saver_threshold_spin.valueChanged.connect(self._on_auto_settings_changed)
        saver_bri_lbl = QLabel("reduz o brilho para")
        self.auto_saver_brightness_spin = self._make_value_spinbox(5, 100, "%")
        self.auto_saver_brightness_spin.setToolTip("Brilho máximo enquanto a poupança estiver ativa.")
        self.auto_saver_brightness_spin.valueChanged.connect(self._on_auto_settings_changed)
        saver_row.addWidget(self.auto_battery_saver_chk)
        saver_row.addWidget(self.auto_saver_threshold_spin)
        saver_row.addWidget(saver_bri_lbl)
        saver_row.addWidget(self.auto_saver_brightness_spin)
        saver_row.addStretch()
        auto_layout.addLayout(saver_row)

        alert_row = QHBoxLayout()
        alert_row.setSpacing(8)
        self.auto_low_alert_chk = QCheckBox("Avisar de bateria fraca até")
        self.auto_low_alert_chk.setToolTip(
            "Mostra uma notificação quando a bateria do teclado, do rato ou dos auscultadores "
            "desce até este valor."
        )
        self.auto_low_alert_chk.stateChanged.connect(self._on_auto_settings_changed)
        self.auto_low_threshold_spin = self._make_value_spinbox(5, 50, "%")
        self.auto_low_threshold_spin.valueChanged.connect(self._on_auto_settings_changed)
        self.autostart_chk = QCheckBox("Iniciar minimizada")
        self.autostart_chk.setChecked(self._is_autostart_enabled())
        self.autostart_chk.stateChanged.connect(self._on_autostart_toggled)
        alert_row.addWidget(self.auto_low_alert_chk)
        alert_row.addWidget(self.auto_low_threshold_spin)
        alert_row.addStretch()
        alert_row.addWidget(self.autostart_chk)
        auto_layout.addLayout(alert_row)

        # Card: Efeito & Brilho & Velocidade
        fx_card = QFrame()
        fx_card.setObjectName("card")
        fx_layout = QVBoxLayout(fx_card)
        fx_layout.setContentsMargins(16, 14, 16, 16)
        fx_layout.setSpacing(12)

        fx_header = QLabel("Iluminação")
        fx_header.setObjectName("sectionTitle")
        fx_layout.addWidget(fx_header)

        # Efeito
        eff_row = QHBoxLayout()
        eff_lbl = QLabel("Efeito")
        eff_lbl.setFixedWidth(85)
        self.effect_combo = QComboBox()
        for eff_id, eff_name in EFFECTS:
            self.effect_combo.addItem(eff_name, eff_id)
        self.effect_combo.currentIndexChanged.connect(self._on_effect_changed)
        eff_row.addWidget(eff_lbl)
        eff_row.addWidget(self.effect_combo, 1)
        fx_layout.addLayout(eff_row)

        # Brilho
        bri_row = QHBoxLayout()
        bri_lbl = QLabel("Brilho")
        bri_lbl.setFixedWidth(85)
        self.brightness_slider = QSlider(Qt.Orientation.Horizontal)
        self.brightness_slider.setRange(0, 255)
        self.brightness_slider.valueChanged.connect(self._on_brightness_changed)
        self.brightness_val = self._make_value_spinbox(0, 100, "%")
        self.brightness_val.valueChanged.connect(self._on_brightness_spin_changed)
        bri_row.addWidget(bri_lbl)
        bri_row.addWidget(self.brightness_slider, 1)
        bri_row.addWidget(self.brightness_val)
        fx_layout.addLayout(bri_row)

        # Velocidade
        spd_row = QHBoxLayout()
        self.speed_lbl = QLabel("Velocidade")
        self.speed_lbl.setFixedWidth(85)
        self.speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.speed_slider.setRange(0, 255)
        self.speed_slider.valueChanged.connect(self._on_speed_changed)
        self.speed_val = self._make_value_spinbox(0, 100, "%")
        self.speed_val.valueChanged.connect(self._on_speed_spin_changed)
        spd_row.addWidget(self.speed_lbl)
        spd_row.addWidget(self.speed_slider, 1)
        spd_row.addWidget(self.speed_val)
        fx_layout.addLayout(spd_row)

        main_layout.addWidget(fx_card)

        # Card: Cor
        self.color_card = QFrame()
        self.color_card.setObjectName("card")
        color_layout = QVBoxLayout(self.color_card)
        color_layout.setContentsMargins(16, 14, 16, 16)
        color_layout.setSpacing(12)

        color_top = QHBoxLayout()
        color_header = QLabel("Cor")
        color_header.setObjectName("sectionTitle")
        self.color_note_lbl = QLabel("")
        self.color_note_lbl.setObjectName("subtitle")
        color_top.addWidget(color_header)
        color_top.addStretch()
        color_top.addWidget(self.color_note_lbl)
        color_layout.addLayout(color_top)

        # Amostra + Botão seletor
        picker_row = QHBoxLayout()
        self.color_swatch = QLabel()
        self.color_swatch.setFixedSize(36, 36)
        self.color_swatch.setStyleSheet(
            "background-color: #ff6b00; border-radius: 8px; border: 1px solid #3e4554;"
        )
        self.picker_btn = QPushButton("Escolher Cor...")
        self.picker_btn.clicked.connect(self._open_color_dialog)
        self.sync_to_mouse_btn = QPushButton("Copiar → Rato")
        self.sync_to_mouse_btn.setToolTip("Aplicar esta cor no rato Glorious Model I 2")
        self.sync_to_mouse_btn.clicked.connect(self._sync_color_to_mouse)
        picker_row.addWidget(self.color_swatch)
        picker_row.addWidget(self.picker_btn)
        picker_row.addWidget(self.sync_to_mouse_btn)
        picker_row.addStretch()
        color_layout.addLayout(picker_row)

        # Hue
        hue_row = QHBoxLayout()
        hue_lbl = QLabel("Tonalidade")
        hue_lbl.setFixedWidth(85)
        self.hue_slider = QSlider(Qt.Orientation.Horizontal)
        self.hue_slider.setObjectName("hueSlider")
        self.hue_slider.setRange(0, 255)
        self.hue_slider.valueChanged.connect(self._on_color_slider_changed)
        self.hue_val = self._make_value_spinbox(0, 255)
        self.hue_val.valueChanged.connect(self._on_color_spin_changed)
        hue_row.addWidget(hue_lbl)
        hue_row.addWidget(self.hue_slider, 1)
        hue_row.addWidget(self.hue_val)
        color_layout.addLayout(hue_row)

        # Saturação
        sat_row = QHBoxLayout()
        sat_lbl = QLabel("Saturação")
        sat_lbl.setFixedWidth(85)
        self.sat_slider = QSlider(Qt.Orientation.Horizontal)
        self.sat_slider.setRange(0, 255)
        self.sat_slider.valueChanged.connect(self._on_color_slider_changed)
        self.sat_val = self._make_value_spinbox(0, 255)
        self.sat_val.valueChanged.connect(self._on_color_spin_changed)
        sat_row.addWidget(sat_lbl)
        sat_row.addWidget(self.sat_slider, 1)
        sat_row.addWidget(self.sat_val)
        color_layout.addLayout(sat_row)

        # Predefinições rápidas
        presets_row = QHBoxLayout()
        presets_row.setSpacing(6)
        for name, h, s, hex_color in COLOR_PRESETS:
            btn = QPushButton()
            btn.setToolTip(name)
            btn.setFixedSize(28, 28)
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {hex_color}; border-radius: 14px; "
                f"border: 2px solid #2b303b; padding: 0; }}"
                f"QPushButton:hover {{ border-color: #ffffff; }}"
            )
            btn.clicked.connect(lambda _, hh=h, ss=s: self._apply_preset(hh, ss))
            presets_row.addWidget(btn)
        presets_row.addStretch()
        color_layout.addLayout(presets_row)

        main_layout.addWidget(self.color_card)

        # Rodapé: Atualizar + Guardar na EEPROM
        footer = QHBoxLayout()
        self.feedback_lbl = QLabel("")
        self.feedback_lbl.setObjectName("subtitle")
        self.refresh_btn = QPushButton("Ler do Teclado")
        self.refresh_btn.clicked.connect(self.connect_and_sync)
        self.save_btn = QPushButton("Guardar na Memória")
        self.save_btn.setObjectName("primaryBtn")
        self.save_btn.clicked.connect(self._save_eeprom)

        footer.addWidget(self.feedback_lbl, 1)
        footer.addWidget(self.refresh_btn)
        footer.addWidget(self.save_btn)
        main_layout.addLayout(footer)

        self.mouse_tab = MouseTab()
        self.mouse_tab.syncColorRequested.connect(self._apply_rgb_from_mouse)
        self.mouse_tab.batteryUpdated.connect(self._update_tray_tooltip)
        self.headphones_tab = HeadphonesTab()
        self.headphones_tab.batteryUpdated.connect(self._update_tray_tooltip)
        self.webcam_tab = WebcamTab()

        auto_tab = QWidget()
        auto_tab_layout = QVBoxLayout(auto_tab)
        auto_tab_layout.setContentsMargins(0, 8, 0, 0)
        auto_tab_layout.setSpacing(12)
        auto_tab_layout.addWidget(self.auto_card)
        auto_tab_layout.addStretch()

        self.tabs.addTab(kb_tab, "Teclado · V6 Max")
        self.tabs.addTab(self.mouse_tab, "Rato · Model I 2")
        self.tabs.addTab(self.headphones_tab, "Auscultadores · Neo")
        self.tabs.addTab(self.webcam_tab, "Webcam · C200")
        self.tabs.addTab(auto_tab, "Automação")
        outer_layout.addWidget(self.tabs)
        self._load_auto_ui()

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.power_btn.setEnabled(enabled)
        self.profiles_card.setEnabled(enabled)
        self.effect_combo.setEnabled(enabled)
        self.brightness_slider.setEnabled(enabled)
        self.brightness_val.setEnabled(enabled)
        self.speed_slider.setEnabled(enabled)
        self.speed_val.setEnabled(enabled)
        self.color_card.setEnabled(enabled)
        self.save_btn.setEnabled(enabled)
        self.refresh_btn.setEnabled(enabled)

    def _update_effect_dependent_state(self, effect_id: int) -> None:
        speed_active = effect_id > 1
        color_active = effect_uses_color(effect_id)
        self.speed_slider.setEnabled(speed_active)
        self.speed_val.setEnabled(speed_active)
        self.speed_lbl.setEnabled(speed_active)
        self.hue_slider.setEnabled(color_active)
        self.hue_val.setEnabled(color_active)
        self.sat_slider.setEnabled(color_active)
        self.sat_val.setEnabled(color_active)
        self.picker_btn.setEnabled(color_active)
        self.color_note_lbl.setText(
            "" if color_active else "(não aplicável neste efeito)"
        )

    def _update_swatch(self) -> None:
        c = qmk_hs_to_qcolor(self.hue_slider.value(), self.sat_slider.value())
        self.color_swatch.setStyleSheet(
            f"background-color: {c.name()}; border-radius: 8px; border: 1px solid #3e4554;"
        )

    def _monitor_kb_activity(self) -> None:
        """Deteta passivamente teclas no Keychron para reconectar/sincronizar ao acordar do sleep 2.4G."""
        while not self._stop_monitors.is_set():
            ev_paths = find_input_events(KB_VID, (KB_USB_PID, KB_DONGLE_PID))
            if not ev_paths:
                self._stop_monitors.wait(2.0)
                continue
            fds: list[int] = []
            try:
                for p in ev_paths:
                    try:
                        fds.append(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
                    except OSError:
                        pass
                if not fds:
                    self._stop_monitors.wait(2.0)
                    continue
                while not self._stop_monitors.is_set():
                    ready, _, _ = select.select(fds, [], [], 2.0)
                    if not ready:
                        continue
                    got_data = False
                    for rfd in ready:
                        while True:
                            try:
                                chunk = os.read(rfd, 4096)
                                if not chunk:
                                    raise OSError("EOF")
                                got_data = True
                            except BlockingIOError:
                                break
                    if not got_data:
                        continue
                    now_m = time.monotonic()
                    self._last_kb_activity_ts = now_m
                    need_bat = (now_m - self._last_kb_bat_ts) >= 300.0
                    if (not self.device.is_connected) or self._kb_needs_sync or need_bat:
                        self._stop_monitors.wait(0.15)
                        if not self._stop_monitors.is_set():
                            self._kbActivityDetected.emit()
            except OSError:
                self._stop_monitors.wait(2.0)
            finally:
                for fd in fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def _on_kb_activity_detected(self) -> None:
        if self._kb_sync_busy:
            return
        if not self.device.is_connected or self._kb_needs_sync:
            self.connect_and_sync()
        elif (time.monotonic() - self._last_kb_bat_ts) >= 300.0:
            self._refresh_kb_battery()

    def _kb_run(
        self,
        work: Callable[[], object],
        on_ok: Callable[[object], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        """Executa um comando do teclado na fila; os callbacks correm na thread da interface.

        Sem `on_error`, uma falha é tratada por `_handle_hid_error`.
        """

        def _done(result: object, exc: Exception | None) -> None:
            if exc is not None:
                (on_error or self._handle_hid_error)(exc)
            elif on_ok is not None:
                on_ok(result)

        self._kb_queue.submit(work, _done)

    def _kb_send_latest(self, key: str, args: tuple, call: Callable[..., object]) -> None:
        """Envia um parâmetro (brilho, velocidade, cor) ficando só com o valor mais recente.

        Se já houver um envio do mesmo parâmetro em fila, apenas lhe atualiza o valor,
        para não acumular comandos quando o teclado responde devagar.
        """
        with self._kb_latest_lock:
            already_queued = key in self._kb_latest
            self._kb_latest[key] = args
        if already_queued:
            return

        def _work() -> None:
            with self._kb_latest_lock:
                latest = self._kb_latest.pop(key)
            call(*latest)

        self._kb_run(_work, on_ok=self._on_kb_value_sent)

    def _on_kb_value_sent(self, _result: object = None) -> None:
        self.feedback_lbl.setText("Alterado (não guardado na memória)")
        # Um ajuste manual com as luzes acesas fica protegido da automação até à próxima transição.
        if int(self.effect_combo.currentData() or 0) > 0:
            self._set_kb_override("on")

    def _set_kb_override(self, desired: str) -> None:
        """Regista a escolha manual do teclado, com as luzes atuais, para o serviço as poder repor."""
        state = None
        if desired == "on":
            state = {
                "effect": int(self.effect_combo.currentData() or 0),
                "brightness": self.brightness_slider.value(),
                "speed": self.speed_slider.value(),
                "hue": self.hue_slider.value(),
                "saturation": self.sat_slider.value(),
            }
        set_manual_override(desired, device="keyboard", state=state)

    def connect_and_sync(self, keep_on_sleep: bool = False) -> None:
        if self._kb_sync_busy:
            return
        self._kb_sync_busy = True
        self.feedback_lbl.setText("")
        self.reconnect_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)

        def _work() -> dict:
            try:
                if keep_on_sleep and self.device.is_connected:
                    state = self.device.get_state()
                    path = self.device.path or ""
                else:
                    path = self.device.connect()
                    state = self.device.get_state()
                return {"ok": True, "path": path, "state": state}
            except TimeoutError as exc:
                return {
                    "ok": False,
                    "sleeping": True,
                    "keep_on_sleep": keep_on_sleep,
                    "error": str(exc),
                }
            except Exception as exc:
                return {"ok": False, "sleeping": False, "keep_on_sleep": False, "error": str(exc)}

        self._kb_queue.submit(_work, lambda res, _exc: self._on_kb_sync_completed(res))

    def _on_kb_sync_completed(self, res: dict) -> None:
        self._kb_sync_busy = False
        self.reconnect_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        if not res.get("ok"):
            self._kb_needs_sync = True
            if res.get("sleeping"):
                if not (res.get("keep_on_sleep") and self.device.is_connected):
                    self._set_controls_enabled(False)
                self.status_lbl.setText(
                    "Em repouso (2.4G) — toca numa tecla para acordar e sincronizar"
                )
                self.status_lbl.setStyleSheet("color: #ffd60a; font-size: 12px;")
                return
            self._set_controls_enabled(False)
            self.status_lbl.setText(
                f"Desligado — verifica o cabo USB-C ou o dongle 2.4G ({res.get('error')})"
            )
            self.status_lbl.setStyleSheet("color: #ff6b6b; font-size: 12px;")
            return

        self._kb_needs_sync = False
        path = res["path"]
        state = res["state"]
        self.status_lbl.setText(
            f"Ligado via {self.device.connection_mode} ({path}) · VIA v{state.protocol_version}"
        )
        self.status_lbl.setStyleSheet("color: #4cd964; font-size: 12px;")
        self._refresh_kb_charging_label()
        self._set_controls_enabled(True)

        self._syncing = True
        try:
            idx = self.effect_combo.findData(state.effect)
            if idx >= 0:
                self.effect_combo.setCurrentIndex(idx)
            self.brightness_slider.setValue(state.brightness)
            self.brightness_val.setValue(round(state.brightness * 100 / 255))
            self.speed_slider.setValue(state.speed)
            self.speed_val.setValue(round(state.speed * 100 / 255))
            self.hue_slider.setValue(state.hue)
            self.hue_val.setValue(state.hue)
            self.sat_slider.setValue(state.saturation)
            self.sat_val.setValue(state.saturation)
            if state.effect > 0:
                self._last_active_effect = state.effect
            self._update_power_button(state.effect > 0 and state.brightness > 0)
            self._update_swatch()
            self._update_effect_dependent_state(state.effect)
        finally:
            self._syncing = False
        self._refresh_kb_battery()

    def _periodic_kb_check(self) -> None:
        if not self.device.is_connected:
            if self.isVisible():
                self.connect_and_sync()
        elif (
            self.device.connection_mode == "USB-C"
            or (time.monotonic() - self._last_kb_activity_ts) < 20.0
        ):
            self._refresh_kb_battery()

    @staticmethod
    def _load_kb_battery() -> int | None:
        if os.path.exists(KB_STATE_PATH):
            try:
                with open(KB_STATE_PATH, "r", encoding="utf-8") as f:
                    pct = json.load(f).get("battery_pct")
                if isinstance(pct, int) and 0 <= pct <= 100:
                    return pct
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        return None

    def _save_kb_battery(self, pct: int) -> None:
        now = time.time()
        last_pct, last_ts = self._last_kb_saved
        if (
            pct == last_pct
            and (now - last_ts) < KB_BATTERY_TS_REFRESH_SEC
            and os.path.exists(KB_STATE_PATH)
        ):
            return
        try:
            # "ts" permite ao serviço ignorar leituras antigas.
            atomic_write_json(KB_STATE_PATH, {"battery_pct": pct, "ts": round(now, 1)})
            self._last_kb_saved = (pct, now)
        except OSError:
            pass

    def _refresh_kb_charging_label(self) -> None:
        if self.device.connection_mode == "USB-C":
            self.kb_charging_lbl.setText("⚡ Ligado por USB-C")
            self.kb_charging_lbl.setStyleSheet("color: #ffd60a; font-size: 12px;")
        elif self._kb_saver_active:
            self.kb_charging_lbl.setText("Sem fios (2.4G) · Poupança RGB")
            self.kb_charging_lbl.setStyleSheet("color: #ffd60a; font-size: 12px;")
        else:
            self.kb_charging_lbl.setText("Sem fios (2.4G)")
            self.kb_charging_lbl.setStyleSheet("color: #9aa3b2; font-size: 12px;")

    def _open_kb_battery_history(self) -> None:
        dlg = BatteryHistoryDialog(
            "keyboard",
            "Keychron V6 Max",
            current_pct=self._kb_battery_pct,
            is_charging=self.device.connection_mode == "USB-C",
            parent=self,
        )
        dlg.exec()
        self._update_kb_battery_note()

    def _update_kb_battery_note(self) -> None:
        is_charging = self.device.connection_mode == "USB-C"
        summary = format_battery_summary("keyboard", self._kb_battery_pct, is_charging)
        self.kb_battery_note_lbl.setText(summary)
        self.kb_battery_note_lbl.setVisible(bool(summary))

    def _check_kb_battery_saver(self) -> None:
        cfg = load_auto_config()
        threshold = int(cfg.get("battery_saver_threshold", 20))
        saver_bri_pct = int(cfg.get("battery_saver_brightness_pct", 15))
        should_save = saver_should_be_active(
            bool(cfg.get("battery_saver_enabled", False))
            and self.device.is_connected
            and self.device.connection_mode != "USB-C",
            self._kb_battery_pct,
            threshold,
            self._kb_saver_active,
        )
        if should_save and not self._kb_saver_active:
            self._kb_saver_active = True
            cur_bri = self.brightness_slider.value()
            self._kb_pre_saver_brightness = cur_bri
            target_raw = min(cur_bri, round(saver_bri_pct * 255 / 100))
            if target_raw < cur_bri:
                self._kb_run(
                    lambda: self.device.set_brightness(target_raw), on_error=lambda _exc: None
                )
            self._refresh_kb_charging_label()
        elif not should_save and self._kb_saver_active:
            self._kb_saver_active = False
            restore_raw = self._kb_pre_saver_brightness
            self._kb_pre_saver_brightness = None
            if restore_raw is not None and self.device.is_connected:
                self._kb_run(
                    lambda: self.device.set_brightness(restore_raw), on_error=lambda _exc: None
                )
            self._refresh_kb_charging_label()

    def _render_kb_battery(self, pct: int) -> None:
        self.kb_battery_bar.setValue(pct)
        self.kb_battery_pct_lbl.setText(f"{pct}%")
        color = "#4cd964" if pct > 50 else ("#ffd60a" if pct > 20 else "#ff453a")
        self.kb_battery_bar.setStyleSheet(
            f"QProgressBar {{ background-color: #252933; border: 1px solid #343a47; border-radius: 5px; }}"
            f"QProgressBar::chunk {{ background-color: {color}; border-radius: 4px; }}"
        )
        self._update_kb_battery_note()

    def _refresh_kb_battery(self) -> None:
        if not self.device.is_connected or self._kb_bat_busy:
            return
        self._kb_bat_busy = True

        def _work() -> tuple[int | None, str]:
            return self.device.get_battery(), self.device.connection_mode

        def _done(res: object, exc: Exception | None) -> None:
            self._kb_bat_busy = False
            # Sem resposta (teclado em repouso): mantém a última percentagem conhecida.
            if exc is None and res is not None and res[0] is not None:
                self._on_kb_battery_read(res[0], res[1])

        self._kb_queue.submit(_work, _done)

    def _on_kb_battery_read(self, raw_pct: int, conn_mode: str) -> None:
        is_charging = conn_mode == "USB-C"
        if conn_mode != self._kb_last_conn_mode:
            self._kb_last_conn_mode = conn_mode
            self._kb_bat_window.clear()

        self._kb_bat_window.append(raw_pct)
        med = sorted(self._kb_bat_window)[len(self._kb_bat_window) // 2]

        # Em 2.4G a bateria não recarrega sozinha: ignora pequenas oscilações ascendentes do ADC
        if not is_charging and self._kb_battery_pct is not None:
            if 0 < (med - self._kb_battery_pct) < 8:
                pct = self._kb_battery_pct
            else:
                pct = med
        else:
            pct = med

        prev_pct = self._kb_battery_pct
        self._kb_battery_pct = pct
        self._last_kb_bat_ts = time.monotonic()
        self._save_kb_battery(pct)
        recorded = record_battery("keyboard", pct, is_charging)
        if pct != prev_pct or recorded:
            self._render_kb_battery(pct)
            self._update_tray_tooltip()
        self._check_kb_battery_saver()
        event = self._kb_alerts.update(pct, is_charging, *low_battery_alert_settings())
        notify_battery_event(event, "Keychron V6 Max", pct)

    def _handle_hid_error(self, exc: Exception) -> None:
        self._kb_needs_sync = True
        if isinstance(exc, TimeoutError):
            self.status_lbl.setText(
                "Em repouso (2.4G) — toca numa tecla para acordar e sincronizar"
            )
            self.status_lbl.setStyleSheet("color: #ffd60a; font-size: 12px;")
            return
        self._set_controls_enabled(False)
        self.status_lbl.setText(f"Ligação perdida: {exc}")
        self.status_lbl.setStyleSheet("color: #ff6b6b; font-size: 12px;")

    def _on_effect_changed(self) -> None:
        if self._syncing or not self.device.is_connected:
            return
        eff_id = self.effect_combo.currentData()
        if eff_id > 0:
            self._last_active_effect = eff_id
        self._update_power_button(eff_id > 0 and self.brightness_slider.value() > 0)
        self._update_effect_dependent_state(eff_id)

        def _ok(_result: object) -> None:
            self._set_kb_override("on" if eff_id > 0 else "off")
            self.feedback_lbl.setText("Alterado (não guardado na memória)")

        self._kb_run(lambda: self.device.set_effect(eff_id), on_ok=_ok)

    def _update_power_button(self, is_on: bool) -> None:
        self.power_btn.blockSignals(True)
        self.power_btn.setChecked(is_on)
        self.power_btn.setText("Luzes: ON" if is_on else "Luzes: OFF")
        self.power_btn.blockSignals(False)

    def _on_power_toggled(self, checked: bool) -> None:
        if not self.device.is_connected:
            return
        self._update_power_button(checked)
        target_effect = self._last_active_effect if checked else 0
        raise_brightness = checked and self.brightness_slider.value() == 0

        self._syncing = True
        if raise_brightness:
            self.brightness_slider.setValue(153)
            self.brightness_val.setValue(60)
        idx = self.effect_combo.findData(target_effect)
        if idx >= 0:
            self.effect_combo.setCurrentIndex(idx)
        self._update_effect_dependent_state(target_effect)
        self._syncing = False

        def _work() -> None:
            if raise_brightness:
                self.device.set_brightness(153)
            self.device.set_effect(target_effect)

        def _ok(_result: object) -> None:
            self._set_kb_override("on" if checked else "off")
            self.feedback_lbl.setText("Luzes ligadas" if checked else "Luzes desligadas")

        self._kb_run(_work, on_ok=_ok)

    def _load_profiles(self) -> dict[str, dict[str, int]]:
        if not os.path.exists(PROFILES_PATH):
            self._save_profiles_file(DEFAULT_PROFILES)
            return dict(DEFAULT_PROFILES)
        try:
            with open(PROFILES_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return dict(DEFAULT_PROFILES)

    @staticmethod
    def _save_profiles_file(profiles: dict[str, dict[str, int]]) -> None:
        write_json_if_changed(PROFILES_PATH, profiles, ensure_ascii=False)

    def _refresh_profile_combo(self, select_name: str | None = None) -> None:
        self.profile_combo.clear()
        for name in self._profiles:
            self.profile_combo.addItem(name)
        if select_name:
            idx = self.profile_combo.findText(select_name)
            if idx >= 0:
                self.profile_combo.setCurrentIndex(idx)
        if hasattr(self, "auto_profile_combo"):
            prev = self.auto_profile_combo.currentText()
            self.auto_profile_combo.blockSignals(True)
            self.auto_profile_combo.clear()
            for name in self._profiles:
                self.auto_profile_combo.addItem(name)
            idx = self.auto_profile_combo.findText(prev)
            if idx >= 0:
                self.auto_profile_combo.setCurrentIndex(idx)
            self.auto_profile_combo.blockSignals(False)
        self._rebuild_tray_profiles()

    def _load_auto_ui(self) -> None:
        cfg = load_auto_config()
        self._syncing = True
        try:
            active = bool(cfg.get("enabled", True)) and is_service_active()
            self.auto_toggle_btn.setChecked(active)
            self.auto_toggle_btn.setText(
                "Automação: ON" if active else "Automação: OFF"
            )
            mode_idx = self.auto_mode_combo.findData(cfg.get("mode", "sunset"))
            if mode_idx >= 0:
                self.auto_mode_combo.setCurrentIndex(mode_idx)
            self.auto_start_edit.setTime(hhmm_to_qtime(cfg.get("start_time"), "18:00"))
            self.auto_end_edit.setTime(hhmm_to_qtime(cfg.get("end_time"), "07:30"))

            self.auto_profile_combo.clear()
            for name in self._profiles:
                self.auto_profile_combo.addItem(name)
            np_idx = self.auto_profile_combo.findText(cfg.get("night_profile", ""))
            if np_idx >= 0:
                self.auto_profile_combo.setCurrentIndex(np_idx)

            self.auto_day_off_chk.setChecked(bool(cfg.get("turn_off_during_day", True)))
            self.auto_lock_off_chk.setChecked(bool(cfg.get("turn_off_on_lock", True)))
            self.auto_keyboard_chk.setChecked(bool(cfg.get("control_keyboard", True)))
            self.auto_mouse_chk.setChecked(bool(cfg.get("control_mouse", True)))
            self.auto_battery_saver_chk.setChecked(bool(cfg.get("battery_saver_enabled", False)))
            self.auto_saver_threshold_spin.setValue(self._cfg_int(cfg, "battery_saver_threshold", 20))
            self.auto_saver_brightness_spin.setValue(
                self._cfg_int(cfg, "battery_saver_brightness_pct", 15)
            )
            self.auto_low_alert_chk.setChecked(bool(cfg.get("low_battery_alert", True)))
            self.auto_low_threshold_spin.setValue(self._cfg_int(cfg, "low_battery_threshold", 20))
            self._update_auto_mode_fields()
        finally:
            self._syncing = False

    def _update_auto_mode_fields(self) -> None:
        is_fixed = self.auto_mode_combo.currentData() == "fixed"
        self.auto_start_edit.setVisible(is_fixed)
        self.auto_dash_lbl.setVisible(is_fixed)
        self.auto_end_edit.setVisible(is_fixed)
        if is_fixed:
            self.auto_info_lbl.setText(
                "Serviço silencioso em segundo plano (liga e desliga no horário definido)."
            )
        else:
            sr, ss = get_sun_times()
            self.auto_info_lbl.setText(
                f"Hoje na Maia: nascer às {sr.strftime('%H:%M')} · pôr do sol às {ss.strftime('%H:%M')}"
            )

    def _on_auto_toggled(self, checked: bool) -> None:
        self.auto_toggle_btn.setText("Automação: ON" if checked else "Automação: OFF")
        cfg = load_auto_config()
        cfg["enabled"] = checked
        save_auto_config(cfg)
        set_manual_override(None)
        ok, err = set_service_enabled(checked)
        if ok:
            self.feedback_lbl.setText(
                "Automação ativada em segundo plano ✓" if checked else "Automação desligada"
            )
        else:
            self.feedback_lbl.setText(f"Erro no serviço: {err}")

    def _on_auto_settings_changed(self) -> None:
        if self._syncing:
            return
        self._update_auto_mode_fields()
        prev_cfg = load_auto_config()
        saver_enabled = self.auto_battery_saver_chk.isChecked()
        cfg = {
            **prev_cfg,
            "enabled": self.auto_toggle_btn.isChecked(),
            "mode": self.auto_mode_combo.currentData(),
            "start_time": self.auto_start_edit.time().toString("HH:mm"),
            "end_time": self.auto_end_edit.time().toString("HH:mm"),
            "night_profile": self.auto_profile_combo.currentText(),
            "turn_off_during_day": self.auto_day_off_chk.isChecked(),
            "turn_off_on_lock": self.auto_lock_off_chk.isChecked(),
            "control_keyboard": self.auto_keyboard_chk.isChecked(),
            "control_mouse": self.auto_mouse_chk.isChecked(),
            "battery_saver_enabled": saver_enabled,
            "battery_saver_threshold": self.auto_saver_threshold_spin.value(),
            "battery_saver_brightness_pct": self.auto_saver_brightness_spin.value(),
            "low_battery_alert": self.auto_low_alert_chk.isChecked(),
            "low_battery_threshold": self.auto_low_threshold_spin.value(),
        }
        save_auto_config(cfg)
        # Só o que muda a iluminação invalida o override manual (os limites de bateria não).
        lighting_keys = (
            "enabled",
            "mode",
            "start_time",
            "end_time",
            "night_profile",
            "turn_off_during_day",
            "turn_off_on_lock",
            "control_keyboard",
            "control_mouse",
        )
        if any(cfg.get(key) != prev_cfg.get(key) for key in lighting_keys):
            set_manual_override(None)
        self._check_kb_battery_saver()
        self.mouse_tab.check_battery_saver(
            saver_enabled,
            int(cfg.get("battery_saver_threshold", 20)),
            int(cfg.get("battery_saver_brightness_pct", 15)),
        )
        self.feedback_lbl.setText("Preferências de automação guardadas ✓")

    def _apply_selected_profile(self) -> None:
        name = self.profile_combo.currentText()
        prof = self._profiles.get(name)
        if not prof:
            return
        if not self.device.is_connected:
            self._finish_profile_apply(name, prof, kb_applied=False)
            return

        eff = int(prof.get("effect", 1))
        bri = int(prof.get("brightness", 153))
        spd = int(prof.get("speed", 127))
        hue = int(prof.get("hue", 0))
        sat = int(prof.get("saturation", 255))

        def _ok(_result: object) -> None:
            self._syncing = True
            idx = self.effect_combo.findData(eff)
            if idx >= 0:
                self.effect_combo.setCurrentIndex(idx)
            self.brightness_slider.setValue(bri)
            self.brightness_val.setValue(round(bri * 100 / 255))
            self.speed_slider.setValue(spd)
            self.speed_val.setValue(round(spd * 100 / 255))
            self.hue_slider.setValue(hue)
            self.hue_val.setValue(hue)
            self.sat_slider.setValue(sat)
            self.sat_val.setValue(sat)
            if eff > 0:
                self._last_active_effect = eff
            self._update_power_button(eff > 0 and bri > 0)
            self._update_swatch()
            self._update_effect_dependent_state(eff)
            self._syncing = False
            self._finish_profile_apply(name, prof, kb_applied=True)

        def _error(exc: Exception) -> None:
            self._handle_hid_error(exc)
            self._finish_profile_apply(name, prof, kb_applied=False)

        self._kb_run(
            lambda: self.device.apply_and_save_rgb(eff, bri, spd, hue, sat),
            on_ok=_ok,
            on_error=_error,
        )

    def _finish_profile_apply(self, name: str, prof: dict, kb_applied: bool) -> None:
        applied_parts: list[str] = []
        if kb_applied:
            applied_parts.append("Teclado")
            self._set_kb_override("on" if int(prof.get("effect", 1)) > 0 else "off")
        mprof = prof.get("mouse")
        if isinstance(mprof, dict):
            if self.mouse_tab.apply_profile(mprof):
                applied_parts.append("Rato")
                mouse_on = self.mouse_tab.state.effect > 0
                set_manual_override("on" if mouse_on else "off", device="mouse")

        if applied_parts:
            self.feedback_lbl.setText(
                f"Perfil '{name}' aplicado ({' + '.join(applied_parts)}) ✓"
            )

    def _save_current_profile(self) -> None:
        name, ok = QInputDialog.getText(
            self, "Guardar Perfil", "Nome do novo perfil (Teclado + Rato):"
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        self._profiles[name] = {
            "effect": int(self.effect_combo.currentData()),
            "brightness": self.brightness_slider.value(),
            "speed": self.speed_slider.value(),
            "hue": self.hue_slider.value(),
            "saturation": self.sat_slider.value(),
            "mouse": self.mouse_tab.get_profile_dict(),
        }
        self._save_profiles_file(self._profiles)
        self._refresh_profile_combo(select_name=name)
        self.feedback_lbl.setText(f"Perfil '{name}' (Teclado + Rato) guardado ✓")

    def _delete_selected_profile(self) -> None:
        name = self.profile_combo.currentText()
        if not name or name not in self._profiles:
            return
        del self._profiles[name]
        self._save_profiles_file(self._profiles)
        self._refresh_profile_combo()
        self.feedback_lbl.setText(f"Perfil '{name}' apagado")

    def _on_brightness_changed(self, value: int) -> None:
        if not self._syncing:
            self.brightness_val.blockSignals(True)
            self.brightness_val.setValue(round(value * 100 / 255))
            self.brightness_val.blockSignals(False)
            if self.device.is_connected:
                self._brightness_timer.start()

    def _on_brightness_spin_changed(self, pct: int) -> None:
        if self._syncing:
            return
        raw = round(pct * 255 / 100)
        self.brightness_slider.blockSignals(True)
        self.brightness_slider.setValue(raw)
        self.brightness_slider.blockSignals(False)
        if self.device.is_connected:
            self._flush_brightness()

    def _flush_brightness(self) -> None:
        self._kb_send_latest(
            "brightness", (self.brightness_slider.value(),), self.device.set_brightness
        )

    def _on_speed_changed(self, value: int) -> None:
        if not self._syncing:
            self.speed_val.blockSignals(True)
            self.speed_val.setValue(round(value * 100 / 255))
            self.speed_val.blockSignals(False)
            if self.device.is_connected:
                self._speed_timer.start()

    def _on_speed_spin_changed(self, pct: int) -> None:
        if self._syncing:
            return
        raw = round(pct * 255 / 100)
        self.speed_slider.blockSignals(True)
        self.speed_slider.setValue(raw)
        self.speed_slider.blockSignals(False)
        if self.device.is_connected:
            self._flush_speed()

    def _flush_speed(self) -> None:
        self._kb_send_latest("speed", (self.speed_slider.value(),), self.device.set_speed)

    def _on_color_slider_changed(self) -> None:
        if not self._syncing:
            self.hue_val.blockSignals(True)
            self.sat_val.blockSignals(True)
            self.hue_val.setValue(self.hue_slider.value())
            self.sat_val.setValue(self.sat_slider.value())
            self.hue_val.blockSignals(False)
            self.sat_val.blockSignals(False)
        self._update_swatch()
        if not self._syncing and self.device.is_connected:
            self._color_timer.start()

    def _on_color_spin_changed(self) -> None:
        if self._syncing:
            return
        self.hue_slider.blockSignals(True)
        self.sat_slider.blockSignals(True)
        self.hue_slider.setValue(self.hue_val.value())
        self.sat_slider.setValue(self.sat_val.value())
        self.hue_slider.blockSignals(False)
        self.sat_slider.blockSignals(False)
        self._update_swatch()
        if self.device.is_connected:
            self._flush_color()

    def _flush_color(self) -> None:
        self._kb_send_latest(
            "color", (self.hue_slider.value(), self.sat_slider.value()), self.device.set_color
        )

    def _apply_preset(self, hue: int, sat: int) -> None:
        if not self.device.is_connected:
            return
        self._syncing = True
        self.hue_slider.setValue(hue)
        self.sat_slider.setValue(sat)
        self.hue_val.setValue(hue)
        self.sat_val.setValue(sat)
        self._update_swatch()
        self._syncing = False
        self._flush_color()

    def _open_color_dialog(self) -> None:
        initial = qmk_hs_to_qcolor(self.hue_slider.value(), self.sat_slider.value())
        chosen = QColorDialog.getColor(initial, self, "Escolher Cor RGB")
        if chosen.isValid():
            h, s = qcolor_to_qmk_hs(chosen)
            self._apply_preset(h, s)

    def _save_eeprom(self) -> None:
        args = (
            int(self.effect_combo.currentData()),
            self.brightness_slider.value(),
            self.speed_slider.value(),
            self.hue_slider.value(),
            self.sat_slider.value(),
        )
        self._kb_run(
            lambda: self.device.apply_and_save_rgb(*args),
            on_ok=lambda _result: self.feedback_lbl.setText("Guardado na memória do teclado ✓"),
        )

    def _setup_tray(self) -> None:
        self._force_quit = False
        self._tray: QSystemTrayIcon | None = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg")
        tray = QSystemTrayIcon(QIcon(icon_path), self)
        menu = QMenu()

        self._tray_bat_action = menu.addAction("Rato: --%")
        self._tray_bat_action.setEnabled(False)
        menu.addSeparator()

        open_act = menu.addAction("Abrir Periféricos RGB")
        open_act.triggered.connect(self._show_window)

        kb_toggle_act = menu.addAction("Teclado: Ligar / Desligar Luzes")
        kb_toggle_act.triggered.connect(lambda: self.power_btn.click())

        mouse_toggle_act = menu.addAction("Rato: Ligar / Desligar Luzes")
        mouse_toggle_act.triggered.connect(lambda: self.mouse_tab.power_btn.click())

        all_on_act = menu.addAction("Teclado + Rato: Ligar Luzes")
        all_on_act.triggered.connect(lambda: self._set_all_lights(True))
        all_off_act = menu.addAction("Teclado + Rato: Desligar Luzes")
        all_off_act.triggered.connect(lambda: self._set_all_lights(False))

        self._tray_profiles_menu = menu.addMenu("Perfis (Teclado + Rato)")
        self._rebuild_tray_profiles()

        self._tray_hp_anc_menu = menu.addMenu("Auscultadores (ANC)")
        for mode_id, mode_label in ((0, "Desligado"), (1, "Cancelamento de Ruído"), (2, "Transparência")):
            act = QAction(mode_label, self._tray_hp_anc_menu)
            act.triggered.connect(lambda _, m=mode_id: self.headphones_tab.set_anc_mode(m))
            self._tray_hp_anc_menu.addAction(act)

        self._tray_webcam_menu = menu.addMenu("Webcam (Anker C200)")
        for fov_deg, fov_label in FOV_PRESETS.items():
            act = QAction(f"FOV: {fov_label}", self._tray_webcam_menu)
            act.triggered.connect(lambda _, d=fov_deg: self.webcam_tab.set_fov(d))
            self._tray_webcam_menu.addAction(act)
        self._tray_webcam_menu.addSeparator()
        for mic_deg, mic_label in MIC_MODES.items():
            act = QAction(f"Microfone: {mic_label}", self._tray_webcam_menu)
            act.triggered.connect(lambda _, d=mic_deg: self.webcam_tab.set_mic_pickup(d))
            self._tray_webcam_menu.addAction(act)
        self._tray_webcam_menu.addSeparator()
        for pname in QUICK_PROFILES:
            act = QAction(f"Perfil: {pname}", self._tray_webcam_menu)
            act.triggered.connect(lambda _, n=pname: self.webcam_tab.apply_quick_profile(n))
            self._tray_webcam_menu.addAction(act)

        menu.addSeparator()
        quit_act = menu.addAction("Sair")
        quit_act.triggered.connect(self._quit_app)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

        self._tray_timer = QTimer(self)
        self._tray_timer.setInterval(3000)
        self._tray_timer.timeout.connect(self._update_tray_tooltip)
        self._tray_timer.start()
        self._update_tray_tooltip()

    def _set_all_lights(self, on: bool) -> None:
        """Liga ou desliga as luzes do teclado e do rato de uma vez (os que estiverem ligados ao PC)."""
        for btn in (self.power_btn, self.mouse_tab.power_btn):
            # click() passa pelo mesmo caminho do botão "Luzes" e ignora um dispositivo ausente.
            if btn.isEnabled() and btn.isChecked() != on:
                btn.click()

    def _rebuild_tray_profiles(self) -> None:
        if not hasattr(self, "_tray_profiles_menu"):
            return
        self._tray_profiles_menu.clear()
        for name in self._profiles:
            act = QAction(name, self._tray_profiles_menu)
            act.triggered.connect(lambda _, n=name: self._apply_profile_by_name(n))
            self._tray_profiles_menu.addAction(act)

    def _apply_profile_by_name(self, name: str) -> None:
        idx = self.profile_combo.findText(name)
        if idx >= 0:
            self.profile_combo.setCurrentIndex(idx)
            self._apply_selected_profile()

    def _build_tray_icon(
        self,
        kb_pct: int | None,
        mouse_pct: int | None,
        any_charging: bool,
    ) -> QIcon:
        vals = [v for v in (kb_pct, mouse_pct) if v is not None]
        min_pct = min(vals) if vals else None
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg")
        base_icon = QIcon(icon_path)
        pm = base_icon.pixmap(64, 64)
        if pm.isNull():
            pm = QPixmap(64, 64)
            pm.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if min_pct is None:
            badge_color = QColor("#7c8598")
            text = "--"
        else:
            if min_pct > 50:
                badge_color = QColor("#4cd964")
            elif min_pct > 20:
                badge_color = QColor("#ffd60a")
            else:
                badge_color = QColor("#ff453a")
            text = f"{min_pct}"

        badge_rect = QRect(22, 30, 40, 32)
        painter.setPen(QPen(QColor("#121418"), 3))
        painter.setBrush(QBrush(badge_color))
        painter.drawRoundedRect(badge_rect, 10, 10)

        font = QFont("Inter", 14, QFont.Weight.Bold)
        font.setPixelSize(18 if len(text) <= 2 else 14)
        painter.setFont(font)
        text_color = QColor("#121418") if min_pct is not None and min_pct > 20 else QColor("#ffffff")
        painter.setPen(text_color)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, text)

        if any_charging:
            dot_rect = QRect(4, 4, 14, 14)
            painter.setPen(QPen(QColor("#121418"), 2))
            painter.setBrush(QBrush(QColor("#ffd60a")))
            painter.drawEllipse(dot_rect)

        painter.end()
        return QIcon(pm)

    def _update_tray_tooltip(self) -> None:
        if not self._tray:
            return
        pct = self.mouse_tab.state.battery_pct
        mouse_charging = self.mouse_tab.device.conn_type == "usb"
        kb_charging = self.device.connection_mode == "USB-C"
        bat_str = f"{pct}%" if pct is not None else "--%"
        if mouse_charging:
            bat_str += " (A carregar)"
        kb_pct = self._kb_battery_pct
        kb_str = f"{kb_pct}%" if kb_pct is not None else "--%"
        if kb_charging:
            kb_str += " (USB-C)"
        hp_pct = self.headphones_tab.state.battery_pct
        hp_str = f"{hp_pct}%" if hp_pct is not None else "--%"
        if self.headphones_tab.device.connected and hp_pct is not None:
            self._tray_bat_action.setText(f"Teclado: {kb_str}  |  Rato: {bat_str}  |  Neo: {hp_str}")
            self._tray.setToolTip(
                f"Periféricos RGB — Teclado: {kb_str} | Rato: {bat_str} | Neo: {hp_str}"
            )
        else:
            self._tray_bat_action.setText(f"Teclado: {kb_str}  |  Rato: {bat_str}")
            self._tray.setToolTip(f"Periféricos RGB — Teclado: {kb_str} | Rato: {bat_str}")

        icon_key = (kb_pct, pct, kb_charging or mouse_charging)
        if icon_key != self._last_tray_icon_key:
            self._last_tray_icon_key = icon_key
            self._tray.setIcon(self._build_tray_icon(kb_pct, pct, kb_charging or mouse_charging))

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.isVisible():
                self.hide()
            else:
                self._show_window()

    def _sync_color_to_mouse(self) -> None:
        c = qmk_hs_to_qcolor(self.hue_slider.value(), self.sat_slider.value())
        self.mouse_tab._apply_color((c.red(), c.green(), c.blue()))
        self.feedback_lbl.setText("Cor copiada para o rato ✓")

    def _apply_rgb_from_mouse(self, rgb: tuple[int, int, int]) -> None:
        if not self.device.is_connected:
            self.mouse_tab.feedback_lbl.setText("Teclado desligado para copiar cor")
            return
        h, s = qcolor_to_qmk_hs(QColor(rgb[0], rgb[1], rgb[2]))
        self._apply_preset(h, s)
        self.mouse_tab.feedback_lbl.setText("Cor copiada para o teclado ✓")

    @staticmethod
    def _autostart_path() -> str:
        return os.path.expanduser("~/.config/autostart/keychron-rgb.desktop")

    def _is_autostart_enabled(self) -> bool:
        return os.path.exists(self._autostart_path())

    def _on_autostart_toggled(self, state: int) -> None:
        path = self._autostart_path()
        if state:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            app_dir = os.path.dirname(os.path.abspath(__file__))
            with open(path, "w", encoding="utf-8") as f:
                f.write(
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Name=Periféricos RGB\n"
                    f'Exec=python3 "{app_dir}/app.py" --minimized\n'
                    f"Icon={app_dir}/icon.svg\n"
                    "X-GNOME-Autostart-enabled=true\n"
                )
            self.feedback_lbl.setText("Arranque minimizado ativado ✓")
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            self.feedback_lbl.setText("Arranque automático desativado")

    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.connect_and_sync(keep_on_sleep=True)

    def _quit_app(self) -> None:
        self._force_quit = True
        self.close()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._tray and self._tray.isVisible() and not self._force_quit:
            event.ignore()
            self.hide()
            return
        if self._tray:
            self._tray.hide()
        self._stop_monitors.set()
        # O fecho vai pela fila, para não tirar o dispositivo a um comando que esteja a meio.
        self._kb_queue.submit(self.device.close)
        self._kb_queue.stop(wait=2.0)
        self.mouse_tab.close_device()
        self.headphones_tab.close_device()
        self.webcam_tab.close_device()
        super().closeEvent(event)


def main() -> int:
    instance = SingleInstance()
    if not instance.acquire():
        # Já há uma app aberta: mostra a janela dela em vez de criar uma segunda.
        if "--minimized" not in sys.argv:
            instance.ask_running_instance_to_show()
        print("Periféricos RGB já está aberta.")
        return 0
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_STYLESHEET)
    icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.svg")
    app.setWindowIcon(QIcon(icon_path))
    win = KeychronRGBWindow()
    instance.listen(win._show_window)
    if "--minimized" not in sys.argv or win._tray is None:
        win.show()
    try:
        return app.exec()
    finally:
        instance.close()


if __name__ == "__main__":
    raise SystemExit(main())
