"""Regras de bateria partilhadas pela app e pelo serviço: avisos, poupança RGB e validade das leituras."""

from __future__ import annotations

import time

# Uma leitura mais antiga do que isto já não diz nada sobre a bateria atual.
READING_MAX_AGE_SEC = 6 * 3600
# Margem (em pontos percentuais) para rearmar avisos e sair da poupança sem oscilar no limite.
HYSTERESIS_PCT = 5


def is_reading_fresh(ts: object, now: float | None = None) -> bool:
    """Indica se uma leitura de bateria com a marca temporal `ts` ainda é recente."""
    if not isinstance(ts, (int, float)) or ts <= 0:
        return False
    age = (now if now is not None else time.time()) - float(ts)
    return age <= READING_MAX_AGE_SEC


def saver_should_be_active(
    enabled: bool, pct: int | None, threshold: int, currently_active: bool
) -> bool:
    """Decide se a poupança RGB deve estar ativa para a bateria `pct`.

    Entra ao chegar ao limite e só sai depois de recuperar HYSTERESIS_PCT acima dele.
    """
    if not enabled or pct is None:
        return False
    return pct <= threshold or (currently_active and pct < threshold + HYSTERESIS_PCT)


class BatteryAlerts:
    """Decide quando avisar de bateria fraca ou de carga completa, uma vez por episódio."""

    def __init__(self) -> None:
        self.low_alerted = False
        self.full_alerted = False

    def update(
        self, pct: int, is_charging: bool, alert_enabled: bool = True, threshold: int = 20
    ) -> str | None:
        """Regista uma leitura e devolve "low", "full" ou None conforme o aviso a mostrar."""
        if is_charging:
            self.low_alerted = False
            if pct == 100 and not self.full_alerted:
                self.full_alerted = True
                return "full"
            if pct < 98:
                self.full_alerted = False
            return None

        self.full_alerted = False
        if pct >= threshold + HYSTERESIS_PCT:
            self.low_alerted = False
        elif alert_enabled and pct <= threshold and not self.low_alerted:
            self.low_alerted = True
            return "low"
        return None
