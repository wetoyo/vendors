"""Kalshi settled-market history over the public REST API. No key needed.

Kalshi splits its data at a cutoff (``GET /historical/cutoff``): markets settled
before it are served under ``/historical/...``, later ones under the live
endpoints. This vendor hides that split, so a backtest can ask for "every
settled event of a series, its markets and their hourly candles" without
caring which side of the cutoff they fall on.

Kept apart from the ``kalshi`` vendor because that one needs the
``prediction_market_scraper`` submodule; this one only needs ``requests``.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from numbers import Real

import pandas as pd
import requests

from vendors.core import Vendor, dataset

BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"
MAX_RETRIES = 5


def get(path: str, params: dict | None = None) -> dict:
    """GET with a short backoff on 429 (public reads are rate limited)."""
    for attempt in range(MAX_RETRIES):
        r = requests.get(BASE_URL + path, params=params, timeout=30)
        if r.status_code == 429 and attempt < MAX_RETRIES - 1:
            time.sleep(0.5 * 2**attempt)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


def _ts(value) -> int:
    """Unix seconds from an int, an ISO string or a datetime."""
    if value is None:
        raise ValueError("timestamp required")
    if isinstance(value, Real):  # includes numpy ints, which pd.Timestamp would read as nanoseconds
        return int(value)
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.timestamp())


def _num(x):
    if x is None:
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _side(d: dict | None, field: str):
    """Candle sub-objects come as ``close`` (historical) or ``close_dollars`` (live)."""
    if not d:
        return None
    return _num(d.get(field, d.get(f"{field}_dollars")))


def flatten_candles(ticker: str, candles: list[dict]) -> pd.DataFrame:
    rows = []
    for c in candles:
        price, ask, bid = c.get("price") or {}, c.get("yes_ask") or {}, c.get("yes_bid") or {}
        rows.append({
            "ticker": ticker,
            "end_period_ts": int(c["end_period_ts"]),
            "time": datetime.fromtimestamp(int(c["end_period_ts"]), tz=timezone.utc),
            "price_close": _side(price, "close"),
            "price_mean": _side(price, "mean"),
            "yes_bid_close": _side(bid, "close"),
            "yes_ask_close": _side(ask, "close"),
            "volume": _num(c.get("volume", c.get("volume_fp"))),
            "open_interest": _num(c.get("open_interest", c.get("open_interest_fp"))),
        })
    return pd.DataFrame(rows)


def _paged(path: str, key: str, params: dict, max_pages: int) -> list[dict]:
    out, cursor = [], None
    for _ in range(max_pages):
        p = dict(params)
        if cursor:
            p["cursor"] = cursor
        d = get(path, p)
        out += d.get(key, [])
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


MAX_BATCH_CANDLES = 10_000  # Kalshi rejects a batch whose markets x periods exceeds this
MAX_BATCH_TICKERS = 100


def batch_chunks(tickers: list[str], start_ts: int, end_ts: int, period_interval: int) -> list[list[str]]:
    """Split tickers so each batch request stays under Kalshi's ticker and candle caps."""
    periods = max(1, (end_ts - start_ts) // (60 * period_interval) + 1)
    per = max(1, min(MAX_BATCH_TICKERS, MAX_BATCH_CANDLES // periods))
    return [tickers[i:i + per] for i in range(0, len(tickers), per)]


class KalshiHistoryVendor(Vendor):
    name = "kalshi_history"
    description = "Kalshi settled events, markets and candles (public, live + historical tiers)"

    @dataset(key=["event_ticker"])
    def events(self, series_ticker: str, status: str | None = None, max_pages: int = 50) -> pd.DataFrame:
        """Every event of a series (KXHIGHNY, KXNBAGAME, ...), newest first."""
        params = {"series_ticker": series_ticker, "limit": 200}
        if status:
            params["status"] = status
        return pd.DataFrame(_paged("/events", "events", params, max_pages))

    @dataset(key=["ticker"])
    def markets(self, event_ticker: str) -> pd.DataFrame:
        """Markets of one event, with ``result``; looks in the live tier, then the historical one."""
        rows = get("/markets", {"event_ticker": event_ticker, "limit": 200}).get("markets", [])
        tier = "live"
        if not rows:
            rows = get("/historical/markets", {"event_ticker": event_ticker, "limit": 200}).get("markets", [])
            tier = "historical"
        df = pd.DataFrame(rows)
        if not df.empty:
            df["tier"] = tier
        return df

    @dataset(key=["ticker"])
    def series_markets(self, series_ticker: str, tiers: str = "historical,live", max_pages: int = 200) -> pd.DataFrame:
        """Every settled market of a series across both tiers, with ``result`` and ``close_time``.

        ``tiers``: comma list of ``historical`` and/or ``live``. The live tier is
        asked for ``status=settled`` only, so open markets are left out.
        """
        frames = []
        for tier in [t.strip() for t in tiers.split(",") if t.strip()]:
            if tier == "historical":
                rows = _paged("/historical/markets", "markets",
                              {"series_ticker": series_ticker, "limit": 1000}, max_pages)
            elif tier == "live":
                rows = _paged("/markets", "markets",
                              {"series_ticker": series_ticker, "status": "settled", "limit": 1000}, max_pages)
            else:
                raise ValueError(f"unknown tier {tier!r}")
            df = pd.DataFrame(rows)
            if not df.empty:
                df["tier"] = tier
                frames.append(df)
        if not frames:
            return pd.DataFrame()
        out = pd.concat(frames, ignore_index=True)
        return out.drop_duplicates("ticker", keep="last").reset_index(drop=True)

    @dataset(key=["ticker", "end_period_ts"])
    def candlesticks(
        self,
        ticker: str,
        start,
        end,
        period_interval: int = 60,
        series_ticker: str | None = None,
        historical: bool | None = None,
    ) -> pd.DataFrame:
        """Candles (price, yes bid/ask closes) for one market. ``period_interval``: 1, 60 or 1440 minutes.

        ``historical=None`` tries the live tier first (needs ``series_ticker``,
        default: the ticker's first dash-separated part) and falls back to
        ``/historical``.
        """
        params = {"start_ts": _ts(start), "end_ts": _ts(end), "period_interval": int(period_interval)}
        series = series_ticker or ticker.split("-")[0]
        candles: list[dict] = []
        if historical is not True:
            try:
                candles = get(f"/series/{series}/markets/{ticker}/candlesticks", params).get("candlesticks", [])
            except requests.HTTPError as e:
                if historical is False or e.response is None or e.response.status_code != 404:
                    raise
        if not candles and historical is not False:
            candles = get(f"/historical/markets/{ticker}/candlesticks", params).get("candlesticks", [])
        return flatten_candles(ticker, candles)

    @dataset(key=["ticker", "end_period_ts"])
    def batch_candlesticks(self, tickers, start, end, period_interval: int = 1) -> pd.DataFrame:
        """Candles for many live-tier markets at once (``GET /markets/candlesticks``).

        Meant for short-lived markets (hourly and 15-minute series) where one
        request per market is too slow. Live tier only: markets past the
        historical cutoff need ``candlesticks``. Kalshi emits a candle only for
        periods where the book changed, so forward-fill before reading a quote
        at a given minute.
        """
        if isinstance(tickers, str):
            tickers = [t for t in tickers.split(",") if t]
        s, e = _ts(start), _ts(end)
        frames = []
        for chunk in batch_chunks(list(tickers), s, e, int(period_interval)):
            d = get("/markets/candlesticks", {"market_tickers": ",".join(chunk), "start_ts": s,
                                               "end_ts": e, "period_interval": int(period_interval)})
            for m in d.get("markets", []):
                frames.append(flatten_candles(m["market_ticker"], m.get("candlesticks", [])))
        frames = [f for f in frames if not f.empty]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
