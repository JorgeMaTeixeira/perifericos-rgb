#!/usr/bin/env python3
"""Cálculo solar offline (Maia, Portugal) e serviço silencioso de automação RGB."""

from __future__ import annotations

import json
import logging
import math
import os
import select
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timezone

from battery_logic import is_reading_fresh, saver_should_be_active
from glorious_hid import (
    GloriousMouseDevice,
    find_glorious_mouse_event,
    load_mouse_state,
    save_mouse_state,
)
from shared_utils import atomic_write_json, find_input_events, write_json_if_changed
from via_hid import DONGLE_PRODUCT_ID as KB_DONGLE_PID
from via_hid import PRODUCT_ID as KB_USB_PID
from via_hid import VENDOR_ID as KB_VID
from via_hid import KeychronRGBDevice, RGBState

log = logging.getLogger("keychron-auto")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "automation_config.json")
PROFILES_PATH = os.path.join(BASE_DIR, "profiles.json")
KB_STATE_PATH = os.path.join(BASE_DIR, "keyboard_state.json")
OVERRIDE_PATH = os.path.join(BASE_DIR, "automation_override.json")
SERVICE_NAME = "keychron-rgb-auto.service"
# Com o sinal D-Bus de bloqueio a funcionar, o estado só é reconfirmado por consulta de vez em quando.
LOCK_POLL_SEC = 120.0

# Último estado aceso que o serviço viu no teclado, para o repor tal como estava
# (por exemplo ao desbloquear o ecrã com um override manual ativo).
_kb_last_lit: RGBState | None = None
_kb_last_lit_ts: float = 0.0
# Brilho que o teclado tinha antes de a poupança RGB o limitar durante um override manual.
_kb_pre_saver_bri: int | None = None

# Coordenadas de Maia, Portugal
MAIA_LAT = 41.2357
MAIA_LON = -8.6199

DEFAULT_CONFIG: dict = {
    "enabled": True,
    "mode": "sunset",  # "sunset" ou "fixed"
    "start_time": "18:00",
    "end_time": "07:30",
    "night_profile": "Noite (Âmbar 20%)",
    "turn_off_during_day": True,
    "turn_off_on_lock": True,
    "control_keyboard": True,
    "control_mouse": True,
    "battery_saver_enabled": False,
    "battery_saver_threshold": 20,
    "battery_saver_brightness_pct": 15,
    "low_battery_alert": True,
    "low_battery_threshold": 20,
}


def _solar_event_utc(day: date, lat: float, lon: float, is_sunrise: bool) -> datetime:
    """Calcula nascer ou pôr do sol em UTC usando a aproximação NOAA."""
    n = day.timetuple().tm_yday
    lng_hour = lon / 15.0
    t = n + ((6.0 - lng_hour) / 24.0 if is_sunrise else (18.0 - lng_hour) / 24.0)

    m = (0.9856 * t) - 3.289
    l = m + (1.916 * math.sin(math.radians(m))) + (0.020 * math.sin(math.radians(2 * m))) + 282.634
    l %= 360.0

    ra = math.degrees(math.atan(0.91764 * math.tan(math.radians(l)))) % 360.0
    l_quad = (math.floor(l / 90.0)) * 90.0
    ra_quad = (math.floor(ra / 90.0)) * 90.0
    ra = (ra + (l_quad - ra_quad)) / 15.0

    sin_dec = 0.39782 * math.sin(math.radians(l))
    cos_dec = math.cos(math.asin(sin_dec))

    zenith = 90.833
    cos_h = (math.cos(math.radians(zenith)) - (sin_dec * math.sin(math.radians(lat)))) / (
        cos_dec * math.cos(math.radians(lat))
    )
    cos_h = max(-1.0, min(1.0, cos_h))

    h = 360.0 - math.degrees(math.acos(cos_h)) if is_sunrise else math.degrees(math.acos(cos_h))
    h /= 15.0

    t_local = h + ra - (0.06571 * t) - 6.622
    ut = (t_local - lng_hour) % 24.0
    hours = int(ut)
    minutes = int((ut - hours) * 60)
    seconds = int((((ut - hours) * 60) - minutes) * 60)
    return datetime(day.year, day.month, day.day, hours, minutes, seconds, tzinfo=timezone.utc)


def get_sun_times(day: date | None = None) -> tuple[datetime, datetime]:
    """Devolve (nascer_do_sol, por_do_sol) no fuso horário local do sistema."""
    d = day or datetime.now().date()
    sunrise = _solar_event_utc(d, MAIA_LAT, MAIA_LON, is_sunrise=True).astimezone()
    sunset = _solar_event_utc(d, MAIA_LAT, MAIA_LON, is_sunrise=False).astimezone()
    return sunrise, sunset


_CONFIG_CACHE: tuple[str, int, int, dict] | None = None


def load_config() -> dict:
    global _CONFIG_CACHE
    cfg = dict(DEFAULT_CONFIG)
    abs_path = os.path.abspath(CONFIG_PATH)
    try:
        st = os.stat(abs_path)
    except FileNotFoundError:
        return cfg
    except OSError:
        st = None

    if (
        st is not None
        and _CONFIG_CACHE is not None
        and _CONFIG_CACHE[0] == abs_path
        and _CONFIG_CACHE[1] == st.st_mtime_ns
        and _CONFIG_CACHE[2] == st.st_size
    ):
        return dict(_CONFIG_CACHE[3])

    try:
        with open(abs_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update(data)
            if st is not None:
                _CONFIG_CACHE = (abs_path, st.st_mtime_ns, st.st_size, dict(cfg))
    except (OSError, json.JSONDecodeError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    write_json_if_changed(CONFIG_PATH, cfg, ensure_ascii=False)


def low_battery_alert_settings(cfg: dict | None = None) -> tuple[bool, int]:
    """Devolve (alerta_ativo, limite_%) da configuração, com valores seguros."""
    cfg = cfg if cfg is not None else load_config()
    try:
        threshold = int(cfg.get("low_battery_threshold", 20))
    except (TypeError, ValueError):
        threshold = 20
    return bool(cfg.get("low_battery_alert", True)), max(1, min(95, threshold))


def get_current_phase(cfg: dict, now: datetime | None = None) -> str:
    night, _ = is_night_now(cfg, now=now)
    return "night" if night else "day"


OVERRIDE_DEVICES = ("keyboard", "mouse")
_KB_STATE_KEYS = ("effect", "brightness", "speed", "hue", "saturation")


def _clean_kb_state(state: object) -> dict[str, int] | None:
    """Valida o estado RGB do teclado guardado num override; None se não servir para repor luzes."""
    if not isinstance(state, dict):
        return None
    try:
        clean = {key: max(0, min(255, int(state[key]))) for key in _KB_STATE_KEYS}
    except (KeyError, TypeError, ValueError):
        return None
    return clean if clean["effect"] > 0 else None


def _clean_override_entry(entry: object) -> dict | None:
    if not isinstance(entry, dict) or entry.get("desired") not in ("on", "off"):
        return None
    clean: dict = {"desired": entry["desired"]}
    ts = entry.get("ts")
    clean["ts"] = float(ts) if isinstance(ts, (int, float)) else 0.0
    state = _clean_kb_state(entry.get("state")) if entry["desired"] == "on" else None
    if state:
        clean["state"] = state
    return clean


def load_manual_override() -> dict | None:
    """Lê o override manual: {"phase": ..., "devices": {"keyboard": {...}, "mouse": {...}}}.

    Cada dispositivo tem a sua entrada ({"desired": "on"|"off", "ts": ...} e, no teclado aceso,
    "state" com o que o utilizador escolheu). Um ficheiro do formato antigo, com um único
    "desired", vale para os dois dispositivos.
    """
    try:
        with open(OVERRIDE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("devices")
    if not isinstance(raw, dict):
        raw = {name: {"desired": data.get("desired"), "ts": data.get("ts")} for name in OVERRIDE_DEVICES}
    devices = {}
    for name in OVERRIDE_DEVICES:
        entry = _clean_override_entry(raw.get(name))
        if entry:
            devices[name] = entry
    if not devices:
        return None
    return {"phase": data.get("phase"), "devices": devices}


def set_manual_override(
    desired: str | None,
    cfg: dict | None = None,
    device: str | None = None,
    state: dict | None = None,
) -> None:
    """Regista ou limpa um override manual, válido apenas até à próxima transição dia/noite.

    `device` ("keyboard" ou "mouse") limita o override a esse dispositivo; sem ele, vale para
    os dois. `state` guarda as luzes que o utilizador escolheu no teclado, para o serviço as
    poder repor depois de um bloqueio de ecrã, suspensão ou reinício.
    """
    targets = (device,) if device else OVERRIDE_DEVICES
    current = load_manual_override()
    if desired is None:
        remaining = {} if device is None or current is None else dict(current["devices"])
        remaining.pop(device, None)
        if not remaining:
            try:
                os.remove(OVERRIDE_PATH)
            except FileNotFoundError:
                pass
            return
        if current is not None and remaining == current["devices"]:
            return
        atomic_write_json(
            OVERRIDE_PATH,
            {"phase": current["phase"], "ts": time.time(), "devices": remaining},
            ensure_ascii=False,
        )
        return

    cfg = cfg or load_config()
    phase = get_current_phase(cfg)
    # Um override de outra fase já caducou: não se aproveita nada dele.
    devices = dict(current["devices"]) if current and current.get("phase") == phase else {}
    now = time.time()
    changed = False
    for name in targets:
        entry: dict = {"desired": desired}
        kb_state = _clean_kb_state(state) if (name == "keyboard" and desired == "on") else None
        if kb_state:
            entry["state"] = kb_state
        old = devices.get(name)
        if old is not None and {k: v for k, v in old.items() if k != "ts"} == entry:
            # Já está registado: reescrever só faria o serviço olhar para o ficheiro sem necessidade.
            continue
        entry["ts"] = now
        devices[name] = entry
        changed = True
    if not changed:
        return
    atomic_write_json(
        OVERRIDE_PATH, {"phase": phase, "ts": now, "devices": devices}, ensure_ascii=False
    )


def plan_devices(
    cfg: dict, locked: bool, night: bool, override: dict | None
) -> dict[str, tuple[str, str]]:
    """Decide, por dispositivo controlado, (estado pretendido, origem da decisão).

    A origem é "lock" (ecrã bloqueado), "override" (escolha manual na app) ou "auto"
    (horário dia/noite). Um dispositivo sem nada a impor não aparece no resultado.
    """
    entries = override["devices"] if override else {}
    plan: dict[str, tuple[str, str]] = {}
    for name in OVERRIDE_DEVICES:
        if not cfg.get(f"control_{name}", True):
            continue
        if locked:
            # O override manual mantém-se: ao desbloquear as luzes voltam como estavam.
            plan[name] = ("off", "lock")
        elif name in entries:
            plan[name] = (str(entries[name]["desired"]), "override")
        elif night:
            plan[name] = ("on", "auto")
        elif cfg.get("turn_off_during_day", True):
            plan[name] = ("off", "auto")
    return plan


def _applied_key(desired: str, source: str) -> tuple[str, bool]:
    """Identifica o que foi aplicado: 'on' por override manual não é o mesmo que 'on' do perfil."""
    return desired, (desired == "on" and source == "override")


def load_profile(name: str) -> dict[str, int] | None:
    if not os.path.exists(PROFILES_PATH):
        return None
    try:
        with open(PROFILES_PATH, "r", encoding="utf-8") as f:
            profiles = json.load(f)
        prof = profiles.get(name)
        if isinstance(prof, dict):
            return prof
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _parse_hhmm(hhmm: object, ref: datetime, fallback: str) -> datetime:
    """Converte "HH:MM" numa hora do dia de `ref`; um valor inválido cai para `fallback`."""
    for candidate in (hhmm, fallback):
        try:
            h, m = map(int, str(candidate).strip().split(":"))
            return ref.replace(hour=h, minute=m, second=0, microsecond=0)
        except (ValueError, TypeError):
            continue
    return ref.replace(hour=0, minute=0, second=0, microsecond=0)


def is_night_now(cfg: dict, now: datetime | None = None) -> tuple[bool, str]:
    now = now or datetime.now().astimezone()
    mode = cfg.get("mode", "sunset")
    if mode == "fixed":
        start = _parse_hhmm(cfg.get("start_time"), now, DEFAULT_CONFIG["start_time"])
        end = _parse_hhmm(cfg.get("end_time"), now, DEFAULT_CONFIG["end_time"])
        if start <= end:
            night = start <= now < end
        else:
            night = now >= start or now < end
        return night, f"Horário {start.strftime('%H:%M')}–{end.strftime('%H:%M')}"

    sunrise, sunset = get_sun_times(now.date())
    night = now < sunrise or now >= sunset
    return night, f"Nascer {sunrise.strftime('%H:%M')} · Pôr do sol {sunset.strftime('%H:%M')}"


_SESS_BUS_LOCK = threading.Lock()
_SESS_BUS: object | None = None


def _get_session_bus() -> tuple[object, object, object] | None:
    """Devolve (bus, Gio, GLib) reutilizando a ligação ao D-Bus de sessão; None se indisponível."""
    global _SESS_BUS
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:
        return None
    with _SESS_BUS_LOCK:
        if _SESS_BUS is None or _SESS_BUS.is_closed():
            try:
                _SESS_BUS = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except Exception:
                _SESS_BUS = None
                return None
        return _SESS_BUS, Gio, GLib


def _query_screen_locked_cli() -> bool | None:
    """Fallback via gdbus caso PyGObject não esteja disponível."""
    try:
        res = subprocess.run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.gnome.ScreenSaver",
                "--object-path",
                "/org/gnome/ScreenSaver",
                "--method",
                "org.gnome.ScreenSaver.GetActive",
            ],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    return "true" in res.stdout.lower()


def query_screen_locked() -> bool | None:
    """Pergunta ao GNOME se o ecrã está bloqueado (via Gio D-Bus, com fallback gdbus)."""
    ctx = _get_session_bus()
    if ctx is not None:
        bus, Gio, GLib = ctx
        try:
            res = bus.call_sync(
                "org.gnome.ScreenSaver",
                "/org/gnome/ScreenSaver",
                "org.gnome.ScreenSaver",
                "GetActive",
                None,
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return bool(res.unpack()[0])
        except Exception:
            return None
    return _query_screen_locked_cli()


def is_screen_locked() -> bool:
    return bool(query_screen_locked())


def _send_notification(icon: str, title: str, body: str) -> None:
    try:
        subprocess.Popen(
            ["notify-send", "-u", "normal", "-i", icon, title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def notify_low_battery(device_name: str, pct: int) -> None:
    """Envia uma notificação nativa do sistema para bateria fraca."""
    _send_notification(
        "battery-low",
        f"Bateria fraca — {device_name}",
        f"Bateria a {pct}%. Liga o cabo USB-C para carregar.",
    )


def notify_full_battery(device_name: str) -> None:
    """Envia uma notificação nativa quando a carga chega a 100%."""
    _send_notification(
        "battery-full-charged",
        f"Carga completa — {device_name}",
        "Bateria a 100%. Já podes desligar o cabo USB-C.",
    )


def notify_battery_event(event: str | None, device_name: str, pct: int) -> None:
    """Mostra o aviso correspondente a um evento de BatteryAlerts ("low", "full" ou None)."""
    if event == "low":
        notify_low_battery(device_name, pct)
    elif event == "full":
        notify_full_battery(device_name)


def is_service_active() -> bool:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.stdout.strip() == "active"
    except Exception:
        return False


def set_service_enabled(enabled: bool) -> tuple[bool, str]:
    action = ["enable", "--now"] if enabled else ["disable", "--now"]
    try:
        res = subprocess.run(
            ["systemctl", "--user", *action, SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            return False, res.stderr.strip() or "Erro ao gerir serviço systemd"
        return True, ""
    except Exception as exc:
        return False, str(exc)


def _fresh_kb_battery_pct() -> int | None:
    """Última bateria do teclado lida pela app, ou None se não existir ou já for antiga."""
    try:
        with open(KB_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        pct = data.get("battery_pct")
        ts = data.get("ts")
        if not isinstance(ts, (int, float)):
            # Ficheiro de uma versão anterior: a app reescreve-o a cada leitura.
            ts = os.path.getmtime(KB_STATE_PATH)
    except (OSError, json.JSONDecodeError, TypeError, AttributeError):
        return None
    if isinstance(pct, int) and 0 <= pct <= 100 and is_reading_fresh(ts):
        return pct
    return None


def _battery_saver_wanted(cfg: dict, currently: dict[str, bool]) -> dict[str, bool]:
    """Decide, por dispositivo, se a poupança RGB deve estar ativa com as leituras recentes."""
    enabled = bool(cfg.get("battery_saver_enabled", False))
    try:
        threshold = int(cfg.get("battery_saver_threshold", 20))
    except (TypeError, ValueError):
        threshold = 20
    mouse_st = load_mouse_state()
    mouse_pct = mouse_st.battery_pct if is_reading_fresh(mouse_st.battery_ts) else None
    return {
        "keyboard": saver_should_be_active(
            enabled, _fresh_kb_battery_pct(), threshold, currently["keyboard"]
        ),
        "mouse": saver_should_be_active(enabled, mouse_pct, threshold, currently["mouse"]),
    }


def _apply_keyboard(
    desired: str,
    cfg: dict,
    persist_eeprom: bool = False,
    force_eeprom_sync: bool = False,
    keep_current: bool = False,
    saver: bool = False,
    restore: dict | None = None,
) -> tuple[bool, str]:
    """Aplica 'on' ou 'off' ao teclado. Devolve (sucesso, connection_mode).

    `restore` é a entrada do override manual do teclado; o seu "state" serve para repor as
    luzes escolhidas pelo utilizador quando o teclado está apagado (bloqueio, sleep, reinício).

    Com keep_current (override manual), 'on' só garante que as luzes estão acesas:
    se o teclado já tiver um efeito ativo, não lhe impõe o perfil noturno.
    Com saver (bateria fraca em 2.4G), 'on' limita o brilho ao valor de poupança.
    """
    global _kb_last_lit, _kb_last_lit_ts, _kb_pre_saver_bri
    dev = KeychronRGBDevice()
    try:
        dev.connect()
        state = dev.get_state()
        if state.effect != 0:
            _kb_last_lit = state
            _kb_last_lit_ts = time.time()
        if desired == "off":
            if state.effect != 0 or (persist_eeprom and force_eeprom_sync):
                if persist_eeprom:
                    dev.disable_and_save()
                else:
                    dev.set_effect(0)
            else:
                log.debug("Teclado: já desligado (%s)", dev.connection_mode)
                return True, dev.connection_mode
        else:
            saver_on = saver and dev.connection_mode != "USB-C"
            saver_raw = round(int(cfg.get("battery_saver_brightness_pct", 15)) * 255 / 100)
            if keep_current and state.effect != 0:
                # Mantém o que o utilizador escolheu; a poupança só mexe no brilho.
                target_bri = _override_brightness(state.brightness, saver_on, saver_raw)
                if target_bri != state.brightness:
                    dev.set_brightness(target_bri)
                    log.info(
                        "Teclado: override manual; brilho ajustado pela poupança RGB (%s)",
                        dev.connection_mode,
                    )
                else:
                    log.debug(
                        "Teclado: override manual; mantido o estado atual (%s)",
                        dev.connection_mode,
                    )
                return True, dev.connection_mode
            lit = _override_restore_state(restore) if keep_current else None
            if lit is not None:
                # Apagado por um bloqueio de ecrã ou pelo sleep: volta ao que o utilizador tinha.
                dev.set_effect(lit["effect"])
                dev.set_brightness(_override_brightness(lit["brightness"], saver_on, saver_raw))
                dev.set_speed(lit["speed"])
                dev.set_color(lit["hue"], lit["saturation"])
                log.info(
                    "Teclado: override manual; repostas as luzes como estavam (%s)",
                    dev.connection_mode,
                )
                return True, dev.connection_mode
            prof = load_profile(cfg.get("night_profile", "")) or {
                "effect": 1,
                "brightness": 51,
                "speed": 127,
                "hue": 21,
                "saturation": 255,
            }
            eff = int(prof.get("effect", 1))
            base_bri = int(prof.get("brightness", 51))
            spd = int(prof.get("speed", 127))
            hue = int(prof.get("hue", 21))
            sat = int(prof.get("saturation", 255))

            _kb_pre_saver_bri = None  # fora do override manda o brilho do perfil
            bri = base_bri
            saver_active = False
            if saver_on:
                if saver_raw < bri:
                    bri = saver_raw
                    saver_active = True

            needs_ram_update = (
                state.effect != eff
                or state.brightness != bri
                or state.speed != spd
                or state.hue != hue
                or state.saturation != sat
            )
            if persist_eeprom and force_eeprom_sync and not saver_active:
                dev.apply_and_save_rgb(eff, bri, spd, hue, sat)
            elif needs_ram_update:
                dev.set_effect(eff)
                dev.set_brightness(bri)
                dev.set_speed(spd)
                dev.set_color(hue, sat)
            else:
                log.debug("Teclado: já no estado pretendido (%s)", dev.connection_mode)
                return True, dev.connection_mode

        log.info(
            "Teclado: aplicado '%s'%s (%s)",
            desired,
            " + EEPROM" if (persist_eeprom and force_eeprom_sync) else "",
            dev.connection_mode,
        )
        return True, dev.connection_mode
    except Exception as exc:
        log.debug("Teclado: falha ao aplicar '%s' (%s)", desired, exc)
        return False, str(exc)
    finally:
        dev.close()


def _override_restore_state(restore: dict | None) -> dict[str, int] | None:
    """Luzes a repor num teclado apagado durante um override manual.

    Usa o mais recente de dois registos: o que a app guardou no override e o último estado
    aceso que o serviço leu do teclado (apanha alterações feitas nas teclas do próprio teclado).
    """
    saved = restore.get("state") if isinstance(restore, dict) else None
    saved_ts = float(restore.get("ts", 0.0)) if saved else 0.0
    if _kb_last_lit is not None and (not saved or _kb_last_lit_ts >= saved_ts):
        return {key: int(getattr(_kb_last_lit, key)) for key in _KB_STATE_KEYS}
    return dict(saved) if saved else None


def _override_brightness(current: int, saver_on: bool, saver_raw: int) -> int:
    """Brilho a usar durante um override manual: limitado na poupança, reposto quando ela termina."""
    global _kb_pre_saver_bri
    if saver_on:
        if current > saver_raw:
            _kb_pre_saver_bri = current
            return saver_raw
        return current
    if _kb_pre_saver_bri is not None:
        original, _kb_pre_saver_bri = _kb_pre_saver_bri, None
        return max(current, original)
    return current


def _verify_keyboard_state(desired: str) -> bool | None:
    """Lê o estado atual do teclado (sem escrever) e verifica se corresponde a 'on'/'off'."""
    dev = KeychronRGBDevice()
    try:
        dev.connect()
        state = dev.get_state()
        return (state.effect == 0) if desired == "off" else (state.effect != 0)
    except Exception:
        return None
    finally:
        dev.close()


def _apply_mouse(
    desired: str, cfg: dict | None = None, use_profile: bool = True, saver: bool = False
) -> tuple[bool, str]:
    """Aplica 'on' ou 'off' ao rato. Devolve (sucesso, conn_type).

    Com use_profile=False (override manual), 'on' usa o estado guardado pelo utilizador
    em vez da secção 'mouse' do perfil noturno.
    Com saver (bateria fraca em 2.4G), 'on' limita o brilho ao valor de poupança.
    """
    cfg = cfg or {}
    mdev = GloriousMouseDevice()
    try:
        mdev.connect()
        conn_type = mdev.conn_type
        st = load_mouse_state()
        if desired == "off":
            mdev.set_lighting(0, 0, st.speed, st.color)
            if st.effect > 0:
                st.last_active_effect = st.effect
            st.effect = 0
            save_mouse_state(st)
        else:
            prof = load_profile(cfg.get("night_profile", "")) if use_profile else None
            mprof = prof.get("mouse") if isinstance(prof, dict) else None
            if isinstance(mprof, dict):
                eff = int(mprof.get("effect", st.last_active_effect or 4))
                bri = int(mprof.get("brightness", 50))
                spd = int(mprof.get("speed", st.speed))
                raw_col = mprof.get("color", list(st.color))
                col = (int(raw_col[0]), int(raw_col[1]), int(raw_col[2]))
            else:
                eff = st.effect if st.effect > 0 else (st.last_active_effect or 4)
                bri = st.brightness if st.brightness > 0 else 50
                spd = st.speed
                col = st.color
            applied_bri = bri
            if saver and conn_type == "receiver":
                applied_bri = min(bri, int(cfg.get("battery_saver_brightness_pct", 15)))
            mdev.set_lighting(eff, applied_bri, spd, col)
            st.effect = eff
            if eff > 0:
                st.last_active_effect = eff
            st.brightness = bri
            st.speed = spd
            st.color = col
            save_mouse_state(st)
        log.info("Rato: aplicado '%s' (%s)", desired, conn_type)
        return True, conn_type
    except Exception as exc:
        log.debug("Rato: falha ao aplicar '%s' (%s)", desired, exc)
        return False, str(exc)
    finally:
        mdev.close()


def _apply_desired_state(
    desired: str,
    cfg: dict,
    targets: set[str] | None = None,
    persist_kb_eeprom: bool = False,
    force_kb_eeprom_sync: bool = False,
    manual_override: bool = False,
    saver: dict[str, bool] | None = None,
    kb_restore: dict | None = None,
) -> dict[str, tuple[bool, str]]:
    """Aplica 'on' ou 'off' aos periféricos pedidos e devolve (ok, info) por dispositivo.

    Com manual_override, 'on' respeita o que o utilizador escolheu na app em vez do perfil noturno.
    `saver` indica, por dispositivo, se a poupança RGB por bateria fraca está ativa.
    """
    saver = saver or {}
    wanted = targets if targets is not None else {"keyboard", "mouse"}
    results: dict[str, tuple[bool, str]] = {}

    if "keyboard" in wanted and cfg.get("control_keyboard", True):
        results["keyboard"] = _apply_keyboard(
            desired,
            cfg,
            persist_eeprom=persist_kb_eeprom,
            force_eeprom_sync=force_kb_eeprom_sync,
            keep_current=manual_override,
            saver=saver.get("keyboard", False),
            restore=kb_restore,
        )

    if "mouse" in wanted and cfg.get("control_mouse", True):
        results["mouse"] = _apply_mouse(
            desired, cfg, use_profile=not manual_override, saver=saver.get("mouse", False)
        )

    return results


def _acquire_logind_inhibit(bus: object, Gio: object, GLib: object) -> int | None:
    """Pede um delay inhibitor ao systemd-logind para shutdown e suspensão."""
    try:
        res, fd_list = bus.call_with_unix_fd_list_sync(
            "org.freedesktop.login1",
            "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager",
            "Inhibit",
            GLib.Variant(
                "(ssss)",
                (
                    "shutdown:sleep",
                    "KeychronRGB",
                    "Apagar LEDs dos periféricos antes de desligar ou suspender",
                    "delay",
                ),
            ),
            GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            None,
        )
        if fd_list is None:
            return None
        idx = res.unpack()[0]
        return int(fd_list.steal_fds()[idx])
    except Exception:
        return None


def run_daemon() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        stream=sys.stdout,
        force=True,
    )
    log.info("Serviço de automação iniciado.")

    wake_event = threading.Event()
    state_lock = threading.Lock()
    # Próprio do estado de bloqueio: o state_lock fica preso durante os envios aos dispositivos.
    screen_lock = threading.Lock()
    power_state = {
        "off_pending": False,
        "force_reapply": False,
        "screen_locked": is_screen_locked(),
        "lock_signal": False,  # True quando o sinal D-Bus de bloqueio está subscrito
        "lock_seq": 0,  # incrementado a cada sinal, para não o sobrepor com uma consulta atrasada
    }
    # Por dispositivo: _applied_key do último estado aplicado com sucesso (None = por aplicar).
    last_applied: dict[str, tuple[str, bool] | None] = {"keyboard": None, "mouse": None}
    mouse_activity = {"last_ts": 0.0, "pending_wake_reapply": False}
    kb_activity = {"last_ts": 0.0}
    warned_offline: dict[str, bool] = {"keyboard": False, "mouse": False}

    def _drain_fd(fd: int) -> bool:
        got_data = False
        while True:
            try:
                chunk = os.read(fd, 4096)
                if not chunk:
                    raise OSError("EOF")
                got_data = True
            except BlockingIOError:
                break
        return got_data

    def monitor_mouse_activity() -> None:
        """Deteta movimento/clique no rato 2.4G para repetir um envio feito com ele a dormir.

        O rato repõe sozinho a iluminação quando acorda; só é preciso reenviar se o último
        comando tiver sido enviado sem atividade recente (pode não ter chegado ao rato).
        """
        while True:
            ev_path = find_glorious_mouse_event()
            if not ev_path:
                time.sleep(2.0)
                continue
            fd: int | None = None
            try:
                fd = os.open(ev_path, os.O_RDONLY | os.O_NONBLOCK)
                while True:
                    ready, _, _ = select.select([fd], [], [], 2.0)
                    if not ready:
                        continue
                    if not _drain_fd(fd):
                        continue
                    mouse_activity["last_ts"] = time.monotonic()
                    if mouse_activity["pending_wake_reapply"]:
                        mouse_activity["pending_wake_reapply"] = False
                        time.sleep(0.8)
                        with state_lock:
                            if not power_state["off_pending"]:
                                last_applied["mouse"] = None
                        log.info("Rato: acordou com um envio por confirmar; a reaplicar iluminação.")
                        wake_event.set()
            except OSError:
                time.sleep(2.0)
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def monitor_keyboard_activity() -> None:
        """Deteta teclas no Keychron (2.4G ou USB-C) para aplicar imediatamente ao acordar."""
        while True:
            ev_paths = find_input_events(KB_VID, (KB_USB_PID, KB_DONGLE_PID))
            if not ev_paths:
                time.sleep(2.0)
                continue
            fds: list[int] = []
            try:
                for p in ev_paths:
                    try:
                        fds.append(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
                    except OSError:
                        pass
                if not fds:
                    time.sleep(2.0)
                    continue
                while True:
                    ready, _, _ = select.select(fds, [], [], 2.0)
                    if not ready:
                        continue
                    got_data = False
                    for rfd in ready:
                        if _drain_fd(rfd):
                            got_data = True
                    if not got_data:
                        continue
                    now_m = time.monotonic()
                    idle = now_m - kb_activity["last_ts"]
                    kb_activity["last_ts"] = now_m
                    # Se o teclado estava offline ou esteve inativo >= 10s, acorda o daemon
                    if warned_offline["keyboard"] or idle >= 10.0 or last_applied["keyboard"] is None:
                        time.sleep(0.15)
                        with state_lock:
                            if not power_state["off_pending"] and idle >= 180.0:
                                last_applied["keyboard"] = None
                        wake_event.set()
            except OSError:
                time.sleep(2.0)
            finally:
                for fd in fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def monitor_dbus() -> None:
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except Exception as exc:
            log.warning(
                "PyGObject (python3-gi) indisponível (%s): as luzes não são apagadas antes de "
                "suspender/desligar e o bloqueio de ecrã só é detetado por consulta periódica.",
                exc,
            )
            return

        try:
            sys_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except Exception as exc:
            sys_bus = None
            log.warning(
                "D-Bus de sistema indisponível (%s): as luzes não são apagadas antes de "
                "suspender/desligar.",
                exc,
            )

        sess_ctx = _get_session_bus()
        sess_bus = sess_ctx[0] if sess_ctx is not None else None
        if sess_bus is None:
            log.warning(
                "D-Bus de sessão indisponível: o bloqueio de ecrã só é detetado por "
                "consulta periódica."
            )

        inhibit_fd: int | None = (
            _acquire_logind_inhibit(sys_bus, Gio, GLib) if sys_bus is not None else None
        )

        def on_prepare(
            _conn: object, _sender: str, _path: str, _iface: str, _signal: str, params: object
        ) -> None:
            nonlocal inhibit_fd
            going_down = bool(params.unpack()[0])
            if going_down:
                power_state["off_pending"] = True
                cfg = load_config()
                if cfg.get("enabled", True):
                    with state_lock:
                        results = _apply_desired_state("off", cfg)
                        for dev_name, (ok, _info) in results.items():
                            if ok:
                                last_applied[dev_name] = _applied_key("off", "auto")
                if inhibit_fd is not None:
                    try:
                        os.close(inhibit_fd)
                    except OSError:
                        pass
                    inhibit_fd = None
            else:
                power_state["off_pending"] = False
                power_state["force_reapply"] = True
                if inhibit_fd is None and sys_bus is not None:
                    inhibit_fd = _acquire_logind_inhibit(sys_bus, Gio, GLib)
                wake_event.set()

        def on_screensaver_active(
            _conn: object, _sender: str, _path: str, _iface: str, _signal: str, params: object
        ) -> None:
            with screen_lock:
                power_state["screen_locked"] = bool(params.unpack()[0])
                power_state["lock_seq"] += 1
            wake_event.set()

        if sys_bus is not None:
            for sig_name in ("PrepareForShutdown", "PrepareForSleep"):
                sys_bus.signal_subscribe(
                    "org.freedesktop.login1",
                    "org.freedesktop.login1.Manager",
                    sig_name,
                    "/org/freedesktop/login1",
                    None,
                    Gio.DBusSignalFlags.NONE,
                    on_prepare,
                )

        if sess_bus is not None:
            sess_bus.signal_subscribe(
                "org.gnome.ScreenSaver",
                "org.gnome.ScreenSaver",
                "ActiveChanged",
                "/org/gnome/ScreenSaver",
                None,
                Gio.DBusSignalFlags.NONE,
                on_screensaver_active,
            )
            power_state["lock_signal"] = True

        GLib.MainLoop().run()

    threading.Thread(target=monitor_dbus, daemon=True).start()
    threading.Thread(target=monitor_mouse_activity, daemon=True).start()
    threading.Thread(target=monitor_keyboard_activity, daemon=True).start()

    def _safe_mtime(path: str) -> float:
        try:
            return os.path.getmtime(path) if os.path.exists(path) else 0.0
        except OSError:
            return 0.0

    last_mtimes = (0.0, 0.0, 0.0)
    eeprom_synced_key: tuple[str, str] | None = None
    kb_verify_at: float | None = None
    kb_verify_desired: str | None = None
    mouse_confirm_at: float | None = None
    mouse_confirm_desired: str | None = None
    retry_step = 0
    backoff_schedule = (5.0, 10.0, 20.0, 30.0, 60.0)
    saver_state: dict[str, bool] = {"keyboard": False, "mouse": False}
    last_lock_poll = time.monotonic()

    while True:
        cfg = load_config()
        mtimes = (
            _safe_mtime(CONFIG_PATH),
            _safe_mtime(PROFILES_PATH),
            _safe_mtime(OVERRIDE_PATH),
        )
        files_changed = mtimes != last_mtimes
        # Mudanças só no override não obrigam a reaplicar tudo: cada dispositivo reage à sua
        # própria entrada (ver _applied_key), para um ajuste no teclado não reenviar o rato.
        settings_changed = mtimes[:2] != last_mtimes[:2]
        last_mtimes = mtimes
        if settings_changed or power_state["force_reapply"]:
            last_applied = {"keyboard": None, "mouse": None}
            mouse_activity["pending_wake_reapply"] = False
            kb_verify_at = None
            kb_verify_desired = None
            mouse_confirm_at = None
            mouse_confirm_desired = None
            power_state["force_reapply"] = False
            retry_step = 0
        if files_changed:
            eeprom_synced_key = None

        still_pending = False
        if cfg.get("enabled", True) and not power_state["off_pending"]:
            locked = False
            if cfg.get("turn_off_on_lock", True):
                # O sinal D-Bus mantém o estado atualizado; a consulta (que lança um processo)
                # só serve de recurso sem sinal e de reconfirmação ocasional.
                now_lock = time.monotonic()
                if not power_state["lock_signal"] or now_lock - last_lock_poll >= LOCK_POLL_SEC:
                    last_lock_poll = now_lock
                    with screen_lock:
                        seq_before = power_state["lock_seq"]
                    polled = query_screen_locked()
                    with screen_lock:
                        if polled is not None and power_state["lock_seq"] == seq_before:
                            power_state["screen_locked"] = polled
                with screen_lock:
                    locked = bool(power_state["screen_locked"])
            phase = get_current_phase(cfg)
            night = phase == "night"

            override = load_manual_override()
            if override and override.get("phase") != phase:
                set_manual_override(None)
                override = None

            # Cada dispositivo tem o seu estado pretendido: um override no teclado não toca no rato.
            plan = plan_devices(cfg, locked, night, override)
            keys = {name: _applied_key(*plan[name]) for name in plan}

            for dev_name in ("keyboard", "mouse"):
                if not cfg.get(f"control_{dev_name}", True):
                    last_applied[dev_name] = None
                    if dev_name == "mouse":
                        mouse_activity["pending_wake_reapply"] = False
                        mouse_confirm_at = None
                        mouse_confirm_desired = None
                    elif dev_name == "keyboard":
                        kb_verify_at = None
                        kb_verify_desired = None

            if any(desired == "on" for desired, _source in plan.values()):
                # Bateria passou o limite de poupança (ou recuperou): reaplica o brilho desse dispositivo.
                for dev_name, want in _battery_saver_wanted(cfg, saver_state).items():
                    if want != saver_state[dev_name]:
                        saver_state[dev_name] = want
                        if dev_name in keys and keys[dev_name][0] == "on" and last_applied[dev_name] == keys[dev_name]:
                            last_applied[dev_name] = None
                            log.info(
                                "%s: poupança RGB %s; a reaplicar brilho.",
                                "Teclado" if dev_name == "keyboard" else "Rato",
                                "ativada" if want else "desativada",
                            )

            if plan:
                # Só grava na EEPROM do teclado em transições normais Dia/Noite (nunca em lock/override)
                persist_kb_eeprom = "keyboard" in plan and plan["keyboard"][1] == "auto"
                sync_key = (phase, plan["keyboard"][0]) if "keyboard" in plan else None

                was_kb_verify_reapply = False
                if kb_verify_at is not None and time.monotonic() >= kb_verify_at:
                    verify_target = kb_verify_desired
                    kb_verify_at = None
                    kb_verify_desired = None
                    kb_key = keys.get("keyboard")
                    if kb_key is not None and last_applied["keyboard"] == kb_key and verify_target == kb_key:
                        with state_lock:
                            if not power_state["off_pending"]:
                                ok_state = _verify_keyboard_state(kb_key[0])
                            else:
                                ok_state = None
                        if ok_state is False:
                            log.info(
                                "Teclado: estado revertido após reconexão/indicador 2.4G; "
                                "a reaplicar '%s'.",
                                kb_key[0],
                            )
                            last_applied["keyboard"] = None
                            if persist_kb_eeprom:
                                eeprom_synced_key = None
                            was_kb_verify_reapply = True

                was_mouse_confirm_reapply = False
                if mouse_confirm_at is not None and time.monotonic() >= mouse_confirm_at:
                    confirm_target = mouse_confirm_desired
                    mouse_confirm_at = None
                    mouse_confirm_desired = None
                    mouse_key = keys.get("mouse")
                    if (
                        mouse_key is not None
                        and last_applied["mouse"] == mouse_key
                        and confirm_target == mouse_key
                        and not mouse_activity["pending_wake_reapply"]
                    ):
                        log.info("Rato: confirmação 2.4G; a reaplicar '%s'.", mouse_key[0])
                        last_applied["mouse"] = None
                        was_mouse_confirm_reapply = True

                force_kb_eeprom = persist_kb_eeprom and (eeprom_synced_key != sync_key)

                pending = [name for name in keys if last_applied[name] != keys[name]]
                if pending:
                    with state_lock:
                        if not power_state["off_pending"]:
                            results: dict[str, tuple[bool, str]] = {}
                            for dev_name in pending:
                                dev_desired, dev_source = plan[dev_name]
                                results.update(
                                    _apply_desired_state(
                                        dev_desired,
                                        cfg,
                                        targets={dev_name},
                                        persist_kb_eeprom=persist_kb_eeprom,
                                        force_kb_eeprom_sync=force_kb_eeprom,
                                        manual_override=dev_source == "override",
                                        saver=saver_state,
                                        kb_restore=(override or {}).get("devices", {}).get("keyboard"),
                                    )
                                )
                            for dev_name, (ok, info) in results.items():
                                desired = plan[dev_name][0]
                                if ok:
                                    if warned_offline[dev_name]:
                                        log.info(
                                            "%s: voltou a responder; estado '%s' aplicado.",
                                            "Teclado" if dev_name == "keyboard" else "Rato",
                                            desired,
                                        )
                                        warned_offline[dev_name] = False
                                    last_applied[dev_name] = keys[dev_name]
                                    if dev_name == "keyboard":
                                        if persist_kb_eeprom:
                                            eeprom_synced_key = sync_key
                                        if info != "USB-C" and not was_kb_verify_reapply:
                                            kb_verify_at = time.monotonic() + 4.0
                                            kb_verify_desired = keys[dev_name]
                                        else:
                                            kb_verify_at = None
                                            kb_verify_desired = None
                                    if dev_name == "mouse":
                                        idle_sec = time.monotonic() - mouse_activity["last_ts"]
                                        if (
                                            info == "receiver"
                                            and idle_sec >= 3.0
                                            and not was_mouse_confirm_reapply
                                        ):
                                            mouse_activity["pending_wake_reapply"] = True
                                            mouse_confirm_at = None
                                            mouse_confirm_desired = None
                                            log.info(
                                                "Rato: enviado via 2.4G sem atividade recente; "
                                                "será confirmado ao mexer no rato."
                                            )
                                        else:
                                            mouse_activity["pending_wake_reapply"] = False
                                            if info == "receiver" and not was_mouse_confirm_reapply:
                                                mouse_confirm_at = time.monotonic() + 3.0
                                                mouse_confirm_desired = keys[dev_name]
                                            else:
                                                mouse_confirm_at = None
                                                mouse_confirm_desired = None
                                else:
                                    if not warned_offline[dev_name]:
                                        log.warning(
                                            "%s: falha ao aplicar '%s' (%s)",
                                            "Teclado" if dev_name == "keyboard" else "Rato",
                                            desired,
                                            info,
                                        )
                                        warned_offline[dev_name] = True

                still_pending = any(last_applied[name] != keys[name] for name in keys)

        backoff: float | None = None
        if still_pending:
            backoff = backoff_schedule[min(retry_step, len(backoff_schedule) - 1)]
            wait_sec = backoff
        else:
            retry_step = 0
            wait_sec = 30.0

        if kb_verify_at is not None:
            wait_sec = min(wait_sec, max(0.2, kb_verify_at - time.monotonic()))
        if mouse_confirm_at is not None:
            wait_sec = min(wait_sec, max(0.2, mouse_confirm_at - time.monotonic()))

        woken = wake_event.wait(timeout=wait_sec)
        wake_event.clear()
        if backoff is not None and not woken and wait_sec >= backoff:
            retry_step += 1


if __name__ == "__main__":
    if "--daemon" in sys.argv:
        raise SystemExit(run_daemon())
    sr, ss = get_sun_times()
    print(f"Maia, PT -> Nascer: {sr.strftime('%H:%M')}, Pôr do sol: {ss.strftime('%H:%M')}")
