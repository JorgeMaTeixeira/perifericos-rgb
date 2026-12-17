"""Separador de controlo da webcam Anker PowerConf C200 (UVC XU 6 + V4L2)."""

from __future__ import annotations

import errno
import socket
from typing import Callable

from PySide6.QtCore import QSocketNotifier, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from anker_uvc import (
    FOV_PRESETS,
    MIC_MODES,
    QUICK_PROFILES,
    V4L2_CID_AUTO_WHITE_BALANCE,
    V4L2_CID_BRIGHTNESS,
    V4L2_CID_CONTRAST,
    V4L2_CID_EXPOSURE_ABSOLUTE,
    V4L2_CID_EXPOSURE_AUTO,
    V4L2_CID_FOCUS_ABSOLUTE,
    V4L2_CID_FOCUS_AUTO,
    V4L2_CID_GAMMA,
    V4L2_CID_HUE,
    V4L2_CID_PAN_ABSOLUTE,
    V4L2_CID_POWER_LINE_FREQUENCY,
    V4L2_CID_SATURATION,
    V4L2_CID_SHARPNESS,
    V4L2_CID_TILT_ABSOLUTE,
    V4L2_CID_WHITE_BALANCE_TEMPERATURE,
    V4L2_CID_ZOOM_ABSOLUTE,
    V4L2_CTRL_FLAG_INACTIVE,
    V4L2_CTRL_FLAG_READ_ONLY,
    V4L2_CTRL_TYPE_BOOLEAN,
    V4L2_CTRL_TYPE_INTEGER,
    V4L2_CTRL_TYPE_INTEGER_MENU,
    V4L2_CTRL_TYPE_MENU,
    AnkerC200Device,
    V4L2ControlInfo,
    VideoMode,
    WebcamState,
    filter_primary_video_modes,
    format_v4l2_value,
    format_video_mode_label,
    load_webcam_state,
    save_webcam_state,
    v4l2_menu_fallback_name,
)
from task_queue import TaskQueue

NETLINK_KOBJECT_UEVENT = 15

_ACTIVE_BTN_STYLE = (
    "background-color: #365999; border: 1px solid #4f8cff; color: #ffffff;"
)

_V4L2_GROUPS: list[tuple[str, list[tuple[int, str]]]] = [
    (
        "ENQUADRAMENTO DIGITAL (PTZ)",
        [
            (V4L2_CID_ZOOM_ABSOLUTE, "Zoom"),
            (V4L2_CID_PAN_ABSOLUTE, "Pan (Horizontal)"),
            (V4L2_CID_TILT_ABSOLUTE, "Tilt (Vertical)"),
        ],
    ),
    (
        "FOCO E EXPOSIÇÃO",
        [
            (V4L2_CID_FOCUS_AUTO, "Foco automático"),
            (V4L2_CID_FOCUS_ABSOLUTE, "Foco manual"),
            (V4L2_CID_EXPOSURE_AUTO, "Modo de exposição"),
            (V4L2_CID_EXPOSURE_ABSOLUTE, "Tempo de exposição"),
            (V4L2_CID_POWER_LINE_FREQUENCY, "Anti-cintilação (Rede)"),
        ],
    ),
    (
        "BALANÇO DE BRANCOS",
        [
            (V4L2_CID_AUTO_WHITE_BALANCE, "Balanço de brancos automático"),
            (V4L2_CID_WHITE_BALANCE_TEMPERATURE, "Temperatura (K)"),
        ],
    ),
    (
        "IMAGEM",
        [
            (V4L2_CID_BRIGHTNESS, "Brilho"),
            (V4L2_CID_CONTRAST, "Contraste"),
            (V4L2_CID_SATURATION, "Saturação"),
            (V4L2_CID_SHARPNESS, "Nitidez"),
            (V4L2_CID_GAMMA, "Gama"),
            (V4L2_CID_HUE, "Matiz"),
        ],
    ),
]


class WebcamTab(QWidget):
    """Painel de controlo UVC/V4L2 da webcam Anker PowerConf C200."""

    statusChanged = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.device = AnkerC200Device()
        self.state: WebcamState = load_webcam_state()
        self._syncing = False
        self._sync_busy = False
        self._fov_buttons: dict[int, QPushButton] = {}
        self._mic_buttons: dict[int, QPushButton] = {}
        self._quick_buttons: list[QPushButton] = []
        self._v4l2_signature: tuple | None = None
        self._v4l2_controls: list[V4L2ControlInfo] = []
        self._v4l2_widgets: dict[int, dict[str, object]] = {}
        self._current_video_mode: VideoMode | None = None
        self._pending_slider_id: int | None = None
        self._pending_slider_val: int | None = None
        self._udev_sock: socket.socket | None = None
        self._udev_notifier: QSocketNotifier | None = None

        self._queue = TaskQueue(self)

        self._udev_debounce = QTimer(self)
        self._udev_debounce.setSingleShot(True)
        self._udev_debounce.setInterval(600)
        self._udev_debounce.timeout.connect(self.connect_and_sync)

        self._slider_debounce = QTimer(self)
        self._slider_debounce.setSingleShot(True)
        self._slider_debounce.setInterval(100)
        self._slider_debounce.timeout.connect(self._flush_pending_slider)

        self._reset_reconnect_timer = QTimer(self)
        self._reset_reconnect_timer.setSingleShot(True)
        self._reset_reconnect_timer.setInterval(3000)
        self._reset_reconnect_timer.timeout.connect(self.connect_and_sync)

        self._build_ui()
        self._load_ui_from_state()
        self._set_controls_enabled(False)
        self._setup_udev_monitor()
        self.connect_and_sync()

    def _submit(
        self,
        work: Callable[[], object],
        on_done: Callable[[object, Exception | None], None],
    ) -> None:
        """Agenda `work` fora da thread Qt e entrega o resultado na thread da interface."""
        self._queue.submit(work, on_done)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        outer.setSpacing(10)

        # Cabeçalho fixo
        header = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_lbl = QLabel("Anker PowerConf C200")
        title_lbl.setObjectName("title")
        self.status_lbl = QLabel("A procurar webcam...")
        self.status_lbl.setObjectName("subtitle")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.status_lbl)

        self.refresh_btn = QPushButton("Atualizar")
        self.refresh_btn.clicked.connect(self.connect_and_sync)

        header.addLayout(title_box, 1)
        header.addWidget(self.refresh_btn)
        outer.addLayout(header)

        # Área com scroll para cartões
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 4, 0)
        content_layout.setSpacing(12)

        # Cartão de Perfis Rápidos
        self.quick_card = QFrame()
        self.quick_card.setObjectName("card")
        quick_layout = QVBoxLayout(self.quick_card)
        quick_layout.setContentsMargins(16, 12, 16, 12)
        quick_layout.setSpacing(8)

        quick_title = QLabel("PERFIS RÁPIDOS")
        quick_title.setObjectName("sectionTitle")
        quick_layout.addWidget(quick_title)

        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)
        for pname in QUICK_PROFILES:
            btn = QPushButton(pname)
            btn.clicked.connect(lambda _checked=False, n=pname: self.apply_quick_profile(n))
            self._quick_buttons.append(btn)
            quick_row.addWidget(btn)
        quick_layout.addLayout(quick_row)
        content_layout.addWidget(self.quick_card)

        # Cartão Câmara e Microfone (Anker XU 6)
        self.vendor_card = QFrame()
        self.vendor_card.setObjectName("card")
        vendor_layout = QVBoxLayout(self.vendor_card)
        vendor_layout.setContentsMargins(16, 14, 16, 14)
        vendor_layout.setSpacing(10)

        vendor_title = QLabel("CÂMARA E MICROFONE (ANKER)")
        vendor_title.setObjectName("sectionTitle")
        vendor_layout.addWidget(vendor_title)

        fov_lbl = QLabel("Campo de visão (FOV)")
        fov_lbl.setObjectName("subtitle")
        vendor_layout.addWidget(fov_lbl)

        fov_row = QHBoxLayout()
        fov_row.setSpacing(8)
        for fov_deg, label in FOV_PRESETS.items():
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, deg=fov_deg: self.set_fov(deg))
            self._fov_buttons[fov_deg] = btn
            fov_row.addWidget(btn)
        vendor_layout.addLayout(fov_row)

        mic_lbl = QLabel("Padrão do microfone")
        mic_lbl.setObjectName("subtitle")
        vendor_layout.addWidget(mic_lbl)

        mic_row = QHBoxLayout()
        mic_row.setSpacing(8)
        for deg, label in MIC_MODES.items():
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, d=deg: self.set_mic_pickup(d))
            self._mic_buttons[deg] = btn
            mic_row.addWidget(btn)
        vendor_layout.addLayout(mic_row)

        opts_row = QHBoxLayout()
        opts_row.setSpacing(16)
        self.hdr_cb = QCheckBox("HDR")
        self.hdr_cb.setToolTip(
            "O firmware da C200 devolve sempre 1 na leitura do HDR, pelo que a app guarda localmente a tua escolha."
        )
        self.hdr_cb.toggled.connect(self._on_hdr_toggled)

        self.mirror_cb = QCheckBox("Espelhar horizontalmente (Mirror)")
        self.mirror_cb.setToolTip(
            "Algumas versões do firmware exigem vídeo ativo noutra app para aplicar visualmente o espelhamento."
        )
        self.mirror_cb.toggled.connect(self._on_mirror_toggled)

        opts_row.addWidget(self.hdr_cb)
        opts_row.addWidget(self.mirror_cb)
        opts_row.addStretch()
        vendor_layout.addLayout(opts_row)

        content_layout.addWidget(self.vendor_card)

        # Cartão de Resolução e Formato (V4L2)
        self.resolution_card = QFrame()
        self.resolution_card.setObjectName("card")
        res_layout = QVBoxLayout(self.resolution_card)
        res_layout.setContentsMargins(16, 14, 16, 14)
        res_layout.setSpacing(8)

        res_title = QLabel("RESOLUÇÃO E FORMATO (V4L2)")
        res_title.setObjectName("sectionTitle")
        res_layout.addWidget(res_title)

        self.resolution_combo = QComboBox()
        self.resolution_combo.currentIndexChanged.connect(self._on_resolution_changed)
        res_layout.addWidget(self.resolution_combo)

        res_note = QLabel(
            "Define o formato por defeito do dispositivo (fecha primeiro qualquer app que esteja a usar a câmara). "
            "Apps como Chrome, Zoom ou OBS podem negociar a sua própria resolução."
        )
        res_note.setObjectName("subtitle")
        res_note.setWordWrap(True)
        res_layout.addWidget(res_note)
        content_layout.addWidget(self.resolution_card)

        # Contentor dinâmico para controlos V4L2 padrão
        self._v4l2_container = QWidget()
        self._v4l2_layout = QVBoxLayout(self._v4l2_container)
        self._v4l2_layout.setContentsMargins(0, 0, 0, 0)
        self._v4l2_layout.setSpacing(12)
        content_layout.addWidget(self._v4l2_container)

        content_layout.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        # Rodapé fixo
        footer = QHBoxLayout()
        self.feedback_lbl = QLabel("")
        self.feedback_lbl.setObjectName("subtitle")

        self.reset_btn = QPushButton("Repor de Fábrica…")
        self.reset_btn.setObjectName("dangerBtn")
        self.reset_btn.clicked.connect(self._confirm_factory_reset)

        footer.addWidget(self.feedback_lbl, 1)
        footer.addWidget(self.reset_btn)
        outer.addLayout(footer)

    @staticmethod
    def _update_toggle_group(buttons: dict[int, QPushButton], active_key: int) -> None:
        for key, btn in buttons.items():
            is_active = key == active_key
            btn.blockSignals(True)
            btn.setChecked(is_active)
            btn.setStyleSheet(_ACTIVE_BTN_STYLE if is_active else "")
            btn.blockSignals(False)

    def _load_ui_from_state(self) -> None:
        self._syncing = True
        self._update_toggle_group(self._fov_buttons, self.state.fov)
        self._update_toggle_group(self._mic_buttons, self.state.mic_pickup)
        self.mirror_cb.setChecked(self.state.horizontal_flip)
        if self.state.hdr is not None:
            self.hdr_cb.setChecked(self.state.hdr)
        self._syncing = False

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.quick_card.setEnabled(enabled)
        self.vendor_card.setEnabled(enabled)
        self.resolution_card.setEnabled(enabled)
        self._v4l2_container.setEnabled(enabled)
        self.reset_btn.setEnabled(enabled)

    def connect_and_sync(self) -> None:
        """Deteta a Anker PowerConf C200 e sincroniza definições XU 6 e V4L2."""
        if self._sync_busy:
            return
        self._sync_busy = True
        self.refresh_btn.setEnabled(False)
        self.status_lbl.setText("A sincronizar webcam...")

        def work() -> dict[str, object]:
            return self.device.read_all()

        def on_done(result: object, exc: Exception | None) -> None:
            self._sync_busy = False
            self.refresh_btn.setEnabled(True)
            if exc is not None or not isinstance(result, dict):
                self._set_controls_enabled(False)
                self.status_lbl.setText("Webcam não detetada (liga por USB)")
                if exc is not None and not isinstance(exc, FileNotFoundError):
                    self.feedback_lbl.setText(f"Erro ao ler webcam: {exc}")
                self.statusChanged.emit()
                return

            self._apply_snapshot(result)

        self._submit(work, on_done)

    def _apply_vendor_values(self, snap: dict[str, object]) -> None:
        path = str(snap.get("path") or self.state.device_path or "")
        fov = int(snap.get("fov", self.state.fov))
        mic_pickup = int(snap.get("mic_pickup", self.state.mic_pickup))
        horizontal_flip = bool(snap.get("horizontal_flip", self.state.horizontal_flip))

        self.state.device_path = path
        self.state.fov = fov
        self.state.mic_pickup = mic_pickup
        self.state.horizontal_flip = horizontal_flip
        save_webcam_state(self.state)
        self._load_ui_from_state()

    def _find_video_mode_index(self, target: VideoMode) -> int:
        for i in range(self.resolution_combo.count()):
            if self.resolution_combo.itemData(i) == target:
                return i
        return -1

    def _sync_video_modes(
        self, modes: list[VideoMode], current: VideoMode | None
    ) -> None:
        visible_modes = filter_primary_video_modes(modes)
        self._syncing = True
        try:
            self.resolution_combo.clear()
            for mode in visible_modes:
                self.resolution_combo.addItem(format_video_mode_label(mode), mode)
            if current is not None and self._find_video_mode_index(current) < 0:
                self.resolution_combo.addItem(format_video_mode_label(current), current)
            self._current_video_mode = current
            if current is not None:
                idx = self._find_video_mode_index(current)
                if idx >= 0:
                    self.resolution_combo.setCurrentIndex(idx)
        finally:
            self._syncing = False

    def _apply_snapshot(self, snap: dict[str, object]) -> None:
        self._apply_vendor_values(snap)
        v4l2_controls = snap.get("v4l2_controls")
        if not isinstance(v4l2_controls, list):
            v4l2_controls = []
        self._v4l2_controls = list(v4l2_controls)
        self._sync_v4l2_controls(self._v4l2_controls)

        video_modes = snap.get("video_modes")
        if not isinstance(video_modes, list):
            video_modes = []
        current_mode = snap.get("current_video_mode")
        if not isinstance(current_mode, VideoMode):
            current_mode = None
        self._sync_video_modes(video_modes, current_mode)

        path = self.state.device_path
        self._set_controls_enabled(True)
        self.status_lbl.setText(f"Ligada · {path}" if path else "Ligada")
        self.statusChanged.emit()

    @staticmethod
    def _controls_signature(controls: list[V4L2ControlInfo]) -> tuple:
        return tuple(
            (
                c.ctrl_id,
                c.ctrl_type,
                c.minimum,
                c.maximum,
                c.step,
                tuple(c.menu_items),
            )
            for c in controls
        )

    def _clear_v4l2_cards(self) -> None:
        self._v4l2_widgets.clear()
        while self._v4l2_layout.count():
            item = self._v4l2_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _sync_v4l2_controls(self, controls: list[V4L2ControlInfo]) -> None:
        sig = self._controls_signature(controls)
        if sig != self._v4l2_signature:
            self._rebuild_v4l2_cards(controls)
            self._v4l2_signature = sig

        self._syncing = True
        try:
            for ctrl in controls:
                entry = self._v4l2_widgets.get(ctrl.ctrl_id)
                if entry is None:
                    continue
                inactive = bool(ctrl.flags & V4L2_CTRL_FLAG_INACTIVE)
                readonly = bool(ctrl.flags & V4L2_CTRL_FLAG_READ_ONLY)
                widget = entry["widget"]
                assert isinstance(widget, QWidget)
                widget.setEnabled(not (inactive or readonly))

                if ctrl.ctrl_type == V4L2_CTRL_TYPE_BOOLEAN:
                    cb = entry["widget"]
                    assert isinstance(cb, QCheckBox)
                    cb.setChecked(ctrl.value != 0)
                elif ctrl.ctrl_type == V4L2_CTRL_TYPE_INTEGER:
                    slider = entry["widget"]
                    val_lbl = entry["value_lbl"]
                    assert isinstance(slider, QSlider)
                    assert isinstance(val_lbl, QLabel)
                    slider.setValue(ctrl.value)
                    val_lbl.setText("auto" if inactive else format_v4l2_value(ctrl.ctrl_id, ctrl.value))
                elif ctrl.ctrl_type in (V4L2_CTRL_TYPE_MENU, V4L2_CTRL_TYPE_INTEGER_MENU):
                    combo = entry["widget"]
                    assert isinstance(combo, QComboBox)
                    self._update_menu_combo(combo, entry, ctrl)
        finally:
            self._syncing = False

    def _update_menu_combo(
        self, combo: QComboBox, entry: dict[str, object], ctrl: V4L2ControlInfo
    ) -> None:
        combo.clear()
        listed_values: set[int] = set()
        for val, label in ctrl.menu_items:
            combo.addItem(label, val)
            listed_values.add(val)

        if ctrl.value not in listed_values:
            fallback_label = v4l2_menu_fallback_name(ctrl.ctrl_id, ctrl.value)
            combo.addItem(fallback_label, ctrl.value)
            entry["unlisted_value"] = ctrl.value
            entry["unlisted_label"] = fallback_label
        else:
            entry["unlisted_value"] = None
            entry["unlisted_label"] = ""

        entry["current_value"] = ctrl.value
        idx = combo.findData(ctrl.value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _rebuild_v4l2_cards(self, controls: list[V4L2ControlInfo]) -> None:
        self._clear_v4l2_cards()
        by_id = {c.ctrl_id: c for c in controls}
        used: set[int] = set()

        for title, rows in _V4L2_GROUPS:
            group_items: list[tuple[V4L2ControlInfo, str]] = []
            for ctrl_id, label in rows:
                ctrl = by_id.get(ctrl_id)
                if ctrl is not None:
                    group_items.append((ctrl, label))
                    used.add(ctrl_id)
            if group_items:
                self._v4l2_layout.addWidget(self._make_v4l2_card(title, group_items))

        other_items = [(c, c.name) for c in controls if c.ctrl_id not in used]
        if other_items:
            self._v4l2_layout.addWidget(self._make_v4l2_card("OUTROS CONTROLOS", other_items))

    def _make_v4l2_card(
        self, title: str, items: list[tuple[V4L2ControlInfo, str]]
    ) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title_lbl = QLabel(title)
        title_lbl.setObjectName("sectionTitle")
        layout.addWidget(title_lbl)

        for ctrl, label in items:
            row = QHBoxLayout()
            row.setSpacing(10)

            if ctrl.ctrl_type == V4L2_CTRL_TYPE_BOOLEAN:
                cb = QCheckBox(label)
                cb.toggled.connect(
                    lambda checked, cid=ctrl.ctrl_id: self._on_v4l2_bool_toggled(cid, checked)
                )
                row.addWidget(cb)
                row.addStretch()
                self._v4l2_widgets[ctrl.ctrl_id] = {"widget": cb, "info": ctrl}
            elif ctrl.ctrl_type == V4L2_CTRL_TYPE_INTEGER:
                name_lbl = QLabel(label)
                name_lbl.setMinimumWidth(165)

                slider = QSlider(Qt.Orientation.Horizontal)
                slider.setRange(ctrl.minimum, ctrl.maximum)
                slider.setSingleStep(ctrl.step)
                slider.setPageStep(max(ctrl.step * 5, 1))

                val_lbl = QLabel("")
                val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                val_lbl.setMinimumWidth(68)
                val_lbl.setObjectName("subtitle")

                slider.valueChanged.connect(
                    lambda val, c=ctrl, vl=val_lbl: self._on_v4l2_slider_moved(c, vl, val)
                )
                slider.sliderReleased.connect(
                    lambda c=ctrl, sl=slider: self._commit_slider_now(c, sl.value())
                )

                row.addWidget(name_lbl)
                row.addWidget(slider, 1)
                row.addWidget(val_lbl)
                self._v4l2_widgets[ctrl.ctrl_id] = {
                    "widget": slider,
                    "value_lbl": val_lbl,
                    "info": ctrl,
                }
            elif ctrl.ctrl_type in (V4L2_CTRL_TYPE_MENU, V4L2_CTRL_TYPE_INTEGER_MENU):
                name_lbl = QLabel(label)
                name_lbl.setMinimumWidth(165)

                combo = QComboBox()
                combo.currentIndexChanged.connect(
                    lambda _idx, cid=ctrl.ctrl_id, cb=combo, lbl=label: self._on_v4l2_menu_changed(
                        cid, cb, lbl
                    )
                )

                row.addWidget(name_lbl)
                row.addWidget(combo, 1)
                self._v4l2_widgets[ctrl.ctrl_id] = {
                    "widget": combo,
                    "info": ctrl,
                    "unlisted_value": None,
                    "unlisted_label": "",
                    "current_value": ctrl.value,
                }

            layout.addLayout(row)

        return card

    def _handle_task_error(self, exc: Exception) -> None:
        self.feedback_lbl.setText(f"Erro: {exc}")
        if not self.device.connected:
            self._set_controls_enabled(False)
            self.status_lbl.setText("Webcam desligada")

    def _run_vendor_and_resync(self, work: Callable[[], object], ok_msg: str) -> None:
        def wrapped() -> dict[str, object]:
            work()
            return self.device.read_vendor()

        def on_done(result: object, exc: Exception | None) -> None:
            if exc is not None:
                self._handle_task_error(exc)
                return
            if isinstance(result, dict):
                self._apply_vendor_values(result)
            self.feedback_lbl.setText(ok_msg)

        self._submit(wrapped, on_done)

    def _run_v4l2_and_refresh(self, work: Callable[[], object], ok_msg: str) -> None:
        known = list(self._v4l2_controls)

        def wrapped() -> list[V4L2ControlInfo]:
            work()
            return self.device.refresh_v4l2_controls(known)

        def on_done(result: object, exc: Exception | None) -> None:
            if exc is not None:
                self._handle_task_error(exc)
                return
            if isinstance(result, list):
                self._v4l2_controls = result
                self._sync_v4l2_controls(result)
            self.feedback_lbl.setText(ok_msg)

        self._submit(wrapped, on_done)

    def set_fov(self, fov: int) -> None:
        """Define o campo de visão (65°, 78° ou 95°)."""
        if self._syncing:
            return
        self._update_toggle_group(self._fov_buttons, fov)
        self.state.fov = fov
        save_webcam_state(self.state)
        self._run_vendor_and_resync(
            lambda: self.device.set_fov(fov),
            f"Campo de visão: {FOV_PRESETS.get(fov, f'{fov}°')} ✓",
        )

    def set_mic_pickup(self, deg: int) -> None:
        """Define o padrão do microfone (`90` direcional ou `0` omnidirecional)."""
        if self._syncing:
            return
        self._update_toggle_group(self._mic_buttons, deg)
        self.state.mic_pickup = deg
        save_webcam_state(self.state)
        self._run_vendor_and_resync(
            lambda: self.device.set_mic_pickup(deg),
            f"Microfone: {MIC_MODES.get(deg, str(deg))} ✓",
        )

    def set_horizontal_flip(self, enabled: bool) -> None:
        """Ativa ou desativa o espelhamento horizontal."""
        self.state.horizontal_flip = enabled
        save_webcam_state(self.state)
        self._run_vendor_and_resync(
            lambda: self.device.set_horizontal_flip(enabled),
            f"Espelhamento {'ativado' if enabled else 'desativado'} ✓",
        )

    def set_hdr(self, enabled: bool) -> None:
        """Ativa ou desativa o HDR e persiste a preferência localmente."""
        self.state.hdr = enabled
        save_webcam_state(self.state)
        self._run_vendor_and_resync(
            lambda: self.device.set_hdr(enabled),
            f"HDR {'ativado' if enabled else 'desativado'} ✓",
        )

    def apply_quick_profile(self, name: str) -> None:
        """Aplica um perfil rápido da webcam (FOV, microfone, HDR e espelho)."""
        profile = QUICK_PROFILES.get(name)
        if not profile:
            return
        fov = int(profile["fov"])  # type: ignore[arg-type]
        mic = int(profile["mic_pickup"])  # type: ignore[arg-type]
        hdr_raw = profile.get("hdr")
        hdr = bool(hdr_raw) if isinstance(hdr_raw, bool) else None
        flip = bool(profile.get("horizontal_flip", False))

        self._syncing = True
        self._update_toggle_group(self._fov_buttons, fov)
        self._update_toggle_group(self._mic_buttons, mic)
        self.mirror_cb.setChecked(flip)
        if hdr is not None:
            self.hdr_cb.setChecked(hdr)
        self._syncing = False

        self.state.fov = fov
        self.state.mic_pickup = mic
        self.state.horizontal_flip = flip
        if hdr is not None:
            self.state.hdr = hdr
        save_webcam_state(self.state)

        self._run_vendor_and_resync(
            lambda: self.device.apply_quick_profile(fov, mic, hdr, flip),
            f"Perfil '{name}' aplicado ✓",
        )

    def set_video_mode(self, mode: VideoMode) -> None:
        """Altera a resolução, formato e FPS padrão da webcam via V4L2."""

        def on_done(result: object, exc: Exception | None) -> None:
            if exc is not None:
                if isinstance(exc, OSError) and exc.errno == errno.EBUSY:
                    self._revert_resolution_combo()
                    self.feedback_lbl.setText(
                        "Câmara ocupada noutra app — fecha-a primeiro para mudar a resolução"
                    )
                    return
                self._revert_resolution_combo()
                self._handle_task_error(exc)
                return

            negotiated = result if isinstance(result, VideoMode) else mode
            self._current_video_mode = negotiated
            self._syncing = True
            idx = self._find_video_mode_index(negotiated)
            if idx < 0:
                self.resolution_combo.addItem(
                    format_video_mode_label(negotiated), negotiated
                )
                idx = self._find_video_mode_index(negotiated)
            if idx >= 0:
                self.resolution_combo.setCurrentIndex(idx)
            self._syncing = False
            self.feedback_lbl.setText(
                f"Resolução: {format_video_mode_label(negotiated)} ✓"
            )

        self._submit(lambda: self.device.set_video_mode(mode), on_done)

    def _revert_resolution_combo(self) -> None:
        if self._current_video_mode is None:
            return
        self._syncing = True
        idx = self._find_video_mode_index(self._current_video_mode)
        if idx >= 0:
            self.resolution_combo.setCurrentIndex(idx)
        self._syncing = False

    def _on_resolution_changed(self, _index: int) -> None:
        if self._syncing:
            return
        mode = self.resolution_combo.currentData()
        if isinstance(mode, VideoMode):
            self.set_video_mode(mode)

    def _on_hdr_toggled(self, checked: bool) -> None:
        if not self._syncing:
            self.set_hdr(checked)

    def _on_mirror_toggled(self, checked: bool) -> None:
        if not self._syncing:
            self.set_horizontal_flip(checked)

    def _on_v4l2_bool_toggled(self, ctrl_id: int, checked: bool) -> None:
        if self._syncing:
            return
        self._run_v4l2_and_refresh(
            lambda: self.device.set_v4l2_control(ctrl_id, 1 if checked else 0),
            "Definição atualizada ✓",
        )

    def _on_v4l2_slider_moved(
        self, ctrl: V4L2ControlInfo, val_lbl: QLabel, raw_value: int
    ) -> None:
        snapped = self._snap_to_step(ctrl, raw_value)
        val_lbl.setText(format_v4l2_value(ctrl.ctrl_id, snapped))
        if self._syncing:
            return
        self._pending_slider_id = ctrl.ctrl_id
        self._pending_slider_val = snapped
        self._slider_debounce.start()

    def _commit_slider_now(self, ctrl: V4L2ControlInfo, raw_value: int) -> None:
        if self._syncing:
            return
        self._slider_debounce.stop()
        snapped = self._snap_to_step(ctrl, raw_value)
        self._pending_slider_id = None
        self._pending_slider_val = None
        self._send_v4l2_slider(ctrl.ctrl_id, snapped)

    def _flush_pending_slider(self) -> None:
        if self._pending_slider_id is None or self._pending_slider_val is None:
            return
        cid = self._pending_slider_id
        val = self._pending_slider_val
        self._pending_slider_id = None
        self._pending_slider_val = None
        self._send_v4l2_slider(cid, val)

    def _send_v4l2_slider(self, ctrl_id: int, value: int) -> None:
        def on_done(_result: object, exc: Exception | None) -> None:
            if exc is not None:
                self._handle_task_error(exc)
                return
            for item in self._v4l2_controls:
                if item.ctrl_id == ctrl_id:
                    item.value = value
                    break
            self.feedback_lbl.setText("Definição atualizada ✓")

        self._submit(lambda: self.device.set_v4l2_control(ctrl_id, value), on_done)

    @staticmethod
    def _snap_to_step(ctrl: V4L2ControlInfo, value: int) -> int:
        step = max(ctrl.step, 1)
        snapped = ctrl.minimum + round((value - ctrl.minimum) / step) * step
        return max(ctrl.minimum, min(ctrl.maximum, int(snapped)))

    def _on_v4l2_menu_changed(self, ctrl_id: int, combo: QComboBox, label: str) -> None:
        if self._syncing:
            return
        data = combo.currentData()
        if data is None:
            return
        new_val = int(data)
        entry = self._v4l2_widgets.get(ctrl_id)
        if entry is None:
            return
        unlisted_val = entry.get("unlisted_value")
        unlisted_lbl = str(entry.get("unlisted_label") or "")

        if unlisted_val is not None and new_val != unlisted_val:
            answer = QMessageBox.question(
                self,
                label,
                f"A câmara não anuncia '{unlisted_lbl}' como opção selecionável.\n\n"
                "Se mudares agora para modo manual, só volta ao modo anterior desligando "
                "e ligando o cabo USB (ou através de Repor de Fábrica).\n\n"
                "Continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._syncing = True
                idx = combo.findData(unlisted_val)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                self._syncing = False
                return

        self._run_v4l2_and_refresh(
            lambda: self.device.set_v4l2_control(ctrl_id, new_val),
            f"{label} atualizado ✓",
        )

    def _confirm_factory_reset(self) -> None:
        answer = QMessageBox.question(
            self,
            "Repor definições de fábrica",
            "Todas as definições da Anker PowerConf C200 voltam aos valores de fábrica "
            "(FOV 95°, microfone omnidirecional 360°, exposição automática, etc.).\n\n"
            "A câmara vai reiniciar e voltar a ligar-se em alguns segundos. Continuar?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self.state.hdr = None
        save_webcam_state(self.state)
        self._set_controls_enabled(False)
        self.status_lbl.setText("A reiniciar câmara...")
        self.feedback_lbl.setText("A repor definições de fábrica...")

        def on_done(_result: object, exc: Exception | None) -> None:
            if exc is not None:
                self.feedback_lbl.setText(f"Erro ao repor de fábrica: {exc}")
                self.connect_and_sync()
                return
            self.feedback_lbl.setText("Reposição enviada; a aguardar reinício...")
            self._reset_reconnect_timer.start()

        self._submit(self.device.factory_reset, on_done)

    def _setup_udev_monitor(self) -> None:
        """Escuta eventos udev (Netlink) para detetar ligação/desligamento da webcam."""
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
        self._udev_notifier = QSocketNotifier(
            sock.fileno(), QSocketNotifier.Type.Read, self
        )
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
            except (BlockingIOError, OSError):
                break
            if not pkt:
                break
            lower = pkt.lower()
            if b"video4linux" in lower or b"291a" in lower:
                relevant = True
        if relevant:
            self._udev_debounce.start()

    def close_device(self) -> None:
        """Liberta monitor udev, timers e termina a fila de comandos."""
        self._udev_debounce.stop()
        self._slider_debounce.stop()
        self._reset_reconnect_timer.stop()
        self._close_udev_monitor()
        self._queue.submit(self.device.close)
        self._queue.stop(wait=2.0)
