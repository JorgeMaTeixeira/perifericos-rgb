"""Registo leve de histórico de bateria e estimativa de autonomia."""

from __future__ import annotations

import copy
import json
import os
import time

from shared_utils import write_json_if_changed

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_PATH = os.path.join(BASE_DIR, "battery_history.json")

MAX_SAMPLES = 200
MIN_SAMPLE_INTERVAL_SEC = 1800  # 30 minutos (registo periódico)
MIN_CHANGE_INTERVAL_SEC = 300   # 5 minutos mínimos entre registos de variação


_HISTORY_CACHE: tuple[str, int, int, dict] | None = None


def _load_history() -> dict:
    global _HISTORY_CACHE
    abs_path = os.path.abspath(HISTORY_PATH)
    try:
        st = os.stat(abs_path)
    except FileNotFoundError:
        return {}
    except OSError:
        st = None

    if (
        st is not None
        and _HISTORY_CACHE is not None
        and _HISTORY_CACHE[0] == abs_path
        and _HISTORY_CACHE[1] == st.st_mtime_ns
        and _HISTORY_CACHE[2] == st.st_size
    ):
        return copy.deepcopy(_HISTORY_CACHE[3])

    try:
        with open(abs_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if st is not None:
                _HISTORY_CACHE = (abs_path, st.st_mtime_ns, st.st_size, copy.deepcopy(data))
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_history(data: dict) -> None:
    global _HISTORY_CACHE
    try:
        write_json_if_changed(HISTORY_PATH, data)
        abs_path = os.path.abspath(HISTORY_PATH)
        st = os.stat(abs_path)
        _HISTORY_CACHE = (abs_path, st.st_mtime_ns, st.st_size, copy.deepcopy(data))
    except OSError:
        pass


def record_battery(device_key: str, pct: int, is_charging: bool) -> bool:
    """Regista uma leitura de bateria e atualiza a marca de última carga.

    Devolve True apenas quando o histórico em disco foi efetivamente alterado.
    """
    now = time.time()
    pct_int = int(pct)
    data = _load_history()
    entry = data.get(device_key)
    is_new_entry = not isinstance(entry, dict)
    if is_new_entry:
        entry = {"samples": []}

    prev_pct = entry.get("last_pct")
    samples = entry.get("samples")
    if not isinstance(samples, list):
        samples = []

    # Deteta carga completa ou aumento significativo de carga
    charged_updated = False
    prev_charged = entry.get("last_charged_ts")
    if isinstance(prev_pct, int) and pct_int >= prev_pct + 10:
        entry["last_charged_ts"] = now
        charged_updated = True
    elif is_charging and pct_int >= 95:
        if (
            not isinstance(prev_charged, (int, float))
            or (now - float(prev_charged)) >= MIN_CHANGE_INTERVAL_SEC
        ):
            entry["last_charged_ts"] = now
            charged_updated = True
    elif pct_int == 100 and "last_charged_ts" not in entry:
        entry["last_charged_ts"] = now
        charged_updated = True

    should_append = False
    if not samples:
        should_append = True
    else:
        last_s = samples[-1]
        dt = now - float(last_s.get("ts", 0))
        dp = abs(pct_int - int(last_s.get("pct", pct_int)))
        if (
            bool(last_s.get("charging")) != is_charging
            or dt >= MIN_SAMPLE_INTERVAL_SEC
            or (dp >= 2 and dt >= MIN_CHANGE_INTERVAL_SEC)
        ):
            should_append = True

    if not (is_new_entry or should_append or charged_updated or prev_pct != pct_int):
        return False

    if should_append:
        samples.append({"ts": round(now, 1), "pct": pct_int, "charging": bool(is_charging)})
        if len(samples) > MAX_SAMPLES:
            samples = samples[-MAX_SAMPLES:]

    entry["last_pct"] = pct_int
    entry["last_seen_ts"] = round(now, 1)
    entry["samples"] = samples
    data[device_key] = entry
    _save_history(data)
    return True


def _format_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 90:
        return "agora mesmo"
    mins = secs // 60
    if mins < 60:
        return f"há {mins} min"
    hours = mins // 60
    if hours < 24:
        rem_m = mins % 60
        return f"há {hours}h {rem_m}m" if rem_m >= 5 else f"há {hours}h"
    days = hours // 24
    rem_h = hours % 24
    return f"há {days}d {rem_h}h" if rem_h > 0 else f"há {days}d"


def _estimate_remaining_hours(samples: list[dict], current_pct: int) -> float | None:
    """Estima horas restantes com base na descarga desde a última carga."""
    # Percorre de trás para a frente enquanto não houver recarga
    drain_pts: list[tuple[float, int]] = []
    for s in reversed(samples):
        if s.get("charging"):
            break
        ts = float(s.get("ts", 0))
        pct = int(s.get("pct", 0))
        if drain_pts and pct < drain_pts[-1][1] - 5:
            # Salto ascendente no passado -> houve carga antes disto
            break
        drain_pts.append((ts, pct))

    if len(drain_pts) < 2:
        return None
    newest_ts, newest_pct = drain_pts[0]
    oldest_ts, oldest_pct = drain_pts[-1]
    dt_hours = (newest_ts - oldest_ts) / 3600.0
    dp = oldest_pct - newest_pct
    if dt_hours < 2.0 or dp < 3:
        return None
    rate_per_hour = dp / dt_hours
    if rate_per_hour <= 0:
        return None
    return current_pct / rate_per_hour


def get_device_history(device_key: str) -> dict:
    """Devolve o dicionário de histórico de um dispositivo."""
    data = _load_history()
    entry = data.get(device_key)
    if isinstance(entry, dict):
        return entry
    return {"samples": []}


def clear_device_history(device_key: str) -> None:
    """Limpa as amostras registadas de um dispositivo."""
    data = _load_history()
    if device_key in data:
        del data[device_key]
        _save_history(data)


def format_battery_summary(
    device_key: str, current_pct: int | None, is_charging: bool
) -> str:
    """Devolve um resumo curto em português para mostrar no cartão de bateria."""
    data = _load_history()
    entry = data.get(device_key)
    if not isinstance(entry, dict):
        return ""

    parts: list[str] = []
    last_charged = entry.get("last_charged_ts")
    if isinstance(last_charged, (int, float)) and last_charged > 0:
        age = time.time() - float(last_charged)
        parts.append(f"Última carga {_format_duration(age)}")

    if not is_charging and current_pct is not None and current_pct > 0:
        samples = entry.get("samples", [])
        if isinstance(samples, list):
            est_h = _estimate_remaining_hours(samples, current_pct)
            if est_h is not None:
                if est_h >= 48:
                    parts.append(f"~{est_h / 24:.1f} dias restantes")
                elif est_h >= 1:
                    parts.append(f"~{round(est_h)}h restantes")

    return " · ".join(parts)
