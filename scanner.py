#!/usr/bin/env python3
"""
Market Alert Bot — free Nifty + Crypto scanner with mobile alerts.

What it does on every run
  1. Downloads candles for every symbol in config.yaml (free Yahoo Finance data).
  2. Reads the market condition: trend, trend strength (ADX), momentum (RSI/MACD),
     volatility (ATR) and the daily (higher-timeframe) trend.
  3. Looks for 3 setups: Breakout, Trend Pullback, Range Support Bounce.
  4. Calculates entry, stop loss (swing low / ATR based) and targets at 1:3, 1:4, 1:5.
  5. BEFORE alerting it checks the exit path: is there resistance in the way of the
     target? Is the target realistic for this timeframe? It picks the biggest reward
     (5 → 4 → 3) that fits. If even 1:3 does not fit, no alert.
  6. Sends a Telegram / ntfy alert with a marked chart, then keeps tracking the trade
     and alerts again for "move SL to entry", target hit, stop loss hit or time exit.
  7. Once a day it sends a market-condition summary + performance of past alerts.

Modes
  python scanner.py --mode scan        normal run (GitHub Actions runs this every 15 min)
  python scanner.py --mode summary     send market-condition overview now
  python scanner.py --mode backtest    test the strategy on past data, report win rate
  python scanner.py --mode test-alert  check that Telegram / ntfy alerts reach your phone

Educational tool. Not financial advice.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.yaml"
STATE_FILE = ROOT / "state" / "state.json"
CHART_DIR = ROOT / "charts"
BACKTEST_DIR = ROOT / "backtest"
IST = timezone(timedelta(hours=5, minutes=30))

log = logging.getLogger("scanner")

INTERVAL_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "60m": 60, "1h": 60, "90m": 90}
# How much history Yahoo allows per interval (used for backtests)
MAX_PERIOD = {"5m": "60d", "15m": "60d", "30m": "60d", "90m": "60d", "60m": "730d", "1h": "730d"}
# How much history a live scan downloads (enough for EMA200 + levels)
SCAN_PERIOD = {"5m": "30d", "15m": "60d", "30m": "60d", "90m": "60d", "60m": "200d", "1h": "200d"}

DEFAULT_STRATEGY = {
    "rr_targets": [5, 4, 3],
    "min_rr": 3,
    "min_score": 4,
    "require_htf_alignment": True,
    "adx_trend": 20,
    "rsi_overbought": 75,
    "breakout_lookback": 20,
    "volume_mult": 1.5,
    "swing_lookback": 8,
    "pivot_k": 5,
    "level_lookback_bars": 300,
    "daily_pivot_k": 3,
    "daily_level_days": 365,
    "sl_atr_min": 1.0,
    "sl_atr_max": 3.0,
    "chase_atr": 0.3,
    "max_target_atr": 18,
    "be_at_r": 2,
    "max_hold_bars": 60,
    "warmup_bars": 220,
}


# ─────────────────────────────── config & state ───────────────────────────────

def load_config(path: Path = CONFIG_FILE) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg["strategy"] = {**DEFAULT_STRATEGY, **(cfg.get("strategy") or {})}
    cfg.setdefault("markets", {})
    cfg.setdefault("alerts", {})
    return cfg


def market_params(cfg: dict, m: dict) -> dict:
    return {**cfg["strategy"], **(m.get("strategy_overrides") or {})}


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:  # corrupted file → start fresh
            st = {}
    else:
        st = {}
    st.setdefault("sent", {})
    st.setdefault("open_trades", [])
    st.setdefault("closed_trades", [])
    st.setdefault("last_summary_date", "")
    return st


def save_state(st: dict) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    st["sent"] = {k: v for k, v in st["sent"].items() if datetime.fromisoformat(v) > cutoff}
    st["closed_trades"] = st["closed_trades"][-300:]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, default=str)


# ──────────────────────────────── market data ─────────────────────────────────

def _normalize(df: pd.DataFrame, tz_name: str) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).lower().replace(" ", "_") for c in df.columns]
    keep = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    df = df[keep]
    if "volume" not in df.columns:
        df["volume"] = 0.0
    df = df.dropna(subset=["open", "high", "low", "close"])
    df["volume"] = df["volume"].fillna(0.0)
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is None:
        idx = idx.tz_localize(tz_name)
    df.index = idx.tz_convert("UTC")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df.astype(float)


def _extract(raw: pd.DataFrame, sym: str) -> pd.DataFrame:
    if isinstance(raw.columns, pd.MultiIndex):
        if sym in raw.columns.get_level_values(0):
            return raw[sym]
        if sym in raw.columns.get_level_values(1):
            return raw.xs(sym, axis=1, level=1)
        raise KeyError(sym)
    return raw


def fetch(symbols: list[str], interval: str, period: str, tz_name: str) -> dict[str, pd.DataFrame]:
    """Download OHLCV from Yahoo Finance. Returns {symbol: DataFrame indexed in UTC}."""
    import yfinance as yf

    out: dict[str, pd.DataFrame] = {}
    raw = None
    for attempt in range(3):
        try:
            raw = yf.download(tickers=symbols, interval=interval, period=period, group_by="ticker",
                              auto_adjust=False, progress=False, threads=True)
            break
        except Exception as e:  # network / rate-limit
            log.warning("download attempt %d failed: %s", attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    for s in symbols:
        df = None
        if raw is not None and len(raw):
            try:
                df = _extract(raw, s)
            except KeyError:
                df = None
        if df is None or df.dropna(how="all").empty:
            try:  # fallback: one symbol at a time
                df = yf.Ticker(s).history(interval=interval, period=period, auto_adjust=False)
            except Exception as e:
                log.warning("%s: no data (%s)", s, e)
                continue
        try:
            df = _normalize(df, tz_name)
        except Exception as e:
            log.warning("%s: bad data (%s)", s, e)
            continue
        if len(df):
            out[s] = df
        else:
            log.warning("%s: empty data for %s", s, interval)
    return out


def drop_incomplete(df: pd.DataFrame, minutes: int, now_utc: datetime) -> pd.DataFrame:
    """Remove the candle that is still forming — signals use closed candles only."""
    if df is None or df.empty:
        return df
    while len(df) and df.index[-1] + pd.Timedelta(minutes=minutes) > now_utc:
        df = df.iloc[:-1]
    return df


# ──────────────────────────────── indicators ──────────────────────────────────

def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def add_indicators(df: pd.DataFrame, P: dict) -> pd.DataFrame:
    d = df.copy()
    c, h, l = d["close"], d["high"], d["low"]
    d["ema20"], d["ema50"], d["ema200"] = ema(c, 20), ema(c, 50), ema(c, 200)

    delta = c.diff()
    up = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    d["rsi"] = (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50)

    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    upm, dnm = h.diff(), -l.diff()
    plus_dm = pd.Series(np.where((upm > dnm) & (upm > 0), upm, 0.0), index=d.index)
    minus_dm = pd.Series(np.where((dnm > upm) & (dnm > 0), dnm, 0.0), index=d.index)
    atr_w = d["atr"].replace(0, np.nan)
    pdi = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr_w
    mdi = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr_w
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    d["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean().fillna(0)

    macd = ema(c, 12) - ema(c, 26)
    d["macd_hist"] = macd - ema(macd, 9)
    d["vol_avg"] = d["volume"].rolling(20).mean().shift(1)
    d["hh_prev"] = h.rolling(P["breakout_lookback"]).max().shift(1)
    d["atr_pct"] = d["atr"] / c.abs()
    d["atr_pct_med"] = d["atr_pct"].rolling(100, min_periods=20).median()
    return d


def pivot_indices(values: np.ndarray, k: int, kind: str) -> np.ndarray:
    """Indices j where values[j] is the max (kind='high') or min of the window j-k..j+k.
    A pivot at j is only *known* at bar j+k (no look-ahead)."""
    s = pd.Series(values)
    roll = s.rolling(2 * k + 1, center=True)
    ref = (roll.max() if kind == "high" else roll.min()).to_numpy()
    return np.where(values == ref)[0]


def mirror(df: pd.DataFrame) -> pd.DataFrame:
    """Flip prices so a SELL setup can be found with the same BUY logic."""
    m = df.copy()
    m["open"], m["close"] = -df["open"], -df["close"]
    m["high"], m["low"] = -df["low"], -df["high"]
    return m


# ───────────────────────────────── frames ─────────────────────────────────────

@dataclass
class Frame:
    """All arrays needed to evaluate one symbol in one direction (BUY frame or mirrored SELL frame)."""
    direction: str
    index: pd.DatetimeIndex
    d: pd.DataFrame
    a: dict
    ph: np.ndarray
    pl: np.ndarray
    htf: np.ndarray
    d_res_avail: np.ndarray
    d_res_date: np.ndarray
    d_res_val: np.ndarray
    d_sup_avail: np.ndarray
    d_sup_date: np.ndarray
    d_sup_val: np.ndarray
    has_volume: bool


def daily_trend_labels(dd: pd.DataFrame) -> pd.Series:
    c = dd["close"]
    e50, e200 = ema(c, 50), ema(c, 200)
    lab = np.where((c > e50) & (e50 > e200), "UP", np.where((c < e50) & (e50 < e200), "DOWN", "NEUTRAL"))
    return pd.Series(lab, index=dd.index)


def build_frame(df: pd.DataFrame, daily: pd.DataFrame | None, P: dict, direction: str) -> Frame:
    src = df if direction == "BUY" else mirror(df)
    d = add_indicators(src, P)
    cols = ["open", "high", "low", "close", "volume", "ema20", "ema50", "ema200", "rsi", "atr",
            "adx", "macd_hist", "vol_avg", "hh_prev", "atr_pct", "atr_pct_med"]
    a = {c: d[c].to_numpy(dtype=float) for c in cols}
    a["t"] = d.index.asi8
    k = int(P["pivot_k"])
    ph, pl = pivot_indices(a["high"], k, "high"), pivot_indices(a["low"], k, "low")

    empty = np.array([], dtype=np.int64), np.array([], dtype=np.int64), np.array([], dtype=float)
    htf = np.full(len(d), "NEUTRAL", dtype=object)
    res, sup = empty, empty
    if daily is not None and len(daily) >= 30:
        dd = daily if direction == "BUY" else mirror(daily)
        lab = daily_trend_labels(dd)
        lab.index = lab.index + pd.Timedelta(days=1)  # a daily candle is known only after it closes
        lab = lab[~lab.index.duplicated(keep="last")].sort_index()
        htf = lab.reindex(d.index, method="ffill").fillna("NEUTRAL").to_numpy(dtype=object)
        kd = int(P["daily_pivot_k"])

        def daily_levels(vals: np.ndarray, kind: str):
            idx = pivot_indices(vals, kd, kind)
            idx = idx[idx + kd < len(dd)]
            avail = (dd.index[idx + kd] + pd.Timedelta(days=1)).asi8
            return avail, dd.index[idx].asi8, vals[idx]

        res = daily_levels(dd["high"].to_numpy(dtype=float), "high")
        sup = daily_levels(dd["low"].to_numpy(dtype=float), "low")

    vol_tail = a["volume"][-100:]
    has_volume = bool(len(vol_tail) and (vol_tail > 0).mean() > 0.8)
    return Frame(direction, d.index, d, a, ph, pl, htf, res[0], res[1], res[2], sup[0], sup[1], sup[2], has_volume)


def _window(idx_arr: np.ndarray, lo: int, hi: int) -> np.ndarray:
    return idx_arr[np.searchsorted(idx_arr, lo, "left"):np.searchsorted(idx_arr, hi, "right")]


def levels_at(fr: Frame, i: int, P: dict, kind: str) -> np.ndarray:
    """Confirmed swing highs (kind='res') or lows ('sup') known at bar i — intraday + daily."""
    k, L = int(P["pivot_k"]), int(P["level_lookback_bars"])
    if kind == "res":
        intr = fr.a["high"][_window(fr.ph, i - L, i - k)]
        avail, dates, vals = fr.d_res_avail, fr.d_res_date, fr.d_res_val
    else:
        intr = fr.a["low"][_window(fr.pl, i - L, i - k)]
        avail, dates, vals = fr.d_sup_avail, fr.d_sup_date, fr.d_sup_val
    t = fr.a["t"][i]
    oldest = t - int(P["daily_level_days"]) * 86_400 * 10**9
    mask = (avail <= t) & (dates >= oldest)
    return np.concatenate([intr, vals[mask]])


# ─────────────────────────── market condition reading ─────────────────────────

def describe_condition(fr: Frame, i: int, P: dict) -> tuple[str, str]:
    a = fr.a
    c, e50, e200 = a["close"][i], a["ema50"][i], a["ema200"][i]
    adx, rsi = a["adx"][i], a["rsi"][i]
    atrp, med = a["atr_pct"][i], a["atr_pct_med"][i]
    if adx < P["adx_trend"]:
        regime = "Sideways / range"
    elif c > e200 and e50 > e200:
        regime = "Uptrend"
    elif c < e200 and e50 < e200:
        regime = "Downtrend"
    else:
        regime = "Mixed / changing"
    strength = "strong" if adx >= 30 else "moderate" if adx >= P["adx_trend"] else "weak"
    if np.isfinite(med) and med > 0:
        vol = "high" if atrp > 1.5 * med else "low" if atrp < 0.7 * med else "normal"
    else:
        vol = "normal"
    mom = ("overbought" if rsi > 70 else "oversold" if rsi < 30 else "bullish" if rsi > 55
           else "bearish" if rsi < 45 else "neutral")
    return regime, f"{regime} (ADX {adx:.0f}, {strength}) · volatility {vol} · RSI {rsi:.0f} {mom}"


# ─────────────────────────────── setup finder ─────────────────────────────────

@dataclass
class RawSetup:
    """Setup in the frame's own price space (mirrored for SELL)."""
    i: int
    setup: str
    entry: float
    entry_limit: float
    sl: float
    risk: float
    rr: int
    target: float
    targets: dict
    be_level: float
    nearest_level: float | None
    blocked: list
    score: int
    score_max: int
    reasons: list
    atr: float


def find_setup(fr: Frame, i: int, P: dict) -> RawSetup | None:
    a = fr.a
    if i < max(int(P["warmup_bars"]), int(P["swing_lookback"]) + 2):
        return None
    c, o, h, l = a["close"][i], a["open"][i], a["high"][i], a["low"][i]
    atr = a["atr"][i]
    if not (np.isfinite(atr) and atr > 0):
        return None
    e20, e50, e200 = a["ema20"][i], a["ema50"][i], a["ema200"][i]
    rsi, rsi_p = a["rsi"][i], a["rsi"][i - 1]
    adx = a["adx"][i]
    mh, mh_p = a["macd_hist"][i], a["macd_hist"][i - 1]
    htf = fr.htf[i]
    if P["require_htf_alignment"] and htf == "DOWN":
        return None

    aligned = c > e200 and e50 > e200
    trending = adx >= P["adx_trend"]
    vol_ok = None
    if fr.has_volume and np.isfinite(a["vol_avg"][i]) and a["vol_avg"][i] > 0:
        vol_ok = bool(a["volume"][i] >= P["volume_mult"] * a["vol_avg"][i])
    rng = h - l
    close_pos = (c - l) / rng if rng > 0 else 0.5
    green = c > o
    lows = a["low"]

    setup, sl = None, None
    # 1) Breakout above the last N-candle high with strong close (+ volume when available)
    hh = a["hh_prev"][i]
    if (np.isfinite(hh) and c > hh and close_pos >= 0.6 and 55 <= rsi <= P["rsi_overbought"]
            and c > e50 and (vol_ok is True or (vol_ok is None and trending))):
        setup = "Breakout"
        sl = lows[i - 4:i + 1].min() - 0.1 * atr
    # 2) Pullback to EMA20/50 inside an uptrend, then bullish turn
    if setup is None and aligned:
        recent_low = lows[i - 2:i + 1].min()
        if (e50 - 0.75 * atr <= recent_low <= e20 + 0.25 * atr and c > e20 and green
                and 40 <= rsi <= 65 and mh > mh_p):
            setup = "Trend Pullback"
            sl = lows[i - int(P["swing_lookback"]) + 1:i + 1].min() - 0.1 * atr
    # 3) Bounce from support in a sideways market
    if setup is None and not trending:
        sups = levels_at(fr, i, P, "sup")
        sups = sups[sups < c]
        if len(sups):
            sup = sups.max()
            if abs(l - sup) <= 0.6 * atr and green and rsi <= 50 and rsi > rsi_p:
                setup = "Support Bounce"
                sl = min(sup, l) - 0.3 * atr
    if setup is None:
        return None

    entry = c
    risk = entry - sl
    if risk < P["sl_atr_min"] * atr:  # too-tight stops get hunted — widen to min ATR
        sl = entry - P["sl_atr_min"] * atr
        risk = entry - sl
    if risk > P["sl_atr_max"] * atr:  # stop too far → poor trade
        return None

    # ── exit-path analysis BEFORE entry ──
    res = levels_at(fr, i, P, "res")
    res = res[res > entry + 0.1 * atr]
    nearest = float(res.min()) if len(res) else None
    chosen, blocked = None, []
    for R in sorted(P["rr_targets"], reverse=True):
        tgt = entry + R * risk
        if R * risk / atr > P["max_target_atr"]:
            blocked.append(f"1:{R} too far for this timeframe")
            continue
        if nearest is not None and tgt > nearest + 0.2 * atr:
            blocked.append(f"1:{R} blocked by level")
            continue
        chosen = R
        break
    if chosen is None or chosen < P["min_rr"]:
        return None

    buy = fr.direction == "BUY"
    reasons = []
    if htf == "UP":
        reasons.append("Daily trend " + ("up" if buy else "down"))
    if aligned:
        reasons.append("Above EMA200 & EMA50>EMA200" if buy else "Below EMA200 & EMA50<EMA200")
    if adx >= 25:
        reasons.append(f"Strong trend (ADX {adx:.0f})")
    if vol_ok:
        reasons.append("Volume spike")
    if 45 <= rsi <= 70:
        reasons.append("RSI healthy")
    if mh > 0:
        reasons.append("MACD " + ("positive" if buy else "negative"))
    if chosen == max(P["rr_targets"]):
        reasons.append("Clear path to max target")
    score = len(reasons)
    if score < P["min_score"]:
        return None

    if not buy:
        setup = {"Breakout": "Breakdown", "Trend Pullback": "Trend Pullback (rally to EMA)",
                 "Support Bounce": "Resistance Rejection"}[setup]
    targets = {int(R): entry + R * risk for R in sorted(P["rr_targets"])}
    return RawSetup(i, setup, entry, entry + P["chase_atr"] * atr, sl, risk, int(chosen),
                    entry + chosen * risk, targets, entry + P["be_at_r"] * risk, nearest, blocked,
                    score, 7, reasons, atr)


# ───────────────────────────────── signals ────────────────────────────────────

@dataclass
class Signal:
    symbol: str
    market: str
    direction: str
    setup: str
    timeframe: str
    bar_time: str
    entry: float
    entry_limit: float
    sl: float
    target: float
    rr: int
    risk: float
    risk_pct: float
    targets: dict
    be_level: float
    level: float | None
    blocked: list
    score: int
    score_max: int
    reasons: list
    condition: str
    htf: str
    max_hold_bars: int
    currency: str = ""
    qty: str = ""
    extra: dict = field(default_factory=dict)


def to_signal(raw: RawSetup, fr: Frame, symbol: str, mkey: str, m: dict, P: dict, condition: str, htf_real: str) -> Signal:
    sg = 1 if fr.direction == "BUY" else -1
    bar_end = fr.index[raw.i] + pd.Timedelta(minutes=INTERVAL_MINUTES[m["timeframe"]])
    entry = sg * raw.entry
    qty = ""
    risk_amt = m.get("risk_per_trade")
    if risk_amt and not symbol.startswith("^"):
        q = risk_amt / raw.risk
        qty = f"{int(q)}" if m.get("whole_quantity", True) else f"{q:.4f}"
    return Signal(
        symbol=symbol, market=mkey, direction=fr.direction, setup=raw.setup, timeframe=m["timeframe"],
        bar_time=bar_end.isoformat(), entry=entry, entry_limit=sg * raw.entry_limit, sl=sg * raw.sl,
        target=sg * raw.target, rr=raw.rr, risk=raw.risk, risk_pct=100 * raw.risk / abs(entry),
        targets={R: sg * v for R, v in raw.targets.items()}, be_level=sg * raw.be_level,
        level=None if raw.nearest_level is None else sg * raw.nearest_level, blocked=raw.blocked,
        score=raw.score, score_max=raw.score_max, reasons=raw.reasons, condition=condition,
        htf=htf_real, max_hold_bars=int(P["max_hold_bars"]), currency=m.get("currency", ""), qty=qty)


def fmt(p: float | None) -> str:
    if p is None or not np.isfinite(p):
        return "-"
    ap = abs(p)
    if ap >= 1:
        return f"{p:,.2f}"
    if ap >= 0.01:
        return f"{p:.4f}"
    return f"{p:.8f}".rstrip("0")


def ist(ts) -> str:
    return pd.Timestamp(ts).tz_convert(IST).strftime("%d %b %H:%M IST")


def format_signal(s: Signal) -> str:
    cur = s.currency
    buy = s.direction == "BUY"
    head = "🟢 BUY ALERT" if buy else "🔴 SELL ALERT"
    chase = "above" if buy else "below"
    lvl_name = "resistance" if buy else "support"
    hours = s.max_hold_bars * INTERVAL_MINUTES[s.timeframe] / 60
    tgt_line = " · ".join(f"1:{R} {cur}{fmt(v)}" for R, v in sorted(s.targets.items()))
    lines = [
        f"{head} · {s.symbol}",
        f"Setup: {s.setup} · {s.timeframe} · Score {s.score}/{s.score_max}",
        "",
        f"📊 Market: {s.condition}",
        f"📅 Daily trend: {s.htf}",
        "",
        f"▶️ Entry: {cur}{fmt(s.entry)} (don't chase {chase} {cur}{fmt(s.entry_limit)})",
        f"🛑 Stop loss: {cur}{fmt(s.sl)} (risk {cur}{fmt(s.risk)} = {s.risk_pct:.2f}%)",
        f"🎯 Target: {cur}{fmt(s.target)} → Risk:Reward 1:{s.rr}",
        f"   {tgt_line}",
        f"🧱 Next {lvl_name}: " + (f"{cur}{fmt(s.level)}" if s.level is not None else "none found (open space)"),
    ]
    if s.blocked:
        lines.append(f"   Skipped: {', '.join(s.blocked)}")
    if s.qty:
        lines.append(f"📦 Qty for {cur}{s.extra.get('risk_amt', '')} risk: {s.qty}")
    if s.symbol.startswith("^"):
        lines.append("ℹ️ Index — trade via futures/options/ETF in the same direction.")
    lines += [
        "",
        "🚪 Exit plan",
        f"• Stop loss {cur}{fmt(s.sl)} hit → exit full",
        f"• Price reaches {cur}{fmt(s.be_level)} → move SL to entry (risk-free)",
        f"• Target {cur}{fmt(s.target)} hit → book profit",
        f"• Not done in {s.max_hold_bars} candles (≈{hours:.0f}h of market time) → exit at market",
        "",
        f"✅ Why: {' · '.join(s.reasons)}",
        f"🕒 Candle closed {ist(s.bar_time)}",
        "⚠️ Auto alert, not financial advice. Check the chart before trading.",
    ]
    return "\n".join(lines)


# ──────────────────────────────── chart image ─────────────────────────────────

def render_chart(fr_buy: Frame, i: int, s: Signal, path: Path, bars: int = 120) -> Path | None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return None
    d = fr_buy.d.iloc[max(0, i - bars + 1):i + 1]
    n = len(d)
    x = np.arange(n)
    fig, ax = plt.subplots(figsize=(11, 6.2), dpi=110)
    fig.patch.set_facecolor("white")
    up = d["close"] >= d["open"]
    colors = np.where(up, "#1a9e5f", "#d64545")
    ax.vlines(x, d["low"], d["high"], color=colors, linewidth=0.8)
    body = (d["close"] - d["open"]).abs().replace(0, 1e-12)
    ax.bar(x, body, bottom=np.minimum(d["open"], d["close"]), color=colors, width=0.65)
    ax.plot(x, d["ema20"], color="#3b82f6", lw=1, label="EMA20")
    ax.plot(x, d["ema50"], color="#f59e0b", lw=1, label="EMA50")
    ax.plot(x, d["ema200"], color="#7c3aed", lw=1.2, label="EMA200")

    right = n + 14
    ax.axhline(s.entry, color="#2563eb", lw=1.4)
    ax.axhline(s.sl, color="#dc2626", lw=1.4)
    ax.axhline(s.target, color="#16a34a", lw=1.6)
    ax.fill_between([n - 1, right], s.entry, s.sl, color="#dc2626", alpha=0.10)
    ax.fill_between([n - 1, right], s.entry, s.target, color="#16a34a", alpha=0.10)
    for R, v in s.targets.items():
        if R != s.rr:
            ax.axhline(v, color="#16a34a", lw=0.7, ls=":", alpha=0.7)
            ax.text(right, v, f" 1:{R}", va="center", fontsize=8, color="#16a34a")
    if s.level is not None:
        ax.axhline(s.level, color="#ea580c", lw=1, ls="--")
        ax.text(right, s.level, " level", va="center", fontsize=8, color="#ea580c")
    ax.text(right, s.entry, f" Entry {fmt(s.entry)}", va="center", fontsize=9, color="#2563eb", weight="bold")
    ax.text(right, s.sl, f" SL {fmt(s.sl)}", va="center", fontsize=9, color="#dc2626", weight="bold")
    ax.text(right, s.target, f" Target 1:{s.rr} {fmt(s.target)}", va="center", fontsize=9, color="#16a34a", weight="bold")
    marker_y = d["low"].iloc[-1] if s.direction == "BUY" else d["high"].iloc[-1]
    ax.annotate(s.direction, (n - 1, marker_y), xytext=(0, -26 if s.direction == "BUY" else 26),
                textcoords="offset points", ha="center", fontsize=9, weight="bold",
                color="#16a34a" if s.direction == "BUY" else "#dc2626",
                arrowprops=dict(arrowstyle="->", color="#555"))

    ticks = np.linspace(0, n - 1, 7).astype(int)
    ax.set_xticks(ticks)
    ax.set_xticklabels([d.index[t].tz_convert(IST).strftime("%d %b\n%H:%M") for t in ticks], fontsize=8)
    ax.set_xlim(-1, right + 20)
    lo = min(d["low"].min(), s.sl, s.target)
    hi = max(d["high"].max(), s.sl, s.target)
    pad = (hi - lo) * 0.05
    ax.set_ylim(lo - pad, hi + pad)
    ax.grid(alpha=0.25)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_title(f"{s.symbol} · {s.timeframe} · {s.direction} {s.setup} · R:R 1:{s.rr}", fontsize=11, weight="bold")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path


# ─────────────────────────────── notifications ────────────────────────────────

class Notifier:
    def __init__(self, cfg: dict):
        al = cfg.get("alerts", {})
        self.tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.ntfy_topic = (os.getenv("NTFY_TOPIC", "") or al.get("ntfy_topic") or "").strip()
        self.ntfy_server = (al.get("ntfy_server") or "https://ntfy.sh").rstrip("/")
        self.send_chart = bool(al.get("send_chart", True))
        self.sent_count = 0

    @property
    def channels(self) -> list[str]:
        ch = []
        if self.tg_token and self.tg_chat:
            ch.append("telegram")
        if self.ntfy_topic:
            ch.append("ntfy")
        return ch

    def _tg(self, method: str, **kw):
        url = f"https://api.telegram.org/bot{self.tg_token}/{method}"
        for attempt in range(3):
            try:
                r = requests.post(url, timeout=30, **kw)
                if r.status_code == 429:
                    time.sleep(int(r.json().get("parameters", {}).get("retry_after", 3)) + 1)
                    continue
                if not r.ok:
                    log.error("Telegram %s failed: %s %s", method, r.status_code, r.text[:300])
                return r.ok
            except requests.RequestException as e:
                log.warning("Telegram error: %s", e)
                time.sleep(2)
        return False

    def send(self, text: str, title: str = "Market Alert", image: Path | None = None, priority: str = "default") -> None:
        print("\n" + "─" * 60 + "\n" + text + "\n" + "─" * 60)
        if "telegram" in self.channels:
            chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]
            if image and self.send_chart and Path(image).exists():
                with open(image, "rb") as f:
                    if len(text) <= 1024:
                        self._tg("sendPhoto", data={"chat_id": self.tg_chat, "caption": text}, files={"photo": f})
                        chunks = []
                    else:
                        self._tg("sendPhoto", data={"chat_id": self.tg_chat, "caption": title}, files={"photo": f})
            for ch in chunks:
                self._tg("sendMessage", data={"chat_id": self.tg_chat, "text": ch, "disable_web_page_preview": "true"})
        if "ntfy" in self.channels:
            try:
                safe_title = title.encode("ascii", "ignore").decode() or "Market Alert"
                requests.post(f"{self.ntfy_server}/{self.ntfy_topic}", data=text.encode("utf-8"), timeout=30,
                              headers={"Title": safe_title, "Priority": priority, "Tags": "chart_with_upwards_trend"})
            except requests.RequestException as e:
                log.warning("ntfy error: %s", e)
        self.sent_count += 1


# ─────────────────────────────── trade tracking ───────────────────────────────

def update_open_trades(st: dict, symbol: str, df: pd.DataFrame, notifier: Notifier, cfg: dict) -> None:
    for tr in [t for t in st["open_trades"] if t["symbol"] == symbol]:
        sg = 1 if tr["direction"] == "BUY" else -1
        E, S, T, BE = sg * tr["entry"], sg * tr["sl"], sg * tr["target"], sg * tr["be_level"]
        last = pd.Timestamp(tr["last_checked"])
        cur = tr.get("currency", "")
        new = df[df.index + pd.Timedelta(minutes=INTERVAL_MINUTES[tr["timeframe"]]) > last]
        closed = None
        for ts, row in new.iterrows():
            H = row["high"] if sg == 1 else -row["low"]
            L = row["low"] if sg == 1 else -row["high"]
            C = sg * row["close"]
            bar_end = ts + pd.Timedelta(minutes=INTERVAL_MINUTES[tr["timeframe"]])
            tr["last_checked"] = bar_end.isoformat()
            if L <= S:
                outcome = "Breakeven exit" if tr["be_moved"] else "Stop loss hit"
                closed = (outcome, S, bar_end)
                break
            if H >= T:
                closed = ("Target hit", T, bar_end)
                break
            if not tr["be_moved"] and H >= BE:
                tr["be_moved"] = True
                S = E
                tr["sl"] = tr["entry"]
                notifier.send(f"🔒 {tr['symbol']} {tr['direction']} reached 1:{cfg['strategy']['be_at_r']}\n"
                              f"Move stop loss to entry {cur}{fmt(tr['entry'])} — trade is now risk-free.\n"
                              f"Target still {cur}{fmt(tr['target'])} (1:{tr['rr']}).",
                              title=f"{tr['symbol']} move SL", priority="default")
            tr["bars_seen"] += 1
            if tr["bars_seen"] >= tr["max_hold_bars"]:
                closed = ("Time exit", C, bar_end)
                break
        if closed:
            outcome, px_m, when = closed
            r_mult = (px_m - E) / tr["risk"]
            px = sg * px_m
            icon = {"Target hit": "🎯", "Stop loss hit": "🛑", "Breakeven exit": "🔒", "Time exit": "⏱️"}[outcome]
            notifier.send(f"{icon} {outcome} · {tr['symbol']} {tr['direction']}\n"
                          f"Entry {cur}{fmt(tr['entry'])} → Exit {cur}{fmt(px)}\n"
                          f"Result: {r_mult:+.2f}R (planned 1:{tr['rr']})\n"
                          f"Signal was {ist(tr['bar_time'])}, closed {ist(when)}",
                          title=f"{tr['symbol']} {outcome}", priority="high" if outcome == "Target hit" else "default")
            st["open_trades"].remove(tr)
            st["closed_trades"].append({**tr, "outcome": outcome, "exit": px, "r": round(float(r_mult), 3),
                                        "closed_at": when.isoformat()})


# ───────────────────────────────── scanning ───────────────────────────────────

def in_market_hours(m: dict, now_utc: datetime) -> bool:
    if not m.get("market_hours_only"):
        return True
    now = now_utc.astimezone(IST)
    if m.get("weekdays_only", True) and now.weekday() >= 5:
        return False
    start, end = m.get("hours_ist", ["09:15", "15:30"])
    sh, sm = map(int, start.split(":"))
    eh, em = map(int, end.split(":"))
    t = now.hour * 60 + now.minute
    return sh * 60 + sm <= t <= eh * 60 + em + int(m.get("grace_minutes", 30))


def build_frames(df: pd.DataFrame, daily: pd.DataFrame | None, P: dict, allow_short: bool) -> dict[str, Frame]:
    frames = {"BUY": build_frame(df, daily, P, "BUY")}
    if allow_short:
        frames["SELL"] = build_frame(df, daily, P, "SELL")
    return frames


def real_daily_trend(fr_buy: Frame, i: int) -> str:
    return str(fr_buy.htf[i])


def run_scan(cfg: dict, st: dict, notifier: Notifier, now_utc: datetime) -> None:
    for mkey, m in cfg["markets"].items():
        if not m.get("enabled", True):
            continue
        if not in_market_hours(m, now_utc):
            log.info("[%s] market closed — skipping", mkey)
            continue
        P = market_params(cfg, m)
        tf, mins = m["timeframe"], INTERVAL_MINUTES[m["timeframe"]]
        symbols = m["symbols"]
        log.info("[%s] scanning %d symbols on %s", mkey, len(symbols), tf)
        intraday = fetch(symbols, tf, SCAN_PERIOD[tf], m.get("timezone", "UTC"))
        daily = fetch(symbols, "1d", "2y", m.get("timezone", "UTC"))
        stale_after = pd.Timedelta(minutes=max(3 * mins, 45))
        for sym in symbols:
            df = drop_incomplete(intraday.get(sym), mins, now_utc)
            if df is None or len(df) < int(P["warmup_bars"]) + 5:
                log.warning("%s: not enough candles", sym)
                continue
            try:
                update_open_trades(st, sym, df, notifier, cfg)
                last_end = df.index[-1] + pd.Timedelta(minutes=mins)
                if now_utc - last_end > stale_after:
                    log.info("%s: last candle is old (%s) — no new signals", sym, ist(last_end))
                    continue
                if any(t["symbol"] == sym for t in st["open_trades"]):
                    continue  # one trade per symbol at a time
                frames = build_frames(df, daily.get(sym), P, bool(m.get("allow_short", False)))
                fb = frames["BUY"]
                i = len(df) - 1
                _, cond = describe_condition(fb, i, P)
                for direction, fr in frames.items():
                    raw = find_setup(fr, i, P)
                    if raw is None:
                        continue
                    htf_real = real_daily_trend(fb, i)
                    sig = to_signal(raw, fr, sym, mkey, m, P, cond, htf_real)
                    sig.extra["risk_amt"] = m.get("risk_per_trade", "")
                    key = f"{sym}|{direction}|{sig.bar_time}"
                    if key in st["sent"]:
                        continue
                    chart = render_chart(fb, i, sig, CHART_DIR / f"{sym.replace('^', '')}_{direction}.png")
                    notifier.send(format_signal(sig), title=f"{direction} {sym} 1:{sig.rr}", image=chart, priority="high")
                    st["sent"][key] = now_utc.isoformat()
                    st["open_trades"].append({
                        "symbol": sym, "market": mkey, "direction": direction, "setup": sig.setup,
                        "timeframe": tf, "bar_time": sig.bar_time, "last_checked": sig.bar_time,
                        "entry": sig.entry, "sl": sig.sl, "orig_sl": sig.sl, "target": sig.target,
                        "rr": sig.rr, "risk": sig.risk, "be_level": sig.be_level, "be_moved": False,
                        "bars_seen": 0, "max_hold_bars": sig.max_hold_bars, "currency": sig.currency,
                    })
                    break  # one alert per symbol per candle
            except Exception as e:  # never let one symbol kill the run
                log.exception("%s: error %s", sym, e)


# ───────────────────────────────── summary ────────────────────────────────────

def perf_line(closed: list[dict], last_n: int = 30) -> str:
    recent = closed[-last_n:]
    if not recent:
        return "No closed alerts yet."
    rs = [t["r"] for t in recent]
    wins = sum(1 for r in rs if r > 0.05)
    return (f"Last {len(rs)} closed alerts: {wins} wins ({100 * wins / len(rs):.0f}%), "
            f"total {sum(rs):+.1f}R, avg {np.mean(rs):+.2f}R")


def build_summary(cfg: dict, st: dict, now_utc: datetime) -> str:
    lines = [f"🧭 Market condition · {now_utc.astimezone(IST).strftime('%a %d %b %Y, %H:%M IST')}"]
    for mkey, m in cfg["markets"].items():
        if not m.get("enabled", True):
            continue
        P = market_params(cfg, m)
        tf, mins = m["timeframe"], INTERVAL_MINUTES[m["timeframe"]]
        intraday = fetch(m["symbols"], tf, SCAN_PERIOD[tf], m.get("timezone", "UTC"))
        daily = fetch(m["symbols"], "1d", "2y", m.get("timezone", "UTC"))
        lines += ["", f"━━ {m.get('name', mkey)} ({tf}) ━━"]
        cur = m.get("currency", "")
        for sym in m["symbols"]:
            df = drop_incomplete(intraday.get(sym), mins, now_utc)
            if df is None or len(df) < 60:
                lines.append(f"• {sym}: no data")
                continue
            fr = build_frame(df, daily.get(sym), P, "BUY")
            i = len(df) - 1
            regime, _ = describe_condition(fr, i, P)
            icon = {"Uptrend": "🟢", "Downtrend": "🔴", "Sideways / range": "🟡"}.get(regime, "⚪")
            c = fr.a["close"][i]
            res = levels_at(fr, i, P, "res")
            sup = levels_at(fr, i, P, "sup")
            r_ = res[res > c].min() if (res > c).any() else None
            s_ = sup[sup < c].max() if (sup < c).any() else None
            lines.append(f"{icon} {sym} {cur}{fmt(c)} · {regime} · ADX {fr.a['adx'][i]:.0f} · RSI {fr.a['rsi'][i]:.0f}"
                         f" · daily {fr.htf[i]} · S {cur}{fmt(s_)} / R {cur}{fmt(r_)}")
    lines += ["", f"📂 Open alerts: {len(st['open_trades'])}"]
    for t in st["open_trades"]:
        lines.append(f"   {t['direction']} {t['symbol']} @ {t.get('currency', '')}{fmt(t['entry'])} "
                     f"SL {fmt(t['sl'])} T {fmt(t['target'])} (1:{t['rr']})")
    lines.append(f"📈 {perf_line(st['closed_trades'])}")
    return "\n".join(lines)


def maybe_send_summary(cfg: dict, st: dict, notifier: Notifier, now_utc: datetime, force: bool = False) -> None:
    al = cfg.get("alerts", {})
    if not force:
        if not al.get("daily_summary", True):
            return
        now = now_utc.astimezone(IST)
        hh, mm = map(int, str(al.get("summary_time_ist", "09:20")).split(":"))
        if now.strftime("%Y-%m-%d") == st["last_summary_date"] or now.hour * 60 + now.minute < hh * 60 + mm:
            return
    notifier.send(build_summary(cfg, st, now_utc), title="Daily market condition")
    st["last_summary_date"] = now_utc.astimezone(IST).strftime("%Y-%m-%d")


# ───────────────────────────────── backtest ───────────────────────────────────

def simulate(fr: Frame, raw: RawSetup, P: dict, fee_pct: float) -> dict | None:
    a, i = fr.a, raw.i
    n = len(a["close"])
    if i + 1 >= n:
        return None
    fill = a["open"][i + 1]
    if fill > raw.entry_limit or fill <= raw.sl:
        return {"skipped": True}
    S, be = raw.sl, False
    end = min(n, i + 1 + int(P["max_hold_bars"]))
    outcome, exit_px, j = None, None, i + 1
    for j in range(i + 1, end):
        if a["low"][j] <= S:
            outcome, exit_px = ("BE" if be else "SL"), S
            break
        if a["high"][j] >= raw.target:
            outcome, exit_px = "TARGET", raw.target
            break
        if not be and a["high"][j] >= raw.be_level:
            be, S = True, fill
    if outcome is None:
        if end - (i + 1) < int(P["max_hold_bars"]):
            return {"skipped": True, "open": True}  # ran out of data
        outcome, exit_px = "TIME", a["close"][end - 1]
    r = (exit_px - fill) / raw.risk - (fee_pct / 100) * abs(fill) / raw.risk
    return {"skipped": False, "outcome": outcome, "r": r, "exit_i": j, "fill": fill}


def backtest_symbol(df: pd.DataFrame, daily: pd.DataFrame | None, sym: str, m: dict, P: dict) -> list[dict]:
    frames = build_frames(df, daily, P, bool(m.get("allow_short", False)))
    n, i, trades = len(df), int(P["warmup_bars"]), []
    fee = float(m.get("fee_pct_roundtrip", 0.1))
    while i < n - 1:
        took = False
        for direction, fr in frames.items():
            raw = find_setup(fr, i, P)
            if raw is None:
                continue
            res = simulate(fr, raw, P, fee)
            if res is None or res["skipped"]:
                continue
            sg = 1 if direction == "BUY" else -1
            trades.append({"symbol": sym, "direction": direction, "setup": raw.setup, "rr": raw.rr,
                           "time_ist": ist(fr.index[i]), "entry": sg * res["fill"], "sl": sg * raw.sl,
                           "target": sg * raw.target, "outcome": res["outcome"], "r": round(float(res["r"]), 3),
                           "score": raw.score})
            i = res["exit_i"] + 1
            took = True
            break
        if not took:
            i += 1
    return trades


def stats(tr: pd.DataFrame) -> str:
    if tr.empty:
        return "0 trades"
    wins = (tr["outcome"] == "TARGET").sum()
    gp = tr.loc[tr["r"] > 0, "r"].sum()
    gl = -tr.loc[tr["r"] < 0, "r"].sum()
    pf = gp / gl if gl > 0 else float("inf")
    return (f"{len(tr)} trades · targets {wins} ({100 * wins / len(tr):.0f}%) · "
            f"total {tr['r'].sum():+.1f}R · avg {tr['r'].mean():+.2f}R · PF {pf:.2f}")


def run_backtest(cfg: dict, notifier: Notifier) -> str:
    all_trades = []
    lines = ["🧪 Backtest report"]
    for mkey, m in cfg["markets"].items():
        if not m.get("enabled", True):
            continue
        P = market_params(cfg, m)
        tf = m["timeframe"]
        intraday = fetch(m["symbols"], tf, MAX_PERIOD[tf], m.get("timezone", "UTC"))
        daily = fetch(m["symbols"], "1d", "5y", m.get("timezone", "UTC"))
        lines += ["", f"━━ {m.get('name', mkey)} · {tf} · last {MAX_PERIOD[tf]} ━━"]
        mk = []
        for sym in m["symbols"]:
            df = intraday.get(sym)
            if df is None or len(df) < int(P["warmup_bars"]) + 50:
                lines.append(f"• {sym}: not enough data")
                continue
            tr = backtest_symbol(df, daily.get(sym), sym, m, P)
            mk += tr
            lines.append(f"• {sym}: {stats(pd.DataFrame(tr))}")
        mdf = pd.DataFrame(mk)
        lines.append(f"▶ {mkey} total: {stats(mdf)}")
        if not mdf.empty:
            for setup, g in mdf.groupby("setup"):
                lines.append(f"   {setup}: {stats(g)}")
        all_trades += mk
    adf = pd.DataFrame(all_trades)
    lines += ["", f"🏁 ALL: {stats(adf)}",
              "R = multiple of risk. +3R means you made 3× what you risked. Fees included.",
              "Past results don't guarantee future results."]
    BACKTEST_DIR.mkdir(exist_ok=True)
    if not adf.empty:
        adf.to_csv(BACKTEST_DIR / "trades.csv", index=False)
    report = "\n".join(lines)
    (BACKTEST_DIR / "report.txt").write_text(report, encoding="utf-8")
    notifier.send(report, title="Backtest report")
    return report


# ─────────────────────────────────── main ─────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", default="scan", choices=["scan", "summary", "backtest", "test-alert"])
    ap.add_argument("--config", default=str(CONFIG_FILE))
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    cfg = load_config(Path(args.config))
    notifier = Notifier(cfg)
    if not notifier.channels:
        log.warning("No alert channel set (TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID or NTFY_TOPIC) — printing only.")
    now_utc = datetime.now(timezone.utc)

    if args.mode == "test-alert":
        notifier.send("✅ Market Alert Bot is connected!\nYou will get BUY alerts with entry, stop loss, "
                      "1:3–1:5 targets and exit plan here.", title="Test alert")
        return 0
    if args.mode == "backtest":
        run_backtest(cfg, notifier)
        return 0

    st = load_state()
    if args.mode == "summary":
        maybe_send_summary(cfg, st, notifier, now_utc, force=True)
    else:
        run_scan(cfg, st, notifier, now_utc)
        try:
            maybe_send_summary(cfg, st, notifier, now_utc)
        except Exception as e:
            log.exception("summary failed: %s", e)
    save_state(st)
    log.info("done · %d message(s) sent · %d open trade(s)", notifier.sent_count, len(st["open_trades"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
