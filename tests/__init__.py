"""Testes sem hardware: dispositivos, ficheiros de estado e notificações são substituídos por falsos.

Correr a partir da raiz do projeto:  python3 -m unittest
"""

import os
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Bloqueios e sockets de teste num diretório próprio, para não interferir com a app nem com o serviço.
os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="perifericos-rgb-tests-")
