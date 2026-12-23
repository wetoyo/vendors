"""Kalshi (prediction markets) via the ``external/prediction_market_scraper`` submodule.

Market/series/order-book/trade listing is public. ``stream()`` needs
``KALSHI_API_KEY_ID`` and ``KALSHI_PRIVATE_KEY_PATH`` (see the submodule's docs).

``settled_markets`` and ``candlesticks`` call the public REST API directly (no
submodule, no key). They read both the live endpoints and the ``/historical``
ones Kalshi moved older markets to, so a backtest sees every settled market.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing
from datetime import datetime, timezone

import time

import pandas as pd
import requests

from vendors.core import Vendor, dataset
from vendors.core.submodules import import_external


def _fetch():
    return import_external("Kalshi.fetch_historical")


def _clean():
    return import_external("Kalshi.clean_historical")


BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"


def get(path: str, **params) -> dict:
    """GETs a public trade-api v2 path as JSON; retries a 429 a few times with backoff."""
    params = {k: v for k, v in params.items() if v is not None}
    for attempt in range(6):
        r = requests.get(f"{BASE_URL}/{path.lstrip('/')}", params=params, timeout=30)
        if r.status_code == 429 and attempt < 5:
            time.sleep(2.0 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


def _paged(path: str, key: str, max_pages: int, **params) -> list[dict]:
    out: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        page = get(path, cursor=cursor, **params)
        out.extend(page.get(key) or [])
        cursor = page.get("cursor")
        if not cursor:
            break
    return out


def _candle_rows(ticker: str, candles: list[dict]) -> list[dict]:
    rows = []
    for c in candles:
        row = {"ticker": ticker, "end_period_ts": int(c["end_period_ts"])}
        for side in ("yes_bid", "yes_ask", "price"):
            for field, value in (c.get(side) or {}).items():
                if field.endswith("_dollars"):
                    field = field[: -len("_dollars")]
                row[f"{side}_{field}"] = None if value is None else float(value)
        for field in ("volume", "open_interest"):
            value = c.get(field, c.get(f"{field}_fp"))
            row[field] = None if value is None else float(value)
        rows.append(row)
    return rows


def _tickers(value: Sequence[str] | str) -> list[str]:
    if isinstance(value, str):
        return [s.strip() for s in value.split(",") if s.strip()]
    return list(value)


class KalshiVendor(Vendor):
    name = "kalshi"
    description = "Kalshi trade-api v2 (event contracts / prediction markets)"

    @dataset(key=["ticker"])
    def series(self, category: str | None = None, limit: int = 200) -> pd.DataFrame:
        """Market series (KXFED, KXBTCD, ...), optionally filtered by category."""
        return pd.DataFrame(_fetch().fetch_series(category=category, limit=limit))

    @dataset(key=["ticker"])
    def markets(
        self,
        series_ticker: str | None = None,
        status: str | None = "open",
        max_pages: int = 10,
    ) -> pd.DataFrame:
        """Markets with all scalar fields plus Kalshi.clean_market's raw_title."""
        clean = _clean()
        rows = []
        for m in _fetch().fetch_markets(series_ticker=series_ticker, status=status, max_pages=max_pages):
            cleaned = clean.clean_market(m)
            cleaned.pop("raw_json", None)
            rows.append({**m, **cleaned})
        return pd.DataFrame(rows)

    @dataset()  # append-only: every fetch is a new point in the book's time series
    def orderbooks(self, tickers: Sequence[str] | str, depth: int | None = None) -> pd.DataFrame:
        """Order-book snapshots (yes/no price levels as JSON) for the given market tickers."""
        fetch, clean = _fetch(), _clean()
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = []
        for t in _tickers(tickers):
            row = clean.clean_orderbook_snapshot(t, fetch.fetch_orderbook(t, depth=depth))
            rows.append({"snapshot_ts": ts, **row})
        return pd.DataFrame(rows)

    @dataset(key=["trade_id"])
    def trades(
        self,
        ticker: str,
        min_ts: int | None = None,
        max_ts: int | None = None,
        max_pages: int = 20,
    ) -> pd.DataFrame:
        """Executed trades for one market (min_ts/max_ts are unix seconds)."""
        return pd.DataFrame(_fetch().fetch_trades(ticker, min_ts=min_ts, max_ts=max_ts, max_pages=max_pages))

    @dataset(key=["ticker"])
    def settled_markets(self, series_ticker: str, max_pages: int = 50) -> pd.DataFrame:
        """Every settled market in a series, from the live and the /historical endpoints."""
        rows = _paged("markets", "markets", max_pages, series_ticker=series_ticker, status="settled", limit=1000)
        rows += _paged("historical/markets", "markets", max_pages, series_ticker=series_ticker, limit=1000)
        seen: dict[str, dict] = {}
        for m in rows:
            seen.setdefault(m["ticker"], m)  # live copy wins over the archived one
        df = pd.DataFrame(list(seen.values()))
        for col in ("price_ranges", "custom_strike", "mve_selected_legs"):
            if col in df:
                df = df.drop(columns=col)
        return df

    @dataset(key=["ticker", "end_period_ts"])
    def candlesticks(
        self,
        tickers: Sequence[str] | str,
        start_ts: int,
        end_ts: int,
        period_interval: int = 60,
        series_ticker: str | None = None,
    ) -> pd.DataFrame:
        """Bid/ask/trade OHLC candles per market (period_interval 1, 60 or 1440 minutes).

        Tries the live ``/series/<series>/markets/<ticker>/candlesticks`` endpoint first
        (when ``series_ticker`` is given), then ``/historical/markets/<ticker>/candlesticks``.
        """
        rows: list[dict] = []
        params = {"start_ts": int(start_ts), "end_ts": int(end_ts), "period_interval": int(period_interval)}
        for t in _tickers(tickers):
            series = series_ticker or t.split("-", 1)[0]
            try:
                candles = get(f"series/{series}/markets/{t}/candlesticks", **params).get("candlesticks")
            except requests.HTTPError as e:
                if e.response is None or e.response.status_code != 404:
                    raise
                candles = None
            if not candles:
                candles = get(f"historical/markets/{t}/candlesticks", **params).get("candlesticks") or []
            rows += _candle_rows(t, candles)
        return pd.DataFrame(rows)

    async def stream(self, market_tickers: Sequence[str]) -> AsyncIterator[dict]:
        """Live orderbook_delta messages (requires Kalshi API credentials)."""
        live = import_external("Kalshi.live_datastream")
        async with aclosing(live.stream_orderbook(_tickers(market_tickers))) as feed:
            async for msg in feed:
                yield msg
