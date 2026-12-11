#!/usr/bin/env python3
"""
FCPO MTF Bias: Python port of Zul's TradingView indicator "MTF Bias + Previous Period Levels".

Per timeframe (Daily / Weekly / Monthly) the LAST COMPLETED candle gives:
  bias  = BULLISH if close > open, BEARISH if close < open, else DOJI
  level = its high / low  (PDH/PDL, PWH/PWL, PMH/PML)
Overall (same rule as the Pine script):
  3 bull = STRONG BULLISH, 3 bear = STRONG BEARISH, 2+ bull = BULLISH, 2+ bear = BEARISH, else NEUTRAL

Candles come from TradingView's own chart feed (same data as the dashboard on Zul's chart),
symbol FCPO_BIAS_SYMBOL (default MYX:FCPO1!, which TradingView rolls to the active contract).
No login: the feed is the public delayed one, which is fine for previous-period candles.

Trading-day rule: FCPO has a night session (21:00-23:30 MYT, Mon-Thu evenings) that belongs to the
NEXT day's candle, so TradingView stamps that candle at 21:00 of the evening before. A candle's
trading date = (start time + 6 h).date(). "Previous" = the last candle whose trading day / week /
month is before today's, so a 09:45 run on Monday uses Friday (not Thursday) as the previous day.

Run standalone to print the block:  python fcpo_bias.py
"""

import asyncio
import json
import logging
import os
import random
import re
import string
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)

MYT = timezone(timedelta(hours=8))
TV_WS_URL = "wss://data.tradingview.com/socket.io/websocket"
TV_ORIGIN = "https://www.tradingview.com"
BIAS_SYMBOL = os.getenv("FCPO_BIAS_SYMBOL", "MYX:FCPO1!")
NIGHT_SHIFT = timedelta(hours=6)  # 21:00 night-session start + 6 h = next calendar day

MONTHS_MS = ["Jan", "Feb", "Mac", "Apr", "Mei", "Jun", "Jul", "Ogos", "Sep", "Okt", "Nov", "Dis"]
DAYS_MS = ["Isn", "Sel", "Rab", "Kha", "Jum", "Sab", "Ahd"]

# timeframe → (TradingView resolution, bars to request, period key of a trading date)
TIMEFRAMES = {
    "DAILY": ("1D", 10, lambda d: d),
    "WEEKLY": ("1W", 6, lambda d: d.isocalendar()[:2]),
    "MONTHLY": ("1M", 4, lambda d: (d.year, d.month)),
}
LEVEL_NAMES = {"DAILY": ("PDH", "PDL"), "WEEKLY": ("PWH", "PWL"), "MONTHLY": ("PMH", "PML")}


@dataclass
class Candle:
    start: datetime  # MYT
    open: float
    high: float
    low: float
    close: float

    @property
    def trade_date(self) -> date:
        return (self.start + NIGHT_SHIFT).date()

    @property
    def bias(self) -> int:
        return 1 if self.close > self.open else -1 if self.close < self.open else 0


@dataclass
class BiasResult:
    symbol: str
    previous: dict[str, Candle]  # "DAILY"/"WEEKLY"/"MONTHLY" → last completed candle
    last: Candle | None          # newest daily candle (may be today's, still forming)

    @property
    def bull_count(self) -> int:
        return sum(c.bias == 1 for c in self.previous.values())

    @property
    def bear_count(self) -> int:
        return sum(c.bias == -1 for c in self.previous.values())

    @property
    def overall(self) -> str:
        if len(self.previous) < 3:
            return "N/A"
        if self.bull_count == 3:
            return "STRONG BULLISH"
        if self.bear_count == 3:
            return "STRONG BEARISH"
        if self.bull_count >= 2:
            return "BULLISH"
        if self.bear_count >= 2:
            return "BEARISH"
        return "NEUTRAL"


# ---------------------------------------------------------------------------
# TradingView chart feed
# ---------------------------------------------------------------------------

def _frame(func: str, params: list) -> str:
    body = json.dumps({"m": func, "p": params}, separators=(",", ":"))
    return f"~m~{len(body)}~m~{body}"


async def fetch_candles(symbol: str, resolution: str, count: int, timeout: float = 20.0) -> list[Candle]:
    """Last `count` candles (oldest first) of one timeframe from TradingView's chart websocket."""
    import websockets

    session = "cs_" + "".join(random.choices(string.ascii_lowercase, k=12))
    candles: list[Candle] = []
    async with websockets.connect(TV_WS_URL, origin=TV_ORIGIN, user_agent_header="Mozilla/5.0",
                                  open_timeout=timeout) as ws:
        for func, params in [
            ("set_auth_token", ["unauthorized_user_token"]),
            ("chart_create_session", [session, ""]),
            ("resolve_symbol", [session, "sym", "=" + json.dumps({"symbol": symbol, "adjustment": "splits"})]),
            ("create_series", [session, "s1", "s1", "sym", resolution, count, ""]),
        ]:
            await ws.send(_frame(func, params))

        async def read_until_complete():
            while True:
                raw = await ws.recv()
                for part in re.split(r"~m~\d+~m~", raw)[1:]:
                    if part.startswith("~h~"):  # heartbeat: echo it back
                        await ws.send(f"~m~{len(part)}~m~{part}")
                        continue
                    if not part.startswith("{"):
                        continue
                    msg = json.loads(part)
                    kind = msg.get("m")
                    if kind in ("timescale_update", "du") and "s1" in msg["p"][1]:
                        for bar in msg["p"][1]["s1"].get("s", []):
                            t, o, h, l, c = bar["v"][:5]
                            candles.append(Candle(datetime.fromtimestamp(t, MYT), o, h, l, c))
                    elif kind == "series_completed":
                        return
                    elif kind in ("critical_error", "symbol_error", "series_error", "protocol_error"):
                        raise RuntimeError(f"TradingView {kind}: {msg.get('p')}")

        await asyncio.wait_for(read_until_complete(), timeout)

    by_start = {c.start: c for c in candles}  # "du" updates repeat the forming bar
    return [by_start[k] for k in sorted(by_start)]


def last_completed(candles: list[Candle], today: date, period_key) -> Candle | None:
    """The newest candle whose trading period is before today's period."""
    done = [c for c in candles if period_key(c.trade_date) < period_key(today)]
    return done[-1] if done else None


async def compute_bias(now: datetime | None = None, symbol: str = BIAS_SYMBOL) -> BiasResult:
    now = now or datetime.now(MYT)
    today = now.astimezone(MYT).date()
    results = await asyncio.gather(*(fetch_candles(symbol, res, n) for res, n, _ in TIMEFRAMES.values()))

    previous: dict[str, Candle] = {}
    for (name, (_, _, key)), candles in zip(TIMEFRAMES.items(), results):
        candle = last_completed(candles, today, key)
        if candle:
            previous[name] = candle
    daily = results[0]
    return BiasResult(symbol=symbol, previous=previous, last=daily[-1] if daily else None)


# ---------------------------------------------------------------------------
# Telegram block
# ---------------------------------------------------------------------------

BIAS_TEXT = {1: "BULLISH", -1: "BEARISH", 0: "DOJI"}
OVERALL_ICON = {"STRONG BULLISH": "🟢🟢", "BULLISH": "🟢", "NEUTRAL": "🟡",
                "BEARISH": "🔴", "STRONG BEARISH": "🔴🔴", "N/A": "⚪"}


def overall_label(result: BiasResult | None) -> str:
    """e.g. '🔴 BEARISH' for the brief header."""
    overall = result.overall if result else "N/A"
    return f"{OVERALL_ICON[overall]} {overall}"


def _period_text(name: str, c: Candle) -> str:
    d = c.trade_date
    if name == "DAILY":
        return f"{DAYS_MS[d.weekday()]} {d.day} {MONTHS_MS[d.month - 1]}"
    if name == "WEEKLY":
        monday = d - timedelta(days=d.weekday())
        return f"minggu {monday.day} {MONTHS_MS[monday.month - 1]}"
    return f"{MONTHS_MS[d.month - 1]} {d.year}"


def _where(price: float, high: float, low: float, hi_name: str, lo_name: str) -> str:
    if price > high:
        return f"atas {hi_name}"
    if price < low:
        return f"bawah {lo_name}"
    return "dalam range"


def format_bias_block(result: BiasResult) -> str:
    """Dashboard as Telegram HTML: table + overall + where the latest price sits."""
    lines = [f"📐 <b>BIAS MTF</b> <i>({result.symbol})</i>", "<pre>",
             f"{'TF':<8}{'BIAS':<9}{'HIGH':>6}{'LOW':>6}"]
    for name in TIMEFRAMES:
        c = result.previous.get(name)
        if c:
            lines.append(f"{name:<8}{BIAS_TEXT[c.bias]:<9}{c.high:>6.0f}{c.low:>6.0f}")
        else:
            lines.append(f"{name:<8}{'n/a':<9}")
    lines.append(f"{'OVERALL':<8}{result.overall}")
    lines.append("</pre>")

    refs = [f"{n[0]} = {_period_text(n, c)}" for n, c in result.previous.items()]
    if refs:
        lines.append("<i>Candle: " + " · ".join(refs) + "</i>")

    if result.last and result.previous:
        price = result.last.close
        where = [f"{n[0]}: {_where(price, c.high, c.low, *LEVEL_NAMES[n])}"
                 for n, c in result.previous.items()]
        stamp = result.last.start + NIGHT_SHIFT  # trading date of the newest candle
        lines.append(f"Harga terkini <b>{price:,.0f}</b> ({DAYS_MS[stamp.weekday()]} {stamp.day} "
                     f"{MONTHS_MS[stamp.month - 1]}) → " + " · ".join(where))
    return "\n".join(lines)


def format_bias_for_prompt(result: BiasResult) -> str:
    """Plain-text version for the Claude prompt."""
    lines = [f"MTF candle bias from TradingView {result.symbol} (Zul's main bias; last completed candles):"]
    for name, c in result.previous.items():
        hi, lo = LEVEL_NAMES[name]
        lines.append(f"- {name} ({_period_text(name, c)}): O {c.open:.0f} H {c.high:.0f} L {c.low:.0f} "
                     f"C {c.close:.0f} → {BIAS_TEXT[c.bias]}; {hi} {c.high:.0f}, {lo} {c.low:.0f}")
    lines.append(f"- OVERALL: {result.overall}")
    if result.last:
        lines.append(f"- Latest price on that feed: {result.last.close:.0f}")
    return "\n".join(lines)


async def build_bias_message(now: datetime | None = None) -> str:
    """Standalone /bias message (no Claude, no API cost)."""
    now = now or datetime.now(MYT)
    result = await compute_bias(now)
    return f"{format_bias_block(result)}\n\n<i>Rujukan teknikal sahaja, bukan nasihat pelaburan.</i>"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(asyncio.run(build_bias_message()))
