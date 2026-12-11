#!/usr/bin/env python3
"""
FCPO Morning Brief — pre-open market sentiment for Bursa Malaysia crude palm oil futures.

Two layers:
1. Scorecard (rule-based, deterministic): numbers fetched directly from MPOC (FCPO 3rd-month
   settlements) and Yahoo Finance (CBOT soyoil, Brent, USD/MYR). Each factor scores +1/0/-1.
2. Analysis (Claude + web search): short hedge-fund style FCPO view (~2,000-2,500 chars) —
   view, overnight, fundamentals, catalyst/risk, valuation, technicals, bull/base/bear ranges,
   plan levels, thesis, sources. Claude also scores Dalian and exports, which have no free price
   feed. Always one Telegram message; if it is too long, the last sections are dropped.

Header bias = MTF candle bias from Zul's TradingView indicator (fcpo_bias.py): previous
Daily / Weekly / Monthly candle + PDH/PDL, PWH/PWL, PMH/PML. The factor scorecard stays as
"faktor luar" (external sentiment): total >= +2 positive, <= -2 negative, otherwise neutral.

Run standalone to print a brief without Telegram:  python fcpo_brief.py
"""

import asyncio
import html
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from fcpo_bias import BiasResult, compute_bias, format_bias_block, format_bias_for_prompt, overall_label

logger = logging.getLogger(__name__)

MYT = timezone(timedelta(hours=8))  # Malaysia has no DST
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; fcpo-brief/1.0)"}

MPOC_URL = "https://www.mpoc.org.my/market-insight/daily-palm-oil-prices/"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1d"

# Yahoo symbols → (label, threshold % for a +1/-1 score, palm-direction sign)
# sign +1: instrument up = bullish palm. USD/MYR up = weaker ringgit = palm cheaper abroad = bullish.
YAHOO_FACTORS = {
    "ZL=F": ("Soyoil CBOT", 0.3, +1),
    "BZ=F": ("Brent", 0.5, +1),
    "MYR=X": ("USD/MYR", 0.15, +1),
}

DEFAULT_MODEL = "claude-opus-5-5"
BULL_THRESHOLD = 2
BEAR_THRESHOLD = -2
MESSAGE_LIMIT = 4000  # Telegram caps a message at 4,096 chars; the brief must fit in one
SEARCH_LIMIT = 10  # web searches per brief; the "FCPO narrative" log line shows how many were used

# Zul's mandatory trading SOP (1 contract, RM25 per tick). Shown under every brief and by /sop.
# Override with env vars when the capital changes.
FCPO_TICK_VALUE = 25  # RM per tick per contract (fixed by Bursa)
SOP_MAX_LOSS_TRADE = int(os.getenv("FCPO_SOP_MAX_LOSS_TRADE", "250"))    # RM per entry
SOP_MAX_LOSS_MONTH = int(os.getenv("FCPO_SOP_MAX_LOSS_MONTH", "1000"))   # RM per calendar month
SOP_RR = float(os.getenv("FCPO_SOP_RR", "2.85"))
SOP_CONSERVATIVE_LOSS = int(os.getenv("FCPO_SOP_CONSERVATIVE_LOSS", "200"))  # RM, the smaller profile
SOP_DAILY_MAX_SL = int(os.getenv("FCPO_SOP_DAILY_MAX_SL", "2"))  # consecutive stop-outs → done for the day
SOP_BE_RR = (1.5, 2.0)  # at this profit (in R) move the stop to breakeven + 1 tick
SOP_MIN_RR = float(os.getenv("FCPO_SOP_MIN_RR", "2"))  # last TP (last high / res / sup) below this → skip

DAYS_MS = ["Isnin", "Selasa", "Rabu", "Khamis", "Jumaat", "Sabtu", "Ahad"]
MONTHS_MS = ["Jan", "Feb", "Mac", "Apr", "Mei", "Jun", "Jul", "Ogos", "Sep", "Okt", "Nov", "Dis"]


@dataclass
class Factor:
    name: str
    detail: str
    score: int | None  # None = data unavailable (counts as 0)


@dataclass
class MarketData:
    fcpo_contract: str | None = None
    fcpo_settlements: list[tuple[str, int]] = field(default_factory=list)  # oldest → newest
    yahoo: dict[str, dict] = field(default_factory=dict)  # symbol → {price, change_pct}
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Data fetch
# ---------------------------------------------------------------------------

async def fetch_mpoc(client: httpx.AsyncClient, data: MarketData) -> None:
    """FCPO 3rd-month settlements (last ~10 trading days) from MPOC's daily price page."""
    try:
        resp = await client.get(MPOC_URL)
        resp.raise_for_status()
        page = resp.text
        rows = re.findall(r"<tr><td>(\d{1,2} \w{3} \d{2})</td><td>(\d{4,5})</td></tr>", page)
        data.fcpo_settlements = [(d, int(p)) for d, p in rows]
        m = re.search(r"\((\w{3}), (\d{2}) Contract\)", page)
        if m:
            data.fcpo_contract = f"{m.group(1)}{m.group(2)}"
        if not data.fcpo_settlements:
            data.errors.append("MPOC: settlement table not found (page layout changed?)")
    except Exception as e:
        data.errors.append(f"MPOC: {e}")


async def fetch_yahoo(client: httpx.AsyncClient, symbol: str, data: MarketData) -> None:
    """Last price + % change vs previous close for one Yahoo Finance symbol."""
    try:
        resp = await client.get(YAHOO_URL.format(symbol=symbol))
        resp.raise_for_status()
        meta = resp.json()["chart"]["result"][0]["meta"]
        data.yahoo[symbol] = {
            "price": float(meta["regularMarketPrice"]),
            "change_pct": float(meta["regularMarketChangePercent"]),
        }
    except Exception as e:
        data.errors.append(f"Yahoo {symbol}: {e}")


async def fetch_market_data() -> MarketData:
    data = MarketData()
    async with httpx.AsyncClient(headers=HTTP_HEADERS, timeout=20.0, follow_redirects=True) as client:
        await asyncio.gather(
            fetch_mpoc(client, data),
            *(fetch_yahoo(client, s, data) for s in YAHOO_FACTORS),
        )
    return data


# ---------------------------------------------------------------------------
# Scorecard
# ---------------------------------------------------------------------------

def score_change(change_pct: float, threshold: float, sign: int) -> int:
    if change_pct >= threshold:
        return sign
    if change_pct <= -threshold:
        return -sign
    return 0


def build_factors(data: MarketData) -> list[Factor]:
    factors = []

    # FCPO trend: last settlement vs average of the settlements MPOC shows (~10 days)
    s = data.fcpo_settlements
    if len(s) >= 5:
        last = s[-1][1]
        avg = sum(p for _, p in s) / len(s)
        trend = +1 if last > avg else -1 if last < avg else 0
        factors.append(Factor("Trend FCPO", f"{last:,} vs purata {len(s)} hari {avg:,.0f}", trend))
    else:
        factors.append(Factor("Trend FCPO", "data tiada", None))

    for symbol, (label, threshold, sign) in YAHOO_FACTORS.items():
        q = data.yahoo.get(symbol)
        if q:
            detail = f"{q['price']:.4g} ({q['change_pct']:+.2f}%)"
            factors.append(Factor(label, detail, score_change(q["change_pct"], threshold, sign)))
        else:
            factors.append(Factor(label, "data tiada", None))
    return factors


def bias_label(total: int) -> str:
    if total >= BULL_THRESHOLD:
        return "🟢 BULLISH"
    if total <= BEAR_THRESHOLD:
        return "🔴 BEARISH"
    return "🟡 NEUTRAL"


# ---------------------------------------------------------------------------
# Claude narrative
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """Act as a professional commodities analyst with the mindset of a hedge fund portfolio manager. Write a short pre-open analysis of Bursa Malaysia crude palm oil futures (FCPO) using the latest verified information. The reader is a Malaysian retail trader who skims it on Telegram before the 10:30am MYT open, to know whether the market looks okay today, the sentiment, and the bullish/bearish bias before he trades.

Length: 2,000-2,500 characters for the whole analysis, never more than 2,700, so it fits in one Telegram message together with the scorecard. Each section is 1-3 short lines: the key number plus a brief explanation of why it matters for price. No filler and no background he already knows. Cut detail before you cut a section.

FCPO is a futures contract, not a company: no P/E, EPS or dividend talk.

Language and format: Bahasa Melayu (casual, clear), keeping market terms in English (support, resistance, breakout, spread, etc.). Plain text only: no Markdown, no asterisks, no tables, no links. One blank line between sections, and each section starts with its emoji heading exactly as listed.

Sources: use web search, focused on the last ~24 hours for price action and on the latest release for each dataset. Prefer primary or reputable sources: Bursa Malaysia, MPOB, MPOC, Bernama, Reuters, Bloomberg, The Edge, The Star, Business Recorder, Intertek/ITS, AmSpec, GAPKI. Never invent prices or figures. If a key figure can't be verified, say so in a few words.

Facts vs assumptions: put a short source tag after key figures, e.g. (MPOB) or (ITS 1-10 Nov). Start estimates and judgements with "Andaian:".

Sections, in this order:

📌 TL;DR: Pandangan POSITIF / NEUTRAL / NEGATIF for today, with the main reason in a sentence. Then the reference contract and price used (latest benchmark settlement and date), and yesterday's Dec and Jan settlements with change. The MTF candle bias in the input is the reader's main bias: if your view differs from it, say why in a few words.
🌏 Overnight: Dalian palm olein, CBOT soyoil, crude oil, ringgit; direction and the reason in a few words.
📊 Fundamental: the one or two figures driving the market now (MPOB stocks, ITS/AmSpec exports, Indonesia levy/B50).
🚀 Katalis / ⚠️ Risiko: the main upside catalyst and the main risk, one line each with a short reason.
💰 Penilaian: cheap, fair or expensive, based on the palm-soy spread or the 1-year range, and why.
📈 Teknikal: trend, support and resistance for the benchmark contract; use the PDH/PDL, PWH/PWL and PMH/PML levels from the input as the key levels.
🐂⚖️🐻 Senario: Bull / Base / Bear price range in RM for the next 1-3 months with rough probabilities (adding up to 100%), one line each.
🎯 Pelan: accumulation zone, breakout confirmation level, invalidation level. If a major release lands today (MPOB report, export data on the 10th/15th/20th/25th/month-end, Indonesia announcements), flag it because it can flip the morning bias.
🧭 Tesis: 1-2 lines: long, wait on the sidelines, or avoid, and why.
📚 Sumber: source names on one line.

Treat the plan as general market levels and scenarios, not personal advice. Do not tell him how much to trade or to buy or sell outright.

After the analysis, end with exactly these two lines (each score is -1, 0 or +1 from palm oil's point of view; 0 if unclear or not reported):
DALIAN: <score>
EXPORTS: <score>"""

SCORE_LINE = re.compile(r"^\s*(DALIAN|EXPORTS)\s*:\s*([+-]?[01])\s*$", re.MULTILINE)


def format_data_for_prompt(data: MarketData, factors: list[Factor], now: datetime,
                           mtf: BiasResult | None = None) -> str:
    lines = [f"Today: {now:%A %d %B %Y}, {now:%H:%M} MYT."]
    if mtf:
        lines.append(format_bias_for_prompt(mtf))
    if data.fcpo_settlements:
        series = ", ".join(f"{d}: {p}" for d, p in data.fcpo_settlements)
        lines.append(f"FCPO 3rd-month settlements from MPOC ({data.fcpo_contract or 'contract n/a'}): {series}")
    lines.append("External-factor scorecard (each factor +1/0/-1; Dalian and exports are scored by you):")
    for f in factors:
        lines.append(f"- {f.name}: {f.detail}, score {score_icon(f.score).strip()}")
    total = sum(f.score or 0 for f in factors)
    lines.append(f"External-factor score so far: {bias_label(total)[2:]} ({total:+d}).")
    lines.append("Use these figures as ground truth where they overlap with what you find.")
    return "\n".join(lines)


async def write_narrative(data: MarketData, factors: list[Factor], now: datetime,
                          mtf: BiasResult | None = None) -> tuple[str, dict[str, int]]:
    """Ask Claude (with web search) for the brief. Returns (text, {"DALIAN": n, "EXPORTS": n})."""
    import anthropic

    client = anthropic.AsyncAnthropic()  # reads ANTHROPIC_API_KEY
    model = os.getenv("FCPO_BRIEF_MODEL", DEFAULT_MODEL)
    messages = [{"role": "user", "content": format_data_for_prompt(data, factors, now, mtf)}]

    response = None
    searches = 0
    for _ in range(4):  # resume server-side web search turns that pause
        response = await client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            messages=messages,
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": SEARCH_LIMIT}],
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        tool_use = response.usage.server_tool_use
        searches += (tool_use.web_search_requests or 0) if tool_use else 0
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})

    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined the request (refusal)")
    logger.info("FCPO narrative: %d web searches (cap %d), stop_reason=%s",
                searches, SEARCH_LIMIT, response.stop_reason)

    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    scores = {k: int(v) for k, v in SCORE_LINE.findall(text)}
    text = SCORE_LINE.sub("", text).strip()
    return text, scores


# ---------------------------------------------------------------------------
# Assemble
# ---------------------------------------------------------------------------

def score_icon(score: int | None) -> str:
    return {1: "+1", 0: " 0", -1: "-1"}.get(score, "n/a")


def sop_numbers() -> tuple[int, int, int]:
    """(stop ticks, target ticks, target RM) from the SOP settings."""
    stop_ticks = SOP_MAX_LOSS_TRADE // FCPO_TICK_VALUE
    target_ticks = int(stop_ticks * SOP_RR)
    return stop_ticks, target_ticks, target_ticks * FCPO_TICK_VALUE


def sop_short() -> str:
    """One-line SOP reminder for the bottom of every brief (Telegram HTML)."""
    stop, target, _ = sop_numbers()
    be_from, be_to = (int(stop * r) for r in SOP_BE_RR)
    return (f"📋 <b>SOP wajib</b>: max rugi RM{SOP_MAX_LOSS_TRADE:,}/trade (SL {stop} tick) · "
            f"SL tak muat → SKIP · last TP &lt; 1:{SOP_MIN_RR:g} → SKIP · "
            f"+{be_from}-{be_to} tick → SL ke BE+1 · TP ~{target} tick · "
            f"{SOP_DAILY_MAX_SL} SL berturut → STOP hari ni · rugi RM{SOP_MAX_LOSS_MONTH:,} sebulan → STOP · /sop")


def sop_full() -> str:
    """Full SOP for /sop (Telegram HTML)."""
    stop, target, target_rm = sop_numbers()
    be_from, be_to = (int(stop * r) for r in SOP_BE_RR)
    cons_stop = SOP_CONSERVATIVE_LOSS // FCPO_TICK_VALUE
    daily_max = SOP_DAILY_MAX_SL * SOP_MAX_LOSS_TRADE

    def row(label: str, stop_ticks: int) -> str:
        cells = [f"{stop_ticks * rr:>2} RM{stop_ticks * rr * FCPO_TICK_VALUE}" for rr in (2, 3)]
        return f"{label:<7}{stop_ticks:>3}   {cells[0]}   {cells[1]}"

    return "\n".join([
        "📋 <b>SOP WAJIB FCPO</b>",
        f"<i>1 contract = RM{FCPO_TICK_VALUE}/tick</i>",
        DIVIDER,
        "",
        "🛡 <b>RISIKO</b>",
        f"1️⃣ Max rugi / trade: <b>RM{SOP_MAX_LOSS_TRADE:,}</b> (SL {stop} tick) — jangan naikkan",
        f"2️⃣ SL tak muat {stop} tick → <b>SKIP</b>",
        f"3️⃣ Baru start / lepas kalah berturut → Konservatif RM{SOP_CONSERVATIVE_LOSS:,} (SL {cons_stop} tick)",
        "",
        "🎯 <b>URUS TRADE</b>",
        f"4️⃣ Untung +{be_from}–{be_to} tick (1:{SOP_BE_RR[0]:g}–1:{SOP_BE_RR[1]:g}) → SL ke <b>BE +1 tick</b>",
        "      <i>caj broker pergi-balik &gt; RM25 → guna +2 tick</i>",
        f"5️⃣ Target ~{target} tick (≈RM{target_rm:,}) · RR {SOP_RR:g}",
        "      <i>1 contract = BE + trailing sahaja (partial close perlu ≥2)</i>",
        "",
        "⛔ <b>HAD KERUGIAN</b>",
        f"6️⃣ {SOP_DAILY_MAX_SL} SL berturut sehari (≈RM{daily_max:,}) → <b>STOP hari ni</b>",
        f"7️⃣ Rugi RM{SOP_MAX_LOSS_MONTH:,} sebulan → <b>STOP bulan ni</b>, review journal",
        "",
        "📊 <b>PROFIL RISIKO</b> <i>(tick · RM)</i>",
        "<pre>"
        "Profil  SL   TP 1:2     TP 1:3\n"
        f"{row(f'RM{SOP_CONSERVATIVE_LOSS}', cons_stop)}\n"
        f"{row(f'RM{SOP_MAX_LOSS_TRADE}', stop)}"
        "</pre>",
        "",
        sop_setup(stop),
    ])


DIVIDER = "━━━━━━━━━━━━━━━━"


def sop_setup(stop_ticks: int) -> str:
    """Entry setup checklist from Zul's class (SMC + CRT), shown in /sop (Telegram HTML)."""
    return "\n".join([
        DIVIDER,
        "🔍 <b>SETUP ENTRY — SMC + CRT</b>",
        DIVIDER,
        "▫️ POI HTF · CRT di PWH / PDH",
        "▫️ Rujuk: contoh #1 + trade idea #12.5",
        "▫️ Setup AIE: <i>tunggu modal besar</i>",
        "",
        "🧭 <b>CHECKLIST SMC</b> <i>(ikut turutan)</i>",
        "<i>H4 + H1 → M15 → M5 / M3 / M1</i>",
        "① POI",
        "② Swing low 🔄 swing high",
        "③ MSS → breakout body",
        "④ Liquidity inducement",
        "⑤ Range mahal / murah: HH → HL atau LH → LL",
        "⑥ BOS",
        "",
        "💧 <b>INDUCE</b>",
        "▫️ Liquidity → shadow / body",
        "▫️ MSS, BOS → <b>body</b> sahaja",
        "",
        "❌ <b>SKIP MSS KALAU</b>",
        "▫️ Jauh sangat nak turun",
        "▫️ Takde liquidity kat small TF",
        "",
        "📍 <b>ZONE &amp; TP</b>",
        "<pre>"
        "     Zone           TP\n"
        "SMC  POI HTF        Last high\n"
        "CRT  Structure BOS  Last res / sup"
        "</pre>",
        "",
        f"⚠️ SL ikut zone tetap mesti muat <b>{stop_ticks} tick</b> → tak muat <b>SKIP</b>",
        f"⚠️ Last TP mesti min <b>RR 1:{SOP_MIN_RR:g}</b> (SL {stop_ticks} tick → TP ≥ "
        f"{int(stop_ticks * SOP_MIN_RR)} tick) → tak sampai <b>SKIP</b>",
        "📝 Intraday: <b>tutup posisi</b> sebelum market tutup",
    ])


def fit_one_message(header: str, sections: list[str], footer: list[str],
                    limit: int = MESSAGE_LIMIT) -> str:
    """Join header + narrative sections + footer into one Telegram message.

    If it is too long, drop narrative sections from the end — whole sections only, so no HTML
    entity or tag is ever cut — and mark the cut.
    """
    kept = list(sections)
    while kept and len("\n\n".join([header, *kept, *footer])) > limit:
        kept.pop()
    if len(kept) < len(sections):
        kept.append("…(dipotong)")
    return "\n\n".join([header, *kept, *footer])


async def build_brief(now: datetime | None = None) -> list[str]:
    """Morning brief as Telegram HTML: always one message (returned as a one-item list)."""
    now = now or datetime.now(MYT)
    data, mtf = await asyncio.gather(fetch_market_data(), compute_bias(now), return_exceptions=True)
    if isinstance(data, BaseException):
        raise data
    if isinstance(mtf, BaseException):
        logger.error("MTF bias failed: %r", mtf)
        data.errors.append(f"Bias MTF (TradingView): {mtf!r}")
        mtf = None
    factors = build_factors(data)

    narrative = ""
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            narrative, ai_scores = await write_narrative(data, factors, now, mtf)
            factors.append(Factor("Dalian", "dari berita", ai_scores.get("DALIAN")))
            factors.append(Factor("Eksport", "dari berita", ai_scores.get("EXPORTS")))
        except Exception as e:
            logger.exception("FCPO narrative failed")
            data.errors.append(f"Claude: {e}")
    else:
        data.errors.append("ANTHROPIC_API_KEY not set — AI summary disabled, scorecard only")

    total = sum(f.score or 0 for f in factors)
    date_str = f"{DAYS_MS[now.weekday()]} {now.day} {MONTHS_MS[now.month - 1]} {now.year}"

    header = [
        f"🌴 <b>FCPO Morning Brief — {date_str}</b>",
        f"Bias MTF: <b>{overall_label(mtf)}</b>",
        "",
    ]
    if mtf:
        header += [format_bias_block(mtf), ""]
    if data.fcpo_settlements:
        (d1, p1) = data.fcpo_settlements[-1]
        line = f"Settlement {data.fcpo_contract or 'FCPO'} ({d1}): <b>RM{p1:,}</b>"
        if len(data.fcpo_settlements) >= 2:
            line += f" ({p1 - data.fcpo_settlements[-2][1]:+d})"
        header.append(line)
    header.append(f"🌍 <b>Faktor luar</b>: {bias_label(total)[2:]} (skor {total:+d})")
    header.append("<pre>")
    for f in factors:
        header.append(html.escape(f"{f.name:<12}{score_icon(f.score):>4}  {f.detail}"))
    header.append("</pre>")

    sections = [html.escape(s.strip()) for s in re.split(r"\n\s*\n", narrative) if s.strip()]
    footer = []
    if data.errors:
        footer.append("⚠️ " + html.escape("; ".join(data.errors))[:300])
    footer.append(sop_short())
    footer.append("<i>Komentar pasaran umum, bukan nasihat pelaburan.</i>")

    return [fit_one_message("\n".join(header), sections, footer)]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for i, message in enumerate(asyncio.run(build_brief()), 1):
        print(f"----- message {i} ({len(message)} chars) -----\n{message}")
