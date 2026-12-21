"""NumPy-accelerated technical indicators, Volume Profile, Swing pivots, and CVD divergence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np


@dataclass
class Candle:
    open_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time_ms: int
    quote_volume: float = 0.0
    taker_buy_quote: float = 0.0
    is_closed: bool = True

    @property
    def taker_sell_quote(self) -> float:
        return max(0.0, self.quote_volume - self.taker_buy_quote)


def ema(values: np.ndarray, period: int) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period or period <= 0:
        return out
    alpha = 2.0 / (period + 1.0)
    out[period - 1] = float(np.mean(values[:period]))
    for i in range(period, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def ema_slope_pct(ema_arr: np.ndarray, lookback: int = 3) -> float:
    valid = ema_arr[~np.isnan(ema_arr)]
    if len(valid) <= lookback or valid[-1 - lookback] == 0:
        return 0.0
    return float((valid[-1] - valid[-1 - lookback]) / valid[-1 - lookback] * 100.0)


def atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period + 1:
        return out
    tr = np.empty(n, dtype=np.float64)
    tr[0] = highs[0] - lows[0]
    prev_close = closes[:-1]
    tr[1:] = np.maximum.reduce(
        [
            highs[1:] - lows[1:],
            np.abs(highs[1:] - prev_close),
            np.abs(lows[1:] - prev_close),
        ]
    )
    out[period] = float(np.mean(tr[1 : period + 1]))
    for i in range(period + 1, n):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def rsi(closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period + 1:
        return out
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    out[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i - 1]) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def macd(
    closes: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    ema_fast = ema(closes, fast)
    ema_slow = ema(closes, slow)
    line = ema_fast - ema_slow
    valid_idx = np.where(~np.isnan(line))[0]
    sig = np.full(len(closes), np.nan, dtype=np.float64)
    if len(valid_idx) >= signal:
        sub_sig = ema(line[valid_idx], signal)
        sig[valid_idx] = sub_sig
    hist = line - sig
    return line, sig, hist


def bollinger_width_and_percentile(
    closes: np.ndarray, period: int = 20, std_mult: float = 2.0, lookback: int = 100
) -> tuple[float, float]:
    n = len(closes)
    if n < period:
        return 0.0, 50.0
    widths: list[float] = []
    start = max(period - 1, n - lookback)
    for i in range(start, n):
        window = closes[i - period + 1 : i + 1]
        mean = float(np.mean(window))
        if mean == 0:
            continue
        std = float(np.std(window))
        widths.append((2.0 * std_mult * std / mean) * 100.0)
    if not widths:
        return 0.0, 50.0
    cur = widths[-1]
    pct_rank = sum(1 for w in widths if w <= cur) / len(widths) * 100.0
    return cur, pct_rank


def anchored_utc_vwap(candles: Sequence[Candle]) -> float:
    if not candles:
        return 0.0
    last_day = candles[-1].open_time_ms // 86_400_000
    pv = 0.0
    vol = 0.0
    for c in reversed(candles):
        if c.open_time_ms // 86_400_000 != last_day:
            break
        tp = (c.high + c.low + c.close) / 3.0
        pv += tp * c.volume
        vol += c.volume
    return pv / vol if vol > 0 else candles[-1].close


def swing_levels(
    highs: np.ndarray, lows: np.ndarray, window: int = 3, max_levels: int = 3
) -> tuple[list[float], list[float]]:
    n = len(highs)
    res_levels: list[float] = []
    sup_levels: list[float] = []
    for i in range(window, n - window):
        seg_h = highs[i - window : i + window + 1]
        if highs[i] == float(np.max(seg_h)):
            res_levels.append(float(highs[i]))
        seg_l = lows[i - window : i + window + 1]
        if lows[i] == float(np.min(seg_l)):
            sup_levels.append(float(lows[i]))
    return res_levels[-max_levels:], sup_levels[-max_levels:]


def volume_profile(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    volumes: np.ndarray,
    bins: int = 24,
) -> tuple[float, float, float]:
    """Compute (POC, VAH, VAL) covering 70% Value Area."""
    if len(closes) == 0:
        return 0.0, 0.0, 0.0
    p_min = float(np.min(lows))
    p_max = float(np.max(highs))
    if p_max <= p_min or float(np.sum(volumes)) <= 0:
        last = float(closes[-1])
        return last, last, last

    edges = np.linspace(p_min, p_max, bins + 1)
    hist = np.zeros(bins, dtype=np.float64)
    typ = (highs + lows + closes) / 3.0
    idxs = np.clip(np.searchsorted(edges, typ, side="right") - 1, 0, bins - 1)
    for idx, v in zip(idxs, volumes):
        hist[idx] += float(v)

    poc_idx = int(np.argmax(hist))
    poc = float((edges[poc_idx] + edges[poc_idx + 1]) / 2.0)

    total_vol = float(np.sum(hist))
    target = total_vol * 0.70
    acc = float(hist[poc_idx])
    lo_idx = poc_idx
    hi_idx = poc_idx
    while acc < target and (lo_idx > 0 or hi_idx < bins - 1):
        left_v = float(hist[lo_idx - 1]) if lo_idx > 0 else -1.0
        right_v = float(hist[hi_idx + 1]) if hi_idx < bins - 1 else -1.0
        if right_v >= left_v and hi_idx < bins - 1:
            hi_idx += 1
            acc += right_v
        elif lo_idx > 0:
            lo_idx -= 1
            acc += left_v
        else:
            break
    val = float(edges[lo_idx])
    vah = float(edges[hi_idx + 1])
    return poc, vah, val


def detect_cvd_divergence(closes: np.ndarray, cvd_deltas: np.ndarray, lookback: int = 12) -> str:
    """Detect simple price vs cumulative volume delta divergence over recent window."""
    if len(closes) < lookback or len(cvd_deltas) < lookback:
        return "NONE"
    c_win = closes[-lookback:]
    d_win = cvd_deltas[-lookback:]
    cum = np.cumsum(d_win)
    mid = lookback // 2
    p1, p2 = float(np.max(c_win[:mid])), float(np.max(c_win[mid:]))
    c1, c2 = float(np.max(cum[:mid])), float(np.max(cum[mid:]))
    if p2 > p1 * 1.001 and c2 < c1:
        return "BEARISH_DIV"
    l1, l2 = float(np.min(c_win[:mid])), float(np.min(c_win[mid:]))
    cl1, cl2 = float(np.min(cum[:mid])), float(np.min(cum[mid:]))
    if l2 < l1 * 0.999 and cl2 > cl1:
        return "BULLISH_DIV"
    return "NONE"


def summarize_timeframe(candles: Sequence[Candle], decimals: int = 2) -> dict:
    if len(candles) < 20:
        last_close = candles[-1].close if candles else 0.0
        return {"bars": len(candles), "close": round(last_close, decimals)}

    highs = np.array([c.high for c in candles], dtype=np.float64)
    lows = np.array([c.low for c in candles], dtype=np.float64)
    closes = np.array([c.close for c in candles], dtype=np.float64)
    vols = np.array([c.volume for c in candles], dtype=np.float64)
    deltas = np.array([c.taker_buy_quote - c.taker_sell_quote for c in candles], dtype=np.float64)

    e20 = ema(closes, 20)
    e50 = ema(closes, 50)
    e200 = ema(closes, 200)
    atr_arr = atr(highs, lows, closes, 14)
    rsi_arr = rsi(closes, 14)
    _, _, macd_hist = macd(closes)
    bb_w, bb_pct = bollinger_width_and_percentile(closes)
    vwap_val = anchored_utc_vwap(candles)
    res_lvl, sup_lvl = swing_levels(highs[-120:], lows[-120:])
    poc, vah, val = volume_profile(highs[-120:], lows[-120:], closes[-120:], vols[-120:])
    cvd_div = detect_cvd_divergence(closes, deltas, lookback=min(12, len(candles)))

    last_c = float(closes[-1])
    last_atr = float(atr_arr[-1]) if not np.isnan(atr_arr[-1]) else 0.0
    last_rsi = float(rsi_arr[-1]) if not np.isnan(rsi_arr[-1]) else 50.0
    last_hist = float(macd_hist[-1]) if not np.isnan(macd_hist[-1]) else 0.0
    prev_hist = (
        float(macd_hist[-2]) if len(macd_hist) >= 2 and not np.isnan(macd_hist[-2]) else last_hist
    )
    e20_v = float(e20[-1]) if not np.isnan(e20[-1]) else None
    e50_v = float(e50[-1]) if not np.isnan(e50[-1]) else None
    e200_v = float(e200[-1]) if not np.isnan(e200[-1]) else None

    trend = "MIXED"
    if e20_v is not None and e50_v is not None:
        if last_c > e20_v > e50_v:
            trend = "BULLISH"
        elif last_c < e20_v < e50_v:
            trend = "BEARISH"

    return {
        "close": round(last_c, decimals),
        "trend": trend,
        "ema20": round(e20_v, decimals) if e20_v is not None else None,
        "ema50": round(e50_v, decimals) if e50_v is not None else None,
        "ema200": round(e200_v, decimals) if e200_v is not None else None,
        "ema20_slope_pct": round(ema_slope_pct(e20), 3),
        "atr14": round(last_atr, decimals),
        "atr_pct": round((last_atr / last_c * 100.0) if last_c > 0 else 0.0, 3),
        "rsi14": round(last_rsi, 1),
        "macd_hist": round(last_hist, decimals + 2),
        "macd_slope": "UP" if last_hist >= prev_hist else "DOWN",
        "bb_width_pct": round(bb_w, 2),
        "bb_squeeze_pctile": round(bb_pct, 1),
        "vwap": round(vwap_val, decimals),
        "vwap_dev_pct": round(((last_c - vwap_val) / vwap_val * 100.0) if vwap_val > 0 else 0.0, 2),
        "poc": round(poc, decimals),
        "vah": round(vah, decimals),
        "val": round(val, decimals),
        "swing_highs": [round(x, decimals) for x in res_lvl],
        "swing_lows": [round(x, decimals) for x in sup_lvl],
        "cvd_12bar": round(float(np.sum(deltas[-12:])), 0),
        "cvd_div": cvd_div,
    }
