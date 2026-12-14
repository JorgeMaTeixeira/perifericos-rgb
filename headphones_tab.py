"""Separador de controlo dos auscultadores REDMI Headphones Neo (Bluetooth RFCOMM)."""

from __future__ import annotations

import threading
from typing import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from automation import low_battery_alert_settings, notify_battery_event
from battery_dialog import BatteryHistoryDialog
from battery_log import format_battery_summary, record_battery
from battery_logic import BatteryAlerts
from redmi_bt import (
    ANC_MODES,
    EQ_PRESETS,
    QUICK_PROFILES,
    HeadphonesState,
    RedmiHeadphonesDevice,
    find_connected_redmi_mac,
    get_audio_profiles,
    load_headphones_state,
    read_bluez_battery,
    save_headphones_state,
    set_audio_profile,
    subscribe_bluez_changes,
)
from task_queue import TaskQueue

_DEFAULT_FIND_MAC = find_connected_redmi_mac


class HeadphonesTab(QWidget):
    """Painel de bateria, perfis rápidos, ANC, EQ e áudio PipeWire dos REDMI Headphones Neo."""

    batteryUpdated = Signal()
    _passivePollCompleted = Signal(object, object)
    _bluezChanged = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.device = RedmiHeadphonesDevice()
        self.state: HeadphonesState = load_headphones_state()
        self._syncing = False
        self._sync_busy = False
        self._poll_busy = False
        self._alerts = BatteryAlerts()
        self._anc_buttons: dict[int, QPushButton] = {}
        self._active_audio: str | None = None  # perfil de áudio realmente ativo
        self._bluez_unsub: Callable[[], None] | None = None

        self._passivePollCompleted.connect(self._on_passive_poll_completed)

        self._bluez_debounce = QTimer(self)
        self._bluez_debounce.setSingleShot(True)
        self._bluez_debounce.setInterval(150)
        self._bluez_debounce.timeout.connect(self._poll_battery_passive)
        self._bluezChanged.connect(self._bluez_debounce.start)

        # Fila única: as operações RFCOMM/pactl correm em série fora da thread da interface
        # (o canal RFCOMM só aceita uma ligação de cada vez).
        self._queue = TaskQueue(self)

        # Fallback por polling apenas quando a subscrição de sinais D-Bus (org.bluez) não está disponível.
        self._battery_timer = QTimer(self)
        self._battery_timer.setInterval(15000)
        self._battery_timer.timeout.connect(self._poll_battery_passive)

        self._build_ui()
        self._load_ui_from_state()
        self.connect_and_sync()
        if find_connected_redmi_mac is _DEFAULT_FIND_MAC:
            self._bluez_unsub = subscribe_bluez_changes(self._bluezChanged.emit)
        if self._bluez_unsub is None:
            self._battery_timer.start()

    def _submit(self, work: Callable[[], object], on_done: Callable[[object], None]) -> None:
        """Agenda `work` na fila; `on_done(resultado)` corre na thread da interface (None se falhar)."""
        self._queue.submit(work, lambda result, _exc: on_done(result))

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)

        # Cabeçalho
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("REDMI Headphones Neo")
        title_lbl.setObjectName("title")
        self.status_lbl = QLabel("A procurar auscultadores...")
        self.status_lbl.setObjectName("subtitle")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.status_lbl)

        self.refresh_btn = QPushButton("Atualizar")
        self.refresh_btn.clicked.connect(self.connect_and_sync)

        header.addLayout(title_box, 1)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)

        # Cartão de Bateria
        bat_card = QFrame()
        bat_card.setObjectName("card")
        bat_layout = QVBoxLayout(bat_card)
        bat_layout.setContentsMargins(16, 14, 16, 14)
        bat_layout.setSpacing(8)

        bat_top = QHBoxLayout()
        bat_title = QLabel("BATERIA")
        bat_title.setObjectName("sectionTitle")
        self.bat_pct_lbl = QLabel("--%")
        self.bat_pct_lbl.setStyleSheet("font-size: 16px; font-weight: 700; color: #30d158;")
        self.history_btn = QPushButton("Histórico")
        self.history_btn.clicked.connect(self._open_battery_history)
        bat_top.addWidget(bat_title)
        bat_top.addStretch()
        bat_top.addWidget(self.bat_pct_lbl)
        bat_top.addWidget(self.history_btn)

        self.bat_bar = QProgressBar()
        self.bat_bar.setRange(0, 100)
        self.bat_bar.setValue(0)
        self.bat_bar.setTextVisible(False)
        self.bat_bar.setFixedHeight(8)
        self.bat_bar.setStyleSheet(
            "QProgressBar { background: #252933; border-radius: 4px; }"
            "QProgressBar::chunk { background: #30d158; border-radius: 4px; }"
        )

        self.bat_summary_lbl = QLabel("Sem registos ainda")
        self.bat_summary_lbl.setObjectName("subtitle")

        bat_layout.addLayout(bat_top)
        bat_layout.addWidget(self.bat_bar)
        bat_layout.addWidget(self.bat_summary_lbl)
        layout.addWidget(bat_card)

        # Cartão de Perfis Rápidos (ANC + EQ)
        quick_card = QFrame()
        quick_card.setObjectName("card")
        quick_layout = QVBoxLayout(quick_card)
        quick_layout.setContentsMargins(16, 12, 16, 12)
        quick_layout.setSpacing(8)

        quick_title = QLabel("PERFIS RÁPIDOS")
        quick_title.setObjectName("sectionTitle")
        quick_layout.addWidget(quick_title)

        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)
        self._quick_buttons: list[QPushButton] = []
        for pname, (anc_m, eq_p) in QUICK_PROFILES.items():
            btn = QPushButton(pname)
            btn.clicked.connect(
                lambda _, n=pname, a=anc_m, e=eq_p: self._apply_quick_profile(n, a, e)
            )
            self._quick_buttons.append(btn)
            quick_row.addWidget(btn)
        quick_layout.addLayout(quick_row)
        layout.addWidget(quick_card)

        # Cartão de Controlo de Ruído (ANC)
        anc_card = QFrame()
        anc_card.setObjectName("card")
        anc_layout = QVBoxLayout(anc_card)
        anc_layout.setContentsMargins(16, 14, 16, 14)
        anc_layout.setSpacing(10)

        anc_title = QLabel("CONTROLO DE RUÍDO (ANC)")
        anc_title.setObjectName("sectionTitle")
        anc_layout.addWidget(anc_title)

        anc_row = QHBoxLayout()
        anc_row.setSpacing(8)
        for mode_id, label in ANC_MODES.items():
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked, m=mode_id: self.set_anc_mode(m))
            self._anc_buttons[mode_id] = btn
            anc_row.addWidget(btn)
        anc_layout.addLayout(anc_row)
        layout.addWidget(anc_card)

        # Cartão de Equalizador (EQ) e Ligação Dupla
        eq_card = QFrame()
        eq_card.setObjectName("card")
        eq_layout = QVBoxLayout(eq_card)
        eq_layout.setContentsMargins(16, 14, 16, 14)
        eq_layout.setSpacing(10)

        eq_top = QHBoxLayout()
        eq_title = QLabel("EQUALIZADOR (EQ)")
        eq_title.setObjectName("sectionTitle")
        self.dual_cb = QCheckBox("Ligação dupla (Dual-Device)")
        self.dual_cb.toggled.connect(self._on_dual_toggled)
        eq_top.addWidget(eq_title)
        eq_top.addStretch()
        eq_top.addWidget(self.dual_cb)

        self.eq_combo = QComboBox()
        for preset_id, label in EQ_PRESETS.items():
            self.eq_combo.addItem(label, preset_id)
        self.eq_combo.currentIndexChanged.connect(self._on_eq_changed)

        eq_layout.addLayout(eq_top)
        eq_layout.addWidget(self.eq_combo)
        layout.addWidget(eq_card)

        # Cartão de Perfil de Áudio Linux (PipeWire / BlueZ)
        audio_card = QFrame()
        audio_card.setObjectName("card")
        audio_layout = QVBoxLayout(audio_card)
        audio_layout.setContentsMargins(16, 12, 16, 14)
        audio_layout.setSpacing(8)

        audio_title = QLabel("ÁUDIO LINUX (PIPEWIRE / CODEC)")
        audio_title.setObjectName("sectionTitle")
        self.audio_combo = QComboBox()
        self.audio_combo.currentIndexChanged.connect(self._on_audio_profile_changed)

        audio_layout.addWidget(audio_title)
        audio_layout.addWidget(self.audio_combo)
        layout.addWidget(audio_card)

        layout.addStretch()

        # Rodapé
        self.feedback_lbl = QLabel("")
        self.feedback_lbl.setObjectName("subtitle")
        self.feedback_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.feedback_lbl)

    def _update_battery_ui(self, pct: int | None) -> None:
        if pct is None:
            self.bat_pct_lbl.setText("--%")
            self.bat_bar.setValue(0)
        else:
            self.bat_pct_lbl.setText(f"{pct}%")
            self.bat_bar.setValue(pct)
            color = "#30d158" if pct > 25 else ("#ffd60a" if pct > 15 else "#ff453a")
            self.bat_pct_lbl.setStyleSheet(f"font-size: 16px; font-weight: 700; color: {color};")
            self.bat_bar.setStyleSheet(
                "QProgressBar { background: #252933; border-radius: 4px; }"
                f"QProgressBar::chunk {{ background: {color}; border-radius: 4px; }}"
            )
            self._check_low_battery_alert(pct)
        self.bat_summary_lbl.setText(format_battery_summary("redmi_neo", pct, False))

    def _check_low_battery_alert(self, pct: int) -> None:
        event = self._alerts.update(pct, False, *low_battery_alert_settings())
        notify_battery_event(event, "REDMI Headphones Neo", pct)

    def _update_anc_buttons(self, active_mode: int) -> None:
        for mode_id, btn in self._anc_buttons.items():
            is_active = mode_id == active_mode
            btn.blockSignals(True)
            btn.setChecked(is_active)
            btn.setStyleSheet(
                "background-color: #365999; border: 1px solid #4f8cff; color: #ffffff;"
                if is_active
                else ""
            )
            btn.blockSignals(False)

    def _load_ui_from_state(self) -> None:
        self._syncing = True
        self._update_battery_ui(self.state.battery_pct)
        self._update_anc_buttons(self.state.anc_mode)
        idx = self.eq_combo.findData(self.state.eq_preset)
        if idx >= 0:
            self.eq_combo.setCurrentIndex(idx)
        if self.state.dual_connection is not None:
            self.dual_cb.setChecked(self.state.dual_connection)
        self._syncing = False

    def _set_rfcomm_controls_enabled(self, enabled: bool) -> None:
        for btn in self._anc_buttons.values():
            btn.setEnabled(enabled)
        for btn in self._quick_buttons:
            btn.setEnabled(enabled)
        self.eq_combo.setEnabled(enabled)
        self.dual_cb.setEnabled(enabled)

    def _refresh_audio_profiles(self, mac: str | None) -> None:
        self._syncing = True
        self._active_audio = None
        self.audio_combo.clear()
        if not mac:
            self.audio_combo.setEnabled(False)
            self._syncing = False
            return
        active, profiles = get_audio_profiles(mac)
        if not profiles:
            self.audio_combo.setEnabled(False)
            self._syncing = False
            return
        self.audio_combo.setEnabled(True)
        for pid, label in profiles:
            self.audio_combo.addItem(label, pid)
        if active:
            idx = self.audio_combo.findData(active)
            if idx >= 0:
                self.audio_combo.setCurrentIndex(idx)
        self._active_audio = self.audio_combo.currentData()
        self._syncing = False

    def _poll_battery_passive(self) -> None:
        if self._poll_busy or self._sync_busy:
            return
        self._poll_busy = True

        known_mac = self.state.mac

        def _worker() -> None:
            mac = find_connected_redmi_mac(known_mac)
            pct = read_bluez_battery(mac) if mac else None
            self._passivePollCompleted.emit(mac, pct)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_passive_poll_completed(self, mac: str | None, pct: int | None) -> None:
        self._poll_busy = False
        if not mac:
            if self.device.connected:
                self.device.connected = False
                self.status_lbl.setText("Auscultadores desligados")
                self._set_rfcomm_controls_enabled(False)
                self._refresh_audio_profiles(None)
            return

        was_connected = self.device.connected
        self.device.mac = mac
        self.device.connected = True
        if pct is not None and pct != self.state.battery_pct:
            self.state.battery_pct = pct
            save_headphones_state(self.state)
            record_battery("redmi_neo", pct, False)
            self._update_battery_ui(pct)
            self.batteryUpdated.emit()
        if not was_connected:
            # Voltaram a ligar: sincroniza para reativar os controlos e atualizar o estado.
            self.connect_and_sync()

    def connect_and_sync(self) -> None:
        if self._sync_busy:
            return
        self._sync_busy = True
        self.refresh_btn.setEnabled(False)
        self.status_lbl.setText("A sincronizar auscultadores...")

        known_mac = self.state.mac

        def _work() -> dict:
            mac = find_connected_redmi_mac(known_mac)
            if not mac:
                return {"mac": None}
            active_audio, audio_profiles = get_audio_profiles(mac)
            info = self.device.sync_all()
            return {
                "mac": mac,
                "active_audio": active_audio,
                "audio_profiles": audio_profiles,
                "rfcomm_busy": self.device.rfcomm_busy,
                **info,
            }

        self._submit(_work, self._on_sync_completed)

    def _on_sync_completed(self, data: dict | None) -> None:
        self._sync_busy = False
        self.refresh_btn.setEnabled(True)
        data = data or {"mac": None}
        mac = data.get("mac")
        if not mac:
            self.device.connected = False
            self.status_lbl.setText("Auscultadores desligados")
            self._set_rfcomm_controls_enabled(False)
            self._refresh_audio_profiles(None)
            self.feedback_lbl.setText("Liga os REDMI Headphones Neo por Bluetooth")
            return

        self.state.mac = mac
        self._syncing = True
        self._active_audio = None
        self.audio_combo.clear()
        audio_profiles = data.get("audio_profiles") or []
        active_audio = data.get("active_audio")
        if audio_profiles:
            self.audio_combo.setEnabled(True)
            for pid, label in audio_profiles:
                self.audio_combo.addItem(label, pid)
            if active_audio:
                idx = self.audio_combo.findData(active_audio)
                if idx >= 0:
                    self.audio_combo.setCurrentIndex(idx)
            self._active_audio = self.audio_combo.currentData()
        else:
            self.audio_combo.setEnabled(False)
        self._syncing = False

        name = data.get("name")
        bat = data.get("battery")
        if name:
            self.state.name = name

        if data.get("rfcomm_busy"):
            self.status_lbl.setText(f"Ligado ({mac}) · Canal ocupado pelo telemóvel")
            self._set_rfcomm_controls_enabled(False)
            self.feedback_lbl.setText("Fecha a app Xiaomi Earbuds no telemóvel para controlar aqui")
        else:
            self.status_lbl.setText(f"Ligado · Bluetooth ({mac})")
            self._set_rfcomm_controls_enabled(True)
            anc = data.get("anc_mode")
            if anc is not None:
                self.state.anc_mode = anc
            eq = data.get("eq_preset")
            if eq is not None:
                self.state.eq_preset = eq
                if self.eq_combo.findData(eq) < 0:
                    self.eq_combo.addItem(f"Perfil (0x{eq:02x})", eq)
            dual = data.get("dual_connection")
            if dual is not None:
                self.state.dual_connection = dual
            self.feedback_lbl.setText("Estado sincronizado ✓")

        if bat is not None:
            self.state.battery_pct = bat
            record_battery("redmi_neo", bat, False)

        save_headphones_state(self.state)
        self._load_ui_from_state()
        self.batteryUpdated.emit()

    def set_anc_mode(self, mode_id: int) -> None:
        if self._syncing:
            return
        self._update_anc_buttons(mode_id)
        self.feedback_lbl.setText("A aplicar ANC...")

        def _work() -> tuple[bool, bool]:
            return self.device.set_anc_mode(mode_id), self.device.rfcomm_busy

        def _done(res: object) -> None:
            ok, busy = res or (False, False)
            if ok:
                self.state.anc_mode = mode_id
                save_headphones_state(self.state)
                self._update_anc_buttons(mode_id)
                self.feedback_lbl.setText(f"ANC: {ANC_MODES.get(mode_id, mode_id)} ✓")
            else:
                self._update_anc_buttons(self.state.anc_mode)
                self.feedback_lbl.setText(
                    "Canal ocupado pelo telemóvel (dual-device)"
                    if busy
                    else "Não foi possível alterar o ANC"
                )

        self._submit(_work, _done)

    def _on_eq_changed(self, _index: int) -> None:
        if self._syncing:
            return
        preset = self.eq_combo.currentData()
        if preset is None:
            return
        preset_id = int(preset)
        label = self.eq_combo.currentText()
        self.feedback_lbl.setText("A aplicar EQ...")

        def _work() -> tuple[bool, bool]:
            return self.device.set_eq_preset(preset_id), self.device.rfcomm_busy

        def _done(res: object) -> None:
            ok, busy = res or (False, False)
            if ok:
                self.state.eq_preset = preset_id
                save_headphones_state(self.state)
                self.feedback_lbl.setText(f"EQ: {label} ✓")
                return
            # Repõe na lista o preset que os auscultadores realmente têm.
            idx = self.eq_combo.findData(self.state.eq_preset)
            if idx >= 0:
                self._syncing = True
                self.eq_combo.setCurrentIndex(idx)
                self._syncing = False
            self.feedback_lbl.setText(
                "Canal ocupado pelo telemóvel (dual-device)"
                if busy
                else "Não foi possível alterar o EQ"
            )

        self._submit(_work, _done)

    def _apply_quick_profile(self, name: str, anc_mode: int, eq_preset: int) -> None:
        self.feedback_lbl.setText(f"A aplicar perfil {name}...")

        def _work() -> tuple[bool, bool, bool]:
            ok_anc, ok_eq = self.device.apply_anc_and_eq(anc_mode, eq_preset)
            return ok_anc, ok_eq, self.device.rfcomm_busy

        def _done(res: object) -> None:
            ok_anc, ok_eq, busy = res or (False, False, False)
            if ok_anc or ok_eq:
                if ok_anc:
                    self.state.anc_mode = anc_mode
                if ok_eq:
                    self.state.eq_preset = eq_preset
                save_headphones_state(self.state)
                self._load_ui_from_state()
                self.feedback_lbl.setText(f"Perfil aplicado: {name} ✓")
            elif busy:
                self.feedback_lbl.setText("Canal ocupado pelo telemóvel (dual-device)")
            else:
                self.feedback_lbl.setText("Não foi possível aplicar o perfil")

        self._submit(_work, _done)

    def _on_dual_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        self.feedback_lbl.setText("A alterar ligação dupla...")

        def _done(ok: object) -> None:
            if ok:
                self.state.dual_connection = checked
                save_headphones_state(self.state)
                estado = "ativada" if checked else "desativada"
                self.feedback_lbl.setText(f"Ligação dupla {estado} ✓")
            else:
                self._syncing = True
                self.dual_cb.setChecked(bool(self.state.dual_connection))
                self._syncing = False
                self.feedback_lbl.setText("Não foi possível alterar ligação dupla")

        self._submit(lambda: self.device.set_dual_connection(checked), _done)

    def _on_audio_profile_changed(self, _index: int) -> None:
        if self._syncing or not self.state.mac:
            return
        pid = self.audio_combo.currentData()
        if not pid:
            return
        mac = self.state.mac
        label = self.audio_combo.currentText()
        self.feedback_lbl.setText("A alterar perfil de áudio...")

        def _done(ok: object) -> None:
            if ok:
                self._active_audio = str(pid)
                self.feedback_lbl.setText(f"Áudio: {label} ✓")
                return
            # Repõe na lista o perfil que continua ativo.
            idx = self.audio_combo.findData(self._active_audio)
            if idx >= 0:
                self._syncing = True
                self.audio_combo.setCurrentIndex(idx)
                self._syncing = False
            self.feedback_lbl.setText("Erro ao alterar perfil PipeWire")

        self._submit(lambda: set_audio_profile(mac, str(pid)), _done)

    def _open_battery_history(self) -> None:
        dlg = BatteryHistoryDialog(
            "redmi_neo",
            "REDMI Headphones Neo",
            current_pct=self.state.battery_pct,
            is_charging=False,
            parent=self,
            idle_label="Bluetooth",
        )
        dlg.exec()

    def close_device(self) -> None:
        self._battery_timer.stop()
        self._bluez_debounce.stop()
        if self._bluez_unsub is not None:
            self._bluez_unsub()
            self._bluez_unsub = None
        self._queue.stop()
