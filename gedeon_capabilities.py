"""Coordinated, offline research layer for Gedeon 2.0's five capabilities.

This module consumes already-available market/news/signal data. It does not fetch
prices, create trade signals, send notifications, or place broker orders.
News is context only and never blocks a technically valid setup.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Iterable, Mapping, Sequence

TIMEFRAMES = ("H4", "H1", "M30", "M15", "M5")
VALID_SIDES = ("BUY", "SELL")
VALID_OUTCOMES = ("TP", "SL", "EXPIRED", "INVALIDATED", "OPEN")


@dataclass(frozen=True)
class Candle:
    time: datetime
    open: float
    high: float
    low: float
    close: float

    def __post_init__(self):
        if self.time.tzinfo is None:
            raise ValueError("candle time must be timezone-aware")
        values = (self.open, self.high, self.low, self.close)
        if not all(isfinite(float(v)) for v in values):
            raise ValueError("OHLC values must be finite")
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close) or self.low > self.high:
            raise ValueError("invalid OHLC candle")


@dataclass(frozen=True)
class EconomicEvent:
    title: str
    currency: str
    impact: str
    at: datetime
    verified: bool = False

    def __post_init__(self):
        if self.at.tzinfo is None:
            raise ValueError("event time must be timezone-aware")


@dataclass(frozen=True)
class SignalRecord:
    signal_id: str
    timeframe: str
    side: str
    observed_at: datetime
    entry: float
    stop_loss: float
    take_profit: float
    regime: str = "UNKNOWN"
    outcome: str = "OPEN"
    user_executed: bool = False

    def __post_init__(self):
        if self.timeframe not in TIMEFRAMES:
            raise ValueError("unsupported timeframe")
        if self.side not in VALID_SIDES:
            raise ValueError("side must be BUY or SELL")
        if self.outcome not in VALID_OUTCOMES:
            raise ValueError("unsupported outcome")
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        if not self.signal_id:
            raise ValueError("signal_id is required")
        if not all(isfinite(float(v)) for v in (self.entry, self.stop_loss, self.take_profit)):
            raise ValueError("signal prices must be finite")


def _ema(values: Sequence[float], period: int) -> float | None:
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = item * alpha + value * (1.0 - alpha)
    return value


# Capability 1 — market intelligence. Each timeframe is reported independently;
# missing history is explicit and never silently replaced by another timeframe.
def market_intelligence(candles_by_timeframe: Mapping[str, Sequence[Candle]]) -> dict:
    frames = {}
    for timeframe in TIMEFRAMES:
        candles = list(candles_by_timeframe.get(timeframe, ()))
        if any(candles[i].time >= candles[i + 1].time for i in range(len(candles) - 1)):
            raise ValueError(f"{timeframe} candles must be strictly chronological")
        closes = [c.close for c in candles]
        ema50, ema200 = _ema(closes, 50), _ema(closes, 200)
        if ema50 is None or ema200 is None:
            trend = "INSUFFICIENT_HISTORY"
        elif closes[-1] > ema50 and ema50 > ema200:
            trend = "BULLISH"
        elif closes[-1] < ema50 and ema50 < ema200:
            trend = "BEARISH"
        else:
            trend = "MIXED"
        frames[timeframe] = {
            "bars": len(candles),
            "last_close": closes[-1] if closes else None,
            "ema50": ema50,
            "ema200": ema200,
            "trend": trend,
        }
    known = [v["trend"] for v in frames.values() if v["trend"] in ("BULLISH", "BEARISH")]
    return {
        "timeframes": frames,
        "bullish_count": known.count("BULLISH"),
        "bearish_count": known.count("BEARISH"),
        "agreement": "INSUFFICIENT_DATA" if not known else ("ALIGNED" if len(set(known)) == 1 else "MIXED"),
        "is_execution_gate": False,
    }


# Capability 2 — economic intelligence. Only verified events are surfaced;
# the output is explicitly contextual and never acts as a trade veto.
def economic_intelligence(events: Iterable[EconomicEvent], now: datetime,
                          before: timedelta = timedelta(minutes=60),
                          after: timedelta = timedelta(hours=2)) -> dict:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    relevant = []
    for event in events:
        if not event.verified or event.impact.upper() != "HIGH":
            continue
        if now - before <= event.at <= now + after:
            relevant.append(event)
    relevant.sort(key=lambda e: e.at)
    return {
        "verified_high_impact_events": [
            {"title": e.title, "currency": e.currency.upper(), "impact": "HIGH",
             "at": e.at.astimezone(timezone.utc).isoformat()}
            for e in relevant
        ],
        "status": "EVENT_CONTEXT" if relevant else "NO_VERIFIED_EVENT",
        "blocks_signal": False,
        "context_only": True,
    }


# Capability 3 — statistical memory. All observed signals count, whether or not
# the user executed them. Outcomes are supplied by the existing signal lifecycle.
def statistical_memory(records: Iterable[SignalRecord], minimum_sample: int = 30) -> dict:
    if minimum_sample < 1:
        raise ValueError("minimum_sample must be positive")
    groups = defaultdict(list)
    all_records = list(records)
    for record in all_records:
        if record.outcome != "OPEN":
            groups[(record.timeframe, record.side, record.regime)].append(record)
    summaries = []
    for (timeframe, side, regime), items in sorted(groups.items()):
        wins = sum(r.outcome == "TP" for r in items)
        losses = sum(r.outcome == "SL" for r in items)
        completed = wins + losses
        summaries.append({
            "timeframe": timeframe, "side": side, "regime": regime,
            "observed": len(items), "wins": wins, "losses": losses,
            "expired": sum(r.outcome == "EXPIRED" for r in items),
            "invalidated": sum(r.outcome == "INVALIDATED" for r in items),
            "win_rate": wins / completed if completed else None,
            "evidence": "MINIMUM_SAMPLE_REACHED" if len(items) >= minimum_sample else "INSUFFICIENT_SAMPLE",
            "executed_by_user": sum(r.user_executed for r in items),
            "not_executed_by_user": sum(not r.user_executed for r in items),
        })
    return {
        "observed_signals": len(all_records),
        "open_signals": sum(r.outcome == "OPEN" for r in all_records),
        "resolved_signals": sum(r.outcome != "OPEN" for r in all_records),
        "groups": summaries,
        "automatic_strategy_changes": False,
    }


# Capability 4 — decision intelligence. It audits an existing scanner decision;
# it does not invent an entry or send/execute an order.
def decision_intelligence(signal_state: str, entry_still_valid: bool,
                          m5_confirmed: bool, quote_fresh: bool,
                          risk_reward: float | None,
                          economic_context: Mapping | None = None) -> dict:
    state = signal_state.upper()
    reasons = []
    if state in ("CANCELLED", "EXPIRED", "INVALIDATED"):
        verdict = state
        reasons.append("La señal ya no está vigente.")
    elif state in ("WAIT", "ESPERAR", "OBSERVATION", "SIN_PREALERTA"):
        verdict = "WAIT"
        reasons.append("No hay una prealerta M15 activa ni una entrada validada.")
    elif not quote_fresh:
        verdict = "WAIT_DATA"
        reasons.append("La cotización no está suficientemente actualizada.")
    elif not entry_still_valid:
        verdict = "CANCELLED"
        reasons.append("El precio ya cruzó el nivel sin la validación requerida; no perseguir la entrada.")
    elif not m5_confirmed:
        verdict = "PREALERT"
        reasons.append("La estructura M5 todavía no ha confirmado la entrada.")
    else:
        verdict = "VALIDATED"
        reasons.append("La entrada conserva su nivel y cuenta con confirmación M5.")
    if risk_reward is not None and (not isfinite(float(risk_reward)) or risk_reward <= 0):
        verdict = "CANCELLED"
        reasons.append("La relación riesgo/beneficio no es válida.")
    if economic_context and economic_context.get("verified_high_impact_events"):
        reasons.append("Hay noticias verificadas de alto impacto cerca; se muestran como contexto, no como veto.")
    return {
        "verdict": verdict,
        "reasons": reasons,
        "automatic_execution": False,
        "news_blocks_signal": False,
    }


# Capability 5 — interactive intelligence. This explanation is generated from
# the actual structured decision evidence, not from invented market claims.
def explain_decision(decision: Mapping, market: Mapping | None = None) -> str:
    verdict = str(decision.get("verdict", "UNKNOWN"))
    reasons = decision.get("reasons") or ["No hay motivos registrados."]
    lines = [f"Decisión de Gedeón: {verdict}."]
    lines.extend(f"- {reason}" for reason in reasons)
    if market:
        agreement = market.get("agreement", "UNKNOWN")
        lines.append(f"- Confluencia multitemporal: {agreement}.")
    lines.append("La explicación no sustituye la validación de cotización ni ejecuta operaciones.")
    return "\n".join(lines)
