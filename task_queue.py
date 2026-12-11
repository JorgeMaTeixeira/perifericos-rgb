"""Fila de tarefas em série fora da thread da interface (comandos HID, Bluetooth, pactl)."""

from __future__ import annotations

import queue
import threading
from typing import Callable

from PySide6.QtCore import QObject, Signal


class TaskQueue(QObject):
    """Executa tarefas uma de cada vez numa thread própria, pela ordem de chegada.

    `on_done(resultado, excecao)` corre na thread da interface quando a tarefa termina,
    por isso pode mexer em widgets à vontade.
    """

    _completed = Signal(object, object, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._tasks: queue.Queue = queue.Queue()
        self._completed.connect(self._deliver)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def submit(
        self,
        work: Callable[[], object],
        on_done: Callable[[object, Exception | None], None] | None = None,
    ) -> None:
        self._tasks.put((work, on_done))

    def stop(self, wait: float = 0.0) -> None:
        """Termina a thread depois das tarefas já em fila; `wait` espera por isso até N segundos."""
        self._tasks.put(None)
        if wait > 0:
            self._thread.join(wait)

    def _loop(self) -> None:
        while True:
            task = self._tasks.get()
            if task is None:
                return
            work, on_done = task
            result: object = None
            error: Exception | None = None
            try:
                result = work()
            except Exception as exc:
                error = exc
            try:
                self._completed.emit(on_done, result, error)
            except RuntimeError:
                return  # objeto Qt já destruído (app a fechar)

    def _deliver(self, on_done: object, result: object, error: object) -> None:
        if on_done is not None:
            on_done(result, error)
