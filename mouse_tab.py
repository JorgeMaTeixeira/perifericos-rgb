"""Separador de controlo do rato Glorious Model I 2 Wireless."""

from __future__ import annotations

import os
import socket
import time

from PySide6.QtCore import QSocketNotifier, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from automation import load_config as load_auto_config
from automation import low_battery_alert_settings, notify_battery_event, set_manual_override
from battery_dialog import BatteryHistoryDialog
from battery_log import format_battery_summary, record_battery
from battery_logic import BatteryAlerts, saver_should_be_active
from glorious_hid import (
    DPI_MAX,
    DPI_MIN,
    DPI_STEP,
    LIFT_OFF_OPTIONS,
    MOUSE_COLOR_EFFECTS,
    MOUSE_EFFECTS,
    MOUSE_STATE_PATH,
    POLLING_RATES,
    GloriousMouseDevice,
    MouseState,
    load_mouse_state,
    save_mouse_state,
)

# Intervalo mínimo para regravar apenas a marca temporal da bateria quando a % não muda
# (muito abaixo das 6h de READING_MAX_AGE_SEC usadas pelo serviço de automação).
BATTERY_TS_REFRESH_SEC = 1800.0
NETLINK_KOBJECT_UEVENT = 15

MOUSE_COLOR_PRESETS: list[tuple[str, tuple[int, int, int], str]] = [
    ("Branco", (255, 255, 255), "#ffffff"),
    ("Vermelho", (255, 40, 40), "#ff3b30"),
    ("Laranja", (255, 110, 0), "#ff7b00"),
    ("Amarelo", (255, 214, 10), "#ffd60a"),
    ("Verde", (48, 209, 88), "#30d158"),
    ("Ciano", (50, 212, 222), "#32d4de"),
    ("Azul", (10, 132, 255), "#0a84ff"),
    ("Roxo", (191, 90, 242), "#bf5af2"),
    ("Rosa", (255, 55, 95), "#ff375f"),
]


class MouseTab(QWidget):
    """Painel de bateria e iluminação RGB do Glorious Model I 2 Wireless."""

    syncColorRequested = Signal(tuple)
    batteryUpdated = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.device = GloriousMouseDevice()
        self.state: MouseState = load_mouse_state()
        self._syncing = False
        self._alerts = BatteryAlerts()
        self._saver_active = False
        self._pre_saver_brightness: int | None = None
        self._reconnect_ticks = 0
        self._fallback_sync_ticks = 0
        self._awaiting_post_charge_reading = False
        self._hid_notifiers: dict[int, QSocketNotifier] = {}
        self._udev_sock: socket.socket | None = None
        self._udev_notifier: QSocketNotifier | None = None
        self._last_active_effect = (
            self.state.effect if self.state.effect > 0 else self.state.last_active_effect
        )
        self._state_mtime: float = self._get_state_mtime()

        self._apply_timer = QTimer(self)
        self._apply_timer.setSingleShot(True)
        self._apply_timer.setInterval(80)
        self._apply_timer.timeout.connect(self._send_lighting)

        self._hotplug_retry_timer = QTimer(self)
        self._hotplug_retry_timer.setSingleShot(True)
        self._hotplug_retry_timer.setInterval(250)
        self._hotplug_retry_timer.timeout.connect(self._refresh_connections)

        self._battery_timer = QTimer(self)
        self._battery_timer.setInterval(1500)
        self._battery_timer.timeout.connect(self._poll_battery)

        self._build_ui()
        self._load_ui_from_state()
        self._setup_udev_monitor()
        self.connect_mouse()
        self._battery_timer.start()

    @staticmethod
    def _make_spin(min_v: int, max_v: int, suffix: str = "%") -> QSpinBox:
        spin = QSpinBox()
        spin.setObjectName("valueBadge")
        spin.setRange(min_v, max_v)
        spin.setSuffix(suffix)
        spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        spin.setKeyboardTracking(False)
        return spin

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)

        # Cabeçalho
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("Glorious Model I 2 Wireless")
        title_lbl.setObjectName("title")
        self.status_lbl = QLabel("A procurar rato...")
        self.status_lbl.setObjectName("subtitle")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.status_lbl)

        self.power_btn = QPushButton("Luzes: ON")
        self.power_btn.setObjectName("powerBtn")
        self.power_btn.setCheckable(True)
        self.power_btn.clicked.connect(self._on_power_toggled)

        self.reconnect_btn = QPushButton("Reconectar")
        self.reconnect_btn.clicked.connect(self.connect_mouse)

        header.addLayout(title_box, 1)
        header.addWidget(self.power_btn)
        header.addWidget(self.reconnect_btn)
        layout.addLayout(header)

        # Card: Bateria
        bat_card = QFrame()
        bat_card.setObjectName("card")
        bat_layout = QVBoxLayout(bat_card)
        bat_layout.setContentsMargins(16, 12, 16, 14)
        bat_layout.setSpacing(8)

        bat_top = QHBoxLayout()
        bat_header = QLabel("Bateria")
        bat_header.setObjectName("sectionTitle")
        self.charging_lbl = QLabel("")
        self.charging_lbl.setObjectName("subtitle")
        self.history_btn = QPushButton("Histórico")
        self.history_btn.setStyleSheet("padding: 3px 9px; font-size: 11px;")
        self.history_btn.setToolTip("Ver gráfico e registo de bateria do rato")
        self.history_btn.clicked.connect(self._open_battery_history)
        bat_top.addWidget(bat_header)
        bat_top.addStretch()
        bat_top.addWidget(self.charging_lbl)
        bat_top.addWidget(self.history_btn)
        bat_layout.addLayout(bat_top)

        bat_row = QHBoxLayout()
        bat_row.setSpacing(10)
        self.battery_bar = QProgressBar()
        self.battery_bar.setRange(0, 100)
        self.battery_bar.setTextVisible(False)
        self.battery_bar.setFixedHeight(10)
        self.battery_pct_lbl = QLabel("--%")
        self.battery_pct_lbl.setObjectName("subtitle")
        self.battery_pct_lbl.setStyleSheet(
            "font-size: 14px; font-weight: 700; color: #f0f3f8; min-width: 46px;"
        )
        self.battery_pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bat_row.addWidget(self.battery_bar, 1)
        bat_row.addWidget(self.battery_pct_lbl)
        bat_layout.addLayout(bat_row)

        self.battery_note_lbl = QLabel(
            "Atualiza automaticamente em 2.4G quando mexes no rato."
        )
        self.battery_note_lbl.setObjectName("subtitle")
        bat_layout.addWidget(self.battery_note_lbl)
        layout.addWidget(bat_card)

        # Card: Iluminação
        self.fx_card = QFrame()
        self.fx_card.setObjectName("card")
        fx_layout = QVBoxLayout(self.fx_card)
        fx_layout.setContentsMargins(16, 14, 16, 16)
        fx_layout.setSpacing(12)

        fx_header = QLabel("Iluminação")
        fx_header.setObjectName("sectionTitle")
        fx_layout.addWidget(fx_header)

        eff_row = QHBoxLayout()
        eff_lbl = QLabel("Efeito")
        eff_lbl.setFixedWidth(85)
        self.effect_combo = QComboBox()
        for eff_id, eff_name in MOUSE_EFFECTS:
            self.effect_combo.addItem(eff_name, eff_id)
        self.effect_combo.currentIndexChanged.connect(self._on_effect_changed)
        eff_row.addWidget(eff_lbl)
        eff_row.addWidget(self.effect_combo, 1)
        fx_layout.addLayout(eff_row)

        bri_row = QHBoxLayout()
        bri_lbl = QLabel("Brilho")
        bri_lbl.setFixedWidth(85)
        self.brightness_slider = QSlider(Qt.Orientation.Horizontal)
        self.brightness_slider.setRange(0, 100)
        self.brightness_slider.valueChanged.connect(self._on_bri_slider)
        self.brightness_spin = self._make_spin(0, 100, "%")
        self.brightness_spin.valueChanged.connect(self._on_bri_spin)
        bri_row.addWidget(bri_lbl)
        bri_row.addWidget(self.brightness_slider, 1)
        bri_row.addWidget(self.brightness_spin)
        fx_layout.addLayout(bri_row)

        spd_row = QHBoxLayout()
        self.speed_lbl = QLabel("Velocidade")
        self.speed_lbl.setFixedWidth(85)
        self.speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.speed_slider.setRange(0, 100)
        self.speed_slider.valueChanged.connect(self._on_spd_slider)
        self.speed_spin = self._make_spin(0, 100, "%")
        self.speed_spin.valueChanged.connect(self._on_spd_spin)
        spd_row.addWidget(self.speed_lbl)
        spd_row.addWidget(self.speed_slider, 1)
        spd_row.addWidget(self.speed_spin)
        fx_layout.addLayout(spd_row)

        layout.addWidget(self.fx_card)

        # Card: Cor (uniforme com o separador do teclado)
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

        picker_row = QHBoxLayout()
        self.color_swatch = QLabel()
        self.color_swatch.setFixedSize(36, 36)
        self.picker_btn = QPushButton("Escolher Cor...")
        self.picker_btn.clicked.connect(self._open_color_dialog)
        self.sync_to_kb_btn = QPushButton("Copiar → Teclado")
        self.sync_to_kb_btn.setToolTip("Aplicar esta cor no teclado Keychron V6 Max")
        self.sync_to_kb_btn.clicked.connect(
            lambda: self.syncColorRequested.emit(self.state.color)
        )
        picker_row.addWidget(self.color_swatch)
        picker_row.addWidget(self.picker_btn)
        picker_row.addWidget(self.sync_to_kb_btn)
        picker_row.addStretch()
        color_layout.addLayout(picker_row)

        presets_row = QHBoxLayout()
        presets_row.setSpacing(6)
        for name, rgb, hex_color in MOUSE_COLOR_PRESETS:
            btn = QPushButton()
            btn.setToolTip(name)
            btn.setFixedSize(28, 28)
            btn.setStyleSheet(
                f"QPushButton {{ background-color: {hex_color}; border-radius: 14px; "
                f"border: 2px solid #2b303b; padding: 0; }}"
                f"QPushButton:hover {{ border-color: #ffffff; }}"
            )
            btn.clicked.connect(lambda _, c=rgb: self._apply_color(c))
            presets_row.addWidget(btn)
        presets_row.addStretch()
        color_layout.addLayout(presets_row)

        layout.addWidget(self.color_card)

        # Card: Desempenho (DPI, Polling Rate, LOD, Debounce)
        self.perf_card = QFrame()
        self.perf_card.setObjectName("card")
        perf_layout = QVBoxLayout(self.perf_card)
        perf_layout.setContentsMargins(16, 12, 16, 14)
        perf_layout.setSpacing(10)

        perf_top = QHBoxLayout()
        perf_header = QLabel("Desempenho (DPI & Polling)")
        perf_header.setObjectName("sectionTitle")
        self.apply_perf_btn = QPushButton("Aplicar Desempenho")
        self.apply_perf_btn.setObjectName("primaryBtn")
        self.apply_perf_btn.clicked.connect(self._apply_performance)
        perf_top.addWidget(perf_header)
        perf_top.addStretch()
        perf_top.addWidget(self.apply_perf_btn)
        perf_layout.addLayout(perf_top)

        perf_row1 = QHBoxLayout()
        perf_row1.setSpacing(8)
        poll_lbl = QLabel("Polling")
        self.polling_combo = QComboBox()
        for rate in sorted(POLLING_RATES):
            self.polling_combo.addItem(f"{rate} Hz", rate)

        lod_lbl = QLabel("LOD")
        self.lod_combo = QComboBox()
        for lod_val, lod_text in LIFT_OFF_OPTIONS:
            self.lod_combo.addItem(lod_text, lod_val)

        deb_lbl = QLabel("Debounce")
        self.debounce_spin = self._make_spin(0, 16, " ms")
        self.debounce_spin.setSingleStep(2)

        perf_row1.addWidget(poll_lbl)
        perf_row1.addWidget(self.polling_combo, 1)
        perf_row1.addWidget(lod_lbl)
        perf_row1.addWidget(self.lod_combo)
        perf_row1.addWidget(deb_lbl)
        perf_row1.addWidget(self.debounce_spin)
        perf_layout.addLayout(perf_row1)

        dpi_row = QHBoxLayout()
        dpi_row.setSpacing(6)
        dpi_lbl = QLabel("DPI")
        dpi_lbl.setFixedWidth(30)
        dpi_row.addWidget(dpi_lbl)

        self._dpi_stage_btns: list[QPushButton] = []
        self._dpi_stage_spins: list[QSpinBox] = []
        for idx in range(4):
            stage_box = QVBoxLayout()
            stage_box.setSpacing(4)
            btn = QPushButton(f"Nível {idx + 1}")
            btn.setCheckable(True)
            btn.setStyleSheet("padding: 4px 6px; font-size: 11px;")
            btn.clicked.connect(lambda _, i=idx: self._select_dpi_stage(i))
            spin = QSpinBox()
            spin.setObjectName("valueBadge")
            spin.setRange(DPI_MIN, DPI_MAX)
            spin.setSingleStep(DPI_STEP)
            spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
            spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
            spin.setKeyboardTracking(False)
            stage_box.addWidget(btn)
            stage_box.addWidget(spin)
            dpi_row.addLayout(stage_box, 1)
            self._dpi_stage_btns.append(btn)
            self._dpi_stage_spins.append(spin)
        perf_layout.addLayout(dpi_row)

        layout.addWidget(self.perf_card)

        self.feedback_lbl = QLabel("")
        self.feedback_lbl.setObjectName("subtitle")
        layout.addWidget(self.feedback_lbl)

    def _load_ui_from_state(self) -> None:
        self._syncing = True
        try:
            idx = self.effect_combo.findData(self.state.effect)
            if idx >= 0:
                self.effect_combo.setCurrentIndex(idx)
            self.brightness_slider.setValue(self.state.brightness)
            self.brightness_spin.setValue(self.state.brightness)
            self.speed_slider.setValue(self.state.speed)
            self.speed_spin.setValue(self.state.speed)
            self._update_swatch()
            self._update_power_button(self.state.effect > 0 and self.state.brightness > 0)
            self._update_dependent_controls(self.state.effect)
            self._render_battery(self.state.battery_pct)
            self._update_battery_note()

            p_idx = self.polling_combo.findData(self.state.polling_rate)
            if p_idx >= 0:
                self.polling_combo.setCurrentIndex(p_idx)
            l_idx = self.lod_combo.findData(self.state.lift_off)
            if l_idx >= 0:
                self.lod_combo.setCurrentIndex(l_idx)
            self.debounce_spin.setValue(self.state.debounce)
            for i in range(4):
                dpi_val = self.state.dpi_stages[i][0] if i < len(self.state.dpi_stages) else 800
                self._dpi_stage_spins[i].setValue(dpi_val)
            self._select_dpi_stage(min(self.state.active_dpi_stage, 3))
        finally:
            self._syncing = False

    def _open_battery_history(self) -> None:
        dlg = BatteryHistoryDialog(
            "mouse",
            "Glorious Model I 2",
            current_pct=self.state.battery_pct,
            is_charging=self.device.conn_type == "usb",
            parent=self,
        )
        dlg.exec()
        self._update_battery_note()

    def _update_battery_note(self) -> None:
        if self._awaiting_post_charge_reading and self.device.conn_type == "receiver":
            self.battery_note_lbl.setText(
                "Cabo desligado — mexe no rato para atualizar a bateria via 2.4G."
            )
            return
        summary = format_battery_summary(
            "mouse", self.state.battery_pct, self.device.conn_type == "usb"
        )
        if summary:
            self.battery_note_lbl.setText(summary)
        else:
            self.battery_note_lbl.setText(
                "Atualiza automaticamente em 2.4G quando mexes no rato."
            )

    def _select_dpi_stage(self, idx: int) -> None:
        self.state.active_dpi_stage = idx
        for i, btn in enumerate(self._dpi_stage_btns):
            active = i == idx
            btn.blockSignals(True)
            btn.setChecked(active)
            if active:
                btn.setStyleSheet(
                    "padding: 4px 6px; font-size: 11px; background-color: #3b76f6; "
                    "border-color: #4f8cff; color: #ffffff;"
                )
            else:
                btn.setStyleSheet("padding: 4px 6px; font-size: 11px;")
            btn.blockSignals(False)
        if not self._syncing:
            self._persist_state()

    def _apply_performance(self) -> None:
        stages: list[tuple[int, tuple[int, int, int]]] = []
        for i in range(4):
            dpi = int(self._dpi_stage_spins[i].value())
            dpi = max(DPI_MIN, min(DPI_MAX, round(dpi / DPI_STEP) * DPI_STEP))
            self._dpi_stage_spins[i].setValue(dpi)
            color = self.state.dpi_stages[i][1] if i < len(self.state.dpi_stages) else (255, 255, 255)
            stages.append((dpi, color))

        # A interface edita 4 níveis; os restantes que o rato tenha guardados são mantidos.
        self.state.dpi_stages = stages + list(self.state.dpi_stages[4:])
        self.state.polling_rate = int(self.polling_combo.currentData())
        self.state.lift_off = int(self.lod_combo.currentData())
        self.state.debounce = int(self.debounce_spin.value())
        self._persist_state()

        if not self.device.is_connected:
            self.feedback_lbl.setText("Rato desligado — desempenho guardado localmente")
            return
        prev_conn = self.device.conn_type
        self._disable_hid_notifiers()
        try:
            self.device.set_performance(
                dpi_stages=self.state.dpi_stages,
                active_stage=self.state.active_dpi_stage,
                polling_rate=self.state.polling_rate,
                lift_off=self.state.lift_off,
                debounce=self.state.debounce,
            )
            self._sync_hid_notifiers()
            if self.device.conn_type != prev_conn:
                self._on_connection_updated(prev_conn, force_ui=True)
            active_dpi = self.state.dpi_stages[self.state.active_dpi_stage][0]
            self.feedback_lbl.setText(
                f"Desempenho aplicado ({active_dpi} DPI · {self.state.polling_rate} Hz) ✓"
            )
        except Exception as exc:
            self._sync_hid_notifiers()
            if not self.device.is_connected:
                self._apply_disconnected_ui(f"Ligação perdida: {exc}", had_connection=True)
            self.feedback_lbl.setText(f"Erro ao aplicar desempenho: {exc}")

    def get_profile_dict(self) -> dict:
        return {
            "effect": self.state.effect,
            "brightness": self.state.brightness,
            "speed": self.state.speed,
            "color": list(self.state.color),
        }

    def apply_profile(self, mprof: dict) -> bool:
        if not isinstance(mprof, dict):
            return False
        self.state.effect = int(mprof.get("effect", self.state.effect))
        self.state.brightness = int(mprof.get("brightness", self.state.brightness))
        self.state.speed = int(mprof.get("speed", self.state.speed))
        raw_col = mprof.get("color", list(self.state.color))
        self.state.color = (int(raw_col[0]), int(raw_col[1]), int(raw_col[2]))
        if self.state.effect > 0:
            self._last_active_effect = self.state.effect
        self._load_ui_from_state()
        self._send_lighting()
        return self.device.is_connected

    def _render_battery(self, pct: int | None) -> None:
        if pct is None:
            self.battery_bar.setValue(0)
            self.battery_pct_lbl.setText("--%")
            return
        self.battery_bar.setValue(pct)
        self.battery_pct_lbl.setText(f"{pct}%")
        color = "#4cd964" if pct > 50 else ("#ffd60a" if pct > 20 else "#ff453a")
        self.battery_bar.setStyleSheet(
            f"QProgressBar {{ background-color: #252933; border: 1px solid #343a47; border-radius: 5px; }}"
            f"QProgressBar::chunk {{ background-color: {color}; border-radius: 4px; }}"
        )

    def _update_swatch(self) -> None:
        r, g, b = self.state.color
        self.color_swatch.setStyleSheet(
            f"background-color: rgb({r},{g},{b}); border-radius: 8px; border: 1px solid #3e4554;"
        )

    def _update_power_button(self, is_on: bool) -> None:
        self.power_btn.blockSignals(True)
        self.power_btn.setChecked(is_on)
        self.power_btn.setText("Luzes: ON" if is_on else "Luzes: OFF")
        self.power_btn.blockSignals(False)

    def _update_dependent_controls(self, eff_id: int) -> None:
        uses_color = eff_id in MOUSE_COLOR_EFFECTS
        uses_speed = eff_id not in (0, 4)
        self.speed_slider.setEnabled(uses_speed)
        self.speed_spin.setEnabled(uses_speed)
        self.speed_lbl.setEnabled(uses_speed)
        self.picker_btn.setEnabled(uses_color)
        self.color_note_lbl.setText("" if uses_color else "(não aplicável neste efeito)")

    def _setup_udev_monitor(self) -> None:
        """Escuta eventos udev (Netlink) para detetar cabo USB-C e dongle sem polling."""
        if not hasattr(socket, "AF_NETLINK"):
            return
        try:
            sock = socket.socket(
                socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT
            )
            sock.setblocking(False)
            sock.bind((0, 1 | 2))
        except OSError:
            return
        self._udev_sock = sock
        self._udev_notifier = QSocketNotifier(sock.fileno(), QSocketNotifier.Type.Read, self)
        self._udev_notifier.activated.connect(self._on_udev_event)

    def _close_udev_monitor(self) -> None:
        if self._udev_notifier is not None:
            self._udev_notifier.setEnabled(False)
            self._udev_notifier.deleteLater()
            self._udev_notifier = None
        if self._udev_sock is not None:
            try:
                self._udev_sock.close()
            except OSError:
                pass
            self._udev_sock = None

    def _on_udev_event(self) -> None:
        if self._udev_sock is None:
            return
        relevant = False
        while True:
            try:
                pkt = self._udev_sock.recv(8192)
            except BlockingIOError:
                break
            except OSError:
                break
            if not pkt:
                break
            lower = pkt.lower()
            if b"hidraw" in lower or b"093a" in lower:
                relevant = True
        if relevant:
            self._refresh_connections()
            # Segunda verificação curta caso o evento do kernel chegue antes da regra uaccess.
            self._hotplug_retry_timer.start()

    def _active_device_fds(self) -> set[int]:
        fds: set[int] = set()
        for attr in ("usb_fd", "receiver_fd", "fd"):
            val = getattr(self.device, attr, None)
            if isinstance(val, int) and val >= 0:
                fds.add(val)
        return fds

    def _disable_hid_notifiers(self) -> None:
        for notifier in self._hid_notifiers.values():
            notifier.setEnabled(False)

    def _clear_hid_notifiers(self) -> None:
        for notifier in self._hid_notifiers.values():
            notifier.setEnabled(False)
            notifier.deleteLater()
        self._hid_notifiers.clear()

    def _sync_hid_notifiers(self) -> None:
        wanted = self._active_device_fds()
        for fd in list(self._hid_notifiers):
            if fd not in wanted:
                notifier = self._hid_notifiers.pop(fd)
                notifier.setEnabled(False)
                notifier.deleteLater()
        for fd in wanted:
            existing = self._hid_notifiers.get(fd)
            if existing is not None:
                existing.setEnabled(True)
            else:
                notifier = QSocketNotifier(fd, QSocketNotifier.Type.Read, self)
                notifier.activated.connect(
                    lambda *_args, watched_fd=fd: self._on_hid_notifier_activated(watched_fd)
                )
                self._hid_notifiers[fd] = notifier

    def _on_hid_notifier_activated(self, fd: int) -> None:
        notifier = self._hid_notifiers.get(fd)
        if notifier is not None:
            notifier.setEnabled(False)
        self._poll_battery()
        self._sync_hid_notifiers()

    def _apply_disconnected_ui(self, reason: str, *, had_connection: bool) -> None:
        self._clear_hid_notifiers()
        self._awaiting_post_charge_reading = False
        self.fx_card.setEnabled(False)
        self.color_card.setEnabled(False)
        self.perf_card.setEnabled(False)
        self.power_btn.setEnabled(False)
        self.status_lbl.setText(f"Desligado ({reason})" if reason else "Desligado")
        self.status_lbl.setStyleSheet("color: #ff6b6b; font-size: 12px;")
        self.charging_lbl.setText("")
        if had_connection:
            self.batteryUpdated.emit()

    def _on_connection_updated(
        self, prev_conn: str, *, path_hint: str = "", force_ui: bool = False
    ) -> None:
        cur_conn = self.device.conn_type
        if cur_conn == "usb" and prev_conn != "usb":
            self._awaiting_post_charge_reading = False
            self._alerts.low_alerted = False
            if self.state.battery_pct is not None:
                record_battery("mouse", self.state.battery_pct, True)
        elif prev_conn == "usb" and cur_conn == "receiver":
            self._awaiting_post_charge_reading = True

        if force_ui or cur_conn != prev_conn:
            self.fx_card.setEnabled(True)
            self.color_card.setEnabled(True)
            self.perf_card.setEnabled(True)
            self.power_btn.setEnabled(True)
            path = getattr(self.device, "path", None) or path_hint
            self.status_lbl.setText(f"Ligado via {self.device.connection_label} ({path})")
            self.status_lbl.setStyleSheet("color: #4cd964; font-size: 12px;")
            self._refresh_charging_label()
            self._update_battery_note()
            if not self._awaiting_post_charge_reading:
                cfg = load_auto_config()
                self.check_battery_saver(
                    bool(cfg.get("battery_saver_enabled", False)),
                    int(cfg.get("battery_saver_threshold", 20)),
                    int(cfg.get("battery_saver_brightness_pct", 15)),
                )
            self.batteryUpdated.emit()

    def _refresh_connections(self) -> None:
        """Sincroniza USB-C e receiver 2.4G sem fechar o receiver já aberto."""
        prev_connected = self.device.is_connected
        prev_conn = self.device.conn_type if prev_connected else ""
        prev_path = getattr(self.device, "path", None)
        self._disable_hid_notifiers()

        sync_fn = getattr(self.device, "sync_connections", None)
        path_hint = ""
        if callable(sync_fn):
            sync_fn()
            if not self.device.is_connected:
                if prev_connected:
                    self._apply_disconnected_ui(
                        "Glorious Model I 2 Wireless não encontrado", had_connection=True
                    )
                else:
                    self._clear_hid_notifiers()
                return
        else:
            try:
                path_hint = self.device.connect() or ""
            except Exception as exc:
                if prev_connected:
                    self._apply_disconnected_ui(str(exc), had_connection=True)
                else:
                    self._clear_hid_notifiers()
                return

        self._sync_hid_notifiers()
        changed = (
            not prev_connected
            or self.device.conn_type != prev_conn
            or getattr(self.device, "path", None) != prev_path
        )
        if changed:
            self._on_connection_updated(prev_conn, path_hint=path_hint, force_ui=True)
            if prev_conn == "usb" and self.device.conn_type == "receiver":
                self._poll_battery()

    def connect_mouse(self) -> None:
        self.feedback_lbl.setText("")
        prev_connected = self.device.is_connected
        prev_conn = self.device.conn_type if prev_connected else ""
        self._clear_hid_notifiers()
        try:
            path = self.device.connect()
        except Exception as exc:
            self._apply_disconnected_ui(str(exc), had_connection=prev_connected)
            return

        self._sync_hid_notifiers()
        # No arranque inicial (prev_connected == False) não forçamos prev_conn="usb"
        effective_prev = prev_conn if prev_connected else self.device.conn_type
        if not prev_connected and self.device.conn_type == "usb":
            # Arranque já com o cabo USB-C ligado: regista estado de carga se houver % conhecida.
            effective_prev = ""
        self._on_connection_updated(effective_prev, path_hint=path, force_ui=True)

    def _refresh_charging_label(self) -> None:
        if not self.device.is_connected:
            self.charging_lbl.setText("")
            return
        if self.device.conn_type == "usb":
            self.charging_lbl.setText("⚡ A carregar por USB-C")
            self.charging_lbl.setStyleSheet("color: #ffd60a; font-size: 12px;")
        elif self._saver_active:
            self.charging_lbl.setText("Sem fios (2.4G) · Poupança RGB")
            self.charging_lbl.setStyleSheet("color: #ffd60a; font-size: 12px;")
        elif self._awaiting_post_charge_reading:
            self.charging_lbl.setText("Sem fios (2.4G) · A aguardar leitura…")
            self.charging_lbl.setStyleSheet("color: #9aa3b2; font-size: 12px;")
        else:
            self.charging_lbl.setText("Sem fios (2.4G)")
            self.charging_lbl.setStyleSheet("color: #9aa3b2; font-size: 12px;")

    def check_battery_saver(
        self, enabled: bool, threshold: int = 20, saver_bri: int = 15
    ) -> None:
        should_save = saver_should_be_active(
            enabled and self.device.is_connected and self.device.conn_type == "receiver",
            self.state.battery_pct,
            threshold,
            self._saver_active,
        )
        if should_save and not self._saver_active:
            self._saver_active = True
            self._pre_saver_brightness = self.state.brightness
            target_bri = min(self.state.brightness, saver_bri)
            if self.state.effect > 0 and target_bri < self.state.brightness:
                try:
                    self.device.set_lighting(
                        self.state.effect, target_bri, self.state.speed, self.state.color
                    )
                except Exception:
                    pass
            self._refresh_charging_label()
        elif not should_save and self._saver_active:
            self._saver_active = False
            restore_bri = (
                self._pre_saver_brightness
                if self._pre_saver_brightness is not None
                else self.state.brightness
            )
            self._pre_saver_brightness = None
            if self.device.is_connected and self.state.effect > 0:
                try:
                    self.device.set_lighting(
                        self.state.effect, restore_bri, self.state.speed, self.state.color
                    )
                except Exception:
                    pass
            self._refresh_charging_label()

    @staticmethod
    def _get_state_mtime() -> float:
        try:
            return os.path.getmtime(MOUSE_STATE_PATH) if os.path.exists(MOUSE_STATE_PATH) else 0.0
        except OSError:
            return 0.0

    def _persist_state(self) -> None:
        if self.state.effect > 0:
            self.state.last_active_effect = self.state.effect
        save_mouse_state(self.state)
        self._state_mtime = self._get_state_mtime()

    def _sync_external_state(self) -> None:
        """Recarrega mouse_state.json se o serviço de automação o tiver alterado."""
        mtime = self._get_state_mtime()
        if mtime > 0 and mtime != self._state_mtime:
            self._state_mtime = mtime
            self.state = load_mouse_state()
            self._last_active_effect = (
                self.state.effect if self.state.effect > 0 else self.state.last_active_effect
            )
            self._load_ui_from_state()

    def _process_battery_pct(self, pct: int) -> None:
        was_awaiting = self._awaiting_post_charge_reading
        self._awaiting_post_charge_reading = False
        now = time.time()
        prev_pct = self.state.battery_pct
        pct_changed = pct != prev_pct
        ts_stale = (
            self.state.battery_ts is None
            or (now - self.state.battery_ts) >= BATTERY_TS_REFRESH_SEC
            or not os.path.exists(MOUSE_STATE_PATH)
        )
        self.state.battery_pct = pct
        if pct_changed or ts_stale or was_awaiting:
            self.state.battery_ts = round(now, 1)
            self._persist_state()
        recorded = record_battery("mouse", pct, self.device.conn_type == "usb")
        if pct_changed or recorded or was_awaiting:
            self._render_battery(pct)
            self._refresh_charging_label()
            self._update_battery_note()
            self.batteryUpdated.emit()
        self._check_low_battery_alert(pct)
        cfg = load_auto_config()
        self.check_battery_saver(
            bool(cfg.get("battery_saver_enabled", False)),
            int(cfg.get("battery_saver_threshold", 20)),
            int(cfg.get("battery_saver_brightness_pct", 15)),
        )

    def _poll_battery(self) -> None:
        self._sync_external_state()
        if not self.device.is_connected:
            self._reconnect_ticks += 1
            retry_every = 4 if self._udev_notifier is not None else 2
            if self._reconnect_ticks >= retry_every:
                self._reconnect_ticks = 0
                self._refresh_connections()
            return
        self._reconnect_ticks = 0

        if self._udev_notifier is None and self.device.conn_type == "receiver":
            self._fallback_sync_ticks += 1
            if self._fallback_sync_ticks >= 2:
                self._fallback_sync_ticks = 0
                self._refresh_connections()

        prev_conn = self.device.conn_type
        prev_path = getattr(self.device, "path", None)
        self._disable_hid_notifiers()
        pct = self.device.poll_battery_frame()
        self._sync_hid_notifiers()

        if not self.device.is_connected:
            # Perdeu o descritor ativo (ex.: cabo USB-C desligado sem receiver pré-aberto):
            # tenta comutar imediatamente para o dongle 2.4G sem esperar vários segundos.
            self._refresh_connections()
            return

        if self.device.conn_type != prev_conn or getattr(self.device, "path", None) != prev_path:
            self._on_connection_updated(prev_conn, force_ui=True)

        if pct is not None:
            self._process_battery_pct(pct)

    def _check_low_battery_alert(self, pct: int) -> None:
        event = self._alerts.update(
            pct, self.device.conn_type == "usb", *low_battery_alert_settings()
        )
        notify_battery_event(event, "Glorious Model I 2", pct)

    def _send_lighting(self) -> None:
        self._persist_state()
        if not self.device.is_connected:
            return
        prev_conn = self.device.conn_type
        self._disable_hid_notifiers()
        try:
            self.device.set_lighting(
                effect_id=self.state.effect,
                brightness_pct=self.state.brightness,
                speed_pct=self.state.speed,
                rgb=self.state.color,
            )
            self._sync_hid_notifiers()
            if self.device.conn_type != prev_conn:
                self._on_connection_updated(prev_conn, force_ui=True)
            self.feedback_lbl.setText("Aplicado ao rato ✓")
        except Exception as exc:
            self._sync_hid_notifiers()
            self._apply_disconnected_ui(f"Ligação perdida: {exc}", had_connection=True)

    def _on_power_toggled(self, checked: bool) -> None:
        self._update_power_button(checked)
        target_eff = self._last_active_effect if checked else 0
        if checked and self.state.brightness == 0:
            self.state.brightness = 60
            self._syncing = True
            self.brightness_slider.setValue(60)
            self.brightness_spin.setValue(60)
            self._syncing = False
        self.state.effect = target_eff
        self._syncing = True
        idx = self.effect_combo.findData(target_eff)
        if idx >= 0:
            self.effect_combo.setCurrentIndex(idx)
        self._update_dependent_controls(target_eff)
        self._syncing = False
        self._send_lighting()
        set_manual_override("on" if checked else "off", device="mouse")

    def _on_effect_changed(self) -> None:
        if self._syncing:
            return
        eff_id = int(self.effect_combo.currentData())
        self.state.effect = eff_id
        if eff_id > 0:
            self._last_active_effect = eff_id
        self._update_power_button(eff_id > 0 and self.state.brightness > 0)
        self._update_dependent_controls(eff_id)
        self._send_lighting()
        set_manual_override("on" if eff_id > 0 else "off", device="mouse")

    def _on_bri_slider(self, val: int) -> None:
        if self._syncing:
            return
        self.brightness_spin.blockSignals(True)
        self.brightness_spin.setValue(val)
        self.brightness_spin.blockSignals(False)
        self.state.brightness = val
        self._update_power_button(self.state.effect > 0 and val > 0)
        self._apply_timer.start()

    def _on_bri_spin(self, val: int) -> None:
        if self._syncing:
            return
        self.brightness_slider.blockSignals(True)
        self.brightness_slider.setValue(val)
        self.brightness_slider.blockSignals(False)
        self.state.brightness = val
        self._update_power_button(self.state.effect > 0 and val > 0)
        self._send_lighting()

    def _on_spd_slider(self, val: int) -> None:
        if self._syncing:
            return
        self.speed_spin.blockSignals(True)
        self.speed_spin.setValue(val)
        self.speed_spin.blockSignals(False)
        self.state.speed = val
        self._apply_timer.start()

    def _on_spd_spin(self, val: int) -> None:
        if self._syncing:
            return
        self.speed_slider.blockSignals(True)
        self.speed_slider.setValue(val)
        self.speed_slider.blockSignals(False)
        self.state.speed = val
        self._send_lighting()

    def _apply_color(self, rgb: tuple[int, int, int]) -> None:
        self.state.color = rgb
        self._update_swatch()
        self._send_lighting()

    def _open_color_dialog(self) -> None:
        r, g, b = self.state.color
        chosen = QColorDialog.getColor(QColor(r, g, b), self, "Escolher Cor do Rato")
        if chosen.isValid():
            self._apply_color((chosen.red(), chosen.green(), chosen.blue()))

    def close_device(self) -> None:
        self._battery_timer.stop()
        self._hotplug_retry_timer.stop()
        self._close_udev_monitor()
        self._clear_hid_notifiers()
        self.device.close()
