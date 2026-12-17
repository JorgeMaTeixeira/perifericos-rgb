"""Protocolo UVC Extension Unit 6 e controlos V4L2 padrão para a webcam Anker PowerConf C200."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import ctypes
import errno
import fcntl
import glob
import json
import os
import re
import struct
from typing import Callable, Iterator

from shared_utils import BASE_DIR, hid_lock, write_json_if_changed

VENDOR_ID = 0x291A
PRODUCT_ID = 0x3369
VENDOR_ID_HEX = "291a"
PRODUCT_ID_HEX = "3369"

WEBCAM_STATE_PATH = os.path.join(BASE_DIR, "webcam_state.json")

# Extension Unit 6 da Anker PowerConf C200 (GUID {41769ea2-04de-e347-8b2b-f4341aff003b})
XU_UNIT_ID = 0x06
XU_MAX_PAYLOAD_SIZE = 64

SEL_VERTICAL = 0x0A
SEL_RESTORE = 0x0D
SEL_FRAME = 0x10
SEL_FLIP = 0x11
SEL_ANTI_FLICKER = 0x12
SEL_HDR = 0x13

UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81
UVC_GET_LEN = 0x85
UVC_GET_INFO = 0x86

# Controlos V4L2 padrão
V4L2_CID_BRIGHTNESS = 0x00980900
V4L2_CID_CONTRAST = 0x00980901
V4L2_CID_SATURATION = 0x00980902
V4L2_CID_HUE = 0x00980903
V4L2_CID_AUTO_WHITE_BALANCE = 0x0098090C
V4L2_CID_GAMMA = 0x00980910
V4L2_CID_POWER_LINE_FREQUENCY = 0x00980918
V4L2_CID_WHITE_BALANCE_TEMPERATURE = 0x0098091A
V4L2_CID_SHARPNESS = 0x0098091B

V4L2_CID_EXPOSURE_AUTO = 0x009A0901
V4L2_CID_EXPOSURE_ABSOLUTE = 0x009A0902
V4L2_CID_PAN_ABSOLUTE = 0x009A0908
V4L2_CID_TILT_ABSOLUTE = 0x009A0909
V4L2_CID_FOCUS_ABSOLUTE = 0x009A090A
V4L2_CID_FOCUS_AUTO = 0x009A090C
V4L2_CID_ZOOM_ABSOLUTE = 0x009A090D

V4L2_CTRL_TYPE_INTEGER = 1
V4L2_CTRL_TYPE_BOOLEAN = 2
V4L2_CTRL_TYPE_MENU = 3
V4L2_CTRL_TYPE_INTEGER_MENU = 9

V4L2_CTRL_FLAG_DISABLED = 0x0001
V4L2_CTRL_FLAG_READ_ONLY = 0x0004
V4L2_CTRL_FLAG_INACTIVE = 0x0010
V4L2_CTRL_FLAG_NEXT_CTRL = 0x80000000

V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_FRMSIZE_TYPE_DISCRETE = 1
V4L2_FRMIVAL_TYPE_DISCRETE = 1

_FORMAT_PRIORITY: dict[str, int] = {"MJPG": 0, "H264": 1, "YUYV": 2}
_RESOLUTION_TAGS: dict[tuple[int, int], str] = {
    (2560, 1440): "2K",
    (1920, 1080): "Full HD",
    (1280, 720): "720p",
}

FOV_PRESETS: dict[int, str] = {
    65: "65° (Estreito)",
    78: "78° (Médio)",
    95: "95° (Amplo)",
}

MIC_MODES: dict[int, str] = {
    90: "Direcional (90°)",
    0: "Omnidirecional (360°)",
}

QUICK_PROFILES: dict[str, dict[str, object]] = {
    "Reunião (78° · Direcional)": {
        "fov": 78,
        "mic_pickup": 90,
        "hdr": True,
        "horizontal_flip": False,
    },
    "Solo / Foco (65° · Direcional)": {
        "fov": 65,
        "mic_pickup": 90,
        "hdr": True,
        "horizontal_flip": False,
    },
    "Grupo / Sala (95° · 360°)": {
        "fov": 95,
        "mic_pickup": 0,
        "hdr": True,
        "horizontal_flip": False,
    },
    "Espelho (78° · Mirror)": {
        "fov": 78,
        "mic_pickup": 90,
        "hdr": True,
        "horizontal_flip": True,
    },
}

_DISCONNECT_ERRNOS = {errno.ENODEV, errno.ENOENT, errno.EIO, errno.ENXIO}


class UvcXuControlQuery(ctypes.Structure):
    """Estrutura `struct uvc_xu_control_query` do kernel Linux."""

    _fields_ = [
        ("unit", ctypes.c_uint8),
        ("selector", ctypes.c_uint8),
        ("query", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("data", ctypes.c_void_p),
    ]


class V4L2QueryCtrl(ctypes.Structure):
    """Estrutura `struct v4l2_queryctrl` do kernel Linux."""

    _fields_ = [
        ("id", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("name", ctypes.c_char * 32),
        ("minimum", ctypes.c_int32),
        ("maximum", ctypes.c_int32),
        ("step", ctypes.c_int32),
        ("default_value", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class V4L2QueryMenu(ctypes.Structure):
    """Estrutura `struct v4l2_querymenu` do kernel Linux."""

    _fields_ = [
        ("id", ctypes.c_uint32),
        ("index", ctypes.c_uint32),
        ("name", ctypes.c_char * 32),
        ("reserved", ctypes.c_uint32),
    ]


class V4L2Control(ctypes.Structure):
    """Estrutura `struct v4l2_control` do kernel Linux."""

    _fields_ = [
        ("id", ctypes.c_uint32),
        ("value", ctypes.c_int32),
    ]


class V4L2FmtDesc(ctypes.Structure):
    """Estrutura `struct v4l2_fmtdesc` do kernel Linux."""

    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("description", ctypes.c_char * 32),
        ("pixelformat", ctypes.c_uint32),
        ("mbus_code", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class V4L2FrmSizeDiscrete(ctypes.Structure):
    """Estrutura `struct v4l2_frmsize_discrete` do kernel Linux."""

    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
    ]


class V4L2FrmSizeEnum(ctypes.Structure):
    """Estrutura `struct v4l2_frmsizeenum` do kernel Linux."""

    _fields_ = [
        ("index", ctypes.c_uint32),
        ("pixel_format", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("discrete", V4L2FrmSizeDiscrete),
        ("_pad", ctypes.c_uint8 * 16),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class V4L2Fract(ctypes.Structure):
    """Estrutura `struct v4l2_fract` do kernel Linux."""

    _fields_ = [
        ("numerator", ctypes.c_uint32),
        ("denominator", ctypes.c_uint32),
    ]


class V4L2FrmIvalEnum(ctypes.Structure):
    """Estrutura `struct v4l2_frmivalenum` do kernel Linux."""

    _fields_ = [
        ("index", ctypes.c_uint32),
        ("pixel_format", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("discrete", V4L2Fract),
        ("_pad", ctypes.c_uint8 * 16),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class V4L2PixFormat(ctypes.Structure):
    """Estrutura `struct v4l2_pix_format` do kernel Linux."""

    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("pixelformat", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("bytesperline", ctypes.c_uint32),
        ("sizeimage", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("priv", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("ycbcr_enc", ctypes.c_uint32),
        ("quantization", ctypes.c_uint32),
        ("xfer_func", ctypes.c_uint32),
    ]


class V4L2Format(ctypes.Structure):
    """Estrutura `struct v4l2_format` do kernel Linux (ramo `fmt.pix`)."""

    _fields_ = [
        ("type", ctypes.c_uint32),
        ("_pad", ctypes.c_uint32),
        ("pix", V4L2PixFormat),
        ("_rest", ctypes.c_uint8 * (200 - ctypes.sizeof(V4L2PixFormat))),
    ]


class V4L2CaptureParm(ctypes.Structure):
    """Estrutura `struct v4l2_captureparm` do kernel Linux."""

    _fields_ = [
        ("capability", ctypes.c_uint32),
        ("capturemode", ctypes.c_uint32),
        ("timeperframe", V4L2Fract),
        ("extendedmode", ctypes.c_uint32),
        ("readbuffers", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 4),
    ]


class V4L2StreamParm(ctypes.Structure):
    """Estrutura `struct v4l2_streamparm` do kernel Linux (ramo `parm.capture`)."""

    _fields_ = [
        ("type", ctypes.c_uint32),
        ("capture", V4L2CaptureParm),
        ("_rest", ctypes.c_uint8 * (200 - ctypes.sizeof(V4L2CaptureParm))),
    ]


def _iowr(type_char: str, nr: int, size: int) -> int:
    return (3 << 30) | (size << 16) | (ord(type_char) << 8) | nr


UVCIOC_CTRL_QUERY = _iowr("u", 0x21, ctypes.sizeof(UvcXuControlQuery))
VIDIOC_ENUM_FMT = _iowr("V", 2, ctypes.sizeof(V4L2FmtDesc))
VIDIOC_G_FMT = _iowr("V", 4, ctypes.sizeof(V4L2Format))
VIDIOC_S_FMT = _iowr("V", 5, ctypes.sizeof(V4L2Format))
VIDIOC_G_PARM = _iowr("V", 21, ctypes.sizeof(V4L2StreamParm))
VIDIOC_S_PARM = _iowr("V", 22, ctypes.sizeof(V4L2StreamParm))
VIDIOC_G_CTRL = _iowr("V", 27, ctypes.sizeof(V4L2Control))
VIDIOC_S_CTRL = _iowr("V", 28, ctypes.sizeof(V4L2Control))
VIDIOC_QUERYCTRL = _iowr("V", 36, ctypes.sizeof(V4L2QueryCtrl))
VIDIOC_QUERYMENU = _iowr("V", 37, ctypes.sizeof(V4L2QueryMenu))
VIDIOC_ENUM_FRAMESIZES = _iowr("V", 74, ctypes.sizeof(V4L2FrmSizeEnum))
VIDIOC_ENUM_FRAMEINTERVALS = _iowr("V", 75, ctypes.sizeof(V4L2FrmIvalEnum))


@dataclass(frozen=True)
class VideoMode:
    """Modo de vídeo V4L2 suportado (resolução, formato fourcc e FPS)."""

    width: int
    height: int
    pixelformat: str
    fps: int


@dataclass
class V4L2ControlInfo:
    """Metadados e valor atual de um controlo V4L2 exposto pela webcam."""

    ctrl_id: int
    ctrl_type: int
    name: str
    minimum: int
    maximum: int
    step: int
    default_value: int
    flags: int
    value: int
    menu_items: list[tuple[int, str]] = field(default_factory=list)


@dataclass
class WebcamState:
    """Último estado conhecido da Anker PowerConf C200."""

    fov: int = 78
    mic_pickup: int = 0
    horizontal_flip: bool = False
    hdr: bool | None = None
    device_path: str = ""


def load_webcam_state() -> WebcamState:
    """Carrega o estado guardado da webcam a partir de `WEBCAM_STATE_PATH`."""
    if os.path.exists(WEBCAM_STATE_PATH):
        try:
            with open(WEBCAM_STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                hdr_raw = data.get("hdr")
                hdr_val = bool(hdr_raw) if isinstance(hdr_raw, bool) else None
                return WebcamState(
                    fov=int(data.get("fov", 78)),
                    mic_pickup=int(data.get("mic_pickup", 0)),
                    horizontal_flip=bool(data.get("horizontal_flip", False)),
                    hdr=hdr_val,
                    device_path=str(data.get("device_path", "")),
                )
        except (OSError, ValueError, TypeError):
            pass
    return WebcamState()


def save_webcam_state(state: WebcamState) -> None:
    """Persiste o estado da webcam de forma atómica quando há alterações."""
    try:
        write_json_if_changed(WEBCAM_STATE_PATH, asdict(state))
    except OSError:
        pass


def parse_frame_payload(payload: bytes | bytearray) -> tuple[int, int]:
    """Extrai `(fov, mic_pickup)` do payload de 60 bytes do seletor `0x10`."""
    if len(payload) < 7:
        raise ValueError(f"Payload 0x10 demasiado curto: {len(payload)} bytes")
    fov = payload[2] | (payload[3] << 8)
    mic = payload[5] | (payload[6] << 8)
    return fov, mic


def pack_fov_payload(payload: bytes | bytearray, fov: int) -> bytearray:
    """Atualiza o FOV no payload do seletor `0x10` preservando o modo do microfone."""
    if len(payload) < 7:
        raise ValueError(f"Payload 0x10 demasiado curto: {len(payload)} bytes")
    out = bytearray(payload)
    out[0] = 0x00
    out[1] = 0x01
    out[2] = fov & 0xFF
    out[3] = (fov >> 8) & 0xFF
    out[4] = 0x00
    return out


def pack_mic_payload(payload: bytes | bytearray, deg: int) -> bytearray:
    """Atualiza o padrão do microfone (`90` ou `0`) no seletor `0x10` preservando o FOV."""
    if len(payload) < 7:
        raise ValueError(f"Payload 0x10 demasiado curto: {len(payload)} bytes")
    out = bytearray(payload)
    out[3] = 0x00
    out[5] = deg & 0xFF
    out[6] = (deg >> 8) & 0xFF
    return out


def pack_bool_payload(payload: bytes | bytearray, enabled: bool) -> bytearray:
    """Atualiza o primeiro byte de um payload booleano XU preservando o tamanho."""
    if len(payload) < 1:
        raise ValueError("Payload booleano vazio")
    out = bytearray(payload)
    out[0] = 0x01 if enabled else 0x00
    return out


def pack_restore_payload(size: int) -> bytearray:
    """Constrói o payload de reposição de fábrica (`[0x01, 0x01, 0x00, ...]`)."""
    if size < 2:
        raise ValueError(f"Tamanho inválido para payload de restore: {size}")
    out = bytearray(size)
    out[0] = 0x01
    out[1] = 0x01
    return out


def format_v4l2_value(ctrl_id: int, value: int) -> str:
    """Formata um valor inteiro V4L2 nas unidades UVC adequadas."""
    if ctrl_id in (V4L2_CID_PAN_ABSOLUTE, V4L2_CID_TILT_ABSOLUTE):
        return f"{int(value // 3600)}°"
    if ctrl_id == V4L2_CID_EXPOSURE_ABSOLUTE:
        return f"{value / 10:.1f} ms"
    if ctrl_id == V4L2_CID_ZOOM_ABSOLUTE:
        return f"{value / 100:.2f}×"
    if ctrl_id == V4L2_CID_WHITE_BALANCE_TEMPERATURE:
        return f"{value} K"
    return str(value)


def v4l2_menu_fallback_name(ctrl_id: int, value: int) -> str:
    """Devolve o rótulo para valores de menu ativos que a câmara não lista explicitamente."""
    if ctrl_id == V4L2_CID_EXPOSURE_AUTO and value == 0:
        return "Automático"
    return str(value)


def fourcc_to_str(pixelformat: int) -> str:
    """Converte um fourcc `uint32` V4L2 para texto ASCII (ex.: `'MJPG'`)."""
    return struct.pack("<I", pixelformat).decode("ascii", errors="replace")


def str_to_fourcc(code: str) -> int:
    """Converte uma string fourcc de 4 caracteres para `uint32` V4L2."""
    raw = code.encode("ascii")
    if len(raw) != 4:
        raise ValueError(f"FourCC inválido: {code!r}")
    return struct.unpack("<I", raw)[0]


def format_video_mode_label(mode: VideoMode) -> str:
    """Formata um `VideoMode` para apresentação legível na interface."""
    tag = _RESOLUTION_TAGS.get((mode.width, mode.height))
    res = f"{mode.width}×{mode.height} ({tag})" if tag else f"{mode.width}×{mode.height}"
    if mode.fps > 0:
        return f"{res} · {mode.pixelformat} · {mode.fps} fps"
    return f"{res} · {mode.pixelformat}"


def filter_primary_video_modes(modes: list[VideoMode]) -> list[VideoMode]:
    """Filtra para os modos principais (≥ 720p em MJPG ou H264 a 60 fps), ordenados do melhor para o menor."""
    primary = [
        m
        for m in modes
        if m.width >= 1280
        and m.height >= 720
        and (m.pixelformat == "MJPG" or (m.pixelformat == "H264" and m.fps >= 60))
    ]
    if not primary:
        return list(modes)
    primary.sort(
        key=lambda m: (
            -(m.width * m.height),
            -m.fps,
            _FORMAT_PRIORITY.get(m.pixelformat, 99),
        )
    )
    return primary


def _read_sysfs_usb_ids(sys_video_dir: str) -> tuple[str, str] | None:
    """Sobe a árvore sysfs a partir de `/sys/class/video4linux/videoN/device` até encontrar VID/PID USB."""
    cur = os.path.realpath(os.path.join(sys_video_dir, "device"))
    for _ in range(8):
        vid_path = os.path.join(cur, "idVendor")
        pid_path = os.path.join(cur, "idProduct")
        if os.path.isfile(vid_path) and os.path.isfile(pid_path):
            try:
                with open(vid_path, "r", encoding="utf-8") as fv:
                    vid = fv.read().strip().lower()
                with open(pid_path, "r", encoding="utf-8") as fp:
                    pid = fp.read().strip().lower()
                return vid, pid
            except OSError:
                return None
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def _video_sort_key(path: str) -> tuple[int, str]:
    base = os.path.basename(path)
    match = re.search(r"(\d+)$", base)
    return (int(match.group(1)) if match else 9999, base)


def find_anker_c200_nodes() -> list[str]:
    """Devolve os nós `/dev/video*` pertencentes à Anker PowerConf C200 por ordem numérica."""
    nodes: list[str] = []
    for sys_dir in sorted(glob.glob("/sys/class/video4linux/video*"), key=_video_sort_key):
        matched = False
        ids = _read_sysfs_usb_ids(sys_dir)
        if ids is not None:
            matched = ids == (VENDOR_ID_HEX, PRODUCT_ID_HEX)
        else:
            name_path = os.path.join(sys_dir, "name")
            try:
                with open(name_path, "r", encoding="utf-8") as f:
                    matched = "C200" in f.read()
            except OSError:
                matched = False
        if matched:
            dev_node = f"/dev/{os.path.basename(sys_dir)}"
            if os.path.exists(dev_node):
                nodes.append(dev_node)
    return nodes


def find_anker_c200_device() -> str | None:
    """Encontra o nó `/dev/videoN` da C200 que aceita queries UVC Extension Unit 6."""
    for dev_node in find_anker_c200_nodes():
        try:
            fd = os.open(dev_node, os.O_RDWR)
        except OSError:
            continue
        try:
            _xu_get_length(fd, SEL_FRAME)
            return dev_node
        except OSError:
            continue
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return None


def _xu_ioctl(fd: int, selector: int, query: int, buf: bytearray) -> None:
    c_buf = (ctypes.c_uint8 * len(buf)).from_buffer(buf)
    ctrl = UvcXuControlQuery(
        unit=XU_UNIT_ID,
        selector=selector,
        query=query,
        size=len(buf),
        data=ctypes.addressof(c_buf),
    )
    fcntl.ioctl(fd, UVCIOC_CTRL_QUERY, ctrl)


def _xu_get_length(fd: int, selector: int) -> int:
    len_buf = bytearray(2)
    _xu_ioctl(fd, selector, UVC_GET_LEN, len_buf)
    size = len_buf[0] | (len_buf[1] << 8)
    if size <= 0 or size > XU_MAX_PAYLOAD_SIZE:
        raise OSError(errno.EMSGSIZE, f"Tamanho XU inválido para seletor 0x{selector:02x}: {size}")
    return size


class AnkerC200Device:
    """Cliente UVC/V4L2 para a Anker PowerConf C200 (sem segurar o `/dev/video*` em repouso)."""

    def __init__(self) -> None:
        self.path: str | None = None
        self.connected: bool = False

    def connect(self) -> str:
        """Deteta o nó de captura da C200 e valida acesso XU 6."""
        node = find_anker_c200_device()
        if not node:
            self.connected = False
            self.path = None
            raise FileNotFoundError("Anker PowerConf C200 não encontrada")
        self.path = node
        self.connected = True
        return node

    def close(self) -> None:
        """Limpa o estado de ligação lógico (não mantém descritor aberto entre comandos)."""
        self.connected = False
        self.path = None

    @contextmanager
    def _open_fd(self) -> Iterator[int]:
        with hid_lock("webcam"):
            if not self.path or not os.path.exists(self.path):
                self.connect()
            assert self.path is not None
            try:
                fd = os.open(self.path, os.O_RDWR)
            except OSError as exc:
                if exc.errno in _DISCONNECT_ERRNOS:
                    self.connected = False
                    self.path = None
                raise
            try:
                yield fd
            except OSError as exc:
                if exc.errno in _DISCONNECT_ERRNOS:
                    self.connected = False
                    self.path = None
                raise
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @staticmethod
    def xu_get(fd: int, selector: int) -> bytearray:
        """Lê o payload atual de um seletor da Extension Unit 6."""
        size = _xu_get_length(fd, selector)
        payload = bytearray(size)
        _xu_ioctl(fd, selector, UVC_GET_CUR, payload)
        return payload

    @staticmethod
    def xu_update(fd: int, selector: int, editor: Callable[[bytearray], bytearray]) -> bytearray:
        """Executa read-modify-write num seletor da Extension Unit 6."""
        current = AnkerC200Device.xu_get(fd, selector)
        updated = editor(current)
        _xu_ioctl(fd, selector, UVC_SET_CUR, updated)
        return updated

    @staticmethod
    def query_v4l2_controls(fd: int) -> list[V4L2ControlInfo]:
        """Enumera e lê todos os controlos V4L2 ativos suportados pela webcam."""
        controls: list[V4L2ControlInfo] = []
        qc = V4L2QueryCtrl()
        qc.id = V4L2_CTRL_FLAG_NEXT_CTRL

        while True:
            try:
                fcntl.ioctl(fd, VIDIOC_QUERYCTRL, qc)
            except OSError:
                break

            ctrl_id = int(qc.id)
            next_id = ctrl_id | V4L2_CTRL_FLAG_NEXT_CTRL

            if not (qc.flags & V4L2_CTRL_FLAG_DISABLED) and qc.type in (
                V4L2_CTRL_TYPE_INTEGER,
                V4L2_CTRL_TYPE_BOOLEAN,
                V4L2_CTRL_TYPE_MENU,
                V4L2_CTRL_TYPE_INTEGER_MENU,
            ):
                ctrl_val = V4L2Control(id=ctrl_id, value=0)
                try:
                    fcntl.ioctl(fd, VIDIOC_G_CTRL, ctrl_val)
                    menu_items: list[tuple[int, str]] = []
                    if qc.type in (V4L2_CTRL_TYPE_MENU, V4L2_CTRL_TYPE_INTEGER_MENU):
                        for idx in range(int(qc.minimum), int(qc.maximum) + 1):
                            qm = V4L2QueryMenu(id=ctrl_id, index=idx)
                            try:
                                fcntl.ioctl(fd, VIDIOC_QUERYMENU, qm)
                            except OSError:
                                continue
                            label = (
                                qm.name.decode("utf-8", errors="replace").strip("\x00")
                                if qc.type == V4L2_CTRL_TYPE_MENU
                                else str(idx)
                            )
                            menu_items.append((idx, label or str(idx)))

                    controls.append(
                        V4L2ControlInfo(
                            ctrl_id=ctrl_id,
                            ctrl_type=int(qc.type),
                            name=qc.name.decode("utf-8", errors="replace").strip("\x00"),
                            minimum=int(qc.minimum),
                            maximum=int(qc.maximum),
                            step=max(int(qc.step), 1),
                            default_value=int(qc.default_value),
                            flags=int(qc.flags),
                            value=int(ctrl_val.value),
                            menu_items=menu_items,
                        )
                    )
                except OSError:
                    pass

            qc = V4L2QueryCtrl()
            qc.id = next_id

        return controls

    @staticmethod
    def query_video_modes(fd: int) -> list[VideoMode]:
        """Enumera formatos, resoluções discretas e taxas de fotogramas V4L2."""
        modes: list[VideoMode] = []
        seen: set[VideoMode] = set()
        fmt_idx = 0
        while True:
            fdsc = V4L2FmtDesc(index=fmt_idx, type=V4L2_BUF_TYPE_VIDEO_CAPTURE)
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FMT, fdsc)
            except OSError:
                break
            pf = int(fdsc.pixelformat)
            pf_str = fourcc_to_str(pf)

            size_idx = 0
            while True:
                fs = V4L2FrmSizeEnum(index=size_idx, pixel_format=pf)
                try:
                    fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, fs)
                except OSError:
                    break
                if fs.type == V4L2_FRMSIZE_TYPE_DISCRETE:
                    w = int(fs.discrete.width)
                    h = int(fs.discrete.height)
                    fps_found: list[int] = []
                    ival_idx = 0
                    while True:
                        fi = V4L2FrmIvalEnum(
                            index=ival_idx, pixel_format=pf, width=w, height=h
                        )
                        try:
                            fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, fi)
                        except OSError:
                            break
                        if fi.type == V4L2_FRMIVAL_TYPE_DISCRETE and fi.discrete.numerator:
                            fps = max(1, round(fi.discrete.denominator / fi.discrete.numerator))
                            fps_found.append(fps)
                        ival_idx += 1

                    for fps in fps_found or [0]:
                        mode = VideoMode(width=w, height=h, pixelformat=pf_str, fps=fps)
                        if mode not in seen:
                            seen.add(mode)
                            modes.append(mode)
                size_idx += 1
            fmt_idx += 1

        modes.sort(
            key=lambda m: (
                _FORMAT_PRIORITY.get(m.pixelformat, 99),
                -(m.width * m.height),
                -m.fps,
            )
        )
        return modes

    @staticmethod
    def get_current_video_mode(fd: int) -> VideoMode | None:
        """Lê o formato e a taxa de fotogramas atuais via `VIDIOC_G_FMT` e `VIDIOC_G_PARM`."""
        fmt = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_CAPTURE)
        try:
            fcntl.ioctl(fd, VIDIOC_G_FMT, fmt)
        except OSError:
            return None

        fps = 0
        parm = V4L2StreamParm(type=V4L2_BUF_TYPE_VIDEO_CAPTURE)
        try:
            fcntl.ioctl(fd, VIDIOC_G_PARM, parm)
            if parm.capture.timeperframe.numerator:
                fps = round(
                    parm.capture.timeperframe.denominator
                    / parm.capture.timeperframe.numerator
                )
        except OSError:
            pass

        return VideoMode(
            width=int(fmt.pix.width),
            height=int(fmt.pix.height),
            pixelformat=fourcc_to_str(int(fmt.pix.pixelformat)),
            fps=fps,
        )

    def read_vendor(self) -> dict[str, object]:
        """Lê apenas os controlos XU 6 (FOV, microfone, mirror) com latência mínima."""
        with self._open_fd() as fd:
            frame_payload = self.xu_get(fd, SEL_FRAME)
            fov, mic_pickup = parse_frame_payload(frame_payload)
            flip_payload = self.xu_get(fd, SEL_FLIP)
            return {
                "path": self.path,
                "fov": fov,
                "mic_pickup": mic_pickup,
                "horizontal_flip": bool(flip_payload[0]),
            }

    def refresh_v4l2_controls(
        self, known: list[V4L2ControlInfo]
    ) -> list[V4L2ControlInfo]:
        """Atualiza valores e flags dos controlos V4L2 já conhecidos sem repetir `VIDIOC_QUERYMENU`."""
        updated: list[V4L2ControlInfo] = []
        with self._open_fd() as fd:
            for item in known:
                qc = V4L2QueryCtrl(id=item.ctrl_id)
                ctrl_val = V4L2Control(id=item.ctrl_id, value=item.value)
                flags = item.flags
                val = item.value
                try:
                    fcntl.ioctl(fd, VIDIOC_QUERYCTRL, qc)
                    flags = int(qc.flags)
                except OSError:
                    pass
                try:
                    fcntl.ioctl(fd, VIDIOC_G_CTRL, ctrl_val)
                    val = int(ctrl_val.value)
                except OSError:
                    pass
                updated.append(
                    V4L2ControlInfo(
                        ctrl_id=item.ctrl_id,
                        ctrl_type=item.ctrl_type,
                        name=item.name,
                        minimum=item.minimum,
                        maximum=item.maximum,
                        step=item.step,
                        default_value=item.default_value,
                        flags=flags,
                        value=val,
                        menu_items=item.menu_items,
                    )
                )
        return updated

    def read_all(self) -> dict[str, object]:
        """Lê definições XU 6, controlos V4L2 e modos de vídeo suportados."""
        if not self.path or not os.path.exists(self.path):
            self.connect()
        with self._open_fd() as fd:
            frame_payload = self.xu_get(fd, SEL_FRAME)
            fov, mic_pickup = parse_frame_payload(frame_payload)
            flip_payload = self.xu_get(fd, SEL_FLIP)
            horizontal_flip = bool(flip_payload[0])
            v4l2_controls = self.query_v4l2_controls(fd)
            video_modes = self.query_video_modes(fd)
            current_video_mode = self.get_current_video_mode(fd)
            return {
                "path": self.path,
                "fov": fov,
                "mic_pickup": mic_pickup,
                "horizontal_flip": horizontal_flip,
                "v4l2_controls": v4l2_controls,
                "video_modes": video_modes,
                "current_video_mode": current_video_mode,
            }

    def set_video_mode(self, mode: VideoMode) -> VideoMode:
        """Define resolução, formato e FPS via `VIDIOC_S_FMT` e `VIDIOC_S_PARM`."""
        with self._open_fd() as fd:
            fmt = V4L2Format(type=V4L2_BUF_TYPE_VIDEO_CAPTURE)
            fcntl.ioctl(fd, VIDIOC_G_FMT, fmt)
            fmt.pix.width = mode.width
            fmt.pix.height = mode.height
            fmt.pix.pixelformat = str_to_fourcc(mode.pixelformat)
            fcntl.ioctl(fd, VIDIOC_S_FMT, fmt)

            fps = mode.fps
            if mode.fps > 0:
                parm = V4L2StreamParm(type=V4L2_BUF_TYPE_VIDEO_CAPTURE)
                try:
                    fcntl.ioctl(fd, VIDIOC_G_PARM, parm)
                    parm.capture.timeperframe.numerator = 1
                    parm.capture.timeperframe.denominator = mode.fps
                    fcntl.ioctl(fd, VIDIOC_S_PARM, parm)
                    if parm.capture.timeperframe.numerator:
                        fps = round(
                            parm.capture.timeperframe.denominator
                            / parm.capture.timeperframe.numerator
                        )
                except OSError:
                    pass

            return VideoMode(
                width=int(fmt.pix.width),
                height=int(fmt.pix.height),
                pixelformat=fourcc_to_str(int(fmt.pix.pixelformat)),
                fps=fps,
            )

    def set_fov(self, fov: int) -> None:
        """Define o campo de visão (65, 78 ou 95) preservando o modo do microfone."""
        with self._open_fd() as fd:
            self.xu_update(fd, SEL_FRAME, lambda b: pack_fov_payload(b, fov))

    def set_mic_pickup(self, deg: int) -> None:
        """Define a captação do microfone (`90` direcional ou `0` omnidirecional) preservando o FOV."""
        with self._open_fd() as fd:
            self.xu_update(fd, SEL_FRAME, lambda b: pack_mic_payload(b, deg))

    def set_horizontal_flip(self, enabled: bool) -> None:
        """Ativa ou desativa o espelhamento horizontal (mirror)."""
        with self._open_fd() as fd:
            self.xu_update(fd, SEL_FLIP, lambda b: pack_bool_payload(b, enabled))

    def set_hdr(self, enabled: bool) -> None:
        """Ativa ou desativa o HDR (nota: o firmware devolve sempre 1 na leitura)."""
        with self._open_fd() as fd:
            self.xu_update(fd, SEL_HDR, lambda b: pack_bool_payload(b, enabled))

    def set_v4l2_control(self, ctrl_id: int, value: int) -> None:
        """Define o valor de um controlo V4L2 padrão via `VIDIOC_S_CTRL`."""
        with self._open_fd() as fd:
            ctrl = V4L2Control(id=ctrl_id, value=value)
            fcntl.ioctl(fd, VIDIOC_S_CTRL, ctrl)

    def apply_quick_profile(
        self,
        fov: int,
        mic_pickup: int,
        hdr: bool | None,
        horizontal_flip: bool,
    ) -> None:
        """Aplica em sequência as definições XU 6 de um perfil rápido."""
        with self._open_fd() as fd:
            self.xu_update(
                fd,
                SEL_FRAME,
                lambda b: pack_mic_payload(pack_fov_payload(b, fov), mic_pickup),
            )
            self.xu_update(fd, SEL_FLIP, lambda b: pack_bool_payload(b, horizontal_flip))
            if hdr is not None:
                self.xu_update(fd, SEL_HDR, lambda b: pack_bool_payload(b, hdr))

    def factory_reset(self) -> None:
        """Repõe as definições de fábrica da câmara (força reinício e re-enumeração USB)."""
        with self._open_fd() as fd:
            self.xu_update(fd, SEL_RESTORE, lambda b: pack_restore_payload(len(b)))
        self.connected = False
        self.path = None
