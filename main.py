import os
import time
import math
import asyncio
import threading
import logging
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
BINGX_BASE_URL = "https://open-api.bingx.com"

TIMEFRAME = "1h"
INTERVAL_MS = 60 * 60 * 1000
VOLUME_SPIKE_MIN = 1.5
MIN_24H_QUOTE_VOLUME_USDT = 300000
SWING_MIN_BARS_AGO = 8
SWING_MAX_BARS_AGO = 24
CORRELATION_PERIOD = 24
CANDLE_CLOSE_GRACE_SECONDS = 5
MAX_CONCURRENT_REQUESTS = 5
REQUEST_TIMEOUT_SECONDS = 15
PORT = int(os.getenv("PORT", "10000"))
KYIV_TZ = ZoneInfo("Europe/Kyiv")
SELF_PING_INTERVAL_SECONDS = 240
EMA20_SCAN_MINUTE = 5
EMA20_VOL_LOOKBACK = 20
EMA20_MIN_REL_VOL = 0.7
EMA20_MAX_REL_VOL = 1.5
EMA20_MAX_SPIKE_MULT = 2.0
EMA20_MIN_BELOW_PCT = 0.1
EMA20_MAX_BELOW_PCT = 2.5
EMA20_MAX_RECENT_PUMP_PCT = 5.0
MAX_BTC_CORRELATION = 0.7
EMA50_PERIOD = 50
EMA50_CORRELATION_MIN = -0.50
EMA50_CORRELATION_MAX = 0.50
EXCLUDED_PREFIXES = ("NCF", "NCS", "NCC")
BLACKLIST = set()
RETEST_STATE_FILE = "reversal_retest_state.json"
RETEST_ATR_PERIOD = 14
RETEST_ATR_MULTIPLIER = 0.2
WICK_STATE_FILE = "wick_sweep_state.json"
WICK_HISTORY_HOURS = 48

def is_excluded_symbol(symbol: str) -> bool:
    sym = symbol.upper().strip()
    return sym in BLACKLIST or sym.startswith(EXCLUDED_PREFIXES)
    
RENDER_URL = os.getenv("RENDER_URL", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("volume_scanner")

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Volume scanner is running")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        return

def run_health_server():
    HTTPServer(("0.0.0.0", PORT), HealthHandler).serve_forever()

async def send_telegram(session, message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("Не задано TELEGRAM_BOT_TOKEN або TELEGRAM_CHAT_ID")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with session.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            body = await response.text()
            if response.status != 200:
                logger.error("Telegram HTTP %s: %s", response.status, body)
                return False
            logger.info("[TELEGRAM SENT] %s", message.replace("\\n", " | "))
            return True
    except Exception:
        logger.exception("Помилка відправлення повідомлення в Telegram")
        return False

async def notify_error(session, title, details):
    # Telegram-повідомлення про помилку; повний traceback залишається в логах Render.
    short_details = str(details).strip()
    if len(short_details) > 2500:
        short_details = short_details[:2500] + "..."
    await send_telegram(session, f"ПОМИЛКА БОТА: {title}\\n\\n{short_details}")

async def self_ping_loop(session):
    if not RENDER_URL:
        logger.warning("RENDER_URL не задано — самопінг вимкнений")
        return
    while True:
        await asyncio.sleep(SELF_PING_INTERVAL_SECONDS)
        try:
            async with session.get(RENDER_URL, timeout=10) as response:
                if response.status >= 400:
                    raise RuntimeError(f"HTTP {response.status}")
                logger.info("[SELF-PING] Успішно, HTTP %s", response.status)
        except Exception as exc:
            logger.exception("[SELF-PING ERROR]")
            await notify_error(session, "Самопінг не вдався", exc)

request_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

async def bingx_get(session, endpoint, params=None):
    url = f"{BINGX_BASE_URL}{endpoint}"
    async with request_semaphore:
        async with session.get(
            url, params=params or {}, timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            response.raise_for_status()
            result = await response.json()
    if not isinstance(result, dict):
        raise ValueError("BingX повернув неочікуваний формат відповіді")
    if str(result.get("code", "0")) != "0":
        raise RuntimeError(
            f"BingX API error {result.get('code')}: {result.get('msg')}"
        )
    return result.get("data")

def _disp_name(item, symbol):
    keys = ("displayName", "name", "alias")
    for k in keys:
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().upper()
    return symbol

async def get_usdt_symbols(session):
    data = await bingx_get(
        session, "/openApi/swap/v2/quote/contracts"
    )
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError(
            "Не вдалося отримати список контрактів BingX"
        )
    out = {}
    for item in data:
        if isinstance(item, dict):
            sym = str(
                item.get("symbol", "")
            ).strip().upper()
            if sym.endswith("-USDT") and not is_excluded_symbol(sym):
                out[sym] = _disp_name(item, sym)
    return out

async def get_24h_quote_volumes(session):
    data = await bingx_get(
        session, "/openApi/swap/v2/quote/ticker"
    )

    if isinstance(data, dict):
        data = [data]

    if not isinstance(data, list):
        raise ValueError("Не вдалося отримати 24h ticker BingX")

    volumes = {}

    for item in data:
        if not isinstance(item, dict):
            continue

        symbol = str(item.get("symbol", "")).strip().upper()
        raw_volume = item.get("quoteVolume")

        if not symbol.endswith("-USDT") or is_excluded_symbol(symbol) or raw_volume is None:
            continue

        try:
            volume = float(raw_volume)
        except (TypeError, ValueError):
            continue

        volumes[symbol] = volume

    return volumes
    
def parse_candle(raw):
    """Підтримка об'єктного та масивного формату klines."""
    try:
        if isinstance(raw, dict):
            timestamp = (
                raw.get("time")
                or raw.get("timestamp")
                or raw.get("openTime")
                or raw.get("t")
            )
            op = raw.get("open", raw.get("o"))
            high = raw.get("high", raw.get("h"))
            low = raw.get("low", raw.get("l"))
            close = raw.get("close", raw.get("c"))
            volume = (
                raw.get("volume")
                or raw.get("vol")
                or raw.get("Volume")
                or raw.get("v")
            )

        elif isinstance(raw, (list, tuple)) and len(raw) >= 6:
            timestamp, op, close, high, low, volume = raw[:6]

        else:
            return None

        timestamp = int(float(timestamp))

        if timestamp < 10_000_000_000:
            timestamp *= 1000

        candle = {
            "time": timestamp,
            "open": float(op),
            "high": float(high),
            "low": float(low),
            "close": float(close),
            "volume": float(volume),
        }

        if not all(
            math.isfinite(candle[k])
            for k in ("open", "high", "low", "close", "volume")
        ):
            return None

        if candle["volume"] < 0:
            return None

        # Перевірка коректності OHLC.
        if (
            candle["high"] < max(candle["open"], candle["close"])
            or candle["low"] > min(candle["open"], candle["close"])
            or candle["high"] < candle["low"]
        ):
            return None

        return candle

    except (TypeError, ValueError, OverflowError):
        return None

async def get_closed_1h_candles(session, symbol, limit=40):
    data = await bingx_get(
        session,
        "/openApi/swap/v2/quote/klines",
        {"symbol": symbol, "interval": TIMEFRAME, "limit": limit}
    )
    if not isinstance(data, list):
        return []

    now_ms = int(time.time() * 1000)
    unique = {}
    for raw in data:
        candle = parse_candle(raw)
        if candle and candle["time"] + INTERVAL_MS <= now_ms:
            unique[candle["time"]] = candle
    return [unique[t] for t in sorted(unique)]

async def get_closed_15m_candles(session, symbol, limit=100):
    data = await bingx_get(
        session,
        "/openApi/swap/v2/quote/klines",
        {"symbol": symbol, "interval": "15m", "limit": limit}
    )

    if not isinstance(data, list):
        return []

    now_ms = int(time.time() * 1000)
    interval_ms = 15 * 60 * 1000
    unique = {}

    for raw in data:
        candle = parse_candle(raw)
        if candle and candle["time"] + interval_ms <= now_ms:
            unique[candle["time"]] = candle

    return [unique[t] for t in sorted(unique)]

def volume_ratio(candles):
    if len(candles) < 2:
        return None
    previous = candles[-2]["volume"]
    current = candles[-1]["volume"]
    if previous <= 0:
        return None
    return current / previous

def pearson_correlation(a, b):
    if len(a) != len(b) or len(a) < 10:
        return None
    mean_a, mean_b = sum(a) / len(a), sum(b) / len(b)
    numerator = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b))
    sum_a = sum((x - mean_a) ** 2 for x in a)
    sum_b = sum((y - mean_b) ** 2 for y in b)
    denominator = math.sqrt(sum_a * sum_b)
    return numerator / denominator if denominator else None

def calculate_btc_correlation(coin_candles, btc_candles):
    coin = {c["time"]: c["close"] for c in coin_candles}
    btc = {c["time"]: c["close"] for c in btc_candles}
    times = sorted(set(coin) & set(btc))
    if len(times) < CORRELATION_PERIOD + 1:
        return None
    times = times[-(CORRELATION_PERIOD + 1):]
    coin_returns, btc_returns = [], []
    for old, new in zip(times, times[1:]):
        cp, cn = coin[old], coin[new]
        bp, bn = btc[old], btc[new]
        if min(cp, cn, bp, bn) <= 0:
            continue
        coin_returns.append((cn / cp - 1) * 100)
        btc_returns.append((bn / bp - 1) * 100)
    return pearson_correlation(coin_returns, btc_returns)


def detect_sweep(candles):
    """
    Перевіряється тільки остання закрита свічка.
    Рівні беруться з 24 попередніх закритих свічок,
    без сигнальної свічки.
    """
    if len(candles) < 25:
        return "Найближчого хай/лоу: немає"

    signal = candles[-1]
    reference = candles[-25:-1]

    lowest = min(c["low"] for c in reference)
    highest = max(c["high"] for c in reference)

    swept_low = signal["low"] < lowest and signal["close"] > lowest
    swept_high = signal["high"] > highest and signal["close"] < highest

    if swept_low and swept_high:
        return "Свіп: верхнього хай та нижнього лоу"
    if swept_low:
        return "Свіп: нижнього лоу"
    if swept_high:
        return "Свіп: верхнього хай"

    return "Найближчого хай/лоу: немає"


def calc_ema(values, period=20):
    if not values:
        return []
    k = 2 / (period + 1)
    ema = [values[0]]
    for price in values[1:]:
        ema.append(price * k + ema[-1] * (1 - k))
    return ema


def check_ema20_approach(candles):
    need = max(30, EMA20_VOL_LOOKBACK + 5)
    if len(candles) < need:
        return None

    closes = [c["close"] for c in candles]
    lows = [c["low"] for c in candles]
    vols = [c["volume"] for c in candles]

    ema20 = calc_ema(closes, 20)
    last_close = closes[-1]
    last_ema20 = ema20[-1]
    if last_ema20 <= 0 or last_close >= last_ema20:
        return None

    # 1. Ціна ще під EMA20 і підходить знизу
    below_pct = ((last_ema20 - last_close) / last_ema20) * 100
    if not (EMA20_MIN_BELOW_PCT <= below_pct <= EMA20_MAX_BELOW_PCT):
        return None

    prev_low_min = min(lows[-5:-3])
    recent_low_min = min(lows[-3:])
    if recent_low_min < prev_low_min * 0.992:
        return None

    # 2. Рівний відносний об'єм без різких спайків
    avg_vol = sum(vols[-(EMA20_VOL_LOOKBACK + 1):-1]) / EMA20_VOL_LOOKBACK
    if avg_vol <= 0:
        return None

    rel_vol = vols[-1] / avg_vol
    max_recent_rel_vol = max(vols[-4:]) / avg_vol
    if not (EMA20_MIN_REL_VOL <= rel_vol <= EMA20_MAX_REL_VOL):
        return None
    if max_recent_rel_vol > EMA20_MAX_SPIKE_MULT:
        return None

    # 3. Немає перегрітого стрибка за останні 4 закриті свічки
    base_4 = closes[-5]
    jump_4_pct = ((last_close - base_4) / base_4) * 100 if base_4 > 0 else 0
    if jump_4_pct > EMA20_MAX_RECENT_PUMP_PCT:
        return None

    return {
        "price": last_close,
        "ema20": last_ema20,
        "below_pct": below_pct,
        "rel_vol": rel_vol,
        "jump_4c_pct": jump_4_pct,
    }
    

async def analyze_symbol(
    session, symbol, disp_name, btc_candles
):
    try:
        candles = await get_closed_1h_candles(session, symbol, limit=40)
        if len(candles) < SWING_MAX_BARS_AGO + 1:
            return None

        ratio = volume_ratio(candles)
        if ratio is None or ratio < VOLUME_SPIKE_MIN:
            return None
            
        sweep_text = detect_sweep(candles)
        if sweep_text == "Свіп: верхнього хай":
            sweep_text = "🟢 " + sweep_text
        elif sweep_text == "Свіп: нижнього лоу":
            sweep_text = "🔴 " + sweep_text
        elif sweep_text == "Свіп: верхнього хай та нижнього лоу":
            sweep_text = "🟢🔴 " + sweep_text
        else:
            sweep_text = "⚪ " + sweep_text
        correlation = calculate_btc_correlation(candles, btc_candles)
        if correlation is not None and correlation > MAX_BTC_CORRELATION:
            return None
        corr_text = f"{correlation:.2f}" if correlation is not None else "н/д"

        s_norm = symbol.replace("-", "").upper()
        d_norm = disp_name.replace("-", "").upper()
        if d_norm and d_norm != s_norm:
            label = f"{disp_name} ({symbol})"
        else:
            label = symbol

        return (
            "Сплеск об'єму\n\n"
            f"Монета: {label}\n\n"
            f"Обсяг: ×{ratio:.1f}\n\n"
            f"{sweep_text}\n\n"
            f"Кореляція: {corr_text}"
        )

    except Exception as exc:
        logger.exception("[ANALYZE ERROR] %s", symbol)
        return {"__error__": f"{symbol}: {exc}"}

async def analyze_ema20_symbol(session, symbol, disp_name, btc_candles):
    try:
        candles = await get_closed_1h_candles(session, symbol, limit=60)
        setup = check_ema20_approach(candles)
        if not setup:
            return None

        sweep_text = detect_sweep(candles)
        correlation = calculate_btc_correlation(candles, btc_candles)
        if correlation is not None and correlation > MAX_BTC_CORRELATION:
            return None
        corr_text = f"{correlation:.2f}" if correlation is not None else "н/д"

        s_norm = symbol.replace("-", "").upper()
        d_norm = disp_name.replace("-", "").upper() if disp_name else s_norm
        label = f"{disp_name} ({symbol})" if d_norm and d_norm != s_norm else symbol

        return (
            "Підтискання під EMA20 (1h)\n"
            f"Монета: {label}\n"
            f"Ціна: {setup['price']} | EMA20: {setup['ema20']:.6f}\n"
            f"Нижче EMA20: {setup['below_pct']:.2f}% | RelVol: {setup['rel_vol']:.2f}\n"
            f"Зміна за 4 свічки: {setup['jump_4c_pct']:+.2f}%\n"
            f"{sweep_text}\n"
            f"Кореляція: {corr_text}"
        )
    except Exception as exc:
        logger.exception("[EMA20 ANALYZE ERROR] %s", symbol)
        return {"__error__": f"{symbol}: {exc}"}

async def analyze_ema50_symbol(session, symbol, disp_name, btc_candles):
    try:
        candles = await get_closed_1h_candles(session, symbol, limit=100)

        if len(candles) < EMA50_PERIOD + 1:
            return None

        closes = [c["close"] for c in candles]
        ema50 = calc_ema(closes, EMA50_PERIOD)

        # Дві останні ЗАКРИТІ свічки
        prev_close = closes[-2]
        last_close = closes[-1]

        prev_ema50 = ema50[-2]
        last_ema50 = ema50[-1]

        signal = None

        # LONG: ціна перетнула EMA50 знизу вгору
        if prev_close < prev_ema50 and last_close > last_ema50:
            signal = "long"

        # SHORT: ціна перетнула EMA50 згори вниз
        elif prev_close > prev_ema50 and last_close < last_ema50:
            signal = "short"

        if signal is None:
            return None

        # Перевірка кореляції з BTC
        correlation = calculate_btc_correlation(candles, btc_candles)

        if correlation is None:
            return None

        if not (EMA50_CORRELATION_MIN <= correlation <= EMA50_CORRELATION_MAX):
            return None

        s_norm = symbol.replace("-", "").upper()
        d_norm = disp_name.replace("-", "").upper() if disp_name else s_norm
        label = (
            f"{disp_name} ({symbol})"
            if d_norm and d_norm != s_norm
            else symbol
        )

        if signal == "long":
            direction = "🔼 ПРОБІЙ EMA50 ВГОРУ"
        else:
            direction = "🔽 ПРОБІЙ EMA50 ВНИЗ"

        return (
            f"{direction} (1H)\n"
            f"Монета: {label}\n"
            f"Ціна закриття: {last_close}\n"
            f"EMA50: {last_ema50:.8f}\n"
            f"Кореляція з BTC: {correlation:.2f}"
        )

    except Exception as exc:
        logger.exception("[EMA50 ANALYZE ERROR] %s", symbol)
        return {"__error__": f"{symbol}: {exc}"}

async def scan_ema50_breakouts(session):
    logger.info("[EMA50 SCAN START]")

    try:
        sym_map = await get_usdt_symbols(session)
        symbols = [
            s for s in sorted(sym_map.keys())
            if s != "BTC-USDT" and not is_excluded_symbol(s)
        ]

        btc_candles = await get_closed_1h_candles(
            session, "BTC-USDT", limit=100
        )

        if len(btc_candles) < CORRELATION_PERIOD + 1:
            logger.error("[EMA50] Недостатньо свічок BTC для кореляції")
            return

    except Exception as exc:
        logger.exception("[EMA50 SCAN INIT ERROR]")
        await notify_error(session, "Помилка запуску сканера EMA50", exc)
        return

    results = await asyncio.gather(
        *(
            analyze_ema50_symbol(
                session,
                symbol,
                sym_map.get(symbol, symbol),
                btc_candles,
            )
            for symbol in symbols
        ),
        return_exceptions=True,
    )

    sent = 0
    errors = 0

    for result in results:
        if isinstance(result, Exception):
            errors += 1
            logger.error("[EMA50 TASK ERROR] %s", result)

        elif isinstance(result, dict) and "__error__" in result:
            errors += 1
            logger.error("[EMA50 SYMBOL ERROR] %s", result["__error__"])

        elif result:
            await send_telegram(session, result)
            sent += 1

    logger.info(
        "[EMA50 SCAN FINISH] Перевірено: %s | Повідомлень: %s | Помилок: %s",
        len(symbols),
        sent,
        errors,
    )

async def analyze_ema_cross_symbol(session, symbol, disp_name, btc_candles):
    try:
        candles = await get_closed_1h_candles(session, symbol, limit=100)

        if len(candles) < 51:
            return None

        closes = [c["close"] for c in candles]
        ema20 = calc_ema(closes, 20)
        ema50 = calc_ema(closes, 50)

        # Перевіряємо дві останні закриті свічки
        if ema20[-2] < ema50[-2] and ema20[-1] > ema50[-1]:
            signal = "🟢 ПЕРЕТИН EMA20/EMA50 ВГОРУ"
        elif ema20[-2] > ema50[-2] and ema20[-1] < ema50[-1]:
            signal = "🔴 ПЕРЕТИН EMA20/EMA50 ВНИЗ"
        else:
            return None

        correlation = calculate_btc_correlation(candles, btc_candles)

        if correlation is None:
            return None

        if not (-0.50 <= correlation <= 0.50):
            return None

        label = (
            f"{disp_name} ({symbol})"
            if disp_name and disp_name.replace("-", "").upper() != symbol.replace("-", "").upper()
            else symbol
        )

        return (
            f"{signal} (1H)\n"
            f"Монета: {label}\n"
            f"EMA20: {ema20[-1]:.8f}\n"
            f"EMA50: {ema50[-1]:.8f}\n"
            f"Кореляція з BTC: {correlation:.2f}"
        )

    except Exception as exc:
        logger.exception("[EMA CROSS ERROR] %s", symbol)
        return {"__error__": f"{symbol}: {exc}"}

async def analyze_ema_cross_15m_symbol(
    session, symbol, disp_name, btc_candles
):
    try:
        candles_15m = await get_closed_15m_candles(
            session, symbol, limit=100
        )

        if len(candles_15m) < 51:
            return None

        closes = [c["close"] for c in candles_15m]
        ema20 = calc_ema(closes, 20)
        ema50 = calc_ema(closes, 50)

        if ema20[-2] < ema50[-2] and ema20[-1] > ema50[-1]:
            signal = "🟢 ПЕРЕТИН EMA20/EMA50 ВГОРУ"
        elif ema20[-2] > ema50[-2] and ema20[-1] < ema50[-1]:
            signal = "🔴 ПЕРЕТИН EMA20/EMA50 ВНИЗ"
        else:
            return None

        # Кореляцію залишаємо за чинною логікою 1H
        coin_1h = await get_closed_1h_candles(
            session, symbol, limit=60
        )

        correlation = calculate_btc_correlation(
            coin_1h, btc_candles
        )

        if correlation is None:
            return None

        if not (-0.50 <= correlation <= 0.50):
            return None

        label = (
            f"{disp_name} ({symbol})"
            if disp_name and disp_name.replace("-", "").upper()
            != symbol.replace("-", "").upper()
            else symbol
        )

        return (
            f"{signal} (15M)\n"
            f"Монета: {label}\n"
            f"EMA20: {ema20[-1]:.8f}\n"
            f"EMA50: {ema50[-1]:.8f}\n"
            f"Кореляція з BTC: {correlation:.2f}"
        )

    except Exception as exc:
        logger.exception("[EMA CROSS 15M ERROR] %s", symbol)
        return {"__error__": f"{symbol}: {exc}"}
        
async def scan_ema_cross(session):
    logger.info("[EMA CROSS SCAN START]")

    try:
        sym_map = await get_usdt_symbols(session)
        symbols = sorted(sym_map.keys())

        btc_candles = await get_closed_1h_candles(
            session, "BTC-USDT", limit=100
        )

        if len(btc_candles) < CORRELATION_PERIOD + 1:
            logger.error("[EMA CROSS] Недостатньо свічок BTC")
            return

    except Exception as exc:
        logger.exception("[EMA CROSS SCAN INIT ERROR]")
        await notify_error(session, "Помилка запуску сканера перетину EMA", exc)
        return

    results = await asyncio.gather(
        *(
            analyze_ema_cross_symbol(
                session,
                symbol,
                sym_map.get(symbol, symbol),
                btc_candles,
            )
            for symbol in symbols
        ),
        return_exceptions=True,
    )

    sent = 0

    for result in results:
        if isinstance(result, Exception):
            logger.error("[EMA CROSS TASK ERROR] %s", result)
        elif isinstance(result, dict) and "__error__" in result:
            logger.error("[EMA CROSS SYMBOL ERROR] %s", result["__error__"])
        elif result:
            if await send_telegram(session, result):
                sent += 1

    logger.info(
        "[EMA CROSS SCAN FINISH] Перевірено: %s | Повідомлень: %s",
        len(symbols),
        sent,
    )

async def scan_ema_cross_15m(session):
    logger.info("[EMA CROSS 15M SCAN START]")

    try:
        sym_map = await get_usdt_symbols(session)
        symbols = sorted(sym_map.keys())

        # Ті самі 1H-дані BTC, що використовуються
        # чинним розрахунком кореляції
        btc_candles = await get_closed_1h_candles(
            session, "BTC-USDT", limit=60
        )

        if len(btc_candles) < CORRELATION_PERIOD + 1:
            logger.error("[EMA CROSS 15M] Недостатньо свічок BTC")
            return

    except Exception as exc:
        logger.exception("[EMA CROSS 15M INIT ERROR]")
        await notify_error(
            session,
            "Помилка запуску сканера перетину EMA 15M",
            exc
        )
        return

    results = await asyncio.gather(
        *(
            analyze_ema_cross_15m_symbol(
                session,
                symbol,
                sym_map.get(symbol, symbol),
                btc_candles,
            )
            for symbol in symbols
        ),
        return_exceptions=True,
    )

    sent = 0

    for result in results:
        if isinstance(result, Exception):
            logger.error("[EMA CROSS 15M TASK ERROR] %s", result)
        elif isinstance(result, dict) and "__error__" in result:
            logger.error(
                "[EMA CROSS 15M SYMBOL ERROR] %s",
                result["__error__"]
            )
        elif result:
            if await send_telegram(session, result):
                sent += 1

    logger.info(
        "[EMA CROSS 15M SCAN FINISH] Перевірено: %s | Повідомлень: %s",
        len(symbols),
        sent,
    )
    
async def scan_market(session, mode="spike"):
    logger.info("[SCAN START] mode=%s | %s", mode, datetime.now(KYIV_TZ).isoformat())
    try:
        sym_map = await get_usdt_symbols(session)
    except Exception as exc:
        logger.exception("[SYMBOLS ERROR]")
        await notify_error(
            session,
            "Не вдалося отримати список BingX-пар",
            exc,
        )
        return

    symbols = sorted(sym_map.keys())
    logger.info("[SYMBOLS] Усього USDT-пар: %s", len(symbols))

    try:
        quote_volumes = await get_24h_quote_volumes(session)
    except Exception as exc:
        logger.exception("[24H VOLUME ERROR]")
        await notify_error(session, "Не вдалося отримати 24h обсяги BingX", exc)
        return

    before_filter = len(symbols)
    symbols = [
        symbol for symbol in symbols
        if not is_excluded_symbol(symbol) and quote_volumes.get(symbol, 0) >= MIN_24H_QUOTE_VOLUME_USDT
    ]

    logger.info(
        "[24H VOLUME FILTER] Мінімум %s USDT | До фільтра: %s | Після фільтра: %s",
        MIN_24H_QUOTE_VOLUME_USDT,
        before_filter,
        len(symbols),
    )

    try:
        btc_candles = await get_closed_1h_candles(session, "BTC-USDT", limit=60)
    except Exception as exc:
        logger.exception("[BTC ERROR]")
        await notify_error(session, "Не вдалося отримати свічки BTC", exc)
        btc_candles = []

    symbols_to_scan = [s for s in symbols if s != "BTC-USDT"]
    worker = analyze_ema20_symbol if mode == "ema20" else analyze_symbol
    results = await asyncio.gather(
        *(
            worker(session, s, sym_map.get(s, s), btc_candles)
            for s in symbols_to_scan
        ),
        return_exceptions=True,
    )

    sent, errors = 0, 0
    for result in results:
        if isinstance(result, Exception):
            errors += 1
            logger.error("[TASK ERROR] %s", result, exc_info=(type(result), result, result.__traceback__))
        elif isinstance(result, dict) and "__error__" in result:
            errors += 1
            logger.error("[SYMBOL ERROR] %s", result["__error__"])
        elif result:
            await send_telegram(session, result)
            sent += 1

    logger.info("[SCAN FINISH] Перевірено: %s | Повідомлень: %s | Помилок: %s", len(symbols_to_scan), sent, errors)
    if errors:
        await notify_error(session, "Помилки під час сканування", f"Кількість помилок: {errors}. Деталі дивись у логах Render.")

def calculate_atr(candles, period=14):
    if len(candles) < period + 1:
        return None

    true_ranges = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        true_range = max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"]),
        )
        true_ranges.append(true_range)

    if len(true_ranges) < period:
        return None

    return sum(true_ranges[-period:]) / period


def load_retest_state():
    if not os.path.exists(RETEST_STATE_FILE):
        return {}

    try:
        with open(RETEST_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)

        return state if isinstance(state, dict) else {}

    except (OSError, json.JSONDecodeError):
        logger.exception("Не вдалося завантажити стан ретестів")
        return {}


def save_retest_state(state):
    temp_file = RETEST_STATE_FILE + ".tmp"

    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

    os.replace(temp_file, RETEST_STATE_FILE)

def load_wick_state():
    if not os.path.exists(WICK_STATE_FILE):
        return {}

    try:
        with open(WICK_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}

    except (OSError, json.JSONDecodeError):
        logger.exception("Не вдалося завантажити стан свічок із тінями")
        return {}


def save_wick_state(state):
    temp_file = WICK_STATE_FILE + ".tmp"

    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

    os.replace(temp_file, WICK_STATE_FILE)

def get_wick_signals(candle):
    body = abs(candle["close"] - candle["open"])

    lower_wick = (
        min(candle["open"], candle["close"]) - candle["low"]
    )

    upper_wick = (
        candle["high"] - max(candle["open"], candle["close"])
    )

    lower_valid = lower_wick > body
    upper_valid = upper_wick > body

    signals = []

    # Обидві тіні довші за тіло.
    if lower_valid and upper_valid:
        longer_wick = max(lower_wick, upper_wick)

        # Тіні вважаються рівними, якщо різниця не більша 5%.
        if (
            longer_wick > 0
            and abs(lower_wick - upper_wick) <= longer_wick * 0.05
        ):
            return [
                {
                    "side": "lower",
                    "level": candle["low"],
                    "time": candle["time"],
                    "equal_wicks": True,
                },
                {
                    "side": "upper",
                    "level": candle["high"],
                    "time": candle["time"],
                    "equal_wicks": True,
                },
            ]

        # Якщо тіні не рівні — залишаємо тільки довшу.
        if lower_wick > upper_wick:
            signals.append({
                "side": "lower",
                "level": candle["low"],
                "time": candle["time"],
            })
        else:
            signals.append({
                "side": "upper",
                "level": candle["high"],
                "time": candle["time"],
            })

        return signals

    # Тільки нижня тінь довша за тіло.
    if lower_valid:
        signals.append({
            "side": "lower",
            "level": candle["low"],
            "time": candle["time"],
        })

    # Тільки верхня тінь довша за тіло.
    elif upper_valid:
        signals.append({
            "side": "upper",
            "level": candle["high"],
            "time": candle["time"],
        })

    return signals

def calculate_wick_btc_correlation(candles, btc_candles):
    try:
        coin_map = {
            c["time"]: float(c["close"])
            for c in candles
        }
        btc_map = {
            c["time"]: float(c["close"])
            for c in btc_candles
        }

        common_times = sorted(set(coin_map) & set(btc_map))

        if len(common_times) < 16:
            return None

        coin_returns = []
        btc_returns = []

        for i in range(1, len(common_times)):
            prev_time = common_times[i - 1]
            curr_time = common_times[i]

            if coin_map[prev_time] <= 0 or btc_map[prev_time] <= 0:
                continue

            coin_returns.append(
                coin_map[curr_time] / coin_map[prev_time] - 1
            )
            btc_returns.append(
                btc_map[curr_time] / btc_map[prev_time] - 1
            )

        if len(coin_returns) < 15:
            return None

        coin_mean = sum(coin_returns) / len(coin_returns)
        btc_mean = sum(btc_returns) / len(btc_returns)

        numerator = sum(
            (x - coin_mean) * (y - btc_mean)
            for x, y in zip(coin_returns, btc_returns)
        )

        coin_var = sum(
            (x - coin_mean) ** 2 for x in coin_returns
        )
        btc_var = sum(
            (y - btc_mean) ** 2 for y in btc_returns
        )

        denominator = (coin_var * btc_var) ** 0.5

        if denominator == 0:
            return None

        return numerator / denominator

    except Exception:
        return None


async def initialize_wick_state(session):
    state = load_wick_state()
    symbols = await get_usdt_symbols(session)

    cutoff = (
        int(time.time() * 1000)
        - WICK_HISTORY_HOURS * INTERVAL_MS
    )

    for symbol in symbols:
        try:
            candles = await get_closed_1h_candles(
                session, symbol, limit=60
            )

            candles = [
                c for c in candles
                if c["time"] >= cutoff
            ]

            if not candles:
                continue

            symbol_state = state.setdefault(
                symbol,
                {"last_processed": 0, "pending": []}
            )

            pending = symbol_state.setdefault("pending", [])

            pending = [
                p for p in pending
                if p.get("time", 0) >= cutoff
            ]

            # Відновлюємо кожен бік окремо.
            for side in ("lower", "upper"):

                # Якщо рівень цього боку вже збережений,
                # не замінюємо його історичними кандидатами.
                if any(
                    p["side"] == side
                    for p in pending
                ):
                    continue

                candidates = []

                for candle in candles:
                    signals = get_wick_signals(candle)

                    for signal in signals:
                        if signal["side"] == side:
                            candidates.append({
                                "side": signal["side"],
                                "level": signal["level"],
                                "time": signal["time"],
                            })

                if candidates:
                    if side == "lower":
                        # Найнижчий рівень нижньої тіні за 48 годин.
                        pending.append(
                            min(
                                candidates,
                                key=lambda x: x["level"]
                            )
                        )

                    else:
                        # Найвищий рівень верхньої тіні за 48 годин.
                        pending.append(
                            max(
                                candidates,
                                key=lambda x: x["level"]
                            )
                        )

            symbol_state["pending"] = pending

            symbol_state["last_processed"] = max(
                symbol_state.get("last_processed", 0),
                candles[-1]["time"]
            )

        except Exception as e:
            logger.exception(
                "[WICK INIT ERROR] %s: %s", symbol, e
            )

    save_wick_state(state)
    
async def scan_wick_sweeps(session):
    state = load_wick_state()
    symbols = await get_usdt_symbols(session)

    cutoff = (
        int(time.time() * 1000)
        - WICK_HISTORY_HOURS * INTERVAL_MS
    )

    # Завантажуємо свічки BTC один раз за цикл сканування.
    try:
        btc_candles = await get_closed_1h_candles(
            session, "BTC-USDT", limit=60
        )
    except Exception as e:
        logger.exception("[WICK BTC DATA ERROR]: %s", e)
        btc_candles = []

    for symbol in symbols:
        try:
            candles = await get_closed_1h_candles(
                session, symbol, limit=60
            )

            if len(candles) < 15:
                continue

            candles = [
                c for c in candles
                if c["time"] >= cutoff
            ]

            if not candles:
                continue

            # Кореляція використовується тільки для фільтрації повідомлень.
            correlation = calculate_wick_btc_correlation(
                candles, btc_candles
            )

            if correlation is None:
                btc_correlation = "н/д"
                send_notification = True
            else:
                btc_correlation = f"{correlation:+.2f}"
                send_notification = -0.50 <= correlation <= 0.50

            symbol_state = state.setdefault(
                symbol,
                {"last_processed": 0, "pending": []}
            )

            pending = symbol_state.setdefault("pending", [])
            last_processed = symbol_state.get("last_processed", 0)

            new_candles = [
                c for c in candles
                if c["time"] > last_processed
            ]

            if not new_candles:
                continue

            for candle in new_candles:
                atr = calculate_atr(
                    [
                        c for c in candles
                        if c["time"] <= candle["time"]
                    ],
                    14
                )

                # Позначаємо, чи спрацював старий рівень на цій свічці.
                level_triggered = False

                # ==================================================
                # 1. ПЕРЕВІРКА РАНІШЕ ЗБЕРЕЖЕНИХ РІВНІВ
                # ==================================================

                for level in pending[:]:
                    if candle["time"] <= level["time"]:
                        continue

                    price = level["level"]
                    side = level["side"]

                    # НИЖНЯ ТІНЬ
                    if side == "lower":

                        # Свіп нижньої тіні.
                        if (
                            candle["low"] < price
                            and candle["close"] > price
                        ):
                            if send_notification:
                                await send_telegram(
                                    session,
                                    f"❗⏫ Свіп нижньої тіні\n"
                                    f"{symbol}\n"
                                    f"Рівень: {price}\n"
                                    f"Кореляція з BTC: {btc_correlation}"
                                )

                            pending.remove(level)
                            level_triggered = True
                            continue

                        # Ретест нижньої тіні без свіпу.
                        if (
                            atr is not None
                            and candle["low"] >= price
                            and candle["low"] - price <= atr * 0.2
                            and candle["close"] > candle["open"]
                        ):
                            if send_notification:
                                await send_telegram(
                                    session,
                                    f"❗⬆️ Ретест нижньої тіні без свіпу\n"
                                    f"{symbol}\n"
                                    f"Рівень: {price}\n"
                                    f"Кореляція з BTC: {btc_correlation}"
                                )

                            pending.remove(level)
                            level_triggered = True
                            continue

                    # ВЕРХНЯ ТІНЬ
                    elif side == "upper":

                        # Свіп верхньої тіні.
                        if (
                            candle["high"] > price
                            and candle["close"] < price
                        ):
                            if send_notification:
                                await send_telegram(
                                    session,
                                    f"❗⏬ Свіп верхньої тіні\n"
                                    f"{symbol}\n"
                                    f"Рівень: {price}\n"
                                    f"Кореляція з BTC: {btc_correlation}"
                                )

                            pending.remove(level)
                            level_triggered = True
                            continue

                        # Ретест верхньої тіні без свіпу.
                        if (
                            atr is not None
                            and candle["high"] <= price
                            and price - candle["high"] <= atr * 0.2
                            and candle["close"] < candle["open"]
                        ):
                            if send_notification:
                                await send_telegram(
                                    session,
                                    f"❗⬇️ Ретест верхньої тіні без свіпу\n"
                                    f"{symbol}\n"
                                    f"Рівень: {price}\n"
                                    f"Кореляція з BTC: {btc_correlation}"
                                )

                            pending.remove(level)
                            level_triggered = True
                            continue

                # Якщо старий рівень спрацював,
                # не шукаємо на цій самій свічці нову тінь.
                if level_triggered:
                    symbol_state["last_processed"] = candle["time"]
                    continue

                # ==================================================
                # 2. ВИЗНАЧЕННЯ НОВИХ ТІНЕЙ ПОТОЧНОЇ СВІЧКИ
                # ==================================================

                signals = get_wick_signals(candle)

                # ==================================================
                # 3. РІВНІ ТІНЕЙ
                # ==================================================

                if signals and signals[0].get("equal_wicks"):

                    lower_signal = next(
                        s for s in signals
                        if s["side"] == "lower"
                    )

                    upper_signal = next(
                        s for s in signals
                        if s["side"] == "upper"
                    )

                    lower_existing = next(
                        (
                            p for p in pending
                            if p["side"] == "lower"
                        ),
                        None
                    )

                    upper_existing = next(
                        (
                            p for p in pending
                            if p["side"] == "upper"
                        ),
                        None
                    )

                    lower_updated = (
                        lower_existing is None
                        or lower_signal["level"] < lower_existing["level"]
                    )

                    upper_updated = (
                        upper_existing is None
                        or upper_signal["level"] > upper_existing["level"]
                    )

                    if lower_updated:
                        if lower_existing is not None:
                            pending.remove(lower_existing)

                        pending.append({
                            "side": "lower",
                            "level": lower_signal["level"],
                            "time": lower_signal["time"],
                        })

                    if upper_updated:
                        if upper_existing is not None:
                            pending.remove(upper_existing)

                        pending.append({
                            "side": "upper",
                            "level": upper_signal["level"],
                            "time": upper_signal["time"],
                        })

                    if (
                        send_notification
                        and (lower_updated or upper_updated)
                    ):
                        await send_telegram(
                            session,
                            f"🟰 Закриття свічки: тіні рівні\n"
                            f"{symbol}\n"
                            f"Нижній рівень: {candle['low']}\n"
                            f"Верхній рівень: {candle['high']}\n"
                            f"Кореляція з BTC: {btc_correlation}"
                        )

                else:
                    for signal in signals:
                        side = signal["side"]

                        existing = next(
                            (
                                p for p in pending
                                if p["side"] == side
                            ),
                            None
                        )

                        # НОВА НИЖНЯ ТІНЬ
                        if side == "lower":

                            # Зберігаємо тільки новий нижчий мінімум.
                            if (
                                existing is None
                                or signal["level"] < existing["level"]
                            ):
                                if existing is not None:
                                    pending.remove(existing)

                                pending.append(signal)

                                if send_notification:
                                    await send_telegram(
                                        session,
                                        f"⬆️ Закриття свічки з нижньою тінню\n"
                                        f"{symbol}\n"
                                        f"Рівень: {signal['level']}\n"
                                        f"Кореляція з BTC: {btc_correlation}"
                                    )

                        # НОВА ВЕРХНЯ ТІНЬ
                        elif side == "upper":

                            # Зберігаємо тільки новий вищий максимум.
                            if (
                                existing is None
                                or signal["level"] > existing["level"]
                            ):
                                if existing is not None:
                                    pending.remove(existing)

                                pending.append(signal)

                                if send_notification:
                                    await send_telegram(
                                        session,
                                        f"⬇️ Закриття свічки з верхньою тінню\n"
                                        f"{symbol}\n"
                                        f"Рівень: {signal['level']}\n"
                                        f"Кореляція з BTC: {btc_correlation}"
                                    )

                # Оновлюємо час останньої обробленої свічки.
                symbol_state["last_processed"] = candle["time"]

            symbol_state["pending"] = pending

        except Exception as e:
            logger.exception(
                "[WICK SCAN ERROR] %s: %s", symbol, e
            )

    save_wick_state(state)
    
def detect_1h_reversal_candle_pattern(candles):
    """Патерн розвороту на трьох останніх закритих свічках 1H."""
    if len(candles) < 3:
        return None

    first, signal_candle, confirmation = candles[-3:]

    first_red = first["close"] < first["open"]
    second_red = signal_candle["close"] < signal_candle["open"]
    confirmation_green = confirmation["close"] > confirmation["open"]

    second_body = abs(signal_candle["open"] - signal_candle["close"])
    confirmation_body = abs(confirmation["open"] - confirmation["close"])

    second_lower_wick = min(
        signal_candle["open"], signal_candle["close"]
    ) - signal_candle["low"]

    confirmation_lower_wick = min(
        confirmation["open"], confirmation["close"]
    ) - confirmation["low"]

    if (
        first_red
        and second_red
        and confirmation_green
        and (
            second_lower_wick > second_body
            or confirmation_lower_wick > confirmation_body
        )
        and confirmation["open"] <= signal_candle["close"]
        and confirmation["close"] >= signal_candle["open"]
    ):
        return {
            "direction": "long",
            "zone_low": signal_candle["low"],
            "zone_high": min(
                signal_candle["open"], signal_candle["close"]
            ),
            "confirmation_time": confirmation["time"],
        }

    first_green = first["close"] > first["open"]
    second_green = signal_candle["close"] > signal_candle["open"]
    confirmation_red = confirmation["close"] < confirmation["open"]

    second_upper_wick = signal_candle["high"] - max(
        signal_candle["open"], signal_candle["close"]
    )

    confirmation_upper_wick = confirmation["high"] - max(
        confirmation["open"], confirmation["close"]
    )

    if (
        first_green
        and second_green
        and confirmation_red
        and (
            second_upper_wick > second_body
            or confirmation_upper_wick > confirmation_body
        )
        and confirmation["open"] >= signal_candle["close"]
        and confirmation["close"] <= signal_candle["open"]
    ):
        return {
            "direction": "short",
            "zone_low": max(
                signal_candle["open"], signal_candle["close"]
            ),
            "zone_high": signal_candle["high"],
            "confirmation_time": confirmation["time"],
        }

    return None
    
async def analyze_reversal_pattern_symbol(
    session, symbol, disp_name, btc_candles
):
    try:
        candles = await get_closed_1h_candles(
            session, symbol, limit=60
        )

        if len(candles) < CORRELATION_PERIOD + 1:
            return None

        pattern = detect_1h_reversal_candle_pattern(candles)

        correlation = None

        if pattern:
            correlation = calculate_btc_correlation(
                candles, btc_candles
            )

        return {
            "symbol": symbol,
            "disp_name": disp_name,
            "candles": candles,
            "pattern": pattern,
            "correlation": correlation,
        }

    except Exception as exc:
        logger.exception("[REVERSAL PATTERN ERROR] %s", symbol)
        return {"__error__": f"{symbol}: {exc}"}


async def scan_reversal_candle_pattern(session):
    logger.info("[1H REVERSAL PATTERN SCAN START]")

    state = load_retest_state()

    try:
        sym_map = await get_usdt_symbols(session)
        symbols = [
            s for s in sorted(sym_map)
            if s != "BTC-USDT"
        ]

        btc_candles = await get_closed_1h_candles(
            session, "BTC-USDT", limit=60
        )

        if len(btc_candles) < CORRELATION_PERIOD + 1:
            logger.error(
                "[1H REVERSAL PATTERN] Недостатньо свічок BTC для кореляції"
            )
            return

    except Exception as exc:
        logger.exception("[1H REVERSAL PATTERN INIT ERROR]")
        await notify_error(
            session,
            "Помилка запуску сканера розворотного патерну 1H",
            exc
        )
        return

    results = await asyncio.gather(
        *(
            analyze_reversal_pattern_symbol(
                session,
                symbol,
                sym_map.get(symbol, symbol),
                btc_candles
            )
            for symbol in symbols
        ),
        return_exceptions=True,
    )

    sent = 0
    errors = 0

    for result in results:
        if isinstance(result, Exception):
            errors += 1
            logger.error(
                "[1H REVERSAL PATTERN TASK ERROR] %s", result
            )
            continue

        if not isinstance(result, dict):
            continue

        if "__error__" in result:
            errors += 1
            logger.error(
                "[1H REVERSAL PATTERN SYMBOL ERROR] %s",
                result["__error__"]
            )
            continue

        symbol = result["symbol"]
        disp_name = result["disp_name"]
        candles = result["candles"]
        pattern = result["pattern"]
        correlation = result["correlation"]

        if not candles:
            continue

        last_candle = candles[-1]

        s_norm = symbol.replace("-", "").upper()
        d_norm = disp_name.replace("-", "").upper() if disp_name else s_norm
        label = (
            f"{disp_name} ({symbol})"
            if d_norm and d_norm != s_norm
            else symbol
        )

        # 1. Перевіряємо кожну нову закриту свічку
        # на дотик до зони раніше підтвердженого поглинання.
        saved = state.get(symbol)

        if saved and last_candle["time"] > saved["confirmation_time"]:
            tolerance = saved["tolerance"]

            expanded_low = saved["zone_low"] - tolerance
            expanded_high = saved["zone_high"] + tolerance

            touched_zone = (
                last_candle["low"] <= expanded_high
                and last_candle["high"] >= expanded_low
            )

            if touched_zone:
                if saved["direction"] == "long":
                    retest_title = "❗📈 Лонг — ретест (1H)"
                else:
                    retest_title = "❗📉 Шорт — ретест (1H)"

                corr_text = (
                    f"{saved['correlation']:.2f}"
                    if saved.get("correlation") is not None
                    else "н/д"
                )

                message = (
                    f"{retest_title}\n"
                    f"Монета: {label}\n"
                    f"Зона ретесту: "
                    f"{saved['zone_low']:.8f} – "
                    f"{saved['zone_high']:.8f}\n"
                    f"Кореляція з BTC: {corr_text}"
                )

                if await send_telegram(session, message):
                    sent += 1

        # 2. Перевіряємо нове початкове поглинання.
        if not pattern:
            continue

        confirmation_time = pattern["confirmation_time"]

        # Не надсилаємо повторно той самий початковий патерн.
        if (
            saved
            and saved.get("confirmation_time") == confirmation_time
        ):
            continue

        if correlation is None:
            continue

        if not (
            EMA50_CORRELATION_MIN
            <= correlation
            <= EMA50_CORRELATION_MAX
        ):
            continue

        atr = calculate_atr(candles, RETEST_ATR_PERIOD)

        if atr is None:
            continue

        tolerance = atr * RETEST_ATR_MULTIPLIER

        direction = pattern["direction"]
        direction_text = (
            "📈 LONG" if direction == "long" else "📉 SHORT"
        )

        message = (
            f"{direction_text} (1H)\n"
            f"Монета: {label}\n"
            f"Кореляція з BTC: {correlation:.2f}"
        )

        if await send_telegram(session, message):
            state[symbol] = {
                "direction": direction,
                "zone_low": pattern["zone_low"],
                "zone_high": pattern["zone_high"],
                "confirmation_time": confirmation_time,
                "tolerance": tolerance,
                "correlation": correlation,
            }

            save_retest_state(state)
            sent += 1

    logger.info(
        "[1H REVERSAL PATTERN SCAN FINISH] Перевірено: %s | "
        "Повідомлень: %s | Помилок: %s",
        len(symbols),
        sent,
        errors
        )
    
    
def seconds_until_next_slot(slots=(1, EMA20_SCAN_MINUTE)):
    now = datetime.now(KYIV_TZ)
    candidates = []
    for m in slots:
        dt = now.replace(minute=m, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(hours=1)
        candidates.append((dt, m))
    next_dt, slot_minute = min(candidates, key=lambda x: x[0])
    return max(1.0, (next_dt - now).total_seconds()), slot_minute
    
async def ema_cross_15m_loop(session):
    while True:
        delay = seconds_until_next_15m_slot()
        await asyncio.sleep(delay)

        try:
            await scan_ema_cross_15m(session)
        except Exception as exc:
            logger.exception("[EMA CROSS 15M LOOP ERROR]")
            await notify_error(
                session,
                "Помилка сканування перетину EMA 20/50 на 15M",
                exc,
            )
def seconds_until_next_15m_slot():
    now = datetime.now(KYIV_TZ)
    current = now.replace(second=0, microsecond=0)

    slots = (1, 16, 31, 46)

    candidates = [
        current.replace(minute=minute)
        for minute in slots
        if minute > current.minute
    ]

    if candidates:
        next_run = candidates[0]
    else:
        next_hour = current.replace(minute=0) + timedelta(hours=1)
        next_run = next_hour.replace(minute=1)

    return max(0, (next_run - now).total_seconds())

async def main():
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    connector = aiohttp.TCPConnector(limit=MAX_CONCURRENT_REQUESTS)

    async with aiohttp.ClientSession(
        timeout=timeout,
        connector=connector
    ) as session:
        logger.info(
            "[BOT START] Активні сповіщення: поглинання 1H, "
            "свіпи тіней 1H, перетин EMA 20/50 на 15M"
        )

        await send_telegram(
            session,
            "Бот BingX запущено.\n"
            "Активні сповіщення:\n"
            "• Поглинання та ретест 1H\n"
            "• Свіпи тіней та їхні ретести 1H\n"
            "• Перетин EMA 20/50 на 15M"
        )

        # Завантажуємо історичні свічки за останні 24 години.
        await initialize_wick_state(session)

        ping_task = asyncio.create_task(self_ping_loop(session))
        ema_task = asyncio.create_task(ema_cross_15m_loop(session))

        delay_1h, _ = seconds_until_next_slot((3,))
        next_1h = datetime.now(KYIV_TZ) + timedelta(seconds=delay_1h)

        try:
            while True:
                now = datetime.now(KYIV_TZ)
                delay = (next_1h - now).total_seconds()

                await asyncio.sleep(max(0, delay))

                delay_1h, _ = seconds_until_next_slot((3,))
                next_1h = datetime.now(KYIV_TZ) + timedelta(
                    seconds=delay_1h
                )

                try:
                    # Чинний сигнал поглинання та його ретест.
                    await scan_reversal_candle_pattern(session)

                    # Окремий сканер тіней та їхніх свіпів.
                    await scan_wick_sweeps(session)

                except Exception as exc:
                    logger.exception("[1H SCAN ERROR]")
                    await notify_error(
                        session,
                        "Помилка сканування сигналів 1H",
                        exc
                    )

        finally:
            ping_task.cancel()
            ema_task.cancel()

            await asyncio.gather(
                ping_task,
                ema_task,
                return_exceptions=True
            )
            
if __name__ == "__main__":
    threading.Thread(
        target=run_health_server,
        daemon=True
    ).start()

    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("[BOT STOP] Зупинено вручну")

    except Exception as exc:
        logger.exception("[BOT CRASH]")

        async def report_crash():
            timeout = aiohttp.ClientTimeout(total=10)

            async with aiohttp.ClientSession(timeout=timeout) as session:
                await notify_error(
                    session,
                    "Бот аварійно завершив роботу",
                    exc
                )

        try:
            asyncio.run(report_crash())
        except Exception:
            logger.exception("[CRASH NOTIFICATION ERROR]")

        raise
            
