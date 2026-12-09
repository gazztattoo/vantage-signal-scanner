
import os
import json
import requests
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Flask, jsonify, request
from flask_cors import CORS
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
import hmac
import math
import time
from strategy_engine import analyze as analyze_strategy
from mt5_ingest import normalize_mt5_batch
from experimental_gate import evaluate_shadow_gate
from biquote_diagnostics import diagnose_biquote
from biquote_signalr_probe import probe_biquote_signalr
from dukascopy_diagnostics import diagnose_dukascopy
from gedeon_capabilities import (
    Candle as GedeonCandle,
    EconomicEvent as GedeonEconomicEvent,
    SignalRecord as GedeonSignalRecord,
    market_intelligence as gedeon_market_intelligence,
    economic_intelligence as gedeon_economic_intelligence,
    statistical_memory as gedeon_statistical_memory,
    decision_intelligence as gedeon_decision_intelligence,
    explain_decision as gedeon_explain_decision,
)
from signal_lifecycle import (
    build_m15_prealert_context,
    encode_m15_prealert_context,
    restore_m15_prealert_context,
    restore_expirable_m15_prealert_context,
    evaluate_m15_confirmation,
    prealert_entry_not_crossed,
    prealert_invalidation_reason,
    same_m15_plan,
    prealert_minimum_lead_elapsed,
)

app = Flask(__name__)
CORS(app, resources={
    r"/api/*": {
        "origins": ["https://gazztattoo.github.io", "https://global-signal-push-test-panel.onrender.com"],
        "allow_headers": ["Content-Type", "Authorization", "X-MT5-Token"],
        "methods": ["GET", "POST", "OPTIONS"]
    }
})

# Fail closed: operational TEST may use verified BiQuote only. Missing/invalid
# configuration disables market analysis; synthetic/mock data is never operational.
DATA_MODE = os.environ.get("TEST_DATA_MODE", "disabled").strip().lower()
if DATA_MODE != "biquote":
    DATA_MODE = "disabled"
# BiQuote feed configuration. This only enables fresh provider-reference data in TEST;
# it never marks quotes as Vantage execution prices or enables automatic trading.
BIQUOTE_RESEARCH_ENABLED = os.environ.get(
    "BIQUOTE_RESEARCH_ENABLED",
    "true" if DATA_MODE == "biquote" else "false",
).strip().lower() in ("1", "true", "yes", "on")
BIQUOTE_INTERVAL_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240}
# Match BiQuote documented rolling windows; keep enough closed bars for MTF analysis.
BIQUOTE_INTERVAL_LIMITS = {"5m": 288, "15m": 192, "30m": 192, "1h": 168, "4h": 180}
BIQUOTE_RESEARCH_CACHE_TTL = {"5m": 20, "15m": 30, "30m": 45, "1h": 60, "4h": 90}
BIQUOTE_RESEARCH_CACHE = {}
BIQUOTE_TICK_RESEARCH_CACHE = {}
BIQUOTE_TICK_RESEARCH_TTL_SECONDS = 5

# MT5 ingestion is a separate shadow feed; it never changes DATA_MODE or signal inputs.
MT5_INGEST_TOKEN = os.environ.get("MT5_INGEST_TOKEN", "")
MT5_TEST_SUPABASE_URL = "https://viiraygjdqwiuawnzyrc.supabase.co"
PANEL_ACCESS_CODE = os.environ.get("PANEL_ACCESS_CODE", "")
ACCESS_TOKEN_SECRET = os.environ.get("ACCESS_TOKEN_SECRET", "")
TOKEN_MAX_AGE_SECONDS = 12 * 60 * 60

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "")
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "").strip()

def supabase_headers():
    if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
        raise RuntimeError("El almacenamiento de notificaciones no está configurado.")
    return {
        "apikey": SUPABASE_SECRET_KEY,
        "Content-Type": "application/json",
    }

def send_web_push(subscription, payload):
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY or not VAPID_SUBJECT:
        raise RuntimeError("La configuración VAPID está incompleta; falta una clave o el contacto VAPID_SUBJECT.")
    from pywebpush import webpush
    from py_vapid import Vapid
    # Render guarda la clave privada como PEM en una variable de entorno.
    # Convertirla a un objeto Vapid evita que pywebpush la interprete como DER.
    if "-----BEGIN" in VAPID_PRIVATE_KEY:
        vapid_key = Vapid.from_pem(VAPID_PRIVATE_KEY.encode("utf-8"))
    else:
        vapid_key = Vapid.from_string(VAPID_PRIVATE_KEY)
    return webpush(
        subscription_info=subscription,
        data=json.dumps(payload, ensure_ascii=False),
        vapid_private_key=vapid_key,
        vapid_claims={"sub": VAPID_SUBJECT},
    )


def _push_subscription_is_stale(exc):
    """Recognize endpoints invalidated by expiration or a VAPID key rotation."""
    response_obj = getattr(exc, "response", None)
    status = getattr(response_obj, "status_code", None)
    detail = getattr(response_obj, "text", "") if response_obj is not None else str(exc)
    return status in (404, 410) or (
        status == 400 and "VapidPkHashMismatch" in str(detail)
    )


def _remove_push_subscription(endpoint):
    """Remove only the specific unusable TEST endpoint; never touches other devices."""
    if not endpoint:
        return False
    response = requests.delete(
        SUPABASE_URL + "/rest/v1/push_subscriptions?endpoint=eq."
        + requests.utils.quote(endpoint, safe=""),
        headers=supabase_headers(),
        timeout=10,
    )
    if response.status_code not in (200, 204):
        app.logger.warning(
            "No se pudo retirar una suscripción push inválida de TEST; HTTP %s",
            response.status_code,
        )
        return False
    return True


def access_serializer():
    if not ACCESS_TOKEN_SECRET:
        raise RuntimeError("Falta configurar ACCESS_TOKEN_SECRET en Render")
    return URLSafeTimedSerializer(ACCESS_TOKEN_SECRET, salt="global-signal-panel-access-v1")


@app.after_request
def disable_api_caching(response):
    # Evita reutilizar respuestas de autenticación o datos protegidos en PWA/navegadores.
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.route("/api/access", methods=["POST"])
def create_access_token():
    if not PANEL_ACCESS_CODE or not ACCESS_TOKEN_SECRET:
        return jsonify({"error": "El acceso privado aún no está configurado en el servidor."}), 503
    payload = request.get_json(silent=True) or {}
    supplied_code = str(payload.get("code", ""))
    if not hmac.compare_digest(supplied_code, PANEL_ACCESS_CODE):
        return jsonify({"error": "Código de acceso incorrecto."}), 401
    token = access_serializer().dumps({"access": True})
    return jsonify({"token": token, "expires_in": TOKEN_MAX_AGE_SECONDS})


@app.route("/api/access/verify", methods=["GET"])
def verify_access_token():
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return jsonify({"valid": False, "stage": "missing_bearer"}), 401
    try:
        data = access_serializer().loads(
            authorization[7:].strip(),
            max_age=TOKEN_MAX_AGE_SECONDS
        )
        if data.get("access") is not True:
            raise BadSignature("Token no válido")
        return jsonify({"valid": True, "service": "global-signal-push-test"})
    except SignatureExpired:
        return jsonify({"valid": False, "stage": "expired"}), 401
    except (BadSignature, RuntimeError):
        return jsonify({"valid": False, "stage": "invalid_signature"}), 401


@app.route("/api/access/status", methods=["GET"])
def access_configuration_status():
    # Diagnóstico no sensible: nunca devuelve códigos, secretos ni tokens.
    return jsonify({
        "service": "global-signal-push-test",
        "data_mode": DATA_MODE,
        "market_api_enabled": False,
        "data_mode": DATA_MODE,
        "panel_code_configured": bool(PANEL_ACCESS_CODE),
        "token_secret_configured": bool(ACCESS_TOKEN_SECRET),
        "token_ttl_seconds": TOKEN_MAX_AGE_SECONDS,
    })


# TEST ACCESS DISABLED TEMPORARILY: this branch is intentionally open for testing only.

ALLOWED_SYMBOLS = {"XAU/USD"} if DATA_MODE == "biquote" else {"EUR/USD", "XAU/USD", "BTC/USD"}
ALLOWED_INTERVALS = {"5min", "15min", "30min"}

CANARY_TZ = ZoneInfo("Atlantic/Canary")
NEW_YORK_TZ = ZoneInfo("America/New_York")


def vantage_server_time(now):
    """Convierte UTC a la hora del servidor Vantage (GMT+2/GMT+3 por DST de EE. UU.)."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    utc_now = now.astimezone(timezone.utc)
    new_york_dst = utc_now.astimezone(NEW_YORK_TZ).dst()
    server_offset = 3 if new_york_dst and new_york_dst.total_seconds() else 2
    server_tz = timezone(timedelta(hours=server_offset))
    return utc_now.astimezone(server_tz), server_offset


def market_session(symbol, now=None):
    """Comprueba las sesiones MT5 observadas para los símbolos Vantage del panel."""
    now = now or datetime.now(timezone.utc)
    server_now, server_offset = vantage_server_time(now)
    server_time_label = server_now.isoformat()

    if symbol == "BTC/USD":
        return {
            "open": True,
            "status": "ABIERTO",
            "reason": (
                "MT5 muestra sesiones de cotización 00:00-24:00 todos los días; "
                "la captura no separa una sesión de trading."
            ),
            "server_time": server_time_label,
            "server_utc_offset": f"UTC+{server_offset}",
        }

    schedules = {
        # (hora de apertura, cierre lun-jue, cierre viernes), en minutos del servidor.
        "EUR/USD": (1, 23 * 60 + 58, 23 * 60 + 57),
        "XAU/USD": (61, 23 * 60 + 58, 23 * 60 + 57),
    }
    if symbol not in schedules:
        return {
            "open": False,
            "status": "MERCADO CERRADO",
            "reason": "Símbolo sin horario Vantage configurado.",
            "server_time": server_time_label,
            "server_utc_offset": f"UTC+{server_offset}",
        }

    weekday = server_now.weekday()  # lunes=0, domingo=6
    if weekday >= 5:
        return {
            "open": False,
            "status": "MERCADO CERRADO",
            "reason": "Fin de semana según la sesión MT5 de Vantage.",
            "server_time": server_time_label,
            "server_utc_offset": f"UTC+{server_offset}",
        }

    start_minute, weekday_close, friday_close = schedules[symbol]
    close_minute = friday_close if weekday == 4 else weekday_close
    seconds_since_midnight = (
        server_now.hour * 3600 + server_now.minute * 60 + server_now.second
    )
    is_open = (
        start_minute * 60 <= seconds_since_midnight < close_minute * 60
    )

    if is_open:
        reason = "Dentro de la sesión de trading mostrada en MT5 Vantage."
    elif seconds_since_midnight < start_minute * 60:
        reason = "Pausa diaria: todavía no ha comenzado la sesión MT5."
    else:
        reason = "Pausa diaria o cierre semanal: la sesión MT5 ya terminó."

    return {
        "open": is_open,
        "status": "ABIERTO" if is_open else "MERCADO CERRADO",
        "reason": reason,
        "server_time": server_time_label,
        "server_utc_offset": f"UTC+{server_offset}",
    }


NEWS_CALENDAR_CACHE = {"stored_at": 0, "payload": None}
NEWS_CALENDAR_TTL_SECONDS = 120
NEWS_CALENDAR_URL = "https://showmytrades.com/api/public/calendar/v1"


def economic_news_context():
    """Free USD macro calendar. Context only: never blocks or changes a signal."""
    now_mono = time.monotonic()
    cached = NEWS_CALENDAR_CACHE.get("payload")
    if cached and now_mono - NEWS_CALENDAR_CACHE["stored_at"] < NEWS_CALENDAR_TTL_SECONDS:
        return {**cached, "cache_hit": True}
    try:
        response = requests.get(
            NEWS_CALENDAR_URL,
            params={"currency": "USD", "impact": "high,medium", "days": 7, "format": "json"},
            headers={"User-Agent": "Gedeon2-TEST/1.0"},
            timeout=8,
        )
        response.raise_for_status()
        body = response.json()
        rows = body.get("events", []) if isinstance(body, dict) else body
        if not isinstance(rows, list):
            raise ValueError("Formato inesperado del calendario económico")
        # Prefer the calendar provider clock so event windows do not inherit VPS clock drift.
        server_time = body.get("server_time") if isinstance(body, dict) else None
        now = datetime.fromtimestamp(float(server_time), timezone.utc) if server_time is not None else datetime.now(timezone.utc)
        events = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            stamp = row.get("ts")
            if stamp is None and row.get("time"):
                stamp = datetime.fromisoformat(str(row["time"]).replace("Z", "+00:00")).timestamp()
            if stamp is None:
                continue
            event_time = datetime.fromtimestamp(float(stamp), timezone.utc)
            minutes = round((event_time - now).total_seconds() / 60)
            impact = str(row.get("impact", "")).lower()
            currency = str(row.get("currency", "")).upper()
            if currency not in ("USD", "ALL"):
                continue
            events.append({
                "id": str(row.get("id", "")),
                "time": event_time.isoformat(),
                "minutes_until": minutes,
                "currency": currency,                "impact": impact,
                "title": str(row.get("title", row.get("name", "Evento económico")))[:180],
                "forecast": row.get("forecast"),
                "previous": row.get("previous"),
                "actual": row.get("actual"),
                "status": str(row.get("status", "scheduled")),
                "confidence": row.get("confidence"),
            })
        events.sort(key=lambda x: x["minutes_until"])
        high_window = [
            e for e in events
            if e["impact"] == "high" and -30 <= e["minutes_until"] <= 30
        ]
        next_high = next((e for e in events if e["impact"] == "high" and e["minutes_until"] >= 0), None)
        payload = {
            "available": True,
            "provider": "ShowMyTrades economic calendar",
            "fetched_at": now.isoformat(),
            "server_time": now.isoformat(),
            "generated_at": body.get("generated_at") if isinstance(body, dict) else None,
            "attribution": "https://showmytrades.com/tools/economic-calendar",
            "cache_ttl_seconds": NEWS_CALENDAR_TTL_SECONDS,
            "events": events[:30],
            "high_impact_window": bool(high_window),
            "active_high_impact_events": high_window,
            "next_high_impact": next_high,
            "signal_policy": "WARNING_ONLY_NO_AUTOMATIC_BLOCK",
        }
        NEWS_CALENDAR_CACHE.update({"stored_at": now_mono, "payload": payload})
        return {**payload, "cache_hit": False}
    except (requests.RequestException, ValueError, TypeError, KeyError, OverflowError) as exc:
        app.logger.warning("Economic calendar unavailable: %s", str(exc)[:160])
        if cached:
            return {**cached, "stale": True, "cache_hit": True, "warning": "Calendario sin actualizar; se muestra la última copia disponible."}
        return {
            "available": False, "provider": "ShowMyTrades economic calendar",
            "events": [], "high_impact_window": None, "stale": True,
            "warning": "No se pudo verificar el calendario. No asumir que no hay noticias.",
        }


@app.route("/api/news/calendar", methods=["GET"])
def economic_news_calendar():
    return jsonify(economic_news_context())


@app.route("/api/market-status", methods=["GET"])
def market_status():
    now = datetime.now(timezone.utc)
    return jsonify({
        "checked_at": now.isoformat(),
        "markets": {symbol: market_session(symbol, now) for symbol in sorted(ALLOWED_SYMBOLS)}
    })


INTERVAL_MINUTES = {
    "5min": 5,
    "15min": 15,
    "30min": 30,
}


def get_symbol(raw):
    symbol = (raw or "").strip().upper()
    return symbol if symbol in ALLOWED_SYMBOLS else None


def ema(values, period):
    if len(values) < period:
        return None

    alpha = 2 / (period + 1)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = value * alpha + result * (1 - alpha)

    return result


def rsi(values, period=14):
    if len(values) <= period:
        return None

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period
        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0

    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def atr(candles, period=14):
    if len(candles) <= period:
        return None

    trs = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous_close = float(candles[i - 1]["close"])

        high = float(current["high"])
        low = float(current["low"])

        trs.append(max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close),
        ))

    value = sum(trs[:period]) / period

    for tr in trs[period:]:
        value = (
            value * (period - 1) + tr
        ) / period

    return value


def macd(values, fast=12, slow=26, signal_period=9):
    if len(values) < slow + signal_period:
        return None, None, None
    line = [ema(values[:i + 1], fast) - ema(values[:i + 1], slow)
            for i in range(slow - 1, len(values))]
    signal_line = ema(line, signal_period)
    return line[-1], signal_line, line[-1] - signal_line

def bollinger(values, period=20, deviations=2.0):
    if len(values) < period: return None, None, None
    window = values[-period:]
    middle = sum(window) / period
    variance = sum((v-middle)**2 for v in window) / period
    width = deviations * variance ** 0.5
    return middle + width, middle, middle - width

def adx(candles, period=14):
    """ADX con suavizado de Wilder para TR, +DM, -DM y DX."""
    if len(candles) < (period * 2 + 1):
        return None

    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        up_move = cur["high"] - prev["high"]
        down_move = prev["low"] - cur["low"]
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0.0)
        trs.append(max(
            cur["high"] - cur["low"],
            abs(cur["high"] - prev["close"]),
            abs(cur["low"] - prev["close"]),
        ))

    smoothed_tr = sum(trs[:period])
    smoothed_plus = sum(plus_dm[:period])
    smoothed_minus = sum(minus_dm[:period])
    dx_values = []

    for i in range(period - 1, len(trs)):
        if i >= period:
            smoothed_tr = smoothed_tr - smoothed_tr / period + trs[i]
            smoothed_plus = smoothed_plus - smoothed_plus / period + plus_dm[i]
            smoothed_minus = smoothed_minus - smoothed_minus / period + minus_dm[i]

        if smoothed_tr <= 0:
            continue
        plus_di = 100.0 * smoothed_plus / smoothed_tr
        minus_di = 100.0 * smoothed_minus / smoothed_tr
        denominator = plus_di + minus_di
        dx_values.append(
            100.0 * abs(plus_di - minus_di) / denominator
            if denominator > 0 else 0.0
        )

    if len(dx_values) < period:
        return None

    adx_value = sum(dx_values[:period]) / period
    for dx_value in dx_values[period:]:
        adx_value = ((adx_value * (period - 1)) + dx_value) / period
    return adx_value

def parse_candle_time(raw_time):
    """Convierte la fecha de la vela a hora consciente de zona horaria."""
    if not raw_time:
        raise RuntimeError(
            "El proveedor no devolvió la fecha de la última vela"
        )

    try:
        parsed = datetime.fromisoformat(
            str(raw_time).replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise RuntimeError(
            "No se pudo interpretar la fecha de la vela"
        ) from exc

    # Si no incluye zona horaria, interpretarla en la zona
    # solicitada al proveedor.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CANARY_TZ)

    return parsed



def fetch_biquote_research_tick(symbol):
    """Fetch a fresh BiQuote quote for display/research only; never for signals."""
    from external_biquote_adapter import normalize_biquote_tick

    provider_symbol = {"EUR/USD": "EURUSD", "XAU/USD": "XAUUSD", "BTC/USD": "BTCUSD"}[symbol]
    response = requests.get(
        f"https://biquote.io/api/{provider_symbol}",
        params={"allowStale": "false"},
        timeout=8,
    )
    response.raise_for_status()
    payload = response.json()
    result = normalize_biquote_tick(
        payload,
        symbol=symbol,
        max_age_seconds=60,
    )
    if not result.get("accepted"):        raise RuntimeError(result.get("reason", "Cotización BiQuote rechazada."))
    result.update({
        "research_only": True,
        "signals_activated": False,
        "execution_price": False,
    })
    return result


def fetch_biquote_research_ohlc(symbol, interval):
    """Fetch and normalize external BiQuote bars for research display only."""
    from external_biquote_adapter import normalize_biquote_ohlc

    provider_symbol = {"EUR/USD": "EURUSD", "XAU/USD": "XAUUSD", "BTC/USD": "BTCUSD"}[symbol]
    response = requests.get(
        f"https://biquote.io/api/{provider_symbol}/ohlc",
        params={"interval": interval, "limit": BIQUOTE_INTERVAL_LIMITS[interval]},
        timeout=12,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("BiQuote devolvió una respuesta OHLC no válida.")
    # The endpoint path and requested interval are authoritative when the
    # provider omits those metadata fields; conflicting values are rejected.
    payload = dict(payload)
    if payload.get("symbol") not in (None, provider_symbol):
        raise RuntimeError("BiQuote devolvió otro símbolo; respuesta rechazada.")
    if payload.get("interval") not in (None, interval):
        raise RuntimeError("BiQuote devolvió otra temporalidad; respuesta rechazada.")
    payload["symbol"] = provider_symbol
    payload["interval"] = interval
    normalized = normalize_biquote_ohlc(
        payload,
        symbol=symbol,
        interval=interval,
        max_last_closed_age_minutes=(BIQUOTE_INTERVAL_MINUTES[interval] + 3),
    )
    if not normalized.get("accepted"):
        reason = normalized.get("reason", "Datos BiQuote rechazados.")
        age = normalized.get("age_minutes")
        if age is not None:
            reason = (
                f"{reason} interval={interval} age_minutes={age} "
                f"max_age_minutes={BIQUOTE_INTERVAL_MINUTES[interval] + 3}"
            )
        app.logger.warning(
            "BiQuote OHLC rejected symbol=%s interval=%s reason=%s age_minutes=%s last_closed_open_time=%s",
            symbol, interval, normalized.get("reason", "rejected"),
            age, normalized.get("last_closed_open_time")
        )
        raise RuntimeError(reason)
    if normalized["closed_bars"] < 55:
        raise RuntimeError("BiQuote devolvió menos de 55 velas cerradas; no se publican datos.")
    return normalized


@app.route("/api/research/biquote/tick", methods=["GET"])
def biquote_research_tick():
    """On-demand fresh Bid/Ask snapshot; isolated from signal generation."""
    if not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({"enabled": False, "research_only": True, "signals_activated": False}), 503
    symbol = get_symbol(request.args.get("symbol"))
    if not symbol:
        return jsonify({"error": "Símbolo no permitido.", "allowed_symbols": sorted(ALLOWED_SYMBOLS)}), 400

    now_mono = time.monotonic()
    cached = BIQUOTE_TICK_RESEARCH_CACHE.get(symbol)
    if cached and now_mono - cached["stored_at"] < BIQUOTE_TICK_RESEARCH_TTL_SECONDS:
        result = dict(cached["payload"])
        result["cache"] = {"hit": True, "age_seconds": round(now_mono - cached["stored_at"], 1)}
        return jsonify(result)

    try:
        result = fetch_biquote_research_tick(symbol)
    except (requests.RequestException, ValueError, TypeError, KeyError, RuntimeError) as exc:
        app.logger.warning("BiQuote research tick rejected symbol=%s reason=%s", symbol, str(exc)[:160])
        return jsonify({
            "error": "No hay cotización BiQuote válida y reciente.",
            "research_only": True,
            "signals_activated": False,
            "execution_price": False,
        }), 503

    result["cache"] = {"hit": False, "ttl_seconds": BIQUOTE_TICK_RESEARCH_TTL_SECONDS}
    BIQUOTE_TICK_RESEARCH_CACHE[symbol] = {"stored_at": now_mono, "payload": result}
    return jsonify(result)


def cached_biquote_research_ohlc(symbol, interval):
    key = (symbol, interval)
    now_mono = time.monotonic()
    cached = BIQUOTE_RESEARCH_CACHE.get(key)
    if cached and now_mono - cached["stored_at"] < BIQUOTE_RESEARCH_CACHE_TTL[interval]:
        return dict(cached["payload"])
    result = fetch_biquote_research_ohlc(symbol, interval)
    result.update({
        "research_only": True,
        "signals_activated": False,
        "data_mode": "provider_research",
        "operational_data_mode": DATA_MODE,
        "cache": {"hit": False, "ttl_seconds": BIQUOTE_RESEARCH_CACHE_TTL[interval]},
    })
    BIQUOTE_RESEARCH_CACHE[key] = {"stored_at": now_mono, "payload": result}
    return result



# Gedeon 2.0 capability integration — TEST only, observational and fail-open.
# The capability layer can explain and measure the scanner; it cannot change
# signal levels, veto valid entries, send pushes, or execute broker orders.
GSS_CAPABILITY_MEMORY_CACHE = {"stored_at": 0.0, "payload": None}
GSS_CAPABILITY_MEMORY_TTL_SECONDS = 90


def _gss_parse_aware_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _gss_capability_statistical_memory(current_context=None):
    now_mono = time.monotonic()
    cached = GSS_CAPABILITY_MEMORY_CACHE.get("payload")
    if cached and now_mono - GSS_CAPABILITY_MEMORY_CACHE["stored_at"] < GSS_CAPABILITY_MEMORY_TTL_SECONDS:
        summary = dict(cached)
        cases = GSS_CAPABILITY_MEMORY_CACHE.get("cases") or []
    else:
        response = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
            params={
                "select": "case_key,timeframe,side,decision_type,strategy_version,context,outcome_status,outcome_source,counterfactual,created_at",
                "symbol": "eq.XAU/USD",
                "order": "created_at.desc",
                "limit": "500",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        if response.status_code != 200:
            raise RuntimeError("No se pudo consultar la memoria estadística TEST.")
        cases = response.json()
        current_version = os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1")
        active_cases = [row for row in cases if row.get("strategy_version") == current_version]
        legacy_cases = [row for row in cases if row.get("strategy_version") != current_version]
        timeframe_map = {"5min": "M5", "15min": "M15", "30min": "M30"}
        records = []
        cf_counts = {"evaluated": 0, "tp": 0, "sl": 0, "no_entry": 0, "expired": 0, "ambiguous": 0}
        for row in active_cases:
            cf = row.get("counterfactual") if isinstance(row.get("counterfactual"), dict) else {}
            cf_status = str(cf.get("status") or "").upper()
            if cf_status in ("TP", "SL", "NO_ENTRY", "EXPIRED", "AMBIGUOUS"):
                cf_counts["evaluated"] += 1
                if cf_status == "TP":
                    cf_counts["tp"] += 1
                elif cf_status == "SL":
                    cf_counts["sl"] += 1
                elif cf_status == "NO_ENTRY":
                    cf_counts["no_entry"] += 1
                elif cf_status == "EXPIRED":
                    cf_counts["expired"] += 1
                elif cf_status == "AMBIGUOUS":
                    cf_counts["ambiguous"] += 1

            if row.get("decision_type") != "VALIDATED":
                continue
            timeframe = timeframe_map.get(row.get("timeframe"))
            side = str(row.get("side") or "").upper()
            context = row.get("context") if isinstance(row.get("context"), dict) else {}
            observed_at = _gss_parse_aware_time(row.get("created_at") or context.get("candle_time"))
            entry = context.get("planned_entry") or context.get("entry")
            stop_loss = context.get("planned_stop_loss") or context.get("stop_loss")
            take_profit = context.get("planned_take_profit") or context.get("take_profit")
            if (
                timeframe is None or side not in ("BUY", "SELL") or observed_at is None
                or any(value is None for value in (entry, stop_loss, take_profit))
            ):
                continue
            try:
                entry, stop_loss, take_profit = float(entry), float(stop_loss), float(take_profit)
                if min(entry, stop_loss, take_profit) <= 0:
                    continue
            except (TypeError, ValueError):
                continue

            # Only user/broker-confirmed labels count as real executed outcomes.
            # Candle replay estimates are kept in the separate counterfactual bucket.
            source = str(row.get("outcome_source") or "").upper()
            status = str(row.get("outcome_status") or "").upper()
            outcome = "OPEN"
            if source.startswith(("USER_CONFIRMED", "BROKER_CONFIRMED")):
                if status == "WIN":
                    outcome = "TP"
                elif status == "LOSS":
                    outcome = "SL"
            regime = str(context.get("regime") or "UNKNOWN")
            executed = (
                cf.get("manual_trade_tracking") == "REGISTERED"
                or source.startswith(("USER_CONFIRMED", "BROKER_CONFIRMED"))
            )
            try:
                records.append(GedeonSignalRecord(
                    signal_id=str(row.get("case_key") or row.get("created_at")),
                    timeframe=timeframe,
                    side=side,
                    observed_at=observed_at,
                    entry=entry,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    regime=regime,
                    outcome=outcome,
                    user_executed=bool(executed),
                ))
            except (TypeError, ValueError):
                continue

        summary = gedeon_statistical_memory(records, minimum_sample=30)
        legacy_verified = [
            row for row in legacy_cases
            if row.get("outcome_status") in ("WIN", "LOSS")
            and str(row.get("outcome_source") or "").upper().startswith(("USER_CONFIRMED", "BROKER_CONFIRMED"))
        ]
        summary.update({
            "available": True,
            "source": "gss_test_learning_cases",
            "cases_available": len(cases),
            "current_version_cases": len(active_cases),
            "legacy_cases_separated": len(legacy_cases),
            "legacy_verified_outcomes_separated": len(legacy_verified),
            "validated_cases_with_levels": len(records),
            "counterfactual_followup": {
                **cf_counts,
                "no_entry_is_not_a_loss": True,
                "counts_are_not_user_pnl": True,
            },
            "real_outcomes_policy": "Solo resultados USER_CONFIRMED o BROKER_CONFIRMED de la versión actual cuentan como operaciones ejecutadas.",
            "counterfactual_policy": "El replay por velas se informa aparte; no se mezcla con P/L real.",
            "similar_case_policy": "Solo compara señales validadas de la misma versión de estrategia; los registros antiguos se mantienen separados.",
        })
        GSS_CAPABILITY_MEMORY_CACHE.update({
            "stored_at": now_mono, "payload": summary, "cases": cases,
        })

    current_version = os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1")
    similar_cases = []
    if isinstance(current_context, dict) and str(current_context.get("side") or "").upper() in ("BUY", "SELL"):
        try:
            from learning_engine import find_similar_cases
            similar_cases = find_similar_cases(
                current_context, cases, strategy_version=current_version, limit=5
            )
        except (ImportError, TypeError, ValueError):
            app.logger.exception("No se pudo comparar la señal actual con la memoria de casos similares.")
    summary.update({
        "current_strategy_version": current_version,
        "similar_cases": similar_cases,
        "similar_case_count": len(similar_cases),
        "similar_case_status": "MATCHES_FOUND" if similar_cases else "NO_COMPARABLE_CASES_YET",
    })
    return summary


def build_gedeon_capabilities(payload):
    """Join all five intelligence capabilities to one real XAU/USD M15 response."""
    if payload.get("symbol") != "XAU/USD" or payload.get("interval") != "15min":
        return {"available": False, "reason": "La inteligencia coordinada se publica sobre la señal final M15."}

    frame_intervals = {"M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h"}
    candles_by_timeframe = {}
    frame_status = {}
    for timeframe, provider_interval in frame_intervals.items():
        try:
            result = cached_biquote_research_ohlc("XAU/USD", provider_interval)
            bars = result.get("bars") or []
            converted = []
            for bar in bars:
                stamp = _gss_parse_aware_time(bar.get("time"))
                if stamp is None:
                    continue
                converted.append(GedeonCandle(
                    time=stamp,
                    open=float(bar["open"]),
                    high=float(bar["high"]),
                    low=float(bar["low"]),
                    close=float(bar["close"]),
                ))
            if converted:
                candles_by_timeframe[timeframe] = converted
            frame_status[timeframe] = {
                "available": bool(converted),
                "bars": len(converted),
                "last_closed_time": converted[-1].time.isoformat() if converted else None,
                "provider": "BiQuote",
                "reference_only": True,
            }
        except (requests.RequestException, RuntimeError, KeyError, TypeError, ValueError) as exc:
            frame_status[timeframe] = {
                "available": False, "bars": 0, "provider": "BiQuote",
                "reason": str(exc)[:180],
            }

    market = gedeon_market_intelligence(candles_by_timeframe)
    market["feed_status"] = frame_status
    market["provider"] = "BiQuote"
    market["reference_only"] = True
    market["execution_price"] = False

    news = payload.get("news_context") if isinstance(payload.get("news_context"), dict) else {}
    news_events = []
    if news.get("available") is True:
        for event in news.get("events") or []:
            if not isinstance(event, dict):
                continue
            stamp = _gss_parse_aware_time(event.get("time"))
            title = str(event.get("title") or "").strip()
            currency = str(event.get("currency") or "").upper()
            impact = str(event.get("impact") or "").upper()
            if stamp and title and currency in ("USD", "ALL") and impact == "HIGH":
                # Verified means the live calendar provider returned a complete,
                # parseable event record; it is context, never a strategy filter.
                news_events.append(GedeonEconomicEvent(
                    title=title, currency=currency, impact=impact,
                    at=stamp, verified=True,
                ))
    economic = gedeon_economic_intelligence(news_events, datetime.now(timezone.utc))
    economic.update({
        "provider_available": news.get("available") is True,
        "provider": news.get("provider"),
        "verification_basis": "Live calendar record with valid time/title/currency/high-impact fields; not independently cross-checked.",
    })

    current_side = (
        str(payload.get("pre_signal_side") or "").upper()
        if payload.get("pre_signal") else
        "BUY" if str(payload.get("signal") or "").upper() in ("BUY", "COMPRA") else
        "SELL" if str(payload.get("signal") or "").upper() in ("SELL", "VENTA") else
        ""
    )
    current_context = {
        "side": current_side,
        "primary_bias": payload.get("primary_bias"),
        "regime": payload.get("regime"),
        "recent_impulse_direction": payload.get("recent_impulse_direction"),
        "structure": payload.get("structure") or {},
    }
    try:
        memory = _gss_capability_statistical_memory(current_context)
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        app.logger.warning("Gedeon statistical memory unavailable: %s", str(exc)[:180])
        memory = {"available": False, "error": str(exc)[:180], "automatic_strategy_changes": False}
    try:
        memory["learning_review"] = run_gss_learning_review()
    except Exception:
        app.logger.exception("No se pudo obtener la revisión de aprendizaje TEST.")
        memory["learning_review"] = {"available": False, "status": "UNAVAILABLE", "automatic_strategy_changes": False}

    lifecycle = str(payload.get("m15_prealert_lifecycle") or "").upper()
    side = str(payload.get("pre_signal_side") or "").upper()
    if lifecycle.startswith("ENTRADA_VALIDADA_"):
        decision_state = "VALIDATED"
        entry_still_valid = True
        m5_confirmed = True
    elif lifecycle in ("PREALERTA_EXPIRADA", "PREALERTA_CANCELADA", "PREALERTA_NO_VIGENTE", "ESTADO_NO_VERIFICADO"):
        decision_state = "CANCELLED"
        entry_still_valid = False
        m5_confirmed = False
    elif payload.get("pre_signal") is True and side in ("BUY", "SELL"):
        decision_state = "PREALERT"
        entry_still_valid = False
        m5_confirmed = False
        try:
            quote = fetch_biquote_research_tick("XAU/USD")
            if quote.get("accepted") is True and quote.get("quote_age_seconds", 999) <= 60:
                entry = float(payload.get("planned_entry"))
                current = float(quote["ask"] if side == "BUY" else quote["bid"])
                entry_still_valid = current < entry if side == "BUY" else current > entry
        except (requests.RequestException, RuntimeError, KeyError, TypeError, ValueError):
            entry_still_valid = False
    else:
        decision_state = "WAIT"
        entry_still_valid = False
        m5_confirmed = False

    try:
        quote = fetch_biquote_research_tick("XAU/USD")
        quote_fresh = quote.get("accepted") is True and 0 <= float(quote.get("quote_age_seconds", 999)) <= 60
    except (requests.RequestException, RuntimeError, TypeError, ValueError):
        quote_fresh = False

    rr = payload.get("planned_risk_reward")
    if rr is None:
        rr = payload.get("risk_reward")
    try:
        rr = float(rr) if rr is not None else None
    except (TypeError, ValueError):
        rr = None
    decision = gedeon_decision_intelligence(
        decision_state, entry_still_valid, m5_confirmed, quote_fresh, rr, economic
    )
    decision["m15_lifecycle"] = lifecycle or "SIN_PREALERTA"
    decision["entry_level_immutable"] = True
    decision["execution_price"] = False
    explanation = gedeon_explain_decision(decision, market)
    return {
        "available": True,
        "version": "gedeon-2.0-capabilities-test",
        "mode": "OBSERVATION_ONLY",
        "capabilities": {
            "market_intelligence": market,
            "economic_intelligence": economic,
            "statistical_memory": memory,
            "decision_intelligence": decision,
            "explanatory_intelligence": {"text": explanation, "source": "structured_live_decision"},
        },
        "safety": {
            "provider": "BiQuote",
            "reference_only": True,
            "execution_price": False,
            "signals_activated": False,
            "orders_sent": False,
            "automatic_strategy_changes": False,
            "economic_news_blocks_signals": False,
        },
    }


@app.route("/api/research/biquote/analysis", methods=["GET"])
def biquote_research_analysis():
    """Shadow-only MTF analysis using direct BiQuote candles; never feeds live signals."""
    if not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({"enabled": False, "research_only": True, "signals_activated": False}), 503
    symbol = get_symbol(request.args.get("symbol"))
    interval = (request.args.get("interval") or "5min").strip()
    # Match the production TEST analysis map: M30 is not a dependency of M5/M15.
    frames = {
        "5min": ("5m", "15m", "1h"),
        "15min": ("15m", "1h", "4h"),
        "30min": ("30m", "1h", "4h"),
    }
    if not symbol:
        return jsonify({"error": "Símbolo no permitido."}), 400
    if interval not in frames:
        return jsonify({"error": "Temporalidad no permitida.", "allowed_intervals": list(frames)}), 400
    try:
        base_interval, htf_interval_1, htf_interval_2 = frames[interval]
        base = cached_biquote_research_ohlc(symbol, base_interval)
        higher_1 = cached_biquote_research_ohlc(symbol, htf_interval_1)
        higher_2 = cached_biquote_research_ohlc(symbol, htf_interval_2)
        if base["closed_bars"] < 120 or higher_1["closed_bars"] < 60 or higher_2["closed_bars"] < 60:
            raise RuntimeError("Historial insuficiente en una o más temporalidades; análisis bloqueado.")
        htf_minutes_1 = BIQUOTE_INTERVAL_MINUTES[htf_interval_1]
        htf_minutes_2 = BIQUOTE_INTERVAL_MINUTES[htf_interval_2]
        strategy = analyze_strategy(
            base["bars"],
            interval,
            symbol,
            higher_timeframes={
                f"{htf_minutes_1}min": higher_1["bars"],
                f"{htf_minutes_2}min": higher_2["bars"],
            },
        )
        return jsonify({
            "symbol": symbol,
            "interval": interval,
            "research_only": True,
            "signals_activated": False,
            "execution_price": False,
            "data_mode": "provider_research",
            "operational_data_mode": DATA_MODE,
            "provider": "biquote",
            "price_basis": "provider_feed_not_verified_as_VANTAGE",
            "signal_research": strategy.get("signal", "WAIT"),
            "pre_signal": strategy.get("pre_signal", False),
            "pre_signal_side": strategy.get("pre_signal_side"),
            "primary_bias": strategy.get("primary_bias"),
            "recent_impulse_direction": strategy.get("recent_impulse_direction"),
            "mtf": strategy.get("mtf"),
            "regime": strategy.get("regime"),
            "structure": strategy.get("structure"),
            "score": strategy.get("score"),
            "score_max": strategy.get("score_max"),
            "confluence_grade": strategy.get("confluence_grade"),
            "setup_grade": strategy.get("setup_grade", strategy.get("quality_grade")),
            "quality_grade": strategy.get("quality_grade"),
            "setup_status": strategy.get("setup_status", "WAIT"),
            "confirmation_missing": strategy.get("confirmation_missing", []),
            "reason": strategy.get("reason"),
            "entry": None,
            "stop_loss": None,
            "take_profit": None,
            "candles": {
                base_interval: base["closed_bars"],
                htf_interval_1: higher_1["closed_bars"],
                htf_interval_2: higher_2["closed_bars"],
            },
            "last_closed": {
                base_interval: base["last_closed_close_time"],
                htf_interval_1: higher_1["last_closed_close_time"],
                htf_interval_2: higher_2["last_closed_close_time"],
            },
            "warning": "Análisis sombra con velas BiQuote. No es señal operativa ni precio de ejecución Vantage.",
        })
    except (requests.RequestException, ValueError, TypeError, KeyError, RuntimeError) as exc:
        app.logger.warning("BiQuote shadow analysis rejected symbol=%s interval=%s reason=%s", symbol, interval, str(exc)[:160])
        return jsonify({
            "error": "No se pudo completar el análisis multitemporal BiQuote.",
            "research_only": True,
            "signals_activated": False,
            "detail": str(exc)[:180],
        }), 503


@app.route("/api/research/biquote/ohlc", methods=["GET"])
def biquote_research_ohlc():
    """On-demand BiQuote OHLC endpoint; never feeds signal generation."""
    if not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({"enabled": False, "research_only": True, "signals_activated": False}), 503
    symbol = get_symbol(request.args.get("symbol"))
    interval = (request.args.get("interval") or "5m").strip()
    if not symbol:
        return jsonify({"error": "Símbolo no permitido.", "allowed_symbols": sorted(ALLOWED_SYMBOLS)}), 400
    if interval not in BIQUOTE_INTERVAL_MINUTES:
        return jsonify({"error": "Temporalidad no permitida.", "allowed_intervals": sorted(BIQUOTE_INTERVAL_MINUTES)}), 400

    key = (symbol, interval)
    now_mono = time.monotonic()
    cached = BIQUOTE_RESEARCH_CACHE.get(key)
    if cached and now_mono - cached["stored_at"] < BIQUOTE_RESEARCH_CACHE_TTL[interval]:
        result = dict(cached["payload"])
        result["cache"] = {"hit": True, "age_seconds": round(now_mono - cached["stored_at"], 1)}
        return jsonify(result)

    try:
        result = fetch_biquote_research_ohlc(symbol, interval)
    except (requests.RequestException, ValueError, TypeError, KeyError, RuntimeError) as exc:
        app.logger.warning("BiQuote research OHLC rejected symbol=%s interval=%s reason=%s", symbol, interval, str(exc)[:160])
        return jsonify({
            "error": "No hay velas BiQuote válidas y recientes para investigación.",
            "research_only": True,
            "signals_activated": False,
        }), 503

    result.update({
        "research_only": True,
        "signals_activated": False,
        "data_mode": "provider_research",
        "operational_data_mode": DATA_MODE,
        "cache": {"hit": False, "ttl_seconds": BIQUOTE_RESEARCH_CACHE_TTL[interval]},
    })
    BIQUOTE_RESEARCH_CACHE[key] = {"stored_at": now_mono, "payload": result}
    return jsonify(result)


def fetch_candles(symbol, interval):
    """No fallback candles: only the verified BiQuote path may supply market data."""
    raise RuntimeError("No hay datos reales BiQuote verificados; análisis bloqueado.")


@app.route("/")
def home():
    return jsonify({
        "app": "Vantage Signal Scanner API",
        "status": "online",
        "message": "Servidor preparado",
    })


@app.route("/api/health")
def health():
    return jsonify({
        "status": "ok",
        "analysis": True,
    })


@app.route("/api/mt5/ingest", methods=["POST"])
def ingest_mt5_candles():
    """Accept closed Vantage MT5 candles into TEST-only shadow storage."""
    if DATA_MODE != "biquote":
        return jsonify({"error": "La ingestión MT5 está limitada al entorno TEST con BiQuote habilitado."}), 403
    if not MT5_INGEST_TOKEN:
        return jsonify({"error": "La recepción MT5 no está habilitada en TEST."}), 503

    supplied_token = request.headers.get("X-MT5-Token", "")
    if not hmac.compare_digest(supplied_token, MT5_INGEST_TOKEN):
        return jsonify({"error": "Token de ingestión no válido."}), 401

    if request.content_length is not None and request.content_length > 256_000:
        return jsonify({"error": "El lote supera el tamaño máximo permitido."}), 413
    if not request.is_json:
        return jsonify({"error": "El contenido debe ser JSON."}), 415

    payload = request.get_json(silent=True)
    try:
        rows = normalize_mt5_batch(payload)
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    # Hard boundary: even a misconfigured Render variable cannot write to production.
    if SUPABASE_URL.rstrip("/") != MT5_TEST_SUPABASE_URL:
        return jsonify({
            "error": "Destino de base de datos no autorizado. Se exige el proyecto Supabase TEST."
        }), 503
    if not SUPABASE_SECRET_KEY:
        return jsonify({"error": "Falta la clave de servidor de Supabase TEST."}), 503

    try:
        headers = {
            **supabase_headers(),
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }
        response = requests.post(
            SUPABASE_URL + "/rest/v1/mt5_market_candles",
            params={"on_conflict": "symbol,timeframe,open_time"},
            json=rows,
            headers=headers,            timeout=15,
        )
    except (requests.RequestException, RuntimeError):
        app.logger.error("Falló el transporte de ingestión MT5 hacia el almacenamiento TEST.")
        return jsonify({"error": "No se pudo guardar el lote MT5 en TEST."}), 502

    if response.status_code not in (200, 201, 204):
        app.logger.error(
            "Supabase TEST rechazó un lote MT5 con HTTP %s.",
            response.status_code,
        )
        return jsonify({"error": "Supabase TEST rechazó el lote MT5."}), 502

    return jsonify({
        "ok": True,
        "stored": len(rows),
        "symbol": rows[0]["symbol"],
        "timeframe": rows[0]["timeframe"],
        "source": "VANTAGE_MT5",
        "data_mode": DATA_MODE,
        "signals_activated": False,
    }), 200



# TEST-only live tick relay. In-memory shadow cache; never feeds signals or orders.
MT5_LIVE_TICK = {}
MT5_LIVE_TICK_LOCK = __import__("threading").Lock()

@app.route("/api/mt5/status", methods=["GET"])
def mt5_bridge_status():
    """Expose connection state only; never returns quote values or credentials."""
    if DATA_MODE != "biquote":
        return jsonify({
            "configured": bool(MT5_INGEST_TOKEN),
            "tick_received": False,
            "tick_fresh": False,
            "status": "DISCONNECTED",
            "reason": "El puente está limitado al servicio TEST con BiQuote.",
            "reference_only": True,
            "signals_activated": False,
            "orders_sent": False,
        })
    with MT5_LIVE_TICK_LOCK:
        row = dict(MT5_LIVE_TICK)
    age = None
    if row.get("received_at"):
        try:
            age = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(row["received_at"]).astimezone(timezone.utc)
            ).total_seconds()
        except (TypeError, ValueError):
            age = None
    fresh = age is not None and 0 <= age <= 15
    return jsonify({
        "configured": bool(MT5_INGEST_TOKEN),
        "tick_received": bool(row),
        "tick_fresh": fresh,
        "tick_age_seconds": round(age, 1) if age is not None else None,
        "status": "CONNECTED" if fresh else "DISCONNECTED",
        "reason": "Tick Vantage reciente recibido." if fresh else "No hay un tick Vantage reciente.",
        "reference_only": True,
        "signals_activated": False,
        "orders_sent": False,
    })


@app.route("/api/mt5/tick", methods=["POST", "GET"])
def mt5_live_tick():
    # This route exists only on the dedicated TEST branch/service. Permit both
    # mock and BiQuote TEST modes; the Vantage tick remains shadow-only.
    if DATA_MODE != "biquote":
        return jsonify({"error": "El puente MT5 está limitado al entorno TEST."}), 403
    if not MT5_INGEST_TOKEN:
        return jsonify({"error": "La recepción MT5 no está habilitada en TEST."}), 503
    supplied_token = request.headers.get("X-MT5-Token", "")
    if not hmac.compare_digest(supplied_token, MT5_INGEST_TOKEN):
        return jsonify({"error": "Token de ingestión no válido."}), 401

    if request.method == "POST":
        if not request.is_json:
            return jsonify({"error": "El contenido debe ser JSON."}), 415
        payload = request.get_json(silent=True) or {}
        symbol = str(payload.get("symbol", "")).strip().upper()
        broker_symbol = str(payload.get("broker_symbol", "")).strip()
        try:
            bid, ask = float(payload.get("bid")), float(payload.get("ask"))
            stamp = datetime.fromisoformat(str(payload.get("timestamp_utc", "")).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("timestamp sin zona")
        except (TypeError, ValueError):
            return jsonify({"error": "Bid/Ask o timestamp no válidos."}), 400
        if symbol != "XAU/USD" or not broker_symbol or not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0 or ask < bid:
            return jsonify({"error": "Solo se acepta XAU/USD con Bid/Ask válidos."}), 400
        now = datetime.now(timezone.utc)
        age = (now - stamp.astimezone(timezone.utc)).total_seconds()
        if age < -10 or age > 30:
            return jsonify({"error": "Tick fuera de ventana temporal.", "age_seconds": round(age, 3)}), 400
        row = {
            "symbol": symbol, "broker_symbol": broker_symbol,
            "bid": bid, "ask": ask, "mid": (bid + ask) / 2,
            "spread": ask - bid, "timestamp_utc": stamp.astimezone(timezone.utc).isoformat(),
            "received_at": now.isoformat(), "age_seconds": round(max(age, 0), 3),
            "source": "VANTAGE_MT5_TEST", "reference_only": True,
            "signals_activated": False, "orders_sent": False,
        }
        with MT5_LIVE_TICK_LOCK:
            MT5_LIVE_TICK.clear()
            MT5_LIVE_TICK.update(row)
        return jsonify({"ok": True, "accepted": True, "source": row["source"],
                        "signals_activated": False, "orders_sent": False}), 200

    with MT5_LIVE_TICK_LOCK:
        row = dict(MT5_LIVE_TICK)
    if not row:
        return jsonify({"available": False, "reason": "Todavía no se ha recibido ningún tick MT5."}), 404
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["received_at"])).total_seconds()
    row["server_age_seconds"] = round(age, 3)
    row["fresh"] = age <= 15
    if age > 60:
        return jsonify({"available": False, "reason": "El último tick MT5 está obsoleto."}), 404
    return jsonify({"available": True, **row}), 200


@app.route("/api/analysis")
def analysis():
    symbol = get_symbol(request.args.get("symbol"))
    interval = (
        request.args.get("interval") or "15min"
    ).strip()

    if not symbol:
        return jsonify({
            "error": "Símbolo no permitido",
            "allowed_symbols": sorted(ALLOWED_SYMBOLS),
        }), 400

    if interval not in ALLOWED_INTERVALS:
        return jsonify({
            "error": "Intervalo no permitido",
            "allowed_intervals": sorted(ALLOWED_INTERVALS),
        }), 400

    # Hard operational boundary: never calculate or display a trade setup unless
    # the TEST service is explicitly configured for real BiQuote data.
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({
            "symbol": symbol,
            "interval": interval,
            "signal": "ESPERAR",
            "reason": "DATOS REALES NO DISPONIBLES. BiQuote no está habilitado; no se genera ninguna entrada.",
            "entry": None, "stop_loss": None, "take_profit": None,
            "planned_entry": None, "planned_stop_loss": None, "planned_take_profit": None,
            "pre_signal": False, "pre_signal_side": None,
            "data_mode": "disabled", "provider": None,
            "data_source": None, "execution_price": False,
            "signals_activated": False, "orders_sent": False,
            "warning": "Escáner bloqueado: no se utilizan datos simulados ni proveedores alternativos.",
        }), 200

    try:
        live_bundle = None
        if DATA_MODE == "biquote":
            if symbol != "XAU/USD":
                raise RuntimeError("El motor BiQuote TEST está limitado a XAU/USD.")
            # Automatic M5/M15 scans must not depend on M30 availability.
            # M30 remains a manual analysis timeframe; higher context is H1/H4.
            frames = {
                "5min": ("5m", "15m", "1h"),
                "15min": ("15m", "1h", "4h"),
                "30min": ("30m", "1h", "4h"),
            }
            base_interval, htf_1, htf_2 = frames[interval]
            base = cached_biquote_research_ohlc(symbol, base_interval)
            higher_1 = cached_biquote_research_ohlc(symbol, htf_1)
            higher_2 = cached_biquote_research_ohlc(symbol, htf_2)
            if base["closed_bars"] < 120 or higher_1["closed_bars"] < 60 or higher_2["closed_bars"] < 60:
                raise RuntimeError("Historial BiQuote insuficiente; análisis bloqueado sin datos sintéticos.")
            candles = base["bars"]
            candle_time = base["last_closed_open_time"]
            candle_age_minutes = base["last_closed_age_minutes"]
            strategy = analyze_strategy(
                candles, interval, symbol,
                higher_timeframes={
                    str(BIQUOTE_INTERVAL_MINUTES[htf_1]) + "min": higher_1["bars"],
                    str(BIQUOTE_INTERVAL_MINUTES[htf_2]) + "min": higher_2["bars"],
                },
            )
            live_bundle = {
                "provider": "biquote",
                "price_basis": "provider_feed_not_verified_as_VANTAGE",
                "reference_only": True,
                "execution_price": False,
                "signals_activated": False,
                "last_closed": {
                    base_interval: base["last_closed_close_time"],
                    htf_1: higher_1["last_closed_close_time"],
                    htf_2: higher_2["last_closed_close_time"],
                },
                "candles_by_timeframe": {
                    base_interval: base["closed_bars"],
                    htf_1: higher_1["closed_bars"],
                    htf_2: higher_2["closed_bars"],
                },
            }
        else:
            candles, candle_time, candle_age_minutes = fetch_candles(symbol, interval)

        closes = [candle["close"] for candle in candles]
        ema20 = ema(closes, 20)
        ema50 = ema(closes, 50)
        rsi14 = rsi(closes, 14)
        atr14 = atr(candles, 14)
        macd_line, macd_signal, macd_hist = macd(closes)
        bb_upper, bb_middle, bb_lower = bollinger(closes, 20, 2.0)

        if (
            None in (ema20, ema50, rsi14, atr14, macd_line, macd_signal, macd_hist,
                     bb_upper, bb_middle, bb_lower)
            or atr14 <= 0
        ):
            raise RuntimeError(
                "No hay suficientes datos válidos para calcular los indicadores."
            )

        if DATA_MODE != "biquote":
            strategy = analyze_strategy(candles, interval, symbol)
        raw_signal = strategy.get("signal", "WAIT")
        pre_signal = bool(strategy.get("pre_signal"))
        if pre_signal:
            signal = "PRESEÑAL"
        elif raw_signal == "BUY":
            signal = "COMPRA"
        elif raw_signal == "SELL":
            signal = "VENTA"
        else:
            signal = "ESPERAR"

        quality_grade = strategy.get("quality_grade", "C")
        quality_score = strategy.get("quality_score", 0)
        quality_label = {
            "A+": "Excelente confluencia",
            "A": "Buena confluencia",
            "B": "Confluencia moderada",
            "C": "Confluencia insuficiente",
        }.get(quality_grade, "Sin clasificar")
        warning = (
            "DATOS SIMULADOS: entorno TEST. No usar para operar ni enviar órdenes."
            if DATA_MODE == "mock"
            else "Señal técnica experimental. Verifica feed, costes y ejecución; no envía órdenes."
        )

        response_payload = {
            "symbol": symbol,
            "interval": interval,
            "signal": signal,
            "reason": strategy.get("reason", "Esperando confirmación."),
            "price": strategy.get("price", closes[-1]),
            "entry": strategy.get("entry"),
            "stop_loss": strategy.get("stop_loss"),
            "take_profit": strategy.get("take_profit"),
            "planned_entry": strategy.get("planned_entry"),
            "planned_stop_loss": strategy.get("planned_stop_loss"),
            "planned_take_profit": strategy.get("planned_take_profit"),
            "planned_risk_distance": strategy.get("planned_risk_distance"),
            "planned_risk_reward": strategy.get("planned_risk_reward"),
            "planned_entry_type": strategy.get("planned_entry_type"),
            "risk_distance": strategy.get("risk_distance"),
            "risk_reward": strategy.get("risk_reward"),
            "ema20": strategy.get("ema20", ema20),
            "ema50": strategy.get("ema50", ema50),
            "rsi14": strategy.get("rsi14", rsi14),
            "atr14": strategy.get("atr14", atr14),
            "adx14": strategy.get("adx14"),
            "plus_di": strategy.get("plus_di"),
            "minus_di": strategy.get("minus_di"),
            "macd": macd_line,
            "macd_signal": macd_signal,
            "macd_histogram": strategy.get("macd_histogram", macd_hist),
            "bollinger_upper": bb_upper,
            "bollinger_middle": bb_middle,
            "bollinger_lower": bb_lower,
            "buy_score": strategy.get("buy_score", 0),
            "sell_score": strategy.get("sell_score", 0),
            "score": strategy.get("score", 0),
            "score_max": 7,
            "quality_grade": quality_grade,
            "quality_score": quality_score,
            "quality_max": 100,
            "quality_label": quality_label,
            "quality_rule": (
                "Entrada: ruptura/retest, sesgo principal no contrario, riesgo estructural aceptable y confluencia mínima 4/7. "
                "Prealerta: estructura cercana, confluencia mínima 3/7 y mercado fuera de rango. "
                "Los indicadores y las temporalidades superiores suman contexto; no todos deben alinearse. "
                "La puntuación no es una probabilidad de acierto."
            ),
            "pre_signal": pre_signal,
            "pre_signal_side": strategy.get("pre_signal_side"),
            "primary_bias": strategy.get("primary_bias"),
            "recent_impulse_direction": strategy.get("recent_impulse_direction"),
            "mtf": strategy.get("mtf"),
            "regime": strategy.get("regime"),
            "structure": strategy.get("structure"),
            "structure_trigger": strategy.get("structure_trigger"),
            "score_components": strategy.get("score_components"),
            "side_diagnostics": strategy.get("side_diagnostics"),
            "wait_diagnostics": strategy.get("wait_diagnostics"),
            "status_code": strategy.get("status_code"),
            "candle_time": candle_time,
            "candle_age_minutes": candle_age_minutes,
            "candles": len(candles),
            "recent_candles": [
                {"time": candle["time"], "open": candle["open"], "high": candle["high"],
                 "low": candle["low"], "close": candle["close"]}
                for candle in candles[-120:]
            ],
            "method": (
                "MTF EMA20/50 (dos marcos superiores) + RSI14 + MACD + DI/ADX; "
                "filtro de régimen; ruptura/retest de rango 20; SL estructural "
                "con buffer ATR; TP objetivo 2R."
            ),
            "data_mode": DATA_MODE,
            "provider": "biquote" if DATA_MODE == "biquote" else "synthetic_mock",
            "price_basis": "provider_feed_not_verified_as_VANTAGE" if DATA_MODE == "biquote" else "synthetic",
            "reference_only": DATA_MODE == "biquote",
            "execution_price": False,
            "signals_activated": False,
            "live_feed": live_bundle,
            "warning": (
                "DATOS REALES BiQuote · niveles de referencia, NO son precios de ejecución Vantage. "
                "Se analiza únicamente con velas cerradas; sin feed fresco no hay análisis."
                if DATA_MODE == "biquote" else warning
            ),
            "indicator_diagnostics": {
                "adx": {
                    "value": round(float(strategy.get("adx14")), 2) if strategy.get("adx14") is not None else None,                    "required": "contexto >=18",
                    "passed": strategy.get("adx14") is not None and float(strategy.get("adx14")) >= 18,
                },
                "macd": {
                    "value": round(float(strategy.get("macd_histogram")), 6) if strategy.get("macd_histogram") is not None else None,
                    "buy_passed": strategy.get("macd_histogram") is not None and float(strategy.get("macd_histogram")) > 0,
                    "sell_passed": strategy.get("macd_histogram") is not None and float(strategy.get("macd_histogram")) < 0,
                },
                "rsi": {
                    "value": round(float(strategy.get("rsi14")), 2) if strategy.get("rsi14") is not None else None,
                    "buy_passed": strategy.get("rsi14") is not None and 50 <= float(strategy.get("rsi14")) <= 70,
                    "sell_passed": strategy.get("rsi14") is not None and 30 <= float(strategy.get("rsi14")) <= 50,
                },
            },
        }
        response_payload["news_context"] = (
            economic_news_context()
            if DATA_MODE != "mock"
            else {
                "available": False,
                "provider": "disabled_in_mock_mode",
                "events": [],
                "high_impact_window": None,
                "signal_policy": "WARNING_ONLY_NO_AUTOMATIC_BLOCK",
                "warning": "Calendario externo desactivado en modo mock para mantener las pruebas sin red.",
            }
        )
        # Shadow-only comparison: the original signal is never modified or activated.
        response_payload["experimental_shadow"] = evaluate_shadow_gate(
            symbol=symbol, timeframe=interval, signal=raw_signal, data_mode=DATA_MODE
        )

        # TEST panel lifecycle guard: show only alert states that the scanner can actually deliver.
        # Raw M15 direction without a saved prealert is context, not an actionable alert.
        if DATA_MODE == "biquote" and interval == "15min" and request.args.get("client") == "panel":
            try:
                lifecycle_state = requests.get(
                    SUPABASE_URL + "/rest/v1/signal_alerts",
                    params={
                        "select": "direction,created_at,fingerprint",
                        "market": "eq." + symbol,
                        "timeframe": "eq.15min",
                        "order": "created_at.desc",
                        "limit": "1",
                    },
                    headers=supabase_headers(),
                    timeout=8,
                )
                if lifecycle_state.status_code == 200:
                    lifecycle_rows = lifecycle_state.json()
                    latest_row = lifecycle_rows[0] if lifecycle_rows else {}
                    latest_direction = str(latest_row.get("direction") or "")

                    if latest_direction.startswith("PREPARAR_"):
                        active_context = restore_m15_prealert_context(
                            latest_row.get("fingerprint"),
                            latest_direction,
                            max_age_minutes=10,
                        )
                        live_quote = {}
                        if active_context:
                            try:
                                live_quote = fetch_biquote_research_tick(symbol)
                            except Exception:
                                live_quote = {}
                        if active_context and prealert_entry_not_crossed(active_context, live_quote):
                            response_payload.update({
                                "signal": "ESPERAR",
                                "pre_signal": True,
                                "pre_signal_side": active_context["side"],
                                "entry": None,
                                "stop_loss": None,
                                "take_profit": None,
                                "planned_entry": active_context["entry"],
                                "planned_stop_loss": active_context["stop_loss"],
                                "planned_take_profit": active_context["take_profit"],
                                "reason": "Prealerta M15 activa. Esperando confirmación M5 en el mismo nivel; no perseguir el precio.",
                                "m15_prealert_lifecycle": latest_direction,
                            })
                        else:
                            response_payload.update({
                                "signal": "ESPERAR",
                                "pre_signal": False,
                                "pre_signal_side": None,
                                "entry": None,
                                "stop_loss": None,
                                "take_profit": None,
                                "planned_entry": None,
                                "planned_stop_loss": None,
                                "planned_take_profit": None,
                                "reason": "La prealerta M15 ya no está vigente o el precio cruzó su nivel. Esperar una nueva oportunidad.",
                                "m15_prealert_lifecycle": "PREALERTA_NO_VIGENTE",
                            })
                    elif latest_direction in ("PREALERTA_EXPIRADA", "PREALERTA_CANCELADA"):
                        response_payload.update({
                            "signal": "ESPERAR",
                            "pre_signal": False,
                            "pre_signal_side": None,
                            "entry": None,
                            "stop_loss": None,
                            "take_profit": None,
                            "planned_entry": None,
                            "planned_stop_loss": None,
                            "planned_take_profit": None,
                            "reason": (
                                "La prealerta anterior fue "
                                + ("expirada" if latest_direction == "PREALERTA_EXPIRADA" else "cancelada")
                                + ". No hay ninguna preparación activa; esperar una nueva oportunidad."
                            ),
                            "m15_prealert_lifecycle": latest_direction,
                        })
                    elif (
                        not latest_direction.startswith("ENTRADA_VALIDADA_")
                        and response_payload.get("signal") in ("COMPRA", "VENTA")
                    ):
                        response_payload.update({
                            "signal": "ESPERAR",
                            "pre_signal": False,
                            "pre_signal_side": None,
                            "entry": None,
                            "stop_loss": None,
                            "take_profit": None,
                            "planned_entry": None,
                            "planned_stop_loss": None,
                            "planned_take_profit": None,
                            "reason": "El análisis M15 detectó dirección, pero no existe una prealerta M15 activa validable por M5. No se envía una entrada tardía; esperar una nueva preparación.",
                            "m15_prealert_lifecycle": latest_direction or "SIN_PREALERTA",
                        })
            except (requests.RequestException, ValueError, TypeError):
                app.logger.exception("No se pudo sincronizar el estado M15 del panel TEST.")
                response_payload.update({
                    "signal": "ESPERAR",
                    "pre_signal": False,
                    "pre_signal_side": None,
                    "entry": None,
                    "stop_loss": None,
                    "take_profit": None,
                    "planned_entry": None,
                    "planned_stop_loss": None,
                    "planned_take_profit": None,
                    "reason": "No se pudo verificar el ciclo M15 en el almacenamiento. Se bloquea la entrada hasta recuperar la sincronización.",
                    "m15_prealert_lifecycle": "ESTADO_NO_VERIFICADO",
                })

        if DATA_MODE == "biquote" and BIQUOTE_RESEARCH_ENABLED and interval == "15min":
            try:
                response_payload["gedeon_intelligence"] = build_gedeon_capabilities(response_payload)
            except Exception:
                app.logger.exception("No se pudo construir la inteligencia coordinada Gedeón TEST.")
                response_payload["gedeon_intelligence"] = {
                    "available": False,
                    "mode": "OBSERVATION_ONLY",
                    "automatic_strategy_changes": False,
                    "reason": "La capa de inteligencia no está disponible; el análisis técnico original no se modifica.",
                }

        return jsonify(response_payload)
    except requests.RequestException:
        return jsonify({
            "error": "La solicitud de datos de prueba no pudo completarse.",
            "data_mode": DATA_MODE,
        }), 502

    except RuntimeError as exc:
        return jsonify({
            "error": str(exc)
        }), 502

    except (ValueError, KeyError, TypeError):
        return jsonify({
            "error": "No se pudieron procesar los datos recibidos"
        }), 502



@app.route("/api/history", methods=["GET"])
def signal_history():
    """Devuelve el historial real de señales registradas por el escáner."""
    try:
        limit = min(max(int(request.args.get("limit", "50")), 1), 200)
    except ValueError:
        return jsonify({"error": "El límite debe ser un número."}), 400

    params = {
        "select": "id,symbol,timeframe,direction,entry_price,stop_loss,take_profit,signal_at,candle_time,status,exit_price,closed_at,result_r,result_source,indicators",
        "order": "signal_at.desc",
        "limit": str(limit),
    }
    for query_name, column in (("symbol", "symbol"), ("timeframe", "timeframe"), ("status", "status")):
        value = (request.args.get(query_name) or "").strip()
        if value:
            allowed = {
                "symbol": ALLOWED_SYMBOLS,
                "timeframe": ALLOWED_INTERVALS,
                "status": {"PENDIENTE", "TP", "SL", "CADUCADA", "CANCELADA", "AMBIGUA"},
            }[query_name]
            if value not in allowed:
                return jsonify({"error": "Filtro no permitido: " + query_name}), 400
            params[column] = "eq." + value

    candle_time = (request.args.get("candle_time") or "").strip()
    if candle_time:
        if len(candle_time) > 64:
            return jsonify({"error": "Fecha de vela no válida."}), 400
        params["candle_time"] = "eq." + candle_time

    try:
        response = requests.get(
            SUPABASE_URL + "/rest/v1/signal_history",
            params=params,
            headers=supabase_headers(),
            timeout=15,
        )
        if response.status_code != 200:
            return jsonify({"error": "No se pudo consultar el historial."}), 502
        rows = response.json()
        return jsonify({"count": len(rows), "signals": rows})
    except (RuntimeError, requests.RequestException):
        return jsonify({"error": "No se pudo conectar con el historial."}), 502


@app.route("/api/performance", methods=["GET"])
def signal_performance():
    """Separa estadísticas BiQuote de referencia, fuentes identificadas y legado desconocido."""
    try:
        rows = []
        page_size = 1000
        offset = 0
        while offset < 20000:
            response = requests.get(
                SUPABASE_URL + "/rest/v1/signal_history",
                params={
                    "select": "symbol,timeframe,direction,status,result_r,closed_at,result_source,indicators",
                    "order": "signal_at.asc",
                    "limit": str(page_size),
                    "offset": str(offset),
                },
                headers=supabase_headers(),
                timeout=20,
            )
            if response.status_code != 200:
                return jsonify({"error": "No se pudo consultar el historial de señales."}), 502
            batch = response.json()
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size

        def summarize(group_rows):
            wins = sum(1 for row in group_rows if row.get("status") == "TP")
            losses = sum(1 for row in group_rows if row.get("status") == "SL")
            pending = sum(1 for row in group_rows if row.get("status") == "PENDIENTE")
            expired = sum(1 for row in group_rows if row.get("status") == "CADUCADA")
            cancelled = sum(1 for row in group_rows if row.get("status") == "CANCELADA")
            ambiguous = sum(1 for row in group_rows if row.get("status") == "AMBIGUA")
            closed = wins + losses
            r_values = [
                float(row["result_r"]) for row in group_rows
                if row.get("status") in ("TP", "SL") and row.get("result_r") is not None
            ]
            positive_r = sum(value for value in r_values if value > 0)
            negative_r = abs(sum(value for value in r_values if value < 0))
            average_r = sum(r_values) / len(r_values) if r_values else None
            breakdown = {}
            direction_breakdown = {}
            for row in group_rows:
                status = row.get("status")
                key = str(row.get("symbol") or "SIN SÍMBOLO") + " · " + str(row.get("timeframe") or "SIN TF")
                item = breakdown.setdefault(key, {
                    "total": 0, "pending": 0, "wins": 0, "losses": 0,
                    "expired": 0, "cancelled": 0, "ambiguous": 0, "closed": 0
                })
                item["total"] += 1
                if status == "PENDIENTE":
                    item["pending"] += 1
                elif status == "TP":
                    item["wins"] += 1
                    item["closed"] += 1
                elif status == "SL":
                    item["losses"] += 1
                    item["closed"] += 1
                elif status == "CADUCADA":
                    item["expired"] += 1
                elif status == "CANCELADA":
                    item["cancelled"] += 1
                elif status == "AMBIGUA":
                    item["ambiguous"] += 1

                direction = row.get("direction") or "SIN DIRECCIÓN"
                side = direction_breakdown.setdefault(direction, {
                    "total": 0, "wins": 0, "losses": 0, "closed": 0, "ambiguous": 0
                })
                side["total"] += 1
                if status == "TP":
                    side["wins"] += 1
                    side["closed"] += 1
                elif status == "SL":
                    side["losses"] += 1
                    side["closed"] += 1
                elif status == "AMBIGUA":
                    side["ambiguous"] += 1

            sample_size = len(r_values)
            sample_note = (
                "Muestra inicial: todavía hacen falta más resultados cerrados para valorar la estrategia."
                if sample_size < 30 else
                "Muestra en desarrollo: conviene acumular al menos 100 resultados y comprobar estabilidad por mercado."
                if sample_size < 100 else
                "Muestra de 100 o más resultados; sigue siendo necesario validar por mercado y en distintos periodos."
            )
            return {
                "total_signals": len(group_rows), "closed_trades": closed,
                "pending": pending, "expired": expired, "cancelled": cancelled,
                "ambiguous": ambiguous, "wins": wins, "losses": losses,
                "win_rate": round((wins / closed) * 100, 2) if closed else None,
                "average_r": round(average_r, 4) if average_r is not None else None,
                "expectancy_r": round(average_r, 4) if average_r is not None else None,
                "profit_factor": round(positive_r / negative_r, 4) if negative_r > 0 else (None if positive_r == 0 else "inf"),
                "sample_size": sample_size, "sample_note": sample_note,
                "breakdown": breakdown, "direction_breakdown": direction_breakdown,
            }

        groups = {}
        for row in rows:
            indicators = row.get("indicators") if isinstance(row.get("indicators"), dict) else {}
            provider = indicators.get("data_provider")
            if provider == "biquote_reference_only":
                status = row.get("status")
                result_source = str(row.get("result_source") or "")
                safe_timing = (
                    "Vela OHLC completa cuyo inicio es igual o posterior" in result_source
                    or "CADUCADA tras 24 velas completas posteriores al instante de señal" in result_source
                )
                if status in ("TP", "SL", "CADUCADA") and not safe_timing:
                    key = "biquote_timing_unverified"
                else:
                    key = "biquote_reference_only"
            else:
                key = str(provider) if provider else "unknown_legacy"
            groups.setdefault(key, []).append(row)

        biquote = summarize(groups.get("biquote_reference_only", []))
        source_breakdown = {
            key: summarize(group_rows) for key, group_rows in groups.items()
        }
        return jsonify({
            **biquote,
            "source_breakdown": source_breakdown,
            "data_quality": {
                "primary_source": "biquote_reference_only",
                "primary_source_note": "Las métricas principales solo incluyen señales etiquetadas biquote_reference_only; son resultados OHLC de referencia, no operaciones ejecutadas en Vantage.",
                "unknown_legacy_count": len(groups.get("unknown_legacy", [])),
                "biquote_timing_unverified_count": len(groups.get("biquote_timing_unverified", [])),
                "other_identified_sources": [key for key in groups if key not in ("biquote_reference_only", "unknown_legacy")],
                "historical_rows_mutated": False,
            },
            "note": "Estadísticas de señales simuladas. La muestra principal es BiQuote de referencia; no representa fills ni P/L reales de Vantage. Los casos AMBIGUA se excluyen de win rate y R.",
            "truncated": len(rows) >= 20000,
        })
    except (RuntimeError, requests.RequestException, ValueError, TypeError, KeyError):
        return jsonify({"error": "No se pudieron calcular las estadísticas."}), 502


@app.route("/api/diagnostics/biquote", methods=["GET"])
def biquote_feed_diagnostics():
    """Read-only provider health/tick/history/OHLC probes; never feeds signals."""
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({
            "enabled": False, "provider": "biquote",
            "research_only": True, "signals_activated": False,
        }), 503
    try:
        return jsonify(diagnose_biquote())
    except Exception as exc:
        app.logger.warning("BiQuote diagnostics failed: %s", type(exc).__name__)
        return jsonify({
            "provider": "biquote", "diagnostics_available": False,
            "error": "diagnostic_probe_failed", "research_only": True,
            "signals_activated": False,
        }), 502

@app.route("/api/diagnostics/biquote-signalr", methods=["GET"])
def biquote_signalr_diagnostics():
    """Short-lived read-only SignalR probe; never feeds the trading engine."""
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({
            "enabled": False, "provider": "biquote", "transport": "signalr",
            "research_only": True, "signals_activated": False,
            "execution_price": False,
        }), 503
    try:
        timeout_seconds = request.args.get("timeout", default=20, type=int)
        result = probe_biquote_signalr(timeout_seconds=timeout_seconds)
        status = 200 if result.get("tick_fresh") else 503
        return jsonify(result), status
    except Exception as exc:
        app.logger.warning("BiQuote SignalR diagnostics failed: %s", type(exc).__name__)
        return jsonify({
            "provider": "biquote", "transport": "signalr",
            "verdict": "SIGNALR_PROBE_FAILED",
            "error": type(exc).__name__, "research_only": True,
            "signals_activated": False, "execution_price": False,
        }), 502


@app.route("/api/diagnostics/dukascopy", methods=["GET"])
def dukascopy_diagnostics():
    """Read-only Dukascopy feed check; never feeds signals or execution."""
    try:
        result = diagnose_dukascopy()
        status = 200 if result.get("data_verified") else 503
        return jsonify(result), status
    except Exception as exc:
        app.logger.warning("Dukascopy diagnostics failed: %s", type(exc).__name__)
        return jsonify({
            "provider": "dukascopy",
            "verdict": "DUKASCOPY_PROBE_FAILED",
            "error": type(exc).__name__,
            "research_only": True,
            "signals_activated": False,
            "execution_price": False,
            "data_verified": False,
        }), 502


@app.route("/api/lab-status", methods=["GET"])
def lab_status():
    """Diagnóstico real del motor y contadores persistidos en Supabase."""
    try:
        def exact_count(path, params=None):
            response = requests.get(
                SUPABASE_URL + path,
                params=params or {"select": "id"},
                headers={**supabase_headers(), "Prefer": "count=exact", "Range": "0-0"},
                timeout=15,
            )
            if response.status_code not in (200, 206):
                raise RuntimeError("No se pudo consultar el estado del laboratorio.")
            content_range = response.headers.get("Content-Range", "")
            total = content_range.rsplit("/", 1)[-1]
            return int(total) if total.isdigit() else 0

        total_signals = exact_count("/rest/v1/signal_history")
        pending_signals = exact_count(
            "/rest/v1/signal_history",
            {"select": "id", "status": "eq.PENDIENTE"},
        )
        closed_signals = exact_count(
            "/rest/v1/signal_history",
            {"select": "id", "status": "in.(TP,SL)"},
        )
        subscriptions = exact_count("/rest/v1/push_subscriptions")
        with MT5_LIVE_TICK_LOCK:
            bridge_tick = dict(MT5_LIVE_TICK)
        bridge_age = None
        bridge_fresh = False
        if bridge_tick.get("received_at"):
            try:
                bridge_age = (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(bridge_tick["received_at"]).astimezone(timezone.utc)
                ).total_seconds()
                bridge_fresh = 0 <= bridge_age <= 15
            except (TypeError, ValueError):
                bridge_age = None
        return jsonify({
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "vantage_bridge": {
                "configured": bool(MT5_INGEST_TOKEN),
                "tick_received": bool(bridge_tick),
                "tick_fresh": bridge_fresh,
                "tick_age_seconds": round(bridge_age, 1) if bridge_age is not None else None,
                "status": "CONNECTED" if bridge_fresh else "DISCONNECTED",
                "reference_only": True,
                "signals_activated": False,
                "orders_sent": False,
            },
            "data_provider": "biquote" if DATA_MODE == "biquote" else None,
            "provider_configured": DATA_MODE == "biquote" and BIQUOTE_RESEARCH_ENABLED,
            "data_mode": DATA_MODE,
            "signals_activated": False,
            "automatic_push_scan_enabled": DATA_MODE == "biquote" and BIQUOTE_RESEARCH_ENABLED and bool(SIGNAL_CRON_SECRET) and TEST_PUSH_ALERTS_ENABLED,
            "push_alerts_enabled": TEST_PUSH_ALERTS_ENABLED,
            "automatic_push_timeframes": ["5min", "15min"] if DATA_MODE == "biquote" else [],
            "automatic_push_symbols": ["XAU/USD"] if DATA_MODE == "biquote" else [],
            "automatic_execution": False,
            "storage_configured": bool(SUPABASE_URL and SUPABASE_SECRET_KEY),
            # Safe diagnostics only: expose presence, never key material.
            "push_configuration": {
                "vapid_public_key_configured": bool(VAPID_PUBLIC_KEY),
                "vapid_private_key_configured": bool(VAPID_PRIVATE_KEY),
                "vapid_subject_configured": bool(
                    os.environ.get("VAPID_SUBJECT", "").strip()
                ),
                "sender_ready": bool(
                    VAPID_PUBLIC_KEY
                    and VAPID_PRIVATE_KEY
                    and os.environ.get("VAPID_SUBJECT", "").strip()
                    and SUPABASE_URL
                    and SUPABASE_SECRET_KEY
                ),
            },
            "engine": {
                "trend": "EMA 20 / EMA 50",
                "momentum": "RSI 14 + MACD 12/26/9",
                "volatility": "ATR 14 + Bollinger 20,2",
                "strength": "ADX 14 (Wilder)",
                "minimum_confluence": "3/4",
                "minimum_adx": 18,
                "risk_model": "SL 1.5 × ATR; TP 3 × ATR",
                "closed_candles_only": True,
                "automatic_execution": False,
            },
            "records": {
                "total_signals": total_signals,
                "pending_signals": pending_signals,
                "closed_signals": closed_signals,
                "push_devices": subscriptions,
            },
            "note": "Contadores exactos del almacenamiento. El laboratorio no inventa resultados ni ejecuta órdenes.",
        })
    except (RuntimeError, requests.RequestException, ValueError, TypeError):
        return jsonify({"error": "No se pudo obtener el diagnóstico real del laboratorio."}), 502


@app.route("/api/push/public-key", methods=["GET"])
def push_public_key():
    if not VAPID_PUBLIC_KEY:
        return jsonify({"error": "Las notificaciones aún no están configuradas."}), 503
    return jsonify({"public_key": VAPID_PUBLIC_KEY})


@app.route("/api/push/subscribe", methods=["POST"])
def push_subscribe():
    payload = request.get_json(silent=True) or {}
    subscription = payload.get("subscription")
    if not isinstance(subscription, dict) or not subscription.get("endpoint"):
        return jsonify({"error": "Suscripción no válida."}), 400
    try:
        response = requests.post(
            SUPABASE_URL + "/rest/v1/push_subscriptions?on_conflict=endpoint",
            headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            json={"endpoint": subscription["endpoint"], "subscription": subscription},
            timeout=15,
        )
        if response.status_code not in (200, 201, 204):
            return jsonify({"error": "No se pudo guardar la suscripción."}), 502
        return jsonify({"ok": True})
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except requests.RequestException:
        return jsonify({"error": "No se pudo conectar con el almacenamiento."}), 502


@app.route("/api/push/unsubscribe", methods=["POST"])
def push_unsubscribe():
    payload = request.get_json(silent=True) or {}
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return jsonify({"error": "Endpoint no válido."}), 400
    try:
        response = requests.delete(
            SUPABASE_URL + "/rest/v1/push_subscriptions?endpoint=eq." + requests.utils.quote(endpoint, safe=""),
            headers=supabase_headers(),
            timeout=15,
        )
        if response.status_code not in (200, 204):
            return jsonify({"error": "No se pudo eliminar la suscripción."}), 502
        return jsonify({"ok": True})
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except requests.RequestException:
        return jsonify({"error": "No se pudo conectar con el almacenamiento."}), 502


@app.route("/api/push/test", methods=["POST"])
def push_test():
    # A test push must target only the browser that requested it. The endpoint
    # is the per-device subscription identifier; never broadcast a test.
    payload = request.get_json(silent=True) or {}
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        return jsonify({"error": "Falta una suscripción válida de este dispositivo."}), 400
    try:
        response = requests.get(
            SUPABASE_URL + "/rest/v1/push_subscriptions",
            params={
                "select": "subscription",
                "endpoint": "eq." + endpoint,
            },
            headers=supabase_headers(),
            timeout=15,
        )
        if response.status_code != 200:
            return jsonify({"error": "No se pudo consultar la suscripción de este dispositivo."}), 502
        subscriptions = response.json()
        if not subscriptions:
            return jsonify({"error": "Este dispositivo no tiene una suscripción guardada en TEST. Activa las notificaciones y vuelve a probar."}), 404
        subscription = subscriptions[0].get("subscription")
        if not isinstance(subscription, dict) or subscription.get("endpoint") != endpoint:
            return jsonify({"error": "La suscripción guardada no coincide con este dispositivo."}), 409
        try:
            send_web_push(subscription, {
                "title": "GLOBAL SIGNAL SCANNER",
                "body": "¡Perfecto! Las notificaciones push están funcionando en este dispositivo.",
                "tag": "gss-push-test",
                "url": "https://global-signal-push-test-panel.onrender.com/panel_escaner_vantage.html",
            })
        except Exception as exc:
            if _push_subscription_is_stale(exc):
                _remove_push_subscription(endpoint)
            response_obj = getattr(exc, "response", None)
            status = getattr(response_obj, "status_code", None)
            detail = getattr(response_obj, "text", "") if response_obj is not None else ""
            app.logger.warning("Falló la prueba push individual TEST HTTP %s: %s", status, str(detail)[:240])
            return jsonify({"error": "El proveedor rechazó la notificación de este dispositivo.", "provider_status": status}), 502
        return jsonify({"ok": True, "sent": 1, "subscriptions_found": 1, "failures": []})
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except requests.RequestException:
        return jsonify({"error": "No se pudo conectar con el almacenamiento."}), 502

def resolve_pending_signal_outcomes(symbol, interval, recent_candles):
    """Follow every validated signal, even when the user did not take the trade.

    Counterfactual results are replayed from the immutable signal levels and
    closed BiQuote candles. They are never presented as the user's real P/L.
    """
    if not recent_candles:
        return {"resolved": 0, "expired": 0, "no_entry": 0, "ambiguous": 0, "errors": 0}
    response = requests.get(
        SUPABASE_URL + "/rest/v1/signal_history",
        params={
            "select": "id,signal_key,direction,signal_at,candle_time,entry_price,stop_loss,take_profit,status",
            "symbol": "eq." + symbol,
            "timeframe": "eq." + interval,
            "status": "eq.PENDIENTE",
            "order": "signal_at.asc",
            "limit": "200",
        },
        headers=supabase_headers(), timeout=15,
    )
    if response.status_code != 200:
        return {"resolved": 0, "expired": 0, "no_entry": 0, "ambiguous": 0, "errors": 1}

    from learning_engine import evaluate_counterfactual_path, measure_pre_entry_excursion
    import hashlib

    resolved = expired = no_entry = ambiguous = errors = 0
    interval_seconds = INTERVAL_MINUTES[interval] * 60
    normalized_candles = []
    for candle in recent_candles:
        try:
            candle_time = datetime.fromisoformat(str(candle["time"]).replace("Z", "+00:00"))
            if candle_time.tzinfo is None:
                candle_time = candle_time.replace(tzinfo=timezone.utc)
            normalized_candles.append({
                "time": candle_time.astimezone(timezone.utc),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    normalized_candles.sort(key=lambda item: item["time"])

    for signal in response.json():
        try:
            raw_signal_at = signal.get("signal_at")
            if raw_signal_at:
                signal_at = datetime.fromisoformat(str(raw_signal_at).replace("Z", "+00:00"))
                if signal_at.tzinfo is None:
                    signal_at = signal_at.replace(tzinfo=timezone.utc)
            else:
                signal_at = datetime.fromisoformat(str(signal["candle_time"]).replace("Z", "+00:00"))
                if signal_at.tzinfo is None:
                    signal_at = signal_at.replace(tzinfo=timezone.utc)
                signal_at += timedelta(seconds=interval_seconds)

            first_eligible_epoch = math.ceil(
                signal_at.astimezone(timezone.utc).timestamp() / interval_seconds
            ) * interval_seconds
            first_eligible_time = datetime.fromtimestamp(first_eligible_epoch, timezone.utc)
            replay = evaluate_counterfactual_path(
                signal["direction"],
                float(signal["entry_price"]),
                float(signal["stop_loss"]),
                float(signal["take_profit"]),
                normalized_candles,
                first_eligible_time,
                max_lifetime_candles=24,
            )
            pre_entry_observation = measure_pre_entry_excursion(
                signal["direction"],
                float(signal["entry_price"]),
                float(signal["stop_loss"]),
                normalized_candles,
                first_eligible_time,
            )
            if replay is None:
                # Persist the adverse path on every scan without closing the
                # signal or calling it a loss. The original entry/SL/TP stay immutable.
                if pre_entry_observation:
                    signal_key = signal.get("signal_key") or "|".join((
                        symbol, interval, signal["direction"], str(signal.get("candle_time") or "")
                    ))
                    case_key = hashlib.sha256((signal_key + "|VALIDATED").encode("utf-8")).hexdigest()
                    observation = {
                        **pre_entry_observation,
                        "source": "BIQUOTE_CLOSED_CANDLES_PRE_ENTRY_OBSERVATION",
                        "reference_only": True,
                        "levels": {
                            "entry": float(signal["entry_price"]),
                            "stop_loss": float(signal["stop_loss"]),
                            "take_profit": float(signal["take_profit"]),
                        },
                    }
                    case_patch = requests.patch(
                        SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
                        params={"case_key": "eq." + case_key},
                        headers={**supabase_headers(), "Prefer": "return=minimal"},
                        json={
                            "counterfactual": observation,
                            "evaluated_at": datetime.now(timezone.utc).isoformat(),
                        },
                        timeout=8,
                    )
                    if case_patch.status_code not in (200, 204):
                        app.logger.warning(
                            "No se pudo actualizar la observación preentrada TEST case_key=%s http=%s",
                            case_key, case_patch.status_code,
                        )
                continue

            status = replay["status"]
            closing_time = replay["resolution_candle_time"]
            closing_candle = next(
                (bar for bar in normalized_candles if bar["time"] == closing_time), None
            )
            if closing_candle is None:
                errors += 1
                continue
            is_no_entry = status == "NO_ENTRY"
            is_ambiguous = status == "AMBIGUOUS"
            is_expired = status in ("NO_ENTRY", "EXPIRED")
            history_status = (
                "AMBIGUA" if is_ambiguous
                else "CADUCADA" if is_expired
                else status
            )
            if is_no_entry:
                result_source = (
                    "NO_EJECUTADA: el precio no alcanzó la entrada original en 24 velas completas; "
                    "no se atribuye TP, SL ni resultado R."
                )
            elif is_ambiguous:
                result_source = (
                    "CONTRAFÁCTICA AMBIGUA: la misma vela OHLC tocó entrada y un nivel de salida, "
                    "o tocó TP y SL; el orden intravela no puede determinarse."
                )
            elif status == "EXPIRED":
                result_source = (
                    "CONTRAFÁCTICA CADUCADA: entrada alcanzada, pero no hubo TP/SL en 24 velas; "
                    "R calculada al cierre de la última vela."
                )
            else:
                result_source = (
                    "CONTRAFÁCTICA BIQUOTE: seguimiento de la señal validada con niveles originales; "
                    "entrada alcanzada antes de evaluar TP/SL. No representa una operación del usuario."
                )

            closed_at = (
                closing_time + timedelta(seconds=interval_seconds)
            ).isoformat()
            patch_data = {
                "status": history_status,
                "exit_price": replay.get("exit_price"),
                "closed_at": closed_at,
                "result_r": replay.get("result_r"),
                "result_source": result_source,
                "closing_candle_time": closing_time.isoformat(),
                "closing_candle_high": closing_candle["high"],
                "closing_candle_low": closing_candle["low"],
                "closing_candle_close": closing_candle["close"],
                "candles_to_resolution": replay["candles_observed"],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            patch = requests.patch(
                SUPABASE_URL + "/rest/v1/signal_history",
                params={"id": "eq." + str(signal["id"]), "status": "eq.PENDIENTE"},
                headers={**supabase_headers(), "Prefer": "return=minimal"},
                json=patch_data,
                timeout=15,
            )
            if patch.status_code not in (200, 204):
                errors += 1
                continue

            # Store the counterfactual path separately from any user-confirmed
            # manual trade outcome on the same validated signal.
            manual_trade_tracking = "UNKNOWN"
            try:
                manual_rows = requests.get(
                    SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                    params={
                        "select": "id,status",
                        "symbol": "eq." + symbol,
                        "timeframe": "eq." + interval,
                        "side": "eq." + signal["direction"],
                        "signal_candle_time": "eq." + str(signal.get("candle_time") or ""),
                        "limit": "5",
                    },
                    headers=supabase_headers(),
                    timeout=6,
                )
                if manual_rows.status_code == 200:
                    manual_trade_tracking = "REGISTERED" if manual_rows.json() else "NOT_REGISTERED"
            except requests.RequestException:
                manual_trade_tracking = "UNKNOWN"

            counterfactual = {
                **(pre_entry_observation or {}),
                **replay,
                "entry_candle_time": replay["entry_candle_time"].isoformat()
                    if replay.get("entry_candle_time") else None,
                "resolution_candle_time": closing_time.isoformat(),
                "source": "BIQUOTE_CLOSED_CANDLES_COUNTERFACTUAL",
                "reference_only": True,
                "manual_trade_tracking": manual_trade_tracking,
                "levels": {
                    "entry": float(signal["entry_price"]),
                    "stop_loss": float(signal["stop_loss"]),
                    "take_profit": float(signal["take_profit"]),
                },
            }
            signal_key = signal.get("signal_key") or "|".join((
                symbol, interval, signal["direction"], str(signal.get("candle_time") or "")
            ))
            case_key = hashlib.sha256((signal_key + "|VALIDATED").encode("utf-8")).hexdigest()
            case_patch = requests.patch(
                SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
                params={"case_key": "eq." + case_key},
                headers={**supabase_headers(), "Prefer": "return=minimal"},
                json={
                    "counterfactual": counterfactual,
                    "evaluated_at": datetime.now(timezone.utc).isoformat(),
                },
                timeout=8,
            )
            if case_patch.status_code not in (200, 204):
                app.logger.warning(
                    "Se resolvió señal contrafactual pero no se pudo actualizar su memoria case_key=%s http=%s",
                    case_key, case_patch.status_code,
                )

            if is_ambiguous:
                ambiguous += 1
            elif is_no_entry:
                no_entry += 1
                expired += 1
            elif is_expired:
                expired += 1
            else:
                resolved += 1
        except (KeyError, TypeError, ValueError, requests.RequestException):
            errors += 1

    return {
        "resolved": resolved,
        "expired": expired,
        "no_entry": no_entry,
        "ambiguous": ambiguous,
        "errors": errors,
    }


SIGNAL_CRON_SECRET = os.environ.get("SIGNAL_CRON_SECRET", "")
GITHUB_OIDC_JWKS_CACHE = {"fetched_at": 0, "keys": []}
GITHUB_OIDC_JWKS_TTL = 3600


def _b64url_decode(value):
    import base64
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def verify_github_actions_oidc(token):
    """Authorize only the scheduled TEST scanner workflow from this repository's main branch."""
    try:
        import time as _time
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        parts = token.split(".")
        if len(parts) != 3:
            return False
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        if header.get("alg") != "RS256" or not header.get("kid"):
            return False

        now = int(_time.time())
        if (
            claims.get("iss") != "https://token.actions.githubusercontent.com"
            or claims.get("repository") != "gazztattoo/vantage-signal-scanner"
            or claims.get("ref") != "refs/heads/main"
            or claims.get("workflow_ref") != "gazztattoo/vantage-signal-scanner/.github/workflows/gedeon-test-scan.yml@refs/heads/main"
            or claims.get("event_name") not in ("schedule", "workflow_dispatch", "push")
            or claims.get("aud") != "gedeon-test-scan"
            or int(claims.get("exp", 0)) < now
            or int(claims.get("nbf", 0)) > now + 60
            or int(claims.get("iat", 0)) > now + 60
        ):
            return False

        cache = GITHUB_OIDC_JWKS_CACHE
        if not cache["keys"] or now - cache["fetched_at"] > GITHUB_OIDC_JWKS_TTL:
            response = requests.get(
                "https://token.actions.githubusercontent.com/.well-known/jwks",
                timeout=8,
            )
            response.raise_for_status()
            cache["keys"] = response.json().get("keys", [])
            cache["fetched_at"] = now

        jwk = next((key for key in cache["keys"] if key.get("kid") == header["kid"]), None)
        if not jwk or jwk.get("kty") != "RSA" or jwk.get("alg") not in (None, "RS256"):
            return False

        public_key = rsa.RSAPublicNumbers(
            int.from_bytes(_b64url_decode(jwk["e"]), "big"),
            int.from_bytes(_b64url_decode(jwk["n"]), "big"),
        ).public_key()
        public_key.verify(
            _b64url_decode(parts[2]),
            (parts[0] + "." + parts[1]).encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except Exception as exc:
        app.logger.warning("GitHub Actions OIDC authentication failed: %s", type(exc).__name__)
        return False


TEST_PUSH_ALERTS_ENABLED = os.environ.get("TEST_PUSH_ALERTS_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
TEST_PUSH_ALERTS_ENABLED = os.environ.get("TEST_PUSH_ALERTS_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")







def _test_registered_subscription(endpoint):
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        return None
    response = requests.get(
        SUPABASE_URL + "/rest/v1/push_subscriptions",
        params={"select":"subscription", "endpoint":"eq." + endpoint, "limit":"1"},
        headers=supabase_headers(), timeout=12,
    )
    if response.status_code != 200:
        raise RuntimeError("No se pudo verificar el dispositivo.")
    rows = response.json()
    return rows[0].get("subscription") if rows else None


@app.route("/api/trades/active", methods=["GET"])
def get_test_active_trade():
    endpoint = (request.args.get("endpoint") or "").strip()
    try:
        if not _test_registered_subscription(endpoint):
            return jsonify({"error":"Activa las notificaciones en este dispositivo antes de registrar una operación."}), 403
        response = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"select":"id,symbol,timeframe,side,entry_price,stop_loss,take_profit,status,created_at,be_alert_sent_at,last_quote_check_at,last_quote_status,last_reference_price,last_adverse_r,monitor_data_issue_alert_sent_at",
                    "owner_endpoint":"eq." + endpoint,
                    "status":"in.(ACTIVE,CLOSE_ALERT_SENT)","order":"created_at.desc","limit":"1"},
            headers=supabase_headers(), timeout=12,
        )
        if response.status_code != 200:
            raise RuntimeError("No se pudo consultar el seguimiento.")
        rows = response.json()
        if rows:
            trade = rows[0]
            checked_at = trade.get("last_quote_check_at")
            checked_age = None
            if checked_at:
                try:
                    checked_age = max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(checked_at.replace("Z","+00:00"))).total_seconds())
                except (TypeError, ValueError):
                    checked_age = None
            quote_status = trade.get("last_quote_status")
            if trade.get("monitor_data_issue_alert_sent_at"):
                health_status = "CANDLE_DATA_UNAVAILABLE"
                health_label = "DATOS DE VELAS NO DISPONIBLES"
            elif quote_status == "fresh_reference_quote" and checked_age is not None and checked_age <= 120:
                health_status = "REFERENCE_FEED_CURRENT"
                health_label = "COTIZACIÓN DE REFERENCIA ACTUALIZADA"
            elif quote_status == "market_closed" and checked_age is not None and checked_age <= 180:
                health_status = "MARKET_CLOSED"
                health_label = "MERCADO CERRADO"
            elif quote_status == "reference_quote_unavailable" and checked_age is not None and checked_age <= 120:
                health_status = "REFERENCE_FEED_UNAVAILABLE"
                health_label = "COTIZACIÓN NO DISPONIBLE"
            else:
                health_status = "NO_RECENT_REFERENCE_CHECK"
                health_label = "SIN COMPROBACIÓN RECIENTE"
            trade["monitor_health"] = {
                "status": health_status,
                "label": health_label,
                "checked_at": checked_at,
                "age_seconds": round(checked_age,1) if checked_age is not None else None,
                "reference_price": trade.get("last_reference_price"),
                "adverse_r": trade.get("last_adverse_r"),
                "execution_price": False,
            }
        return jsonify({"active_trade": rows[0] if rows else None})
    except (RuntimeError, requests.RequestException):
        return jsonify({"error":"No se pudo consultar el seguimiento de TEST."}), 502


@app.route("/api/trades/start", methods=["POST"])
def start_test_trade():
    if not request.is_json:
        return jsonify({"error":"Se requiere JSON."}), 415
    payload = request.get_json(silent=True) or {}
    endpoint = str(payload.get("endpoint") or "").strip()
    symbol = str(payload.get("symbol") or "").upper()
    timeframe = str(payload.get("timeframe") or "")
    side = str(payload.get("side") or "").upper()
    try:
        entry = float(payload.get("entry_price"))
        sl = float(payload.get("stop_loss")) if payload.get("stop_loss") not in (None,"") else None
        tp = float(payload.get("take_profit")) if payload.get("take_profit") not in (None,"") else None
    except (TypeError, ValueError):
        return jsonify({"error":"Niveles de operación no válidos."}), 400
    if (symbol != "XAU/USD" or timeframe not in ("5min","15min","30min") or side not in ("COMPRA","VENTA")
        or not math.isfinite(entry) or entry <= 0
        or sl is None or not math.isfinite(sl) or sl <= 0
        or (side == "COMPRA" and sl >= entry)
        or (side == "VENTA" and sl <= entry)
        or (tp is not None and (not math.isfinite(tp) or tp <= 0))):
        return jsonify({"error":"Datos de operación no permitidos o incorrectos."}), 400
    try:
        if not _test_registered_subscription(endpoint):
            return jsonify({"error":"Este dispositivo no tiene notificaciones registradas."}), 403
        signal_candle_time = str(payload.get("candle_time") or "").strip()[:80]
        existing = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"select":"id,status,symbol,timeframe,side,entry_price,stop_loss,take_profit,signal_candle_time",
                    "owner_endpoint":"eq."+endpoint,
                    "status":"in.(ACTIVE,CLOSE_ALERT_SENT)","limit":"1"},
            headers=supabase_headers(), timeout=12,
        )
        if existing.status_code != 200:
            raise RuntimeError("No se pudo comprobar la operación activa.")
        existing_rows = existing.json()
        if existing_rows:
            current = existing_rows[0]
            same_signal = (
                current.get("symbol") == symbol
                and current.get("timeframe") == timeframe
                and current.get("side") == side
                and str(current.get("signal_candle_time") or "").strip() == signal_candle_time
            )
            try:
                same_signal = same_signal and all((
                    math.isclose(float(current.get("entry_price")), entry, rel_tol=0, abs_tol=0.00001),
                    math.isclose(float(current.get("stop_loss")), sl, rel_tol=0, abs_tol=0.00001),
                    (tp is None and current.get("take_profit") is None)
                    or (tp is not None and math.isclose(float(current.get("take_profit")), tp, rel_tol=0, abs_tol=0.00001)),
                ))
            except (TypeError, ValueError):
                same_signal = False
            if same_signal:
                return jsonify({"ok":True,"already_active":True,"trade":current,
                                "orders_sent":False,"environment":"TEST"}), 200
            return jsonify({"error":"Ya tienes otra operación en seguimiento. No se registró una segunda."}), 409
        row = {
            "owner_endpoint":endpoint,"symbol":symbol,"timeframe":timeframe,"side":side,
            "entry_price":entry,"stop_loss":sl,"take_profit":tp,
            "signal_candle_time":signal_candle_time,
            "status":"ACTIVE",
        }
        saved = requests.post(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            headers={**supabase_headers(),"Prefer":"return=representation"},
            json=row, timeout=12,
        )
        if saved.status_code not in (200,201):
            raise RuntimeError("No se pudo guardar la operación.")
        return jsonify({"ok":True,"trade":saved.json()[0] if saved.json() else None,
                        "orders_sent":False,"environment":"TEST"}), 201
    except (RuntimeError, requests.RequestException):
        return jsonify({"error":"No se pudo registrar la operación en TEST."}), 502


@app.route("/api/trades/levels", methods=["POST"])
def update_test_trade_levels():
    payload = request.get_json(silent=True) or {}
    endpoint = str(payload.get("endpoint") or "").strip()
    trade_id = str(payload.get("trade_id") or "").strip()
    try:
        entry = float(payload.get("entry_price"))
        sl = float(payload.get("stop_loss"))
    except (TypeError, ValueError):
        return jsonify({"error":"Introduce una entrada y un stop loss válidos."}), 400
    if (not trade_id or len(trade_id) > 64 or not math.isfinite(entry) or entry <= 0
        or not math.isfinite(sl) or sl <= 0):
        return jsonify({"error":"Niveles de operación no válidos."}), 400
    try:
        if not _test_registered_subscription(endpoint):
            return jsonify({"error":"Dispositivo no autorizado."}), 403
        current = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"select":"id,side,be_alert_sent_at","id":"eq."+trade_id,
                    "owner_endpoint":"eq."+endpoint,"status":"eq.ACTIVE","limit":"1"},
            headers=supabase_headers(), timeout=12,
        )
        if current.status_code != 200:
            raise RuntimeError("No se pudo consultar la operación activa.")
        rows = current.json()
        if not rows:
            return jsonify({"error":"No se encontró una operación activa para este dispositivo."}), 404
        trade = rows[0]
        if trade.get("be_alert_sent_at"):
            return jsonify({"error":"La alerta +1R ya fue enviada; no se pueden recalibrar sus niveles."}), 409
        if ((trade["side"] == "COMPRA" and sl >= entry)
            or (trade["side"] == "VENTA" and sl <= entry)):
            return jsonify({"error":"El SL inicial debe quedar por debajo de la entrada en COMPRA y por encima en VENTA."}), 400
        updated = requests.patch(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"id":"eq."+trade_id,"owner_endpoint":"eq."+endpoint,"status":"eq.ACTIVE",
                    "be_alert_sent_at":"is.null"},
            headers={**supabase_headers(),"Prefer":"return=representation"},
            json={"entry_price":entry,"stop_loss":sl},
            timeout=12,
        )
        if updated.status_code != 200 or not updated.json():
            return jsonify({"error":"No se pudieron guardar los niveles; vuelve a consultar el seguimiento."}), 409
        return jsonify({"ok":True,"trade":updated.json()[0],"orders_sent":False})
    except (RuntimeError, requests.RequestException):
        return jsonify({"error":"No se pudieron actualizar los niveles de TEST."}), 502


@app.route("/api/trades/close", methods=["POST"])
def close_test_trade():
    payload = request.get_json(silent=True) or {}
    endpoint = str(payload.get("endpoint") or "").strip()
    trade_id = str(payload.get("trade_id") or "").strip()
    if not trade_id or len(trade_id) > 64:
        return jsonify({"error":"Identificador de seguimiento no válido."}), 400
    try:
        if not _test_registered_subscription(endpoint):
            return jsonify({"error":"Dispositivo no autorizado."}), 403
        response = requests.patch(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"id":"eq."+trade_id,"owner_endpoint":"eq."+endpoint,
                    "status":"in.(ACTIVE,CLOSE_ALERT_SENT)"},
            headers={**supabase_headers(),"Prefer":"return=representation"},
            json={"status":"CLOSED","closed_at":datetime.now(timezone.utc).isoformat()},
            timeout=12,
        )
        if response.status_code not in (200,204):
            raise RuntimeError("No se pudo cerrar el seguimiento.")
        return jsonify({"ok":True,"closed":bool(response.json() if response.content else True),
                        "orders_sent":False})
    except (RuntimeError, requests.RequestException):
        return jsonify({"error":"No se pudo detener el seguimiento."}), 502


def _evaluate_break_even_1r(side, entry_price, stop_loss, bid, ask):
    """Check +1R using the executable side of a fresh reference quote."""
    try:
        entry = float(entry_price)
        stop = float(stop_loss)
        bid_price = float(bid)
        ask_price = float(ask)
    except (TypeError, ValueError):
        return {"eligible": False, "reached": False, "reason": "invalid_prices"}
    if not all(math.isfinite(value) and value > 0 for value in (entry, stop, bid_price, ask_price)):
        return {"eligible": False, "reached": False, "reason": "invalid_prices"}
    if ask_price < bid_price:
        return {"eligible": False, "reached": False, "reason": "invalid_quote"}
    side = str(side or "").upper()
    if side == "COMPRA":
        if stop >= entry:
            return {"eligible": False, "reached": False, "reason": "stop_not_below_entry"}
        risk = entry - stop
        trigger = entry + risk
        current = bid_price
        reached = current >= trigger
    elif side == "VENTA":
        if stop <= entry:
            return {"eligible": False, "reached": False, "reason": "stop_not_above_entry"}
        risk = stop - entry
        trigger = entry - risk
        current = ask_price
        reached = current <= trigger
    else:
        return {"eligible": False, "reached": False, "reason": "invalid_side"}
    return {
        "eligible": True,
        "reached": bool(reached),
        "risk_distance": risk,
        "trigger_price": trigger,
        "reference_price": current,
        "risk_multiple": (abs(current - entry) / risk) if risk else 0.0,
    }


def _evaluate_manual_reversal_candle(side, candles, atr_value, rsi_value, adx_value, hist):
    """Pure TEST monitor rule: one decisive closed candle is a warning; two confirm."""
    if side not in ("COMPRA", "VENTA") or len(candles) < 11:
        return {"qualifies": False, "reason": "insufficient_data"}
    current = candles[-1]
    prior = candles[-11:-1]
    try:
        close = float(current["close"])
        open_price = float(current["open"])
        atr = float(atr_value or 0)
        rsi = float(rsi_value if rsi_value is not None else 50)
        adx = float(adx_value or 0)
        macd_hist = float(hist or 0)
        if side == "COMPRA":
            structure_break = close < min(float(c["low"]) for c in prior)
            momentum = rsi <= 42 and macd_hist < 0 and adx >= 20
        else:
            structure_break = close > max(float(c["high"]) for c in prior)
            momentum = rsi >= 58 and macd_hist > 0 and adx >= 20
        body = abs(close - open_price)
        strong_bar = atr > 0 and body >= 0.70 * atr
        return {
            "qualifies": bool(structure_break and strong_bar and momentum),
            "structure_break": bool(structure_break),
            "strong_bar": bool(strong_bar),
            "opposite_momentum": bool(momentum),
        }
    except (KeyError, TypeError, ValueError):
        return {"qualifies": False, "reason": "invalid_candle_data"}



def _evaluate_adverse_trade_risk(side, entry_price, stop_loss, bid, ask):
    """Measure adverse movement against initial risk using the correct quote side."""
    try:
        entry, stop, bid_price, ask_price = map(float, (entry_price, stop_loss, bid, ask))
    except (TypeError, ValueError):
        return {"eligible": False, "reason": "invalid_prices"}
    if not all(math.isfinite(v) and v > 0 for v in (entry, stop, bid_price, ask_price)):
        return {"eligible": False, "reason": "invalid_prices"}
    if ask_price < bid_price:
        return {"eligible": False, "reason": "invalid_quote"}
    side = str(side or "").upper()
    if side == "COMPRA":
        if stop >= entry:
            return {"eligible": False, "reason": "stop_not_below_entry"}
        risk = entry - stop
        current = bid_price
        adverse_distance = max(entry - current, 0.0)
        stop_distance = max(current - stop, 0.0)
    elif side == "VENTA":
        if stop <= entry:
            return {"eligible": False, "reason": "stop_not_above_entry"}
        risk = stop - entry
        current = ask_price
        adverse_distance = max(current - entry, 0.0)
        stop_distance = max(stop - current, 0.0)
    else:
        return {"eligible": False, "reason": "invalid_side"}
    adverse_r = adverse_distance / risk if risk else 0.0
    return {
        "eligible": True,
        "reference_price": current,
        "risk_distance": risk,
        "adverse_distance": adverse_distance,
        "adverse_r": adverse_r,
        "distance_to_stop": stop_distance,
        "early_warning": adverse_r >= 0.25,
        "sl_proximity": adverse_r >= 0.75,
        "reference_crossed_stop": adverse_r >= 1.0,
    }


def _send_test_trade_one_shot(trade, state_column, title, body, event_type, tag, extra_data=None):
    """Atomically claim and send one TEST push per trade/event; never sends orders."""
    allowed_columns = {
        "adverse_warning_sent_at",
        "sl_proximity_alert_sent_at",
        "monitor_data_issue_alert_sent_at",
    }
    if state_column not in allowed_columns:
        return "invalid_state_column"
    claimed_at = datetime.now(timezone.utc).isoformat()
    claim = requests.patch(
        SUPABASE_URL + "/rest/v1/gss_test_active_trades",
        params={"id":"eq."+trade["id"], "status":"eq.ACTIVE", state_column:"is.null"},
        headers={**supabase_headers(), "Prefer":"return=representation"},
        json={state_column:claimed_at},
        timeout=12,
    )
    if claim.status_code not in (200, 204):
        return "alert_claim_error"
    claimed_rows = claim.json() if claim.status_code == 200 else []
    if not claimed_rows:
        return "already_sent_or_trade_inactive"
    subscription = _test_registered_subscription(trade["owner_endpoint"])
    if not subscription:
        requests.patch(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"id":"eq."+trade["id"], state_column:"eq."+claimed_at},
            headers={**supabase_headers(), "Prefer":"return=minimal"},
            json={state_column:None}, timeout=12,
        )
        return "device_subscription_missing"
    payload = {
        "title": title,
        "body": body,
        "tag": tag + "-" + trade["id"],
        "url": "https://global-signal-push-test-panel.onrender.com/panel_escaner_vantage.html?view=scanner&trade_tracking=1",
        "data": {
            "event_type": event_type,
            "trade_id": trade["id"],
            "symbol": trade["symbol"],
            "timeframe": trade["timeframe"],
            "side": trade["side"],
            "provider": "biquote",
            "execution_price": False,
            "orders_sent": False,
            **(extra_data or {}),
        },
    }
    try:
        send_web_push(subscription, payload)
    except Exception as exc:
        if _push_subscription_is_stale(exc):
            _remove_push_subscription(trade["owner_endpoint"])
            requests.patch(
                SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                params={"id":"eq."+trade["id"], state_column:"eq."+claimed_at},
                headers={**supabase_headers(), "Prefer":"return=minimal"},
                json={state_column:None}, timeout=12,
            )
            return "device_subscription_stale"
        requests.patch(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"id":"eq."+trade["id"], state_column:"eq."+claimed_at},
            headers={**supabase_headers(), "Prefer":"return=minimal"},
            json={state_column:None}, timeout=12,
        )
        raise
    return "alert_sent"


def _record_test_trade_quote_health(trade, status, reference_price=None, adverse_r=None):
    """Persist the latest TEST reference-quote check for truthful panel health."""
    checked_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "last_quote_check_at": checked_at,
        "last_quote_status": status,
        "last_reference_price": reference_price,
        "last_adverse_r": adverse_r,
    }
    response = requests.patch(
        SUPABASE_URL + "/rest/v1/gss_test_active_trades",
        params={"id":"eq."+trade["id"],"status":"eq.ACTIVE"},
        headers={**supabase_headers(),"Prefer":"return=minimal"},
        json=payload, timeout=12,
    )
    if response.status_code not in (200,204):
        app.logger.warning("No se pudo guardar estado de cotización TEST trade_id=%s status=%s http=%s",
                           trade.get("id"), status, response.status_code)
        return False
    return True


def monitor_test_manual_trades(check_candles=True, check_quotes=True):
    """Cron-side monitor: two consecutive closed-bar reversal confirmations before push."""
    try:
        active = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_active_trades",
            params={"select":"id,owner_endpoint,symbol,timeframe,side,entry_price,stop_loss,status,last_checked_candle_time,reversal_confirmations,reversal_warning_sent_at,be_alert_sent_at,adverse_warning_sent_at,sl_proximity_alert_sent_at,monitor_data_issue_alert_sent_at",
                    "status":"eq.ACTIVE","limit":"100"},
            headers=supabase_headers(), timeout=15,
        )
        if active.status_code != 200:
            return [{"status":"active_trade_read_error"}]
        outcomes = []
        for trade in active.json():
            interval = trade["timeframe"]
            quote_monitor_details = {"quote_status":"not_checked"}
            try:
                if check_quotes:
                    # Check live reference Bid/Ask on every cron pass. This adds an
                    # intrabar adverse-risk warning; closed-candle reversal checks remain separate.
                    try:
                        if not market_session(trade["symbol"])["open"]:
                            _record_test_trade_quote_health(trade, "market_closed")
                            quote_monitor_details = {"quote_status":"market_closed"}
                        else:
                            tick = fetch_biquote_research_tick(trade["symbol"])
                            adverse = _evaluate_adverse_trade_risk(
                                trade["side"], trade["entry_price"], trade["stop_loss"],
                                tick.get("bid"), tick.get("ask")
                            )
                            if adverse.get("eligible"):
                                _record_test_trade_quote_health(
                                    trade, "fresh_reference_quote",
                                    adverse["reference_price"], adverse["adverse_r"]
                                )
                                quote_monitor_details = {
                                    "quote_status":"fresh_reference_quote",
                                    "reference_price":adverse["reference_price"],
                                    "adverse_r":round(adverse["adverse_r"],4),
                                    "early_warning_threshold_met":adverse["early_warning"],
                                    "sl_proximity_threshold_met":adverse["sl_proximity"],
                                    "distance_to_stop":round(adverse["distance_to_stop"],4),
                                }
                                if adverse.get("early_warning") and not trade.get("adverse_warning_sent_at"):
                                    risk_r = adverse["adverse_r"]
                                    alert_status = _send_test_trade_one_shot(
                                        trade, "adverse_warning_sent_at",
                                        "⚠️ OPERACIÓN EN CONTRA · REVISA MT5",
                                        f"XAU/USD · {trade['side']} {interval}. BiQuote de referencia muestra un movimiento adverso de {risk_r:.2f}R desde la entrada. Revisa el riesgo y el SL directamente en Vantage MT5. No es precio de ejecución.",
                                        "ADVERSE_MOVE_025R", "gss-adverse-warning",
                                        {"reference_price":adverse["reference_price"],"adverse_r":risk_r,
                                         "entry_price":trade["entry_price"],"stop_loss":trade["stop_loss"]}
                                    )
                                    outcomes.append({"trade_id":trade["id"],"status":alert_status,"stage":"adverse_025r"})
                                if adverse.get("sl_proximity") and not trade.get("sl_proximity_alert_sent_at"):
                                    crossed = adverse.get("reference_crossed_stop")
                                    title = "🚨 REFERENCIA SUPERÓ EL NIVEL SL · VERIFICA MT5" if crossed else "🔴 PRECIO CERCA DEL SL · REVISA MT5"
                                    body = (
                                        f"XAU/USD · {trade['side']} {interval}. La cotización BiQuote de referencia "
                                        f"{'ha superado' if crossed else 'está cerca de'} tu nivel SL ({float(trade['stop_loss']):.3f}). "
                                        "Comprueba inmediatamente el estado real de la operación en Vantage MT5. "
                                        "Gedeón no puede confirmar ejecución ni modificar órdenes."
                                    )
                                    alert_status = _send_test_trade_one_shot(
                                        trade, "sl_proximity_alert_sent_at", title, body,
                                        "SL_PROXIMITY_REFERENCE", "gss-sl-proximity",
                                        {"reference_price":adverse["reference_price"],
                                         "adverse_r":adverse["adverse_r"],
                                         "distance_to_stop":adverse["distance_to_stop"],
                                         "reference_crossed_stop":crossed,
                                         "stop_loss":trade["stop_loss"]}
                                    )
                                    outcomes.append({"trade_id":trade["id"],"status":alert_status,"stage":"sl_proximity"})
                            if not trade.get("be_alert_sent_at") and trade.get("stop_loss") is not None:
                                be_check = _evaluate_break_even_1r(
                                    trade["side"], trade["entry_price"], trade["stop_loss"],
                                    tick.get("bid"), tick.get("ask")
                                )
                                if be_check.get("eligible") and be_check.get("reached"):
                                    claimed_at = datetime.now(timezone.utc).isoformat()
                                    claim = requests.patch(
                                        SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                                        params={"id":"eq."+trade["id"],"status":"eq.ACTIVE","be_alert_sent_at":"is.null"},
                                        headers={**supabase_headers(),"Prefer":"return=representation"},
                                        json={"be_alert_sent_at":claimed_at},
                                        timeout=12,
                                    )
                                    if claim.status_code != 200:
                                        outcomes.append({"trade_id":trade["id"],"status":"be_alert_claim_error"})
                                    elif claim.json():
                                        subscription = _test_registered_subscription(trade["owner_endpoint"])
                                        if not subscription:
                                            requests.patch(
                                                SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                                                params={"id":"eq."+trade["id"],"be_alert_sent_at":"eq."+claimed_at},
                                                headers={**supabase_headers(),"Prefer":"return=minimal"},
                                                json={"be_alert_sent_at":None}, timeout=12,
                                            )
                                            outcomes.append({"trade_id":trade["id"],"status":"device_subscription_missing","stage":"break_even"})
                                        else:
                                            try:
                                                send_web_push(subscription,{
                                                    "title":"🟢 +1R ALCANZADO · REVISA BREAK EVEN",
                                                    "body":f"XAU/USD · {trade['side']} en seguimiento {interval}. BiQuote de referencia alcanzó +1R (nivel orientativo {be_check['trigger_price']:.3f}). Verifica tu precio real y costes en Vantage MT5; si procede, considera ajustar el SL a BE neto. Gedeón no modifica órdenes.",
                                                    "tag":"gss-break-even-1r-"+trade["id"],
                                                    "url":"https://global-signal-push-test-panel.onrender.com/panel_escaner_vantage.html?view=scanner&trade_tracking=1",
                                                    "data":{"event_type":"BREAK_EVEN_1R","trade_id":trade["id"],"symbol":"XAU/USD",
                                                            "timeframe":interval,"side":trade["side"],"entry_price":trade["entry_price"],
                                                            "initial_stop_loss":trade["stop_loss"],"trigger_price":be_check["trigger_price"],
                                                            "reference_price":be_check["reference_price"],"risk_multiple":1,
                                                            "provider":"biquote","execution_price":False,"orders_sent":False}
                                                })
                                                outcomes.append({"trade_id":trade["id"],"status":"break_even_1r_alert_sent","trigger_price":be_check["trigger_price"]})
                                            except Exception as exc:
                                                if _push_subscription_is_stale(exc):
                                                    _remove_push_subscription(trade["owner_endpoint"])
                                                    outcomes.append({"trade_id":trade["id"],"status":"device_subscription_stale","stage":"break_even"})
                                                else:
                                                    requests.patch(
                                                        SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                                                        params={"id":"eq."+trade["id"],"be_alert_sent_at":"eq."+claimed_at},
                                                        headers={**supabase_headers(),"Prefer":"return=minimal"},
                                                        json={"be_alert_sent_at":None}, timeout=12,
                                                    )
                                                    raise
                    except Exception:
                        app.logger.exception("No se pudo evaluar cotización de riesgo TEST trade_id=%s",trade.get("id"))
                        _record_test_trade_quote_health(trade, "reference_quote_unavailable")
                        quote_monitor_details = {"quote_status":"reference_quote_unavailable"}
                        outcomes.append({"trade_id":trade.get("id"),"status":"reference_quote_unavailable"})

                if not check_candles:
                    outcomes.append({"trade_id":trade["id"],"status":"quote_monitor_only",**quote_monitor_details})
                    continue

                with app.test_client() as client:
                    token = access_serializer().dumps({"access":True})
                    response = client.get("/api/analysis",
                        query_string={"symbol":"XAU/USD","interval":interval},
                        headers={"Authorization":"Bearer "+token})
                if response.status_code != 200:
                    issue_status = _send_test_trade_one_shot(
                        trade, "monitor_data_issue_alert_sent_at",
                        "⚠️ SEGUIMIENTO SIN DATOS · REVISA MT5",
                        "Gedeón no pudo obtener velas recientes para vigilar esta operación. El seguimiento automático no está garantizado; comprueba MT5 directamente.",
                        "MONITOR_DATA_UNAVAILABLE", "gss-monitor-data-issue"
                    )
                    outcomes.append({"trade_id":trade["id"],"status":"analysis_unavailable","alert":issue_status})
                    continue
                data = response.get_json() or {}
                candles = data.get("recent_candles") or []
                candle_time = str(data.get("candle_time") or "")
                try:
                    candle_age = float(data.get("candle_age_minutes"))
                except (TypeError, ValueError):
                    candle_age = float("inf")
                timeframe_minutes = {"5min":5,"15min":15,"30min":30}.get(interval)
                max_monitor_age = (timeframe_minutes + 3) if timeframe_minutes else 0
                if len(candles) < 15 or not candle_time or candle_age > max_monitor_age:
                    issue_status = _send_test_trade_one_shot(
                        trade, "monitor_data_issue_alert_sent_at",
                        "⚠️ VELAS DESACTUALIZADAS · REVISA MT5",
                        f"Gedeón no recibió velas M15/M5 recientes para el seguimiento (edad informada: {candle_age:.1f} min). No confíes en la vigilancia automática hasta recuperar datos frescos.",
                        "MONITOR_DATA_STALE", "gss-monitor-data-stale",
                        {"candle_age_minutes":candle_age,"candle_time":candle_time}
                    )
                    outcomes.append({"trade_id":trade["id"],"status":"stale_or_insufficient_candles","alert":issue_status,"candle_age_minutes":candle_age})
                    continue
                if trade.get("monitor_data_issue_alert_sent_at"):
                    requests.patch(
                        SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                        params={"id":"eq."+trade["id"],"status":"eq.ACTIVE"},
                        headers={**supabase_headers(),"Prefer":"return=minimal"},
                        json={"monitor_data_issue_alert_sent_at":None}, timeout=12,
                    )
                if candle_time == trade.get("last_checked_candle_time"):
                    outcomes.append({"trade_id":trade["id"],"status":"same_closed_candle","candle_age_minutes":candle_age})
                    continue
                # Require a decisive close beyond the previous 10-bar swing,
                # a large opposite candle body, and opposite momentum.
                reversal_check = _evaluate_manual_reversal_candle(
                    trade["side"], candles, data.get("atr14"), data.get("rsi14"),
                    data.get("adx14"), data.get("macd_histogram")
                )
                confirmed = reversal_check["qualifies"]
                count = int(trade.get("reversal_confirmations") or 0)+1 if confirmed else 0
                update = requests.patch(
                    SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                    params={"id":"eq."+trade["id"],"status":"eq.ACTIVE"},
                    headers={**supabase_headers(),"Prefer":"return=minimal"},
                    json={
                    "last_checked_candle_time":candle_time,
                    "reversal_confirmations":count,
                    "reversal_warning_sent_at": None if count == 0 else trade.get("reversal_warning_sent_at"),
                },
                    timeout=12,
                )
                if update.status_code not in (200,204):
                    outcomes.append({"trade_id":trade["id"],"status":"state_update_error"})
                    continue
                if count == 1 and not trade.get("reversal_warning_sent_at"):
                    subscription = _test_registered_subscription(trade["owner_endpoint"])
                    if not subscription:
                        outcomes.append({"trade_id":trade["id"],"status":"device_subscription_missing","stage":"warning"})
                        continue
                    try:
                        send_web_push(subscription,{
                            "title":"⚠️ POSIBLE GIRO · REVISA MT5",
                            "body":f"XAU/USD · {('COMPRA' if trade['side']=='COMPRA' else 'VENTA')} en seguimiento {interval}. Una vela cerrada cumple las condiciones de giro contrario. Es un aviso preventivo, aún no confirmado; revisa tu riesgo y el SL en MT5.",
                            "tag":"gss-reversal-warning-"+trade["id"],
                            "url":"https://global-signal-push-test-panel.onrender.com/panel_escaner_vantage.html?view=scanner&trade_tracking=1",
                            "data":{"event_type":"ALERTA_PREVENTIVA_GIRO","trade_id":trade["id"],"symbol":"XAU/USD",
                                    "timeframe":interval,"side":trade["side"],"orders_sent":False}
                        })
                    except Exception as exc:
                        if _push_subscription_is_stale(exc):
                            _remove_push_subscription(trade["owner_endpoint"])
                            outcomes.append({"trade_id":trade["id"],"status":"device_subscription_stale","stage":"warning"})
                            continue
                        raise
                    warning_update = requests.patch(
                        SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                        params={"id":"eq."+trade["id"],"status":"eq.ACTIVE"},
                        headers={**supabase_headers(),"Prefer":"return=minimal"},
                        json={"reversal_warning_sent_at":datetime.now(timezone.utc).isoformat()},
                        timeout=12,
                    )
                    if warning_update.status_code not in (200,204):
                        outcomes.append({"trade_id":trade["id"],"status":"warning_state_update_error"})
                        continue
                    outcomes.append({"trade_id":trade["id"],"status":"reversal_warning_sent","confirmations":1})
                    continue
                if count < 2:
                    outcomes.append({"trade_id":trade["id"],"status":"reversal_not_confirmed","confirmations":count})
                    continue
                subscription = _test_registered_subscription(trade["owner_endpoint"])
                if not subscription:
                    outcomes.append({"trade_id":trade["id"],"status":"device_subscription_missing","stage":"confirmed"})
                    continue
                try:
                    send_web_push(subscription,{
                        "title":"🔴 GIRO CONFIRMADO · REVISA CIERRE",
                        "body":f"XAU/USD · {('COMPRA' if trade['side']=='COMPRA' else 'VENTA')} en seguimiento {interval}. Dos velas cerradas confirman ruptura y momentum contrario. Revisa MT5; Gedeón no cierra operaciones.",
                        "tag":"gss-close-"+trade["id"],
                        "url":"https://global-signal-push-test-panel.onrender.com/panel_escaner_vantage.html?view=scanner&trade_tracking=1",
                        "data":{"event_type":"ALERTA_CIERRE","trade_id":trade["id"],"symbol":"XAU/USD",
                                "timeframe":interval,"side":trade["side"],"orders_sent":False}
                    })
                except Exception as exc:
                    if _push_subscription_is_stale(exc):
                        _remove_push_subscription(trade["owner_endpoint"])
                        outcomes.append({"trade_id":trade["id"],"status":"device_subscription_stale","stage":"confirmed"})
                        continue
                    raise
                requests.patch(
                    SUPABASE_URL + "/rest/v1/gss_test_active_trades",
                    params={"id":"eq."+trade["id"],"status":"eq.ACTIVE"},
                    headers={**supabase_headers(),"Prefer":"return=minimal"},
                    json={"status":"CLOSE_ALERT_SENT","close_alert_sent_at":datetime.now(timezone.utc).isoformat()},
                    timeout=12,
                )
                outcomes.append({"trade_id":trade["id"],"status":"close_alert_sent"})
            except Exception:
                app.logger.exception("Error en seguimiento manual TEST trade_id=%s",trade.get("id"))
                outcomes.append({"trade_id":trade.get("id"),"status":"monitor_error"})
        return outcomes
    except Exception:
        app.logger.exception("No se pudo ejecutar el monitor manual TEST.")
        return [{"status":"monitor_error"}]


@app.route("/api/trades/monitor", methods=["POST"])
def trade_risk_monitor_scan():
    """One-minute TEST-only reference-quote monitor; does not run signal scanning."""
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({"error":"El monitor requiere BiQuote en TEST.","signals_activated":False,"orders_sent":False}), 503
    supplied = request.headers.get("X-Scanner-Cron-Secret", "")
    secret_authorized = bool(
        SIGNAL_CRON_SECRET and hmac.compare_digest(supplied, SIGNAL_CRON_SECRET)
    )
    authorization = request.headers.get("Authorization", "")
    oidc_authorized = (
        authorization.startswith("Bearer ")
        and verify_github_actions_oidc(authorization[7:].strip())
    )
    if not (secret_authorized or oidc_authorized):
        return jsonify({"error":"No autorizado."}), 401
    results = monitor_test_manual_trades(check_candles=False, check_quotes=True)
    return jsonify({
        "ok": True,
        "status": "trade_risk_monitor_only",
        "trade_monitor": results,
        "signals_activated": False,
        "orders_sent": False,
    }), 200



@app.route("/api/push/scan", methods=["POST"])
def push_scan():
    # This scanner is enabled only in the dedicated BiQuote TEST service.
    # BiQuote remains reference-only: no Vantage execution price and no orders.
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({
            "error": "El escáner automático requiere BiQuote en TEST.",
            "data_mode": DATA_MODE,
            "signals_activated": False,
            "orders_sent": False,
        }), 503
    supplied = request.headers.get("X-Scanner-Cron-Secret", "")
    secret_authorized = bool(
        SIGNAL_CRON_SECRET and hmac.compare_digest(supplied, SIGNAL_CRON_SECRET)
    )
    authorization = request.headers.get("Authorization", "")
    oidc_authorized = (
        authorization.startswith("Bearer ")
        and verify_github_actions_oidc(authorization[7:].strip())
    )
    if not (secret_authorized or oidc_authorized):
        return jsonify({"error": "No autorizado."}), 401
    # Safety gate: no trading alerts until the live provider has been checked
    # against the user's Vantage MT5 Bid/Ask feed and explicitly enabled in TEST.
    if not TEST_PUSH_ALERTS_ENABLED:
        trade_monitor_results = monitor_test_manual_trades()
        return jsonify({
            "ok": True,
            "status": "push_alerts_paused",
            "reason": "A la espera de verificar la paridad de precios con Vantage MT5.",
            "signals_activated": False,
            "orders_sent": False,
            "alerts_sent": 0,
            "trade_monitor": trade_monitor_results,
        }), 200

    scan_started_at = datetime.now(timezone.utc).isoformat()
    app.logger.info("TEST push scan started at %s", scan_started_at)
    # Notificaciones TEST: prealerta M15 y validación M15→M5; sin avisos de gestión.
    trade_monitor_results = []
    results = []
    sent_total = 0
    token = access_serializer().dumps({"access": True})
    # TEST only: M15 is the sole user-facing timeframe. M30 is context and M5 confirms.
    intervals = ["15min", "30min", "5min"]
    symbols = ["XAU/USD"]
    m15_prealert_context = None
    m30_context = None

    # Reutiliza el mismo endpoint de análisis que consume el panel.
    # Pausa entre consultas para no superar de golpe el límite del proveedor.
    import time
    with app.test_client() as client:
        for index, (symbol, interval) in enumerate(
            (pair for interval in intervals for pair in [(s, interval) for s in symbols])
        ):
            session = market_session(symbol)
            if not session["open"]:
                results.append({
                    "symbol": symbol, "interval": interval,
                    "status": "market_closed",
                    "detail": "Mercado cerrado: no se analiza ni se envían alertas."
                })
                if index < 8:
                    time.sleep(8)
                continue

            response = client.get(
                "/api/analysis",
                query_string={"symbol": symbol, "interval": interval},
                headers={"Authorization": "Bearer " + token},
            )
            if response.status_code != 200:
                results.append({
                    "symbol": symbol, "interval": interval,
                    "status": "analysis_error",
                    "detail": (response.get_json(silent=True) or {}).get("error", "Error de análisis"),
                })
            else:
                data = response.get_json() or {}
                cross_timeframe_confirmation = False
                trade_direction = data.get("signal") or "ESPERAR"
                already_validated_same_candle = False

                # M30 is context only: it never creates or sends an independent alert.
                if interval == "30min":
                    m30_context = {
                        "primary_bias": data.get("primary_bias"),
                        "candle_age_minutes": data.get("candle_age_minutes"),
                        "candle_time": data.get("candle_time"),
                    }
                    results.append({
                        "symbol": symbol, "interval": "30min",
                        "status": "internal_context_only",
                        "primary_bias": m30_context["primary_bias"],
                        "candle_age_minutes": m30_context["candle_age_minutes"],
                    })
                    continue

                if interval == "15min":
                    # Read the persisted M15 lifecycle on every scan so a validated
                    # opportunity cannot fall back to PREPARAR and notify twice.
                    saved_row = None
                    saved_state_ok = False
                    try:
                        saved = requests.get(
                            SUPABASE_URL + "/rest/v1/signal_alerts",
                            params={
                                "select": "direction,created_at,fingerprint",
                                "market": "eq." + symbol,
                                "timeframe": "eq.15min",
                                "order": "created_at.desc",
                                "limit": "1",
                            },
                            headers=supabase_headers(),
                            timeout=12,
                        )
                        if saved.status_code == 200:
                            saved_state_ok = True
                            if saved.json():
                                saved_row = saved.json()[0]
                    except Exception:
                        saved_state_ok = False
                        app.logger.exception("No se pudo recuperar el estado M15 persistido en TEST.")
                    if not saved_state_ok:
                        results.append({
                            "symbol": symbol, "interval": "15min",
                            "status": "m15_lifecycle_state_unavailable",
                        })
                        continue

                    fresh_context = build_m15_prealert_context(data)
                    # Keep one immutable M15 plan active until it is validated,
                    # cancelled, or expired. Do not replace it with a fresh plan
                    # on every new M15 candle: that creates a stream of BUY/SELL
                    # preparation pushes while M5 is still evaluating the first one.
                    saved_active_context = restore_m15_prealert_context(
                        saved_row.get("fingerprint") if saved_row else None,
                        saved_row.get("direction") if saved_row else None,
                        max_age_minutes=10,
                    )
                    active_prealert_invalidation_reason = prealert_invalidation_reason(
                        saved_active_context, data
                    )
                    if saved_active_context is not None:
                        fresh_context = None
                    current_m15_candle = str(data.get("candle_time") or "")
                    already_validated_same_candle = bool(
                        saved_row
                        and str(saved_row.get("direction") or "").startswith("ENTRADA_VALIDADA_")
                        and current_m15_candle
                        and str(saved_row.get("fingerprint") or "").endswith("|" + current_m15_candle)
                    )
                    if already_validated_same_candle:
                        m15_prealert_context = None
                        direction = saved_row["direction"]
                    else:
                        # Check the live reference quote for BOTH a newly detected
                        # prealert and a restored persisted prealert. Otherwise a
                        # crossed level could be resurrected from storage and sent.
                        prealert_quote = {}
                        saved_is_prealert = bool(
                            saved_row
                            and str(saved_row.get("direction") or "").startswith("PREPARAR_")
                        )
                        if fresh_context or saved_is_prealert:
                            try:
                                prealert_quote = fetch_biquote_research_tick(symbol)
                            except Exception:
                                prealert_quote = {}
                        if fresh_context and not prealert_entry_not_crossed(fresh_context, prealert_quote):
                            fresh_context = None
                        if fresh_context:
                            m15_prealert_context = fresh_context
                        else:
                            m15_prealert_context = restore_m15_prealert_context(
                                saved_row.get("fingerprint") if saved_row else None,
                                saved_row.get("direction") if saved_row else None,
                                max_age_minutes=10,
                            )
                            if (
                                m15_prealert_context
                                and not prealert_entry_not_crossed(m15_prealert_context, prealert_quote)
                            ):
                                m15_prealert_context = None
                        terminal_prealert_reason = None
                        if m15_prealert_context:
                            direction = "PREPARAR_" + (
                                "COMPRA" if m15_prealert_context["side"] == "BUY" else "VENTA"
                            )
                            data["planned_entry"] = m15_prealert_context["entry"]
                            data["planned_stop_loss"] = m15_prealert_context["stop_loss"]
                            data["planned_take_profit"] = m15_prealert_context["take_profit"]
                        elif (
                            saved_row
                            and str(saved_row.get("direction") or "").startswith("ENTRADA_VALIDADA_")
                            and current_m15_candle
                            and str(saved_row.get("fingerprint") or "").endswith("|" + current_m15_candle)
                        ):
                            direction = saved_row["direction"]
                        elif saved_is_prealert:
                            # Recover the immutable plan even after its 20-minute
                            # validation window, solely to notify its terminal state.
                            try:
                                raw_fingerprint = str(saved_row.get("fingerprint") or "")
                                raw_context = json.loads(raw_fingerprint.split("M15_PREALERT|", 1)[1])
                                raw_side = raw_context.get("side")
                                raw_candle = datetime.fromisoformat(
                                    str(raw_context.get("candle_time") or "").replace("Z", "+00:00")
                                )
                                if raw_candle.tzinfo is None:
                                    raw_candle = raw_candle.replace(tzinfo=timezone.utc)
                                # candle_time is the M15 candle OPEN; the alert
                                # lifecycle starts when that 15-minute candle closes.
                                candle_close = raw_candle.astimezone(timezone.utc) + timedelta(minutes=15)
                                age_minutes = (
                                    datetime.now(timezone.utc) - candle_close
                                ).total_seconds() / 60.0
                                # A terminal alert must point to the exact persisted prealert.
                                # Allow only a short 10-minute grace after expiry so a delayed
                                # scan can report it; never expire an old prealert resurrected
                                # after the cron was paused or after a later candle appeared.
                                expirable_context = restore_expirable_m15_prealert_context(
                                    saved_row.get("fingerprint") if saved_row else None,
                                    saved_row.get("direction") if saved_row else None,
                                    min_age_minutes=10,
                                    max_age_minutes=20,
                                )
                                if expirable_context and raw_side in ("BUY", "SELL"):
                                    saved_active_context = expirable_context
                                    candle_time = str(expirable_context["candle_time"])
                                    direction = "PREALERTA_EXPIRADA"
                                    terminal_prealert_reason = "La prealerta M15 cumplió 10 minutos sin confirmación M5."
                                elif (
                                    raw_side in ("BUY", "SELL")
                                    and prealert_quote.get("accepted") is True
                                    and float(prealert_quote.get("quote_age_seconds", 9999)) <= 60
                                ):
                                    current_quote = float(
                                        prealert_quote["ask"] if raw_side == "BUY" else prealert_quote["bid"]
                                    )
                                    raw_entry = float(raw_context["entry"])
                                    crossed = current_quote >= raw_entry if raw_side == "BUY" else current_quote <= raw_entry
                                    if crossed:
                                        direction = "PREALERTA_CANCELADA"
                                        terminal_prealert_reason = "El precio ya cruzó el nivel M15 sin validación M5."
                                    else:
                                        direction = "ESPERAR"
                                else:
                                    direction = "ESPERAR"
                            except (KeyError, TypeError, ValueError, IndexError):
                                direction = "ESPERAR"
                        else:
                            direction = "ESPERAR"

                    if active_prealert_invalidation_reason:
                        m15_prealert_context = None
                        direction = "PREALERTA_CANCELADA"
                        terminal_prealert_reason = active_prealert_invalidation_reason

                    outcome_result = resolve_pending_signal_outcomes(
                        symbol, "15min", data.get("recent_candles", [])
                    )
                    candle_time = str(
                        m15_prealert_context["candle_time"]
                        if m15_prealert_context else data.get("candle_time") or ""
                    )

                elif interval == "5min":
                    # M5 can only validate an active M15 opportunity. It can never
                    # create a standalone alert or replace the M15 entry/SL/TP.
                    if not m15_prealert_context:
                        results.append({
                            "symbol": symbol, "interval": "5min",
                            "status": "internal_m5_no_active_m15_prealert",
                        })
                        continue
                    try:
                        quote_check = fetch_biquote_research_tick(symbol)
                    except Exception:
                        quote_check = {}
                    confirmation = evaluate_m15_confirmation(
                        m15_prealert_context, data, m30_context, quote_check
                    )
                    if not confirmation.get("valid"):
                        # TEST-only evidence: expose the exact M5/M30/quote inputs
                        # that caused the lifecycle rejection. No strategy gates,
                        # levels, or production services are changed by diagnostics.
                        structure = data.get("structure") if isinstance(data.get("structure"), dict) else {}
                        quote_age = quote_check.get("quote_age_seconds")
                        try:
                            quote_age = float(quote_age) if quote_age is not None else None
                        except (TypeError, ValueError):
                            quote_age = None
                        try:
                            m5_age = float(data.get("candle_age_minutes"))
                        except (TypeError, ValueError):
                            m5_age = None
                        m30_diagnostics = {}
                        if isinstance(m30_context, dict):
                            m30_diagnostics = {
                                "primary_bias": m30_context.get("primary_bias"),
                                "candle_age_minutes": m30_context.get("candle_age_minutes"),
                                "mtf": m30_context.get("mtf"),
                            }
                        results.append({
                            "symbol": symbol, "interval": "5min",
                            "status": "internal_m5_waiting_or_late",
                            "reason": confirmation.get("reason"),
                            "diagnostics": {
                                "m15_side": m15_prealert_context.get("side"),
                                "m15_entry": m15_prealert_context.get("entry"),
                                "m15_age_minutes": m15_prealert_context.get("age_minutes"),
                                "m5": {
                                    "signal": data.get("signal"),
                                    "pre_signal": data.get("pre_signal"),
                                    "pre_signal_side": data.get("pre_signal_side"),
                                    "primary_bias": data.get("primary_bias"),
                                    "score": data.get("score"),
                                    "score_max": data.get("score_max"),
                                    "structure": {
                                        "type": structure.get("type"),
                                        "direction": structure.get("direction"),
                                        "near_direction": structure.get("near_direction"),
                                        "distance_atr": structure.get("distance_atr"),
                                    },
                                    "structure_trigger": data.get("structure_trigger"),
                                    "candle_age_minutes": m5_age,
                                    "status_code": data.get("status_code"),
                                    "confirmation_missing": data.get("confirmation_missing"),
                                    "wait_diagnostics": data.get("wait_diagnostics"),
                                    "side_diagnostics": data.get("side_diagnostics"),
                                },
                                "m30": m30_diagnostics,
                                "quote": {
                                    "accepted": quote_check.get("accepted"),
                                    "quote_age_seconds": quote_age,
                                    "bid": quote_check.get("bid"),
                                    "ask": quote_check.get("ask"),
                                    "provider": quote_check.get("provider"),
                                },
                            },
                        })
                        continue

                    # Do not create a validation/history record unless the exact
                    # M15 prealert was durably saved and is still recent.
                    prealert_state = requests.get(
                        SUPABASE_URL + "/rest/v1/signal_alerts",
                        params={
                            "select": "direction,created_at,fingerprint",
                            "market": "eq." + symbol,
                            "timeframe": "eq.15min",
                            "order": "created_at.desc",
                            "limit": "1",
                        },
                        headers=supabase_headers(),
                        timeout=12,
                    )
                    try:
                        prealert_rows = prealert_state.json() if prealert_state.status_code == 200 else []
                    except ValueError:
                        prealert_rows = []
                    if not isinstance(prealert_rows, list) or not prealert_rows:
                        results.append({
                            "symbol": symbol, "interval": "5min",
                            "status": "m15_prealert_state_unavailable",
                        })
                        continue
                    prealert_row = prealert_rows[0]
                    expected_prealert = (
                        "PREPARAR_COMPRA" if m15_prealert_context["side"] == "BUY"
                        else "PREPARAR_VENTA"
                    )
                    persisted_context = restore_m15_prealert_context(
                        prealert_row.get("fingerprint"),
                        prealert_row.get("direction"),
                        max_age_minutes=10,
                    )
                    try:
                        persisted_at = datetime.fromisoformat(
                            str(prealert_row.get("created_at")).replace("Z", "+00:00")
                        )
                        if persisted_at.tzinfo is None:
                            persisted_at = persisted_at.replace(tzinfo=timezone.utc)
                        persisted_age = (
                            datetime.now(timezone.utc) - persisted_at.astimezone(timezone.utc)
                        ).total_seconds()
                    except (TypeError, ValueError):
                        persisted_age = float("inf")
                    minimum_lead_elapsed = prealert_minimum_lead_elapsed(
                        prealert_row.get("created_at"), scan_started_at, minimum_seconds=0
                    )
                    if not (
                        prealert_row.get("direction") == expected_prealert
                        and persisted_context is not None
                        and same_m15_plan(persisted_context, m15_prealert_context)
                        and -60 <= persisted_age <= 10 * 60
                        and minimum_lead_elapsed
                    ):
                        results.append({
                            "symbol": symbol, "interval": "5min",
                            "status": (
                                "m15_prealert_waiting_minimum_lead_time"
                                if not minimum_lead_elapsed
                                else "m15_prealert_not_current_for_validation"
                            ),
                            "minimum_lead_seconds": 240,
                        })
                        continue

                    cross_timeframe_confirmation = True
                    trade_direction = (
                        "COMPRA" if m15_prealert_context["side"] == "BUY" else "VENTA"
                    )
                    # Promote the validated event to the M15 lifecycle and freeze
                    # all displayed levels to the original M15 prealert.
                    data = dict(data)
                    data.update({
                        "signal": trade_direction,
                        "entry": confirmation["entry"],
                        "stop_loss": confirmation["stop_loss"],
                        "take_profit": confirmation["take_profit"],
                        "candle_time": confirmation["opportunity_candle_time"],
                        "planned_entry": confirmation["entry"],
                        "planned_entry_type": confirmation["entry_type"],
                        "planned_stop_loss": confirmation["stop_loss"],
                        "planned_take_profit": confirmation["take_profit"],
                        "reference_confirmation_price": confirmation["reference_price"],
                    })
                    interval = "15min"
                    candle_time = str(m15_prealert_context["candle_time"])
                    outcome_result = {"resolved": 0, "errors": 0}
                    direction = "ENTRADA_VALIDADA_" + trade_direction
                else:
                    results.append({
                        "symbol": symbol, "interval": interval,
                        "status": "unsupported_internal_timeframe",
                    })
                    continue

                # Asegurar el historial de la oportunidad M15; M5 solo confirma.
                candle_time = str(data.get("candle_time") or candle_time or "")
                if direction.startswith("ENTRADA_VALIDADA_") and not already_validated_same_candle:
                    signal_key = "|".join([symbol, interval, trade_direction, candle_time])
                    history_payload = {
                        "signal_key": signal_key,
                        "symbol": symbol,
                        "timeframe": interval,
                        "direction": trade_direction,
                        "entry_price": data.get("entry"),
                        "stop_loss": data.get("stop_loss"),
                        "take_profit": data.get("take_profit"),
                        "signal_at": datetime.now(timezone.utc).isoformat(),
                        "candle_time": data.get("candle_time"),
                        "status": "PENDIENTE",
                        "indicators": {
                            "data_provider": "biquote_reference_only",
                            "execution_price": False,
                            "ema20": data.get("ema20"),
                            "ema50": data.get("ema50"),
                            "rsi14": data.get("rsi14"),
                            "adx14": data.get("adx14"),
                            "atr14": data.get("atr14"),
                            "macd": data.get("macd"),
                            "macd_signal": data.get("macd_signal"),
                            "macd_histogram": data.get("macd_histogram"),
                            "bollinger_upper": data.get("bollinger_upper"),
                            "bollinger_middle": data.get("bollinger_middle"),
                            "bollinger_lower": data.get("bollinger_lower"),
                            "buy_score": data.get("buy_score"),
                            "sell_score": data.get("sell_score"),
                        },
                    }
                    history_response = requests.post(
                        SUPABASE_URL + "/rest/v1/signal_history?on_conflict=signal_key",
                        headers={
                            **supabase_headers(),
                            "Prefer": "resolution=ignore-duplicates,return=minimal",
                        },
                        json=history_payload,
                        timeout=15,
                    )
                    if history_response.status_code not in (200, 201, 204):
                        results.append({
                            "symbol": symbol, "interval": interval,
                            "status": "history_save_error",
                            "http_status": history_response.status_code,
                        })
                        continue

                    # Persist the actually M15→M5 validated decision separately from
                    # raw timeframe observations; this is the only validated label.
                    try:
                        import hashlib
                        validated_side = "BUY" if trade_direction == "COMPRA" else "SELL"
                        validated_context = {
                            "candle_time": data.get("candle_time"),
                            "primary_bias": data.get("primary_bias"),
                            "mtf": data.get("mtf") or {},
                            "regime": data.get("regime"),
                            "structure": data.get("structure") or {},
                            "recent_impulse_direction": data.get("recent_impulse_direction"),
                            "score": data.get("score"),
                            "buy_score": data.get("buy_score"),
                            "sell_score": data.get("sell_score"),
                            "side_diagnostics": data.get("side_diagnostics") or {},
                            "wait_diagnostics": data.get("wait_diagnostics") or {},
                            "rsi14": data.get("rsi14"),
                            "adx14": data.get("adx14"),
                            "atr14": data.get("atr14"),
                            "macd_histogram": data.get("macd_histogram"),
                            "price": data.get("price"),
                            "entry": data.get("entry"),
                            "stop_loss": data.get("stop_loss"),
                            "take_profit": data.get("take_profit"),
                            "provider": "biquote",
                            "reference_only": True,
                            "execution_price": False,
                        }
                        validated_identity = str(signal_key) + "|VALIDATED"
                        validated_case_key = hashlib.sha256(validated_identity.encode("utf-8")).hexdigest()
                        requests.post(
                            SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
                            params={"on_conflict": "case_key"},
                            headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                            json={
                                "case_key": validated_case_key,
                                "symbol": symbol,
                                "timeframe": "15min",
                                "decision_type": "VALIDATED",
                                "side": validated_side,
                                "strategy_version": os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
                                "data_source": "BIQUOTE_REFERENCE",
                                "context": validated_context,
                                "decision_reason": "Validación M15→M5 confirmada; resultado pendiente.",
                            },
                            timeout=5,
                        )
                    except Exception:
                        app.logger.exception("No se pudo guardar la decisión validada en memoria TEST.")

                # Consultar el último estado registrado para este mercado y temporalidad.
                # Así no se repite una alerta mientras COMPRA/VENTA siga vigente.
                state_response = requests.get(
                    SUPABASE_URL + "/rest/v1/signal_alerts",
                    params={
                        "select": "direction,created_at,fingerprint",
                        "market": "eq." + symbol,
                        "timeframe": "eq." + interval,
                        "order": "created_at.desc",
                        "limit": "1",
                    },
                    headers=supabase_headers(),
                    timeout=15,
                )
                if state_response.status_code != 200:
                    results.append({
                        "symbol": symbol, "interval": interval,
                        "status": "state_read_error"
                    })
                else:
                    previous_rows = state_response.json()
                    previous_direction = (
                        previous_rows[0].get("direction") if previous_rows else None
                    )

                    same_signal = previous_direction == direction
                    if same_signal and direction.startswith("PREPARAR_") and interval == "15min":
                        stored_context = restore_m15_prealert_context(
                            previous_rows[0].get("fingerprint") if previous_rows else None,
                            previous_direction,
                            max_age_minutes=10,
                        )
                        same_signal = bool(
                            stored_context
                            and m15_prealert_context
                            and stored_context.get("candle_time") == m15_prealert_context.get("candle_time")
                        )

                    if same_signal:
                        results.append({
                            "symbol": symbol, "interval": interval,
                            "status": "same_signal_no_notification",
                            "direction": direction,
                            "outcomes_resolved": outcome_result["resolved"],
                            "outcome_errors": outcome_result["errors"]
                        })
                    else:
                        # Stage 2 must follow the exact recent M15 prealert and side.
                        # M5/M30 are internal evidence only; the alert remains M15.
                        if direction.startswith("ENTRADA_VALIDADA_"):
                            expected_prealert = "PREPARAR_" + direction.removeprefix("ENTRADA_VALIDADA_")
                            previous_created = previous_rows[0].get("created_at") if previous_rows else None
                            prealert_is_recent = False
                            if previous_direction == expected_prealert and previous_created:
                                try:
                                    created_dt = datetime.fromisoformat(previous_created.replace("Z", "+00:00"))
                                    if created_dt.tzinfo is None:
                                        created_dt = created_dt.replace(tzinfo=timezone.utc)
                                    previous_context = restore_m15_prealert_context(
                                        previous_rows[0].get("fingerprint") if previous_rows else None,
                                        previous_direction,
                                        max_age_minutes=10,
                                    )
                                    prealert_is_recent = (
                                        previous_context is not None
                                        and m15_prealert_context is not None
                                        and same_m15_plan(previous_context, m15_prealert_context)
                                        and -60 <= (datetime.now(timezone.utc) - created_dt).total_seconds() <= 20 * 60
                                    )
                                except (TypeError, ValueError):
                                    prealert_is_recent = False
                            if not prealert_is_recent:
                                results.append({
                                    "symbol": symbol, "interval": interval,
                                    "status": "validated_without_matching_recent_prealert_no_notification",
                                    "direction": direction,
                                    "previous_direction": previous_direction,
                                    "required_previous_direction": expected_prealert,
                                })
                                continue

                        # El historial ya quedó asegurado arriba antes de leer/guardar el estado.
                        # El estado se guarda solo después de asegurar el historial.
                        # Si falla este paso, la inserción idempotente del historial
                        # permitirá reintentar el siguiente ciclo sin duplicar señales.
                        fingerprint = (
                            encode_m15_prealert_context(m15_prealert_context)
                            if interval == "15min"
                            and direction.startswith("PREPARAR_")
                            and m15_prealert_context
                            else "|".join([symbol, interval, direction, candle_time])
                        )
                        insert_response = requests.post(
                            SUPABASE_URL + "/rest/v1/signal_alerts?on_conflict=market,timeframe,fingerprint",
                            headers={
                                **supabase_headers(),
                                "Prefer": "resolution=ignore-duplicates,return=representation",
                            },
                            json={
                                "market": symbol,
                                "timeframe": interval,
                                "direction": direction,
                                "fingerprint": fingerprint,
                            },
                            timeout=15,
                        )
                        if insert_response.status_code not in (200, 201):
                            results.append({
                                "symbol": symbol, "interval": interval,
                                "status": "state_save_error",
                                "http_status": insert_response.status_code,
                            })
                            continue
                        if not insert_response.json():
                            results.append({
                                "symbol": symbol, "interval": interval,
                                "status": "duplicate_state"
                            })
                            continue
                        # Solo se notifican las dos etapas M15: PREALERTA y VALIDACIÓN.
                        # M5 y M30 nunca generan avisos independientes.
                        if direction == "ESPERAR":
                            results.append({
                                "symbol": symbol, "interval": interval,
                                "status": "state_reset_no_notification",
                                "previous_direction": previous_direction,
                            })
                            continue

                        is_terminal_prealert = direction in (
                            "PREALERTA_CANCELADA", "PREALERTA_EXPIRADA"
                        )
                        if is_terminal_prealert:
                            try:
                                import hashlib
                                terminal_context = saved_active_context or {}
                                terminal_side = terminal_context.get("side")
                                terminal_candle = str(terminal_context.get("candle_time") or candle_time or "")
                                terminal_type = "CANCELLED" if direction == "PREALERTA_CANCELADA" else "EXPIRED"
                                terminal_identity = "|".join((symbol, "15min", terminal_candle, terminal_type, str(terminal_side or "NONE")))
                                terminal_key = hashlib.sha256(terminal_identity.encode("utf-8")).hexdigest()
                                terminal_snapshot = dict(terminal_context)
                                terminal_snapshot["candle_time"] = terminal_candle
                                terminal_snapshot["terminal_reason"] = terminal_prealert_reason
                                terminal_snapshot["reference_only"] = True
                                terminal_snapshot["execution_price"] = False
                                requests.post(
                                    SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
                                    params={"on_conflict": "case_key"},
                                    headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                                    json={
                                        "case_key": terminal_key,
                                        "symbol": symbol,
                                        "timeframe": "15min",
                                        "decision_type": terminal_type,
                                        "side": terminal_side,
                                        "strategy_version": os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
                                        "data_source": "BIQUOTE_REFERENCE",
                                        "context": terminal_snapshot,
                                        "decision_reason": terminal_prealert_reason or direction,
                                    },
                                    timeout=5,
                                )
                            except Exception:
                                app.logger.exception("No se pudo guardar el fin de prealerta en memoria TEST.")
                        if not (
                            direction.startswith("PREPARAR_")
                            or direction.startswith("ENTRADA_VALIDADA_")
                            or is_terminal_prealert
                        ):
                            results.append({
                                "symbol": symbol, "interval": interval,
                                "status": "non_actionable_state_recorded_no_notification",
                                "direction": direction,
                            })
                            continue

                        # Solo se notifica una transición nueva a COMPRA o VENTA.
                        price_digits = 2

                        def display_price(value):
                            return f"{float(value):,.{price_digits}f}" if value is not None else "—"

                        short_interval = {"5min": "M5", "15min": "M15", "30min": "M30"}.get(interval, interval)
                        is_prealert = direction.startswith("PREPARAR_")
                        signal_side = "COMPRA" if direction.endswith("COMPRA") else "VENTA"
                        entry_type_value = data.get("planned_entry_type") or (
                            "BUY_STOP" if signal_side == "COMPRA" else "SELL_STOP"                        )
                        entry_value = data.get("planned_entry") if is_prealert else data.get("entry")
                        stop_value = data.get("planned_stop_loss") if is_prealert else data.get("stop_loss")
                        target_value = data.get("planned_take_profit") if is_prealert else data.get("take_profit")
                        if is_terminal_prealert:
                            alert_title = (
                                "PREALERTA CANCELADA · XAU/USD"
                                if direction == "PREALERTA_CANCELADA"
                                else "PREALERTA EXPIRADA · XAU/USD"
                            )
                            alert_body = (
                                (terminal_prealert_reason or "La oportunidad M15 terminó sin entrada validada.")
                                + " No coloques la orden. Espera una nueva prealerta."
                            )
                        elif is_prealert:
                            alert_title = "PREPARAR MT5 · XAU/USD"
                            alert_body = (
                                f"PREALERTA {signal_side} · {short_interval}. "
                                f"Prepara {entry_type_value} en {display_price(entry_value)} · "
                                f"SL {display_price(stop_value)} · TP {display_price(target_value)}. "
                                "Aún NO es entrada. Datos BiQuote de referencia; compara con Vantage."
                            )
                        else:
                            alert_title = (
                                "ENTRADA VALIDADA · M15→M5"
                                if cross_timeframe_confirmation
                                else "ENTRADA VALIDADA · REFERENCIA"
                            )
                            alert_body = (
                                f"XAU/USD · {short_interval} · {signal_side}. "
                                f"Orden pendiente {entry_type_value} · nivel M15 {display_price(entry_value)} · "
                                f"SL {display_price(stop_value)} · TP {display_price(target_value)}. "
                                + (
                                    "Prealerta M15 confirmada por estructura M5; el precio sigue cerca del nivel previsto. "
                                    if cross_timeframe_confirmation else ""
                                )
                                + "Confirmación técnica BiQuote, NO precio Vantage. No uses entrada a mercado por el precio actual: deja la orden pendiente en el nivel M15 indicado y verifica cotización y spread en Vantage."
                            )

                        subs_response = requests.get(
                            SUPABASE_URL + "/rest/v1/push_subscriptions?select=subscription",
                            headers=supabase_headers(), timeout=15,
                        )
                        if subs_response.status_code != 200:
                            results.append({
                                "symbol": symbol, "interval": interval,
                                "status": "subscription_read_error"
                            })
                        else:
                            subscriptions = subs_response.json()
                            delivered = 0
                            push_errors = 0
                            stale_endpoints = []
                            for row in subscriptions:
                                subscription = row.get("subscription")
                                if not isinstance(subscription, dict):
                                    continue
                                try:
                                    send_web_push(subscription, {
                                        "title": alert_title,
                                        "body": alert_body,
                                        "tag": "gss-" + symbol.replace("/", "") + "-" + interval + "-" + direction,
                                        "url": (
                                            "https://global-signal-push-test-panel.onrender.com/panel_escaner_vantage.html?"
                                            + "view=scanner"
                                            + "&symbol=" + requests.utils.quote(symbol, safe="")
                                            + "&timeframe=" + requests.utils.quote(interval, safe="")
                                            + "&interval=" + requests.utils.quote(interval, safe="")
                                            + "&alert_timeframe=" + requests.utils.quote(interval, safe="")
                                            + "&alert_stage=" + requests.utils.quote("PREALERTA" if is_prealert else "ENTRADA_VALIDADA", safe="")
                                            + "&alert_side=" + requests.utils.quote(signal_side, safe="")
                                            + "&alert_entry=" + requests.utils.quote("" if entry_value is None else str(entry_value), safe="")
                                            + "&alert_entry_type=" + requests.utils.quote(entry_type_value, safe="")
                                            + "&alert_stop_loss=" + requests.utils.quote("" if stop_value is None else str(stop_value), safe="")
                                            + "&alert_take_profit=" + requests.utils.quote("" if target_value is None else str(target_value), safe="")
                                            + "&alert_candle_time=" + requests.utils.quote(candle_time, safe="")
                                        ),
                                        "data": {
                                            "symbol": symbol, "interval": interval,
                                            "event_type": "PREALERTA" if is_prealert else "ENTRADA_VALIDADA",
                                            "alert_timeframe": interval,
                                            "source_timeframe": "5min" if cross_timeframe_confirmation else interval,
                                            "confirmation_timeframe": "5min" if cross_timeframe_confirmation else interval,
                                            "cross_timeframe_confirmation": bool(cross_timeframe_confirmation),
                                            "direction": signal_side,
                                            "reference_only": True,
                                            "execution_price": False,
                                            "entry": entry_value,
                                            "entry_type": entry_type_value,
                                            "stop_loss": stop_value,
                                            "take_profit": target_value,
                                            "reference_confirmation_price": data.get("reference_confirmation_price"),
                                            "opportunity_candle_time": candle_time,
                                        },
                                    })
                                    delivered += 1
                                except Exception as exc:
                                    push_errors += 1
                                    if _push_subscription_is_stale(exc):
                                        stale_endpoints.append(subscription.get("endpoint", ""))
                                    else:
                                        app.logger.exception(
                                            "Falló la entrega push TEST symbol=%s interval=%s",
                                            symbol, interval,
                                        )

                            removed_stale = sum(
                                1 for endpoint in stale_endpoints
                                if _remove_push_subscription(endpoint)
                            )

                            sent_total += delivered
                            results.append({
                                "symbol": symbol, "interval": interval,
                                "status": "new_signal_notified" if delivered else "new_signal_no_delivery",
                                "devices": delivered,
                                "push_errors": push_errors,
                                "stale_subscriptions_removed": removed_stale,
                            })
            if index < 8:
                time.sleep(8)

    # Reanuda el monitor manual de operaciones registradas por el usuario en TEST.
    trade_monitor_results = monitor_test_manual_trades()

    scan_completed_at = datetime.now(timezone.utc).isoformat()
    app.logger.info(
        "TEST push scan completed started_at=%s completed_at=%s alerts_sent=%s checks=%s",
        scan_started_at, scan_completed_at, sent_total, json.dumps(results, ensure_ascii=False),
    )
    return jsonify({
        "ok": True,
        "started_at": scan_started_at,
        "completed_at": scan_completed_at,
        "alerts_sent": sent_total,
        "trade_monitor": trade_monitor_results,
        "checks": results,
    })

# ---------------------------------------------------------------------------
LEARNING_FOLLOWUP_COOLDOWN_SECONDS = 300
_LAST_LEARNING_FOLLOWUP_MONOTONIC = 0.0


# Gedeon Learning Intelligence (TEST only): persistent market memory.
# It records observations but never changes the signal strategy or places orders.
# ---------------------------------------------------------------------------
@app.after_request
def record_gss_learning_observation(response):
    global _LAST_LEARNING_FOLLOWUP_MONOTONIC
    if request.path != "/api/analysis" or response.status_code != 200:
        return response
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return response
    try:
        payload = response.get_json(silent=True) or {}
        candle_time = payload.get("candle_time")
        symbol = payload.get("symbol")
        timeframe = payload.get("interval") or payload.get("timeframe")
        if not candle_time or symbol != "XAU/USD" or timeframe not in ("5min", "15min", "30min"):
            return response
        import hashlib
        signal = str(payload.get("signal") or "WAIT").upper()
        pre_signal = bool(payload.get("pre_signal"))
        decision_type = "PREALERT" if timeframe == "15min" and pre_signal else "OBSERVATION"
        side = (
            str(payload.get("pre_signal_side") or "").upper() if pre_signal
            else signal if signal in ("BUY", "SELL")
            else str((payload.get("wait_diagnostics") or {}).get("best_side") or "").upper()
        )
        if side not in ("BUY", "SELL"):
            side = None
        context = {
            "candle_time": candle_time,
            "primary_bias": payload.get("primary_bias"),
            "mtf": payload.get("mtf") or {},
            "regime": payload.get("regime"),
            "structure": payload.get("structure") or {},
            "recent_impulse_direction": payload.get("recent_impulse_direction"),
            "score": payload.get("score"),
            "buy_score": payload.get("buy_score"),
            "sell_score": payload.get("sell_score"),
            "side_diagnostics": payload.get("side_diagnostics") or {},
            "wait_diagnostics": payload.get("wait_diagnostics") or {},
            "rsi14": payload.get("rsi14"),
            "adx14": payload.get("adx14"),
            "atr14": payload.get("atr14"),
            "macd_histogram": payload.get("macd_histogram"),
            "price": payload.get("price"),
            "entry": payload.get("entry"),
            "planned_entry": payload.get("planned_entry"),
            "stop_loss": payload.get("stop_loss"),
            "take_profit": payload.get("take_profit"),
            "planned_stop_loss": payload.get("planned_stop_loss"),
            "planned_take_profit": payload.get("planned_take_profit"),
            "candle_age_minutes": payload.get("candle_age_minutes"),
            "provider": payload.get("provider"),
            "reference_only": True,
            "execution_price": False,
        }
        reason = str(payload.get("reason") or payload.get("status_code") or "")[:1200]
        identity = "|".join((symbol, timeframe, str(candle_time), decision_type, side or "NONE"))
        case_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        requests.post(
            SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
            params={"on_conflict": "case_key"},
            headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
            json={
                "case_key": case_key,
                "symbol": symbol,
                "timeframe": timeframe,
                "decision_type": decision_type,
                "side": side,
                "strategy_version": os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
                "data_source": "BIQUOTE_REFERENCE",
                "context": context,
                "decision_reason": reason,
            },
            timeout=4,
        )
        # While the TEST panel refreshes M15, follow validated opportunities
        # even when Carlos did not execute them. Counterfactual research only:
        # it never sends alerts, changes signals, or records user P/L.
        if timeframe == "15min" and payload.get("recent_candles"):
            now_monotonic = time.monotonic()
            if now_monotonic - _LAST_LEARNING_FOLLOWUP_MONOTONIC >= LEARNING_FOLLOWUP_COOLDOWN_SECONDS:
                _LAST_LEARNING_FOLLOWUP_MONOTONIC = now_monotonic
                try:
                    followup = resolve_pending_signal_outcomes(
                        symbol, "15min", payload.get("recent_candles") or []
                    )
                    app.logger.info(
                        "TEST learning follow-up: resolved=%s expired=%s no_entry=%s ambiguous=%s errors=%s",
                        followup.get("resolved", 0), followup.get("expired", 0),
                        followup.get("no_entry", 0), followup.get("ambiguous", 0),
                        followup.get("errors", 0),
                    )
                except Exception:
                    app.logger.exception("No se pudo actualizar el seguimiento de señales TEST.")
    except Exception:
        app.logger.exception("No se pudo guardar una observación de aprendizaje TEST.")
    return response


def _learning_access_ok():
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return False
    try:
        token_data = access_serializer().loads(
            authorization[7:].strip(), max_age=TOKEN_MAX_AGE_SECONDS
        )
        return token_data.get("access") is True
    except (SignatureExpired, BadSignature, RuntimeError):
        return False



# Evidence-gated TEST learning review. It persists research findings only.
GSS_LEARNING_REVIEW_TTL_SECONDS = 900
GSS_LEARNING_REVIEW_CACHE = {"stored_at": 0.0, "payload": None}


def run_gss_learning_review(force=False):
    now_mono = time.monotonic()
    cached = GSS_LEARNING_REVIEW_CACHE.get("payload")
    if (
        not force and cached
        and now_mono - GSS_LEARNING_REVIEW_CACHE["stored_at"] < GSS_LEARNING_REVIEW_TTL_SECONDS
    ):
        return dict(cached)

    version = os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1")
    now = datetime.now(timezone.utc)
    try:
        # After a process restart, reuse a recent persisted review instead of
        # writing duplicate rows inside the 15-minute review window.
        latest = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_learning_reviews",
            params={
                "select": "id,created_at,status,recommendation,metrics,findings",
                "strategy_version": "eq." + version,
                "order": "created_at.desc",
                "limit": "1",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        if latest.status_code == 200 and latest.json() and not force:
            row = latest.json()[0]
            created = _gss_parse_aware_time(row.get("created_at"))
            if created and (now - created).total_seconds() < GSS_LEARNING_REVIEW_TTL_SECONDS:
                payload = {
                    "available": True,
                    "id": row.get("id"),
                    "status": row.get("status"),
                    "recommendation": row.get("recommendation"),
                    "metrics": row.get("metrics") or {},
                    "findings": row.get("findings") or [],
                    "created_at": row.get("created_at"),
                    "automatic_strategy_changes": False,
                    "candidate_is_not_applied": True,
                    "source": "PERSISTED_TEST_REVIEW",
                }
                GSS_LEARNING_REVIEW_CACHE.update({"stored_at": now_mono, "payload": payload})
                return payload

        cases_response = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
            params={
                "select": "case_key,decision_type,side,timeframe,strategy_version,context,outcome_status,outcome_r,outcome_source,counterfactual,created_at",
                "symbol": "eq.XAU/USD",
                "order": "created_at.asc",
                "limit": "500",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        history_response = requests.get(
            SUPABASE_URL + "/rest/v1/signal_history",
            params={
                "select": "timeframe,candle_time,direction,status,result_r,result_source,signal_at",
                "symbol": "eq.XAU/USD",
                "order": "signal_at.desc",
                "limit": "500",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        if cases_response.status_code != 200 or history_response.status_code != 200:
            raise RuntimeError("No se pudo leer la memoria histórica para la revisión TEST.")

        cases = cases_response.json()
        verified = {}
        for history in history_response.json():
            source = str(history.get("result_source") or "").upper()
            status = history.get("status")
            if status not in ("TP", "SL") or not source.startswith(("USER_CONFIRMED", "BROKER_CONFIRMED")):
                continue
            side = "BUY" if history.get("direction") == "COMPRA" else "SELL"
            verified[(history.get("timeframe"), str(history.get("candle_time") or ""), side)] = history
        for case in cases:
            context = case.get("context") if isinstance(case.get("context"), dict) else {}
            key = (case.get("timeframe"), str(context.get("candle_time") or ""), case.get("side"))
            match = verified.get(key)
            if match:
                case["outcome_status"] = "WIN" if match["status"] == "TP" else "LOSS"
                case["outcome_r"] = match.get("result_r")
                case["outcome_source"] = (
                    "USER_CONFIRMED" if str(match.get("result_source") or "").upper().startswith("USER_CONFIRMED")
                    else "BROKER_CONFIRMED"
                )

        from learning_engine import build_learning_summary, evaluate_shadow_rule_experiments
        from hashlib import sha256

        report = build_learning_summary(cases, strategy_version=version)
        current_cases = [row for row in cases if row.get("strategy_version") == version]
        experiment = evaluate_shadow_rule_experiments(current_cases, version)
        actual_patterns = report.get("patterns") or []
        counterfactual_patterns = (report.get("counterfactual") or {}).get("patterns") or []
        stored_pattern_count = 0

        for source_name, items in (
            ("VERIFIED_EXECUTED", actual_patterns),
            ("COUNTERFACTUAL_REPLAY", counterfactual_patterns),
        ):
            for item in items:
                dimension = str(item.get("dimension") or "unknown")
                value = str(item.get("value") or "unknown")
                key = sha256((version + "|" + source_name + "|" + dimension + "|" + value).encode("utf-8")).hexdigest()
                sample_count = int(item.get("sample_count") or 0)
                average_r = item.get("average_r")
                lower = item.get("wilson_95_lower")
                # A descriptive counterfactual pattern is never marked validated.
                pattern_status = "OBSERVING"
                if (
                    source_name == "VERIFIED_EXECUTED"
                    and sample_count >= 30
                    and lower is not None and float(lower) >= 0.50
                    and average_r is not None and float(average_r) > 0.10
                ):
                    pattern_status = "CANDIDATE"
                pattern_payload = {
                    "pattern_key": key,
                    "dimension": source_name + ":" + dimension,
                    "pattern_value": value,
                    "sample_count": sample_count,
                    "wins": int(item.get("wins") or 0),
                    "losses": int(item.get("losses") or 0),
                    "average_r": average_r,
                    "false_prealerts": 0,
                    "confidence": lower,
                    "evidence": {
                        "strategy_version": version,
                        "source": source_name,
                        "win_rate": item.get("win_rate"),
                        "wilson_95_lower": lower,
                        "minimum_sample": 30 if source_name == "VERIFIED_EXECUTED" else 50,
                        "counterfactual_is_not_user_pnl": source_name == "COUNTERFACTUAL_REPLAY",
                    },
                    "status": pattern_status,
                    "updated_at": now.isoformat(),
                }
                saved = requests.post(
                    SUPABASE_URL + "/rest/v1/gss_test_learning_patterns",
                    params={"on_conflict": "pattern_key"},
                    headers={**supabase_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                    json=pattern_payload,
                    timeout=8,
                )
                if saved.status_code not in (200, 201, 204):
                    app.logger.warning("No se pudo guardar un patrón de aprendizaje TEST; HTTP %s", saved.status_code)
                else:
                    stored_pattern_count += 1

        diagnostics = report.get("error_diagnostics") or {}
        weaknesses = diagnostics.get("recurring_weaknesses") or []
        promising = [
            item for item in (experiment.get("experiments") or [])
            if item.get("status") == "PROMISING_FOR_LAB"
        ]
        if promising:
            review_status = "READY_FOR_LAB"
            best = promising[0]
            recommendation = (
                "Hay una variante candidata para otra prueba aislada: excluir como hipótesis el contexto "
                + str(best.get("dimension")) + "=" + str(best.get("value"))
                + ". Mejoró el holdout histórico; todavía no se aplica al motor ni a Producción."
            )
        elif experiment.get("status") == "NO_PROMISING_VARIANT":
            review_status = "OBSERVATION"
            recommendation = (
                "La muestra permite comparar variantes, pero ninguna mejoró el holdout con el umbral exigido. "
                "Mantener la estrategia base y seguir observando; no introducir filtros nuevos."
            )
        else:
            review_status = "NEEDS_MORE_DATA"
            recommendation = (
                "Muestra insuficiente para autocorrección. Seguir recopilando señales validadas y sus recorridos "
                "contrafactuales; no cambiar filtros ni niveles."
            )

        legacy_count = sum(row.get("strategy_version") != version for row in cases)
        findings = [
            {"type": "verified_patterns", "items": actual_patterns[:10]},
            {"type": "counterfactual_patterns", "items": counterfactual_patterns[:10]},
            {"type": "repeated_weaknesses", "items": weaknesses[:10]},
            {"type": "shadow_rule_experiments", "items": (experiment.get("experiments") or [])[:10]},
        ]
        window_start = min(
            (str(row.get("created_at")) for row in current_cases if row.get("created_at")),
            default=None,
        )
        metrics = {
            "current_version_cases": len(current_cases),
            "legacy_cases_excluded": legacy_count,
            "verified_resolved": report.get("resolved_verified", 0),
            "verified_win_rate": report.get("win_rate"),
            "verified_average_r": report.get("average_r"),
            "counterfactual_evaluated": (report.get("counterfactual") or {}).get("evaluated", 0),
            "counterfactual_no_entry": (report.get("counterfactual") or {}).get("no_entry", 0),
            "counterfactual_ambiguous": (report.get("counterfactual") or {}).get("ambiguous", 0),
            "shadow_experiment": experiment,
            "patterns_upserted": stored_pattern_count,
            "automatic_strategy_changes": False,
        }
        review_row = {
            "strategy_version": version,
            "window_start": window_start,
            "window_end": now.isoformat(),
            "sample_count": int(experiment.get("sample_count") or 0),
            "metrics": metrics,
            "findings": findings,
            "recommendation": recommendation,
            "status": review_status,
        }
        inserted = requests.post(
            SUPABASE_URL + "/rest/v1/gss_test_learning_reviews",
            headers={**supabase_headers(), "Prefer": "return=representation"},
            json=review_row,
            timeout=8,
        )
        if inserted.status_code not in (200, 201):
            raise RuntimeError("No se pudo guardar la revisión de aprendizaje TEST.")
        rows = inserted.json() if inserted.content else []
        row_id = rows[0].get("id") if rows and isinstance(rows[0], dict) else None
        payload = {
            "available": True,
            "id": row_id,
            "status": review_status,
            "recommendation": recommendation,
            "metrics": metrics,
            "findings": findings,
            "created_at": now.isoformat(),
            "automatic_strategy_changes": False,
            "candidate_is_not_applied": True,
            "source": "LIVE_TEST_EVIDENCE_REVIEW",
        }
        GSS_LEARNING_REVIEW_CACHE.update({"stored_at": now_mono, "payload": payload})
        return payload
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        app.logger.exception("No se pudo ejecutar la revisión de aprendizaje TEST: %s", str(exc)[:180])
        return {
            "available": False,
            "status": "UNAVAILABLE",
            "reason": "La revisión de aprendizaje no pudo completarse.",
            "automatic_strategy_changes": False,
            "candidate_is_not_applied": True,
        }


@app.route("/api/learning/summary", methods=["GET"])
def learning_summary():
    # This endpoint exposes aggregate TEST learning metrics only; raw cases and
    # credentials remain server-side. The panel itself is public/read-only.
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({
            "available": False,
            "mode": "DISABLED",
            "message": "El aprendizaje requiere datos reales de referencia BiQuote en TEST.",
        }), 503
    try:
        cases_response = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
            params={
                "select": "decision_type,side,timeframe,strategy_version,context,outcome_status,outcome_r,outcome_source,counterfactual,evaluated_at,created_at",
                "order": "created_at.desc",
                "limit": "500",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        patterns_response = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_learning_patterns",
            params={"select": "*", "order": "updated_at.desc", "limit": "30"},
            headers=supabase_headers(),
            timeout=8,
        )
        history_response = requests.get(
            SUPABASE_URL + "/rest/v1/signal_history",
            params={
                "select": "timeframe,candle_time,direction,status,result_r,result_source,signal_at",
                "symbol": "eq.XAU/USD",
                "order": "signal_at.desc",
                "limit": "500",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        if any(r.status_code != 200 for r in (cases_response, patterns_response, history_response)):
            raise RuntimeError("No se pudo consultar la memoria de aprendizaje TEST.")
        # Join only exact timeframe + candle + side matches. Only user/broker
        # confirmed outcomes count as verified learning labels; candle estimates
        # and unknown legacy rows remain excluded.
        verified = {}
        for history in history_response.json():
            source = str(history.get("result_source") or "").upper()
            status = history.get("status")
            if status not in ("TP", "SL") or not source.startswith(("USER_CONFIRMED", "BROKER_CONFIRMED")):
                continue
            side = "BUY" if history.get("direction") == "COMPRA" else "SELL"
            verified[(history.get("timeframe"), str(history.get("candle_time") or ""), side)] = history
        cases = cases_response.json()
        for case in cases:
            context = case.get("context") or {}
            key = (case.get("timeframe"), str(context.get("candle_time") or ""), case.get("side"))
            match = verified.get(key)
            if match:
                case["outcome_status"] = "WIN" if match["status"] == "TP" else "LOSS"
                case["outcome_r"] = match.get("result_r")
                case["outcome_source"] = "USER_CONFIRMED" if str(match.get("result_source") or "").upper().startswith("USER_CONFIRMED") else "BROKER_CONFIRMED"
        from learning_engine import build_learning_summary
        report = build_learning_summary(
            cases,
            patterns_response.json(),
            strategy_version=os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
        )
        report.update({
            "available": True,
            "mode": "OBSERVATION_ONLY",
            "strategy_version": os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "message": "Memoria activa. Las mejoras no se aplican automáticamente.",
        })
        report["learning_review"] = run_gss_learning_review()
        return jsonify(report), 200
    except (requests.RequestException, RuntimeError, ValueError):
        app.logger.exception("No se pudo construir el resumen de aprendizaje TEST.")
        return jsonify({"available": False, "error": "Memoria de aprendizaje temporalmente no disponible."}), 502



@app.route("/api/learning/similar", methods=["POST"])
def learning_similar_cases():
    """Compare a current XAU/USD setup with prior validated TEST cases only."""
    if DATA_MODE != "biquote" or not BIQUOTE_RESEARCH_ENABLED:
        return jsonify({"available": False, "mode": "DISABLED"}), 503
    payload = request.get_json(silent=True) or {}
    context = payload.get("context")
    if not isinstance(context, dict):
        return jsonify({"available": False, "error": "Falta el contexto del análisis."}), 400
    side = str(payload.get("side") or context.get("side") or "").upper()
    if side not in ("BUY", "SELL"):
        return jsonify({"available": False, "error": "La comparación requiere dirección BUY o SELL."}), 400
    context = {**context, "side": side}
    try:
        cases_response = requests.get(
            SUPABASE_URL + "/rest/v1/gss_test_learning_cases",
            params={
                "select": "case_key,side,timeframe,strategy_version,decision_type,context,counterfactual,created_at",
                "strategy_version": "eq." + os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
                "decision_type": "eq.VALIDATED",
                "order": "created_at.desc",
                "limit": "500",
            },
            headers=supabase_headers(),
            timeout=8,
        )
        if cases_response.status_code != 200:
            raise RuntimeError("No se pudo consultar la memoria de casos similares.")
        from learning_engine import find_similar_cases
        matches = find_similar_cases(
            context,
            cases_response.json(),
            strategy_version=os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
            limit=5,
        )
        return jsonify({
            "available": True,
            "strategy_version": os.environ.get("GSS_STRATEGY_VERSION", "gss-test-v1"),
            "matches": matches,
            "message": (
                "Comparación histórica orientativa; no es una señal ni modifica la estrategia."
                if matches else
                "Todavía no hay suficientes casos históricos comparables."
            ),
            "automatic_strategy_changes": False,
        }), 200
    except (requests.RequestException, RuntimeError, ValueError):
        app.logger.exception("No se pudo comparar la oportunidad con casos similares TEST.")
        return jsonify({"available": False, "error": "La memoria de casos similares no está disponible."}), 502
