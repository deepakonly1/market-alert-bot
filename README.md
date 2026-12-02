# 📈 Market Alert Bot — Nifty + Crypto (100% free)

The bot scans Nifty/NSE stocks and crypto every 15 minutes. It reads the market condition and finds BUY setups. For each setup it works out the entry, stop loss and a target at **1:3, 1:4 or 1:5 risk:reward**, then sends the alert to your phone on **Telegram** with a marked chart.

**Costs nothing:** GitHub Actions (free server) + Yahoo Finance (free data) + Telegram bot (free alerts).

---

## What one alert looks like

```
🟢 BUY ALERT · RELIANCE.NS
Setup: Trend Pullback · 15m · Score 5/7

📊 Market: Uptrend (ADX 27, moderate) · volatility normal · RSI 56 bullish
📅 Daily trend: UP

▶️ Entry: ₹2,915.40 (don't chase above ₹2,921.10)
🛑 Stop loss: ₹2,898.20 (risk ₹17.20 = 0.59%)
🎯 Target: ₹2,984.20 → Risk:Reward 1:4
   1:3 ₹2,967.00 · 1:4 ₹2,984.20 · 1:5 ₹3,001.40
🧱 Next resistance: ₹2,990.00
   Skipped: 1:5 blocked by level
📦 Qty for ₹1000 risk: 58

🚪 Exit plan
• Stop loss ₹2,898.20 hit → exit full
• Price reaches ₹2,949.80 → move SL to entry (risk-free)
• Target ₹2,984.20 hit → book profit
• Not done in 60 candles (≈15h of market time) → exit at market

✅ Why: Daily trend up · Above EMA200 & EMA50>EMA200 · MACD positive · RSI healthy · Volume spike
```
+ a chart image with the Entry, SL and Target lines and the resistance level marked.

After an alert, the bot **keeps watching that trade** and messages you again:
🔒 "move SL to entry" → 🎯 target hit / 🛑 stop loss hit / ⏱️ time exit (with result in R).

Every morning at 09:20 IST you also get a **market-condition summary** for each symbol: trend, ADX, RSI, daily trend and nearest support/resistance. It also shows the win rate of past alerts.

---

## How the bot decides (simple version)

1. **Market condition**: Uptrend / Downtrend / Sideways is set by EMA 50/200 and ADX. Volatility comes from ATR and momentum from RSI + MACD. The daily chart trend is a filter: no BUY when the daily trend is down.
2. **Three setups**
   - **Breakout**: candle closes above the last 20-candle high, with a strong close and a volume spike.
   - **Trend Pullback**: in an uptrend, price dips to the EMA20/EMA50 zone and turns up.
   - **Support Bounce**: in a sideways market, price bounces from a tested support.
3. **Stop loss**: placed below the recent swing low. It is at least 1 ATR away (so normal noise doesn't hit it). The trade is skipped if the stop would need to be more than 3 ATR away.
4. **Exit check before entry**: the bot finds the next resistance (intraday + daily swing highs). It tries 1:5 first, then 1:4, then 1:3, and keeps the biggest target that sits **before** that resistance and is realistic for the timeframe. If even 1:3 doesn't fit, **no alert**.
5. **Score 0–7**: counts how many things agree (trend, ADX, volume, RSI, MACD, daily trend, clear path). The default needs 4+.

---

## Setup (about 20 minutes, can be done from a phone browser)

### Step 1: Create your Telegram bot
1. In Telegram, search **@BotFather** → send `/newbot` → choose a name. BotFather gives you a **token** like `7123456789:AAH...`. Keep it secret.
2. Open your new bot, press **Start**, then send it any message ("hi").
3. In your browser, open the link below, with your token pasted in place of `<TOKEN>`:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   Find `"chat":{"id":123456789` → that number is your **chat ID**.

### Step 2: Put the bot on GitHub (free server)
1. Make a free account at **github.com** → **New repository** → name it `market-alert-bot`.
   - **Public** = unlimited free run time (recommended; your Telegram token stays hidden in Secrets).
   - **Private** = 2,000 free minutes/month. In that case, change the cron in `scanner.yml` to `"*/30 * * * *"`.
2. **Add file → Upload files**: upload `scanner.py`, `config.yaml`, `requirements.txt`, `README.md`.
3. **Add file → Create new file**: type the name `.github/workflows/scanner.yml` exactly, paste in the contents of `scanner.yml`, then **Commit**.
4. **Add file → Create new file**: name it `state/.gitkeep` (leave it empty) → Commit.

### Step 3: Add your secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**:
- `TELEGRAM_BOT_TOKEN` = your bot token
- `TELEGRAM_CHAT_ID` = your chat ID

### Step 4: Switch it on
1. Open the **Actions** tab → enable workflows if asked.
2. **Market Scanner → Run workflow → mode: `test-alert`**. You should get a Telegram message within about a minute. ✅
3. Run it again with **mode: `backtest`**. This tests the rules on past data and sends you the win rate and total R per symbol.
4. Done. From now on it runs by itself every 15 minutes.

### Optional: ntfy app instead of / alongside Telegram
Install **ntfy** (Play Store) and subscribe to a long random topic name, e.g. `nifty-alerts-x7k29qp`. Then add the secret `NTFY_TOPIC` with that name. Anyone who guesses the topic name can read it, so keep the name hard to guess.

---

## Customising (edit `config.yaml`)

| Want to… | Change |
|---|---|
| Add/remove stocks or coins | `symbols:` list (NSE stocks end with `.NS`, crypto is `XXX-USD`) |
| Change chart timeframe | `timeframe: 15m` → `5m`, `30m`, `1h` |
| Fewer but stronger alerts | raise `min_score` to 5 or 6 |
| Only 1:4 and 1:5 | `rr_targets: [5, 4]` and `min_rr: 4` |
| Get SELL alerts too (futures) | `allow_short: true` |
| Position size per trade | `risk_per_trade` (amount you accept losing) |
| Turn off Nifty or crypto | `enabled: false` |

After any change, run **backtest** again and compare the results.

---

## Important limits — please read

- **Data delay:** Yahoo's free data for NSE can lag by a few minutes, and GitHub sometimes starts runs 5–15 minutes late. This suits 15m/1h swing-style trades. It does **not** suit scalping or fast option trades.
- **Signals use closed candles only**, so the entry is around the close of the signal candle. If price has already run past the "don't chase" level, skip the trade.
- `^NSEI` / `^NSEBANK` are indices: use the signal for direction in futures/options/NIFTYBEES.
- **No strategy wins every time.** With 1:3 to 1:5 targets, you can lose most trades and still be profitable. That only works if you take the stop loss every time. Check the backtest and paper-trade for 2–4 weeks before using real money.
- The bot only sends alerts. It never places orders. This is an educational tool, **not financial advice**.

## Files
- `scanner.py`: the bot (analysis, alerts, tracking, backtest)
- `config.yaml`: your settings
- `.github/workflows/scanner.yml`: the free 15-minute schedule
- `state/state.json`: the bot's memory (sent alerts, open trades, results), created automatically
