"""Comunicação Bluetooth RFCOMM (protocolo Xiaomi/JieLi RCSP) para REDMI Headphones Neo."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
import re
import socket
import subprocess
import threading
import time
from typing import Callable

from shared_utils import write_json_if_changed

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HEADPHONES_STATE_PATH = os.path.join(BASE_DIR, "headphones_state.json")

TARGET_NAME = "REDMI Headphones Neo"
RFCOMM_CHANNEL = 6

# Modos ANC (opcode 0x08 / attr 0x000B)
ANC_MODES: dict[int, str] = {
    0: "Desligado",
    1: "Cancelamento de Ruído",
    2: "Transparência",
}

# Presets de Equalizador observados na captura (attr 0x0007)
EQ_PRESETS: dict[int, str] = {
    0x15: "Som Balanceado",
    0x05: "Melhorar Graves",
    0x06: "Melhorar Agudos",
    0x01: "Melhorar Voz",
    0x0A: "Personalizado",
}

# Perfis rápidos (nome -> (anc_mode, eq_preset))
QUICK_PROFILES: dict[str, tuple[int, int]] = {
    "Foco (ANC + Balanceado)": (1, 0x15),
    "Chamada (Transp. + Voz)": (2, 0x01),
    "Música (Graves)": (0, 0x05),
}

AUDIO_PROFILE_LABELS: dict[str, str] = {
    "a2dp-sink-sbc_xq": "Alta Fidelidade (A2DP SBC-XQ)",
    "a2dp-sink": "Alta Fidelidade (A2DP SBC)",
    "a2dp-sink-aac": "Alta Fidelidade (A2DP AAC)",
    "headset-head-unit-msbc": "Chamada / Microfone (HFP mSBC)",
    "headset-head-unit-cvsd": "Chamada / Microfone (HFP CVSD)",
    "headset-head-unit": "Chamada / Microfone (HSP/HFP)",
}


@dataclass
class HeadphonesState:
    mac: str = ""
    name: str = TARGET_NAME
    battery_pct: int | None = None
    anc_mode: int = 0
    eq_preset: int = 0x15
    dual_connection: bool | None = None


def load_headphones_state() -> HeadphonesState:
    if os.path.exists(HEADPHONES_STATE_PATH):
        try:
            with open(HEADPHONES_STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return HeadphonesState(
                    mac=str(data.get("mac", "")),
                    name=str(data.get("name", TARGET_NAME)),
                    battery_pct=data.get("battery_pct"),
                    anc_mode=int(data.get("anc_mode", 0)),
                    eq_preset=int(data.get("eq_preset", 0x15)),
                    dual_connection=data.get("dual_connection"),
                )
        except (OSError, ValueError, TypeError):
            pass
    return HeadphonesState()


def save_headphones_state(state: HeadphonesState) -> None:
    try:
        write_json_if_changed(HEADPHONES_STATE_PATH, asdict(state))
    except OSError:
        pass


def pick_headphones_mac(devices: list[tuple[str, str]], known_mac: str = "") -> str | None:
    """Escolhe os auscultadores numa lista de (MAC, nome) de dispositivos Bluetooth ligados.

    Prefere o MAC já conhecido; senão exige o nome exato, para não apanhar outro
    dispositivo "Redmi" (por exemplo um telemóvel) que esteja ligado ao PC.
    """
    known = known_mac.strip().upper()
    if known and any(mac == known for mac, _ in devices):
        return known
    for mac, name in devices:
        if name.strip().lower() == TARGET_NAME.lower():
            return mac
    return None


_SYS_BUS_LOCK = threading.Lock()
_SYS_BUS: object | None = None


def _load_gio() -> tuple[object, object] | None:
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        return Gio, GLib
    except Exception:
        return None


def _get_system_bus() -> tuple[object, object, object] | None:
    """Devolve (bus, Gio, GLib) reutilizando a ligação ao D-Bus de sistema; None se indisponível."""
    global _SYS_BUS
    loaded = _load_gio()
    if loaded is None:
        return None
    Gio, GLib = loaded
    with _SYS_BUS_LOCK:
        if _SYS_BUS is None or _SYS_BUS.is_closed():
            try:
                _SYS_BUS = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            except Exception:
                _SYS_BUS = None
                return None
        return _SYS_BUS, Gio, GLib


def _bluez_managed_objects() -> dict | None:
    """Lê a árvore de objetos do BlueZ via D-Bus (sem lançar subprocessos); None se indisponível."""
    ctx = _get_system_bus()
    if ctx is None:
        return None
    bus, Gio, GLib = ctx
    try:
        res = bus.call_sync(
            "org.bluez",
            "/",
            "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects",
            None,
            GLib.VariantType("(a{oa{sa{sv}}})"),
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        unpacked = res.unpack()[0]
        return unpacked if isinstance(unpacked, dict) else None
    except Exception:
        return None


def _extract_battery_pct(ifaces: dict) -> int | None:
    bat = ifaces.get("org.bluez.Battery1")
    if not isinstance(bat, dict):
        return None
    pct = bat.get("Percentage")
    if isinstance(pct, int) and not isinstance(pct, bool):
        return max(0, min(100, pct))
    return None


def parse_bluez_managed_objects(
    objects: dict, known_mac: str = ""
) -> tuple[str | None, int | None]:
    """Extrai (mac_ligado, bateria_%) dos objetos geridos pelo org.bluez."""
    connected: list[tuple[str, str]] = []
    batteries: dict[str, int] = {}
    for ifaces in objects.values():
        if not isinstance(ifaces, dict):
            continue
        dev = ifaces.get("org.bluez.Device1")
        if not isinstance(dev, dict):
            continue
        addr = str(dev.get("Address") or "").strip().upper()
        if not addr:
            continue
        pct = _extract_battery_pct(ifaces)
        if pct is not None:
            batteries[addr] = pct
        if bool(dev.get("Connected")):
            label = str(dev.get("Alias") or dev.get("Name") or "").strip()
            connected.append((addr, label))
    mac = pick_headphones_mac(connected, known_mac)
    if not mac:
        return None, None
    return mac, batteries.get(mac)


def parse_bluez_battery_for_mac(objects: dict, mac: str) -> int | None:
    """Extrai a % de bateria (org.bluez.Battery1) para um MAC específico."""
    target = mac.strip().upper()
    if not target:
        return None
    for ifaces in objects.values():
        if not isinstance(ifaces, dict):
            continue
        dev = ifaces.get("org.bluez.Device1")
        if not isinstance(dev, dict):
            continue
        if str(dev.get("Address") or "").strip().upper() == target:
            return _extract_battery_pct(ifaces)
    return None


def _is_relevant_bluez_signal(signal_name: str, params_tuple: tuple) -> bool:
    """Filtra sinais do BlueZ para ignorar ruído (RSSI, anúncios BLE, etc.)."""
    if signal_name == "PropertiesChanged" and len(params_tuple) >= 3:
        iface, changed, invalidated = params_tuple[0], params_tuple[1], params_tuple[2]
        keys = set(changed.keys() if isinstance(changed, dict) else ()) | set(invalidated or ())
        if iface == "org.bluez.Device1":
            return bool(keys & {"Connected", "Alias", "Name"})
        if iface == "org.bluez.Battery1":
            return "Percentage" in keys
        return False
    if signal_name in ("InterfacesAdded", "InterfacesRemoved") and len(params_tuple) >= 2:
        ifaces = params_tuple[1]
        names = set(ifaces.keys() if isinstance(ifaces, dict) else (ifaces or ()))
        return bool(names & {"org.bluez.Device1", "org.bluez.Battery1"})
    if signal_name == "NameOwnerChanged" and len(params_tuple) >= 1:
        return params_tuple[0] == "org.bluez"
    return False


def subscribe_bluez_changes(callback: Callable[[], None]) -> Callable[[], None] | None:
    """Subscreve alterações de ligação e bateria no org.bluez via D-Bus.

    Devolve uma função `unsubscribe()`, ou None se o D-Bus/PyGObject não estiver disponível.
    """
    ctx = _get_system_bus()
    if ctx is None:
        return None
    bus, Gio, _GLib = ctx

    def _on_signal(
        _conn: object, _sender: str, _path: str, _iface: str, sig: str, params: object
    ) -> None:
        try:
            unpacked = params.unpack()
        except Exception:
            return
        if _is_relevant_bluez_signal(sig, unpacked):
            callback()

    sub_ids: list[int] = []
    try:
        sub_ids.append(
            bus.signal_subscribe(
                "org.bluez",
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                _on_signal,
            )
        )
        for sig_name in ("InterfacesAdded", "InterfacesRemoved"):
            sub_ids.append(
                bus.signal_subscribe(
                    "org.bluez",
                    "org.freedesktop.DBus.ObjectManager",
                    sig_name,
                    None,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    _on_signal,
                )
            )
        sub_ids.append(
            bus.signal_subscribe(
                "org.freedesktop.DBus",
                "org.freedesktop.DBus",
                "NameOwnerChanged",
                "/org/freedesktop/DBus",
                "org.bluez",
                Gio.DBusSignalFlags.NONE,
                _on_signal,
            )
        )
    except Exception:
        for sid in sub_ids:
            try:
                bus.signal_unsubscribe(sid)
            except Exception:
                pass
        return None

    def _unsubscribe() -> None:
        for sid in sub_ids:
            try:
                bus.signal_unsubscribe(sid)
            except Exception:
                pass
        sub_ids.clear()

    return _unsubscribe


def _find_connected_redmi_mac_cli(known_mac: str = "") -> str | None:
    """Fallback via bluetoothctl caso PyGObject / D-Bus não esteja disponível."""
    try:
        out = subprocess.check_output(
            ["bluetoothctl", "devices", "Connected"],
            text=True,
            timeout=3.0,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    devices: list[tuple[str, str]] = []
    for line in out.splitlines():
        # Formato: Device AA:BB:CC:DD:EE:FF REDMI Headphones Neo
        m = re.match(r"^Device\s+([0-9A-Fa-f:]{17})\s+(.+)$", line.strip())
        if m:
            devices.append((m.group(1).upper(), m.group(2)))
    return pick_headphones_mac(devices, known_mac)


def find_connected_redmi_mac(known_mac: str = "") -> str | None:
    """Procura o endereço MAC dos REDMI Headphones Neo ligados (D-Bus org.bluez, fallback bluetoothctl)."""
    objs = _bluez_managed_objects()
    if objs is not None:
        return parse_bluez_managed_objects(objs, known_mac)[0]
    return _find_connected_redmi_mac_cli(known_mac)


def _read_bluez_battery_cli(mac: str) -> int | None:
    """Fallback via bluetoothctl info caso PyGObject / D-Bus não esteja disponível."""
    try:
        out = subprocess.check_output(
            ["bluetoothctl", "info", mac],
            text=True,
            timeout=3.0,
            stderr=subprocess.DEVNULL,
        )
        m = re.search(r"Battery Percentage:\s+0x[0-9a-fA-F]+\s+\((\d+)\)", out)
        if m:
            return max(0, min(100, int(m.group(1))))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def read_bluez_battery(mac: str) -> int | None:
    """Lê a percentagem de bateria diretamente do BlueZ (D-Bus org.bluez, fallback bluetoothctl)."""
    if not mac:
        return None
    objs = _bluez_managed_objects()
    if objs is not None:
        return parse_bluez_battery_for_mac(objs, mac)
    return _read_bluez_battery_cli(mac)


class RedmiHeadphonesDevice:
    """Cliente RFCOMM para os REDMI Headphones Neo."""

    def __init__(self) -> None:
        self.mac: str | None = None
        self.connected: bool = False
        self.rfcomm_busy: bool = False
        self._seq: int = 1

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq = (self._seq % 254) + 1
        return seq

    @staticmethod
    def _build_frame(flag: int, opcode: int, payload: bytes) -> bytes:
        length = len(payload)
        return (
            b"\xfe\xdc\xba"
            + bytes([flag, opcode, (length >> 8) & 0xFF, length & 0xFF])
            + payload
            + b"\xef"
        )

    @staticmethod
    def _parse_frames(raw: bytes) -> list[tuple[int, int, bytes]]:
        """Extrai frames FE DC BA <flag> <opcode> <len:2> <payload> EF."""
        frames: list[tuple[int, int, bytes]] = []
        i = 0
        n = len(raw)
        while i + 8 <= n:
            idx = raw.find(b"\xfe\xdc\xba", i)
            if idx < 0 or idx + 8 > n:
                break
            flag = raw[idx + 3]
            opcode = raw[idx + 4]
            plen = (raw[idx + 5] << 8) | raw[idx + 6]
            end = idx + 7 + plen
            if end < n and raw[end] == 0xEF:
                frames.append((flag, opcode, raw[idx + 7 : end]))
                i = end + 1
            else:
                i = idx + 3
        return frames

    def _rfcomm_exchange_batch(
        self, commands: list[tuple[int, bytes]], timeout: float = 2.5
    ) -> list[bytes | None]:
        """Abre uma única ligação RFCOMM ao canal 6 e executa uma lista de comandos."""
        results: list[bytes | None] = [None] * len(commands)
        mac = find_connected_redmi_mac(self.mac or "")
        if not mac:
            self.mac = None
            self.connected = False
            self.rfcomm_busy = False
            return results

        self.mac = mac
        self.connected = True

        for attempt in range(2):
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            sock.settimeout(timeout)
            try:
                sock.connect((mac, RFCOMM_CHANNEL))
                self.rfcomm_busy = False
                buf = bytearray()
                for idx, (opcode, body) in enumerate(commands):
                    seq = self._next_seq()
                    frame = self._build_frame(0xC4, opcode, bytes([seq]) + body)
                    sock.sendall(frame)
                    matched: bytes | None = None
                    for _ in range(4):
                        chunk = sock.recv(1024)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        for flag, rx_op, payload in self._parse_frames(bytes(buf)):
                            if flag == 0x04 and rx_op == opcode and len(payload) >= 2 and payload[1] == seq:
                                matched = payload
                                break
                        if matched is not None:
                            break
                    results[idx] = matched
                return results
            except ConnectionRefusedError:
                if attempt == 0:
                    time.sleep(0.2)
                    continue
                self.rfcomm_busy = True
                return results
            except (OSError, socket.timeout):
                return results
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
        return results

    def _rfcomm_exchange(self, opcode: int, body: bytes, timeout: float = 2.5) -> bytes | None:
        """Abre uma ligação RFCOMM curta ao canal 6, envia o comando e devolve a resposta."""
        return self._rfcomm_exchange_batch([(opcode, body)], timeout=timeout)[0]

    @staticmethod
    def _parse_device_info_payload(payload: bytes | None) -> tuple[str | None, int | None]:
        name: str | None = None
        bat: int | None = None
        if payload and len(payload) >= 3 and payload[0] == 0x00:
            # TLVs após [status=0, seq]: [len_com_tipo, tipo, dados...]
            pos = 2
            while pos + 2 <= len(payload):
                tlen = payload[pos]
                if tlen < 1 or pos + 1 + tlen > len(payload):
                    break
                ttype = payload[pos + 1]
                tdata = payload[pos + 2 : pos + 1 + tlen]
                if ttype == 0x00:
                    name = tdata.decode("utf-8", errors="replace").strip("\x00")
                elif ttype == 0x02 and len(tdata) >= 1:
                    bat = int(tdata[0])
                elif ttype == 0x07 and len(tdata) >= 2 and bat is None:
                    bat = int(tdata[1])
                pos += 1 + tlen
        return name, bat

    @staticmethod
    def _parse_attr_payload(payload: bytes | None) -> bytes | None:
        if not payload or len(payload) < 5 or payload[0] != 0x00:
            return None
        tlen = payload[2]
        if tlen < 2 or 3 + tlen > len(payload):
            return None
        return payload[5 : 3 + tlen]

    def get_device_info(self) -> tuple[str | None, int | None]:
        """Lê o nome e a percentagem de bateria via opcode 0x02 (com fallback BlueZ)."""
        payload = self._rfcomm_exchange(0x02, b"\xff\xff\xff\xff")
        name, bat = self._parse_device_info_payload(payload)
        if bat is None and self.mac:
            bat = read_bluez_battery(self.mac)
        return name, bat

    def sync_all(self) -> dict[str, object]:
        """Lê info/bateria, ANC, EQ e ligação dupla numa única ligação RFCOMM."""
        res = self._rfcomm_exchange_batch(
            [
                (0x02, b"\xff\xff\xff\xff"),
                (0xF3, b"\x00\x0b"),
                (0xF3, b"\x00\x07"),
                (0xF3, b"\x00\x04"),
            ]
        )
        name, bat = self._parse_device_info_payload(res[0])
        if bat is None and self.mac:
            bat = read_bluez_battery(self.mac)
        anc_val = self._parse_attr_payload(res[1])
        eq_val = self._parse_attr_payload(res[2])
        dual_val = self._parse_attr_payload(res[3])
        return {
            "name": name,
            "battery": bat,
            "anc_mode": int(anc_val[0]) if anc_val else None,
            "eq_preset": int(eq_val[0]) if eq_val else None,
            "dual_connection": bool(dual_val[0]) if dual_val else None,
        }

    def _get_attr(self, attr_id: int) -> bytes | None:
        payload = self._rfcomm_exchange(0xF3, bytes([(attr_id >> 8) & 0xFF, attr_id & 0xFF]))
        return self._parse_attr_payload(payload)

    def get_anc_mode(self) -> int | None:
        val = self._get_attr(0x000B)
        if val and len(val) >= 1:
            return int(val[0])
        return None

    def set_anc_mode(self, mode: int) -> bool:
        if mode not in ANC_MODES:
            return False
        payload = self._rfcomm_exchange(0x08, bytes([0x02, 0x04, mode]))
        return bool(payload and payload[0] == 0x00)

    def get_eq_preset(self) -> int | None:
        val = self._get_attr(0x0007)
        if val and len(val) >= 1:
            return int(val[0])
        return None

    def set_eq_preset(self, preset: int) -> bool:
        payload = self._rfcomm_exchange(0xF2, bytes([0x03, 0x00, 0x07, preset & 0xFF]))
        return bool(payload and payload[0] == 0x00)

    def get_dual_connection(self) -> bool | None:
        val = self._get_attr(0x0004)
        if val and len(val) >= 1:
            return bool(val[0])
        return None

    def set_dual_connection(self, enabled: bool) -> bool:
        payload = self._rfcomm_exchange(0xF2, bytes([0x03, 0x00, 0x04, 1 if enabled else 0]))
        return bool(payload and payload[0] == 0x00)

    def apply_anc_and_eq(self, anc_mode: int, eq_preset: int) -> tuple[bool, bool]:
        """Aplica ANC e EQ numa única ligação RFCOMM para evitar conflito de reconexão."""
        if anc_mode not in ANC_MODES:
            return False, self.set_eq_preset(eq_preset)
        res = self._rfcomm_exchange_batch(
            [
                (0x08, bytes([0x02, 0x04, anc_mode])),
                (0xF2, bytes([0x03, 0x00, 0x07, eq_preset & 0xFF])),
            ]
        )
        ok_anc = bool(res[0] and res[0][0] == 0x00)
        ok_eq = bool(res[1] and res[1][0] == 0x00)
        return ok_anc, ok_eq


def _bluez_card_name(mac: str) -> str:
    return f"bluez_card.{mac.replace(':', '_').upper()}"


def parse_audio_profiles_json(raw: str, card: str) -> tuple[str | None, list[tuple[str, str]]] | None:
    """Extrai (perfil_ativo, perfis) da saída de `pactl -f json list cards`; None se não for JSON."""
    try:
        cards = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(cards, list):
        return None
    for entry in cards:
        if not isinstance(entry, dict) or entry.get("name") != card:
            continue
        raw_profiles = entry.get("profiles")
        profiles = [
            (pid, AUDIO_PROFILE_LABELS.get(pid, pid))
            for pid in (raw_profiles if isinstance(raw_profiles, dict) else {})
            if pid != "off"
        ]
        active = entry.get("active_profile")
        return (active if isinstance(active, str) else None), profiles
    return None, []


def parse_audio_profiles_text(out: str, card: str) -> tuple[str | None, list[tuple[str, str]]]:
    """Extrai (perfil_ativo, perfis) da saída em texto de `pactl list cards` (pactl antigo)."""
    blocks = out.split("Card #") if "Card #" in out else out.split("Placa #")
    target_block = ""
    for blk in blocks:
        if card in blk:
            target_block = blk
            break
    if not target_block:
        return None, []

    active: str | None = None
    profiles: list[tuple[str, str]] = []
    in_profiles = False
    for raw_line in target_block.splitlines():
        line = raw_line.strip()
        m_act = re.match(r"^(?:Active Profile|Perfil Activo|Perfil Ativo):\s*(\S+)", line)
        if m_act:
            active = m_act.group(1)
            in_profiles = False
            continue
        if re.match(r"^(?:Profiles|Perfis):", line):
            in_profiles = True
            continue
        if re.match(r"^(?:Ports|Portas):", line):
            in_profiles = False
            continue
        if in_profiles:
            m_prof = re.match(r"^([a-zA-Z0-9_.-]+):\s+(.+)$", line)
            if m_prof:
                pid = m_prof.group(1)
                if pid == "off":
                    continue
                label = AUDIO_PROFILE_LABELS.get(pid, pid)
                profiles.append((pid, label))
    return active, profiles


def _run_pactl(args: list[str]) -> str | None:
    try:
        return subprocess.check_output(
            ["pactl", *args],
            text=True,
            timeout=3.0,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None


def get_audio_profiles(mac: str) -> tuple[str | None, list[tuple[str, str]]]:
    """Devolve (perfil_ativo, [(id_perfil, nome_legivel), ...]) via pactl."""
    if not mac:
        return None, []
    card = _bluez_card_name(mac)
    # JSON não depende do idioma do sistema; o texto fica como recurso para versões antigas do pactl.
    raw = _run_pactl(["-f", "json", "list", "cards"])
    if raw is not None:
        parsed = parse_audio_profiles_json(raw, card)
        if parsed is not None:
            return parsed
    out = _run_pactl(["list", "cards"])
    return parse_audio_profiles_text(out, card) if out is not None else (None, [])


def set_audio_profile(mac: str, profile_id: str) -> bool:
    """Altera o perfil PipeWire/PulseAudio (A2DP / HFP) dos auscultadores."""
    if not mac or not profile_id:
        return False
    try:
        subprocess.check_call(
            ["pactl", "set-card-profile", _bluez_card_name(mac), profile_id],
            timeout=3.0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False
