"""Compresses multi-timeframe market & derivatives data into a compact <2500-token snapshot."""

from __future__ import annotations

import json
from typing import Any

from app.domain.models import get_symbol_rules
from app.perception.binance_ws import MarketDataCache
from app.perception.indicators import Candle, summarize_timeframe


def _price_decimals(symbol: str) -> int:
    tick = get_symbol_rules(symbol).tick_size
    s = format(tick.normalize(), "f")
    if "." in s:
        return len(s.split(".")[1])
    return 0


def _compact_bars(candles: list[Candle], count: int, decimals: int) -> list[list[float]]:
    """Format recent bars as [open, high, low, close, volume] compact tuples."""
    out: list[list[float]] = []
    for c in candles[-count:]:
        out.append(
            [
                round(c.open, decimals),
                round(c.high, decimals),
                round(c.low, decimals),
                round(c.close, decimals),
                round(c.volume, 2),
            ]
        )
    return out


def _pct_change(candles: list[Candle], bars_back: int) -> float:
    if len(candles) <= bars_back or candles[-1 - bars_back].close == 0:
        return 0.0
    prev = candles[-1 - bars_back].close
    cur = candles[-1].close
    return round((cur - prev) / prev * 100.0, 2)


class ContextBuilder:
    """Produces a single unified multi-symbol snapshot optimized for low token usage."""

    def __init__(self, cache: MarketDataCache) -> None:
        self.cache = cache

    def build_portfolio_snapshot(self, whitelist_symbols: list[str]) -> dict[str, Any]:
        symbols = [s.upper() for s in whitelist_symbols]
        assets: dict[str, Any] = {}
        rel_strength: dict[str, Any] = {}

        btc_1h = self.cache.get_candles("BTCUSDT", "1h")
        btc_ret_1h = _pct_change(btc_1h, 1) if btc_1h else 0.0
        btc_ret_4h = _pct_change(btc_1h, 4) if btc_1h else 0.0
        btc_ret_24h = _pct_change(btc_1h, 24) if btc_1h else 0.0

        for sym in symbols:
            dec = _price_decimals(sym)
            q = self.cache.quotes.get(sym)
            c5 = self.cache.get_candles(sym, "5m")
            c15 = self.cache.get_candles(sym, "15m")
            c1h = self.cache.get_candles(sym, "1h")
            c4h = self.cache.get_candles(sym, "4h")

            mark = float(q.mark_price) if q else 0.0
            bid = float(q.best_bid) if q else 0.0
            ask = float(q.best_ask) if q else 0.0
            spread_bps = ((ask - bid) / mark * 10000.0) if mark > 0 and ask >= bid else 0.0

            ret_1h = _pct_change(c1h, 1)
            ret_4h = _pct_change(c1h, 4)
            ret_24h = _pct_change(c1h, 24)
            rel_strength[sym] = {
                "1h%": ret_1h,
                "4h%": ret_4h,
                "24h%": ret_24h,
                "vs_btc_4h%": round(ret_4h - btc_ret_4h, 2) if sym != "BTCUSDT" else 0.0,
                "vs_btc_24h%": round(ret_24h - btc_ret_24h, 2) if sym != "BTCUSDT" else 0.0,
                "vs_btc_1h%": round(ret_1h - btc_ret_1h, 2) if sym != "BTCUSDT" else 0.0,
            }

            deriv = q.derivatives if q else None
            cvd_15_net = round((q.cvd_15m_buy - q.cvd_15m_sell) if q else 0.0, 0)
            cvd_5_net = round((q.cvd_5m_buy - q.cvd_5m_sell) if q else 0.0, 0)

            assets[sym] = {
                "mark": round(mark, dec),
                "bid": round(bid, dec),
                "ask": round(ask, dec),
                "spread_bps": round(spread_bps, 2),
                "derivatives": {
                    "funding_pct": round((deriv.funding_rate * 100.0) if deriv else 0.0, 4),
                    "oi_chg_15m%": round(deriv.oi_change_15m_pct if deriv else 0.0, 2),
                    "oi_chg_1h%": round(deriv.oi_change_1h_pct if deriv else 0.0, 2),
                    "oi_chg_4h%": round(deriv.oi_change_4h_pct if deriv else 0.0, 2),
                    "top_ls_ratio": round(deriv.top_long_short_ratio if deriv else 1.0, 2),
                    "book_imbal": deriv.book_imbalance_ratio if deriv else 1.0,
                    "cvd_5m_usd": cvd_5_net,
                    "cvd_15m_usd": cvd_15_net,
                },
                "tf": {
                    "4h": summarize_timeframe(c4h, dec),
                    "1h": summarize_timeframe(c1h, dec),
                    "15m": summarize_timeframe(c15, dec),
                    "5m": summarize_timeframe(c5, dec),
                },
                "bars_15m_ohlcv_24": _compact_bars(c15, 24, dec),
                "bars_1h_ohlcv_12": _compact_bars(c1h, 12, dec),
            }

        return {
            "relative_strength": rel_strength,
            "assets": assets,
        }

    @staticmethod
    def estimate_tokens(payload: Any) -> int:
        text = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
        return max(1, len(text) // 4)
