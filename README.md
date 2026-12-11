# Position Sizing Calculator Bot 🤖

Fast Telegram bot untuk calculate position sizing instantly. Public deployment on Railway.

**Untuk Bursa Malaysia trading** — Input EP/SL/ATR/star, dapat position size table terus.

## Features

✅ **Instant calculation** — <1s response time  
✅ **Public always-on** — Railway free tier (RM0)  
✅ **Template-based input** — Copy-paste format  
✅ **Pretty output table** — Easy to read  

## Input Format

```
execute
MY.CODE
EP=2.28
SL=2.25
ATR=0.08
3★
Env : REAL
```

### US stocks (moomoo fractional shares)

First line starts with `US.` — prices in USD:

```
US.AAPL
EP=50.00
SL=48.50
ATR=1.20
STAR=4
Env : REAL
```

- Equity stays in RM (`EQUITY=`, default RM10,000), converted at a fixed FX of 1 USD = RM4.08 (override with `FX=4.10`)
- EP ≥ $5 → risk/share = ATR; EP < $5 → risk/share = EP − SL
- Shares floored to 0.0001 (fractional), plus a whole-share option
- moomoo MY US fees included (entry + exit): commission 0.03% (rounded up to $0.01), platform $0.99/order, settlement $0.003/share (max 1%), SEC fee 0.0000206 on sells (min $0.01), CAT $0.000003/share, stamp duty RM1 per RM1,000 (max RM1,000). Size is reduced until total max loss incl. fees ≤ target risk
- Warns when the buy is below moomoo's $5 fractional minimum

## Output Example

```
📊 Position Sizing — MY.5199
Environment: REAL

Input:
└ Entry Price (EP): RM2.28
└ Stop Loss (SL): RM2.25
└ ATR: 0.080
└ Risk Level: 3★ ★★★☆☆ (25 RM)

Calculation:
Lots            3 lot(s)
Qty             300 shares
Capital         RM684.00
Max Loss (SL)   RM24.00

✅ Ready to execute on moomoo
```

## FCPO Morning Brief (Mon–Fri, 09:45 MYT)

Pre-open sentiment for Bursa Malaysia crude palm oil futures, sent before the 10:30 open.

- **Bias MTF (header bias, `fcpo_bias.py`):** Python port of Zul's TradingView indicator "MTF Bias + Previous Period Levels". Last completed Daily / Weekly / Monthly candle of `FCPO_BIAS_SYMBOL` (default `MYX:FCPO1!`, which TradingView rolls to the active contract): close > open = BULLISH, < = BEARISH, else DOJI; overall 3 bull/bear = STRONG, 2+ = BULLISH/BEARISH, else NEUTRAL. Shows PDH/PDL, PWH/PWL, PMH/PML and where the latest price sits. Candles come from TradingView's public chart websocket (no login). Night-session candles (stamped 21:00 the evening before) count for the next trading day, so a Monday 09:45 run uses Friday as the previous day. `/bias` shows it on demand (no API cost).
- **Faktor luar (rule-based scorecard):** FCPO trend (latest 3rd-month settlement vs the ~10-day average from MPOC), CBOT soyoil (±0.3%), Brent (±0.5%), USD/MYR (±0.15%, weaker ringgit = +1), all from MPOC + Yahoo Finance. Claude adds Dalian and export scores from the news. Total ≥ +2 = bullish, ≤ −2 = bearish, otherwise neutral.
- **Analysis (Claude + web search), hedge-fund style, short (~2,000-2,500 chars, always one Telegram message):** view POSITIF / NEUTRAL / NEGATIF (vs the MTF bias; technicals use PDH/PDL, PWH/PWL, PMH/PML), Dec/Jan settlements, overnight, key fundamentals, catalyst/risk, valuation, technicals, bull/base/bear ranges, plan levels (accumulation, breakout, invalidation), thesis, sources. Key figures carry a source tag; estimates start with "Andaian:". Takes ~1-3 minutes.
- Without `ANTHROPIC_API_KEY`, the brief still sends the scorecard only.
- **Trading SOP:** every brief ends with a one-line reminder of Zul's mandatory rules (max loss RM250 per trade = 10-tick stop at RM25/tick, skip if the right stop doesn't fit, at +15-20 ticks move the stop to breakeven +1 tick, target ~28 ticks at RR 2.85, 2 stop-outs in a row → done for the day, RM1,000 monthly loss → stop for the month). `/sop` shows the full list plus the Conservative (RM200 / 8 ticks) and Balanced (RM250 / 10 ticks) profiles with 1:2 and 1:3 targets.

| Env var | Purpose |
|---|---|
| `FCPO_BOT_TOKEN` | Optional second BotFather token: the brief gets its own Telegram bot/chat, run by the same service. Unset = brief on the main bot |
| `ANTHROPIC_API_KEY` | Claude API key (K8s: secret `customsupp-secret`, key `anthropic-api-key`) |
| `FCPO_BRIEF_CHAT_ID` | Chat that receives the brief — send `/chatid` to the bot to get it |
| `FCPO_BRIEF_TIME` | `HH:MM` MYT, default `09:45` |
| `FCPO_BRIEF_MODEL` | default `claude-opus-5-5` |
| `FCPO_BIAS_SYMBOL` | TradingView symbol for the MTF bias, default `MYX:FCPO1!` |
| `FCPO_SOP_MAX_LOSS_TRADE` | SOP max loss per trade in RM, default `250` (stop ticks = this ÷ RM25) |
| `FCPO_SOP_MAX_LOSS_MONTH` | SOP monthly loss limit in RM, default `1000` |
| `FCPO_SOP_RR` | SOP risk:reward for the target, default `2.85` |
| `FCPO_SOP_CONSERVATIVE_LOSS` | SOP Conservative profile in RM, default `200` |
| `FCPO_SOP_DAILY_MAX_SL` | SOP consecutive stop-outs that end the day, default `2` |

Commands: `/fcpo` (brief now — only in the configured chat), `/bias` (MTF bias + levels, any chat), `/sop` (trading SOP), `/chatid`.

**Separate chat for the brief:** set `FCPO_BOT_TOKEN` (K8s: `customsupp-secret`, key `fcpo-bot-token`). One pod then polls both bots: the main bot does position sizing only, the FCPO Brief bot does `/fcpo`, `/chatid` and the morning brief. Polling mode only.
Test locally without Telegram: `python fcpo_brief.py` (full brief) or `python fcpo_bias.py` (bias only).

## Quick Deploy (Railway.app) — 5 Minit

### Step 1: Get Telegram Bot Token
- Open Telegram → `@BotFather`
- `/newbot` → kasih name + username
- **Copy token**

### Step 2: Deploy to Railway
1. Go to **railway.app** → Sign up (free)
2. **New Project** → **Deploy from GitHub**
3. Connect this repo
4. Railway auto-detects `Procfile` & `requirements.txt`
5. Add environment variable:
   - Name: `TELEGRAM_BOT_TOKEN`
   - Value: Token dari Step 1
6. **Deploy**

### Step 3: Get Public URL
Railway gives you: `https://railway-proj-name-prod.up.railway.app`

### Step 4: Activate Webhook
```bash
curl -X POST https://api.telegram.org/botTOKEN/setWebhook \
  -d url=https://YOUR_RAILWAY_URL/TOKEN
```

### Step 5: Test
- Find bot di Telegram
- Send order calculation request
- Get result terus! ⚡

## Calculation Rules

- **Equity baseline**: RM10,000 (adjust in code if capai RM20,000+)
- **Risk per star**: 5★=1R, 4★=0.5R, 3★=0.25R, 2★=0.125R, 1★=0.05R
- **1R = 1% of equity** = RM100
- **SL rule**: If EP ≥ RM1, use ATR; else use manual SL
- **Lot size = floor(risk / (SL × 100))** — always floor, never round up
- **Bursa board lot**: 100 shares = 1 lot

## Adjusting Equity

Edit `bot.py`, line ~24:

```python
EQUITY_DEFAULT = 10000  # Change to 20000 when reach RM20k capital
```

Push to GitHub → Railway auto-redeploys

## Files

- `bot.py` — Bot logic + calculation
- `requirements.txt` — Dependencies
- `Procfile` — Railway config
- `README.md` — This file

---

**Built untuk speed.** Deploy once, use forever. ⚡
