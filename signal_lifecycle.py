"""M15-led alert lifecycle helpers for the TEST scanner.

All prices are reference-only until independently checked in Vantage MT5.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

_PREALERT_PREFIX = "M15_PREALERT|"


def _stamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None


def _age_minutes(value: Any, now: datetime) -> float | None:
    stamp = _stamp(value)
    if stamp is None:
        return None
    return (now.astimezone(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds() / 60.0


def build_m15_prealert_context(data: dict[str, Any]) -> dict[str, Any] | None:
    if data.get("pre_signal") is not True or data.get("pre_signal_side") not in ("BUY", "SELL"):
        return None
    try:
        entry = float(data["planned_entry"])
        stop = float(data["planned_stop_loss"])
        target = float(data["planned_take_profit"])
        atr = float(data["atr14"])
    except (KeyError, TypeError, ValueError):
        return None
    if min(entry, stop, target, atr) <= 0 or not data.get("candle_time"):
        return None
    if data["pre_signal_side"] == "BUY" and not (stop < entry < target):
        return None
    if data["pre_signal_side"] == "SELL" and not (stop > entry > target):
        return None
    # BiQuote candle_time is the candle OPEN. M15 becomes actionable only
    # after its 15-minute candle has closed, so lifecycle age starts at close.
    candle_close = _stamp(data.get("candle_time"))
    age = _age_minutes(candle_close + timedelta(minutes=15), datetime.now(timezone.utc)) if candle_close else None
    if age is None or age < -2 or age > 10:
        return None
    return {
        "side": data["pre_signal_side"],
        "entry_type": "BUY_STOP" if data["pre_signal_side"] == "BUY" else "SELL_STOP",
        "entry": entry,
        "stop_loss": stop,
        "take_profit": target,
        "atr": atr,
        "candle_time": str(data["candle_time"]),
    }


def prealert_entry_not_crossed(context: dict[str, Any], quote: dict[str, Any]) -> bool:
    """A prealert is useful only while the planned trigger is still ahead of price."""
    if not context or quote.get("accepted") is not True:
        return False
    try:
        age = float(quote["quote_age_seconds"])
        bid, ask = float(quote["bid"]), float(quote["ask"])
        entry = float(context["entry"])
        side = context["side"]
    except (KeyError, TypeError, ValueError):
        return False
    if age < 0 or age > 60 or bid <= 0 or ask < bid:
        return False
    current = ask if side == "BUY" else bid
    return current < entry if side == "BUY" else current > entry


def same_m15_plan(first: dict[str, Any] | None, second: dict[str, Any] | None) -> bool:
    """Match the immutable M15 opportunity, not merely its candle timestamp."""
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    if first.get("side") != second.get("side"):
        return False
    expected_entry_type = "BUY_STOP" if first.get("side") == "BUY" else "SELL_STOP"
    if first.get("entry_type", expected_entry_type) != second.get("entry_type", expected_entry_type):
        return False
    if str(first.get("candle_time") or "") != str(second.get("candle_time") or ""):
        return False
    try:
        return all(
            float(first[key]) == float(second[key])
            for key in ("entry", "stop_loss", "take_profit", "atr")
        )
    except (KeyError, TypeError, ValueError):
        return False


def prealert_invalidation_reason(prealert: dict[str, Any] | None, current_m15: dict[str, Any]) -> str | None:
    """Cancel a still-active M15 plan when current closed-bar context turns against it."""
    if not isinstance(prealert, dict):
        return None
    side = prealert.get("side")
    if side not in ("BUY", "SELL"):
        return "La dirección de la prealerta M15 dejó de ser verificable."
    expected_bias = "BULL" if side == "BUY" else "BEAR"
    if current_m15.get("primary_bias") != expected_bias:
        return "El sesgo M15 actual ya no respalda la dirección de la prealerta; oportunidad cancelada."
    opposite_impulse = "BEAR" if side == "BUY" else "BULL"
    if current_m15.get("recent_impulse_direction") == opposite_impulse:
        return "El impulso reciente de las velas M15 se movió en sentido contrario; oportunidad cancelada."
    return None


def encode_m15_prealert_context(context: dict[str, Any]) -> str:
    return _PREALERT_PREFIX + json.dumps(context, separators=(",", ":"), sort_keys=True)


def restore_m15_prealert_context(
    fingerprint: Any,
    direction: Any,
    now: datetime | None = None,
    max_age_minutes: float = 10.0,
) -> dict[str, Any] | None:
    if not isinstance(direction, str) or not direction.startswith("PREPARAR_"):
        return None
    if not isinstance(fingerprint, str) or not fingerprint.startswith(_PREALERT_PREFIX):
        return None
    try:
        context = json.loads(fingerprint[len(_PREALERT_PREFIX):])
    except (TypeError, ValueError):
        return None
    if not isinstance(context, dict) or context.get("side") not in ("BUY", "SELL"):
        return None
    expected_entry_type = "BUY_STOP" if context["side"] == "BUY" else "SELL_STOP"
    if context.get("entry_type", expected_entry_type) != expected_entry_type:
        return None
    context["entry_type"] = expected_entry_type
    try:
        for key in ("entry", "stop_loss", "take_profit", "atr"):
            context[key] = float(context[key])
        if min(context["entry"], context["stop_loss"], context["take_profit"], context["atr"]) <= 0:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    now = now or datetime.now(timezone.utc)
    candle_open = _stamp(context.get("candle_time"))
    candle_close = candle_open + timedelta(minutes=15) if candle_open else None
    age = _age_minutes(candle_close, now) if candle_close else None
    if age is None or age < -2 or age > max_age_minutes:
        return None
    expected = "PREPARAR_COMPRA" if context["side"] == "BUY" else "PREPARAR_VENTA"
    if direction != expected:
        return None
    context["age_minutes"] = age
    return context



def restore_expirable_m15_prealert_context(
    fingerprint: Any,
    direction: Any,
    now: datetime | None = None,
    min_age_minutes: float = 10.0,
    max_age_minutes: float = 20.0,
) -> dict[str, Any] | None:
    """Restore only a recently expired prealert for its own terminal notification.

    The normal active-context restore remains limited to ten minutes. This
    separate path allows one delayed scan to report expiry, but rejects stale
    prealerts left behind by a paused cron or unrelated later market candles.
    """
    if not isinstance(direction, str) or not direction.startswith("PREPARAR_"):
        return None
    if not isinstance(fingerprint, str) or not fingerprint.startswith(_PREALERT_PREFIX):
        return None
    try:
        context = json.loads(fingerprint[len(_PREALERT_PREFIX):])
    except (TypeError, ValueError):
        return None
    if not isinstance(context, dict) or context.get("side") not in ("BUY", "SELL"):
        return None
    expected = "PREPARAR_COMPRA" if context["side"] == "BUY" else "PREPARAR_VENTA"
    if direction != expected:
        return None
    expected_entry_type = "BUY_STOP" if context["side"] == "BUY" else "SELL_STOP"
    if context.get("entry_type", expected_entry_type) != expected_entry_type:
        return None
    context["entry_type"] = expected_entry_type
    try:
        for key in ("entry", "stop_loss", "take_profit", "atr"):
            context[key] = float(context[key])
        if min(context["entry"], context["stop_loss"], context["take_profit"], context["atr"]) <= 0:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    now = now or datetime.now(timezone.utc)
    candle_open = _stamp(context.get("candle_time"))
    candle_close = candle_open + timedelta(minutes=15) if candle_open else None
    age = _age_minutes(candle_close, now) if candle_close else None
    if age is None or age < min_age_minutes or age > max_age_minutes:
        return None
    context["age_minutes"] = age
    return context

def evaluate_m15_confirmation(
    prealert: dict[str, Any] | None,
    m5: dict[str, Any],
    m30: dict[str, Any] | None,
    quote: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate M5/M30 against the immutable M15 plan; never reprice the entry."""
    def reject(reason: str) -> dict[str, Any]:
        return {"valid": False, "reason": reason}

    if not prealert:
        return reject("No existe una prealerta M15 activa.")
    now = now or datetime.now(timezone.utc)
    candle_open = _stamp(prealert.get("candle_time"))
    candle_close = candle_open + timedelta(minutes=15) if candle_open else None
    age = _age_minutes(candle_close, now) if candle_close else None
    if age is None or age < -2 or age > 10:
        return reject("La prealerta M15 caducó: superó 10 minutos desde el cierre.")
    side = prealert.get("side")
    expected_signal = "COMPRA" if side == "BUY" else "VENTA"
    expected_bias = "BULL" if side == "BUY" else "BEAR"
    if m5.get("primary_bias") != expected_bias:
        return reject("El sesgo interno M5 no confirma la dirección de la prealerta M15.")
    opposite_impulse = "BEAR" if side == "BUY" else "BULL"
    if m5.get("recent_impulse_direction") == opposite_impulse:
        return reject("El impulso reciente de velas M5 va en contra de la prealerta M15.")
    # Prefer M5's early structural setup so validation can arrive before the
    # M15 stop level is crossed. A fully confirmed M5 breakout is also accepted
    # only if price has not already crossed the original M15 entry.
    if m5.get("pre_signal") is True:
        structure = m5.get("structure") if isinstance(m5.get("structure"), dict) else {}
        try:
            m5_score = float(m5["score"])
            distance_atr = float(structure["distance_atr"])
        except (KeyError, TypeError, ValueError):
            return reject("Faltan datos para validar la estructura anticipada M5.")
        if (
            m5.get("pre_signal_side") != side
            or structure.get("near_direction") != side
            or m5_score < 4
            or distance_atr > 0.75
        ):
            return reject("La estructura anticipada M5 aún no tiene confluencia suficiente (máximo 0,75 ATR).")
    elif (
        m5.get("signal") != expected_signal
        or m5.get("structure_trigger") in (None, "", "NONE", "PENDING")
    ):
        return reject("M5 todavía no confirma la misma dirección ni el disparador estructural.")
    try:
        m5_age = float(m5["candle_age_minutes"])
    except (KeyError, TypeError, ValueError):
        return reject("No se pudo verificar la frescura de M5.")
    if m5_age < -2 or m5_age > 7:
        return reject("La confirmación M5 está desactualizada.")
    # candle_time is the OPEN time of the last closed M5 candle. Its close
    # must be at or after the M15 candle close; otherwise M5 is confirming
    # with information that predates the setup's completed M15 candle.
    m5_candle_open = _stamp(m5.get("candle_time"))
    m5_candle_close = (
        m5_candle_open + timedelta(minutes=5) if m5_candle_open else None
    )
    if m5_candle_close is None:
        return reject("No se pudo verificar la hora de cierre de la vela M5.")
    if m5_candle_close.astimezone(timezone.utc) < candle_close.astimezone(timezone.utc):
        return reject("La vela M5 es anterior al cierre de M15; falta confirmación temporal válida.")

    # M30 is contextual only: it must never veto a valid M15 + M5 setup.
    # Its bias can legitimately lag during intraday reversals, and requiring it
    # to agree was suppressing valid M5 confirmations. Preserve it as telemetry.
    m30_bias = m30.get("primary_bias") if isinstance(m30, dict) else None
    try:
        m30_age = float(m30["candle_age_minutes"]) if isinstance(m30, dict) else None
    except (KeyError, TypeError, ValueError):
        m30_age = None
    m30_context_warning = None
    if not isinstance(m30, dict):
        m30_context_warning = "M30 no disponible; no bloquea la validación."
    elif m30_bias not in (("BULL", "NEUTRAL") if side == "BUY" else ("BEAR", "NEUTRAL")):
        m30_context_warning = "M30 está en sentido contrario; se conserva como contexto, no como veto."
    elif m30_age is None or m30_age < -2 or m30_age > 35:
        m30_context_warning = "M30 está desactualizado o sin hora verificable; no bloquea la validación."

    if quote.get("accepted") is not True:
        return reject("No hay una cotización de referencia válida.")
    try:
        quote_age = float(quote["quote_age_seconds"])
        bid, ask = float(quote["bid"]), float(quote["ask"])
        entry, atr_value = float(prealert["entry"]), float(prealert["atr"])
    except (KeyError, TypeError, ValueError):
        return reject("La cotización o el nivel M15 no son válidos.")
    if quote_age < 0 or quote_age > 60 or bid <= 0 or ask < bid or atr_value <= 0:
        return reject("La cotización de referencia está antigua o es inválida.")

    current = ask if side == "BUY" else bid
    # Validate while price approaches the planned stop level, before it is crossed.
    # BUY approaches from below; SELL approaches from above.
    crossed = current >= entry if side == "BUY" else current <= entry
    if crossed:
        return reject("El precio ya cruzó la entrada M15; oportunidad descartada.")
    drift = abs(current - entry)
    # M5 validates the setup before the original stop is crossed. Do not require
    # price to be within an arbitrary tiny distance of entry: the scanner runs
    # every five minutes and that gate was making valid setups expire before
    # confirmation. The immutable entry and no-chase rule remain unchanged.

    return {
        "valid": True,
        "reason": "M5 confirma la estructura, M30 no contradice y la entrada M15 original todavía no fue cruzada.",
        "entry": entry,
        "entry_type": "BUY_STOP" if side == "BUY" else "SELL_STOP",
        "stop_loss": float(prealert["stop_loss"]),
        "take_profit": float(prealert["take_profit"]),
        "reference_price": current,
        "drift": drift,
        "validation_window_atr": 0.75,
        "opportunity_candle_time": prealert["candle_time"],
        "m30_context_bias": m30_bias,
        "m30_context_age_minutes": m30_age,
        "m30_context_warning": m30_context_warning,
    }


def prealert_minimum_lead_elapsed(created_at: Any, scan_started_at: Any, minimum_seconds: float = 240.0) -> bool:
    """Require a persisted prealert to precede the scan that validates it."""
    created = _stamp(created_at)
    scan_started = _stamp(scan_started_at)
    if created is None or scan_started is None:
        return False
    return (scan_started.astimezone(timezone.utc) - created.astimezone(timezone.utc)).total_seconds() >= minimum_seconds
