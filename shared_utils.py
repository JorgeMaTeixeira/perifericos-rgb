"""Utilitários partilhados: bloqueio HID entre processos, escrita atómica JSON e deteção de input."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import glob
import json
import os
import tempfile
import threading
from typing import Iterator

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

class _DeviceLock:
    """Estado do bloqueio de um dispositivo: RLock entre threads + flock entre processos."""

    def __init__(self) -> None:
        self.local = threading.RLock()
        self.depth = 0
        self.fd: int | None = None


_LOCKS: dict[str, _DeviceLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_file_path(device: str) -> str:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isdir(runtime_dir):
        return os.path.join(runtime_dir, f"perifericos-rgb-hid-{device}.lock")
    return f"/tmp/perifericos-rgb-hid-{device}-{os.getuid()}.lock"


@contextmanager
def hid_lock(device: str) -> Iterator[None]:
    """Serializa acessos ao /dev/hidraw* de um dispositivo entre threads e entre processos.

    Cada dispositivo ("keyboard", "mouse") tem o seu bloqueio, para que um timeout
    do teclado a dormir não atrase as leituras do rato (e vice-versa).
    """
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(device, _DeviceLock())
    with lock.local:
        if lock.depth == 0:
            fd = os.open(_lock_file_path(device), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except Exception:
                os.close(fd)
                raise
            lock.fd = fd
        lock.depth += 1
        try:
            yield
        finally:
            lock.depth -= 1
            if lock.depth == 0 and lock.fd is not None:
                fd_to_close = lock.fd
                lock.fd = None
                try:
                    fcntl.flock(fd_to_close, fcntl.LOCK_UN)
                finally:
                    os.close(fd_to_close)


_JSON_CACHE: dict[str, tuple[int, int, str]] = {}
_JSON_CACHE_LOCK = threading.Lock()


def _write_bytes_atomic(abs_path: str, raw_bytes: bytes) -> os.stat_result:
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
        return os.stat(abs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, data: object, indent: int = 2, ensure_ascii: bool = True) -> None:
    """Escreve JSON de forma atómica (ficheiro temporário no mesmo diretório + os.replace)."""
    abs_path = os.path.abspath(path)
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    st = _write_bytes_atomic(abs_path, payload.encode("utf-8"))
    with _JSON_CACHE_LOCK:
        _JSON_CACHE[abs_path] = (st.st_mtime_ns, st.st_size, payload)


def write_json_if_changed(
    path: str, data: object, indent: int = 2, ensure_ascii: bool = True
) -> bool:
    """Escreve JSON de forma atómica apenas se o conteúdo diferir do que já está em disco.

    Devolve True se gravou o ficheiro, False se a escrita foi suprimida.
    """
    abs_path = os.path.abspath(path)
    payload = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    payload_bytes = payload.encode("utf-8")
    try:
        st = os.stat(abs_path)
    except FileNotFoundError:
        st = None

    if st is not None:
        with _JSON_CACHE_LOCK:
            cached = _JSON_CACHE.get(abs_path)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            if cached[2] == payload:
                return False
        else:
            try:
                with open(abs_path, "r", encoding="utf-8") as f:
                    existing = f.read()
                if existing == payload or json.loads(existing) == data:
                    with _JSON_CACHE_LOCK:
                        _JSON_CACHE[abs_path] = (st.st_mtime_ns, st.st_size, payload)
                    return False
            except (OSError, json.JSONDecodeError):
                pass

    new_st = _write_bytes_atomic(abs_path, payload_bytes)
    with _JSON_CACHE_LOCK:
        _JSON_CACHE[abs_path] = (new_st.st_mtime_ns, new_st.st_size, payload)
    return True


def find_input_events(vid: int, pids: tuple[int, ...], require_rel_xy: bool = False) -> list[str]:
    """Devolve /dev/input/event* legíveis para o VID e PIDs indicados."""
    target_vid = f"{vid:04x}"
    target_pids = {f"{p:04x}" for p in pids}
    paths: list[str] = []
    for sys_path in sorted(glob.glob("/sys/class/input/event*")):
        try:
            with open(os.path.join(sys_path, "device", "id", "vendor"), "r", encoding="utf-8") as f:
                ev_vid = f.read().strip().lower()
            with open(os.path.join(sys_path, "device", "id", "product"), "r", encoding="utf-8") as f:
                ev_pid = f.read().strip().lower()
            if ev_vid != target_vid or ev_pid not in target_pids:
                continue
            if require_rel_xy:
                rel_path = os.path.join(sys_path, "device", "capabilities", "rel")
                with open(rel_path, "r", encoding="utf-8") as f:
                    rel_caps = int(f.read().strip().split()[-1], 16)
                if (rel_caps & 0x3) != 0x3:
                    continue
            ev_path = f"/dev/input/{os.path.basename(sys_path)}"
            if os.access(ev_path, os.R_OK):
                paths.append(ev_path)
        except (OSError, ValueError, IndexError):
            continue
    return paths
