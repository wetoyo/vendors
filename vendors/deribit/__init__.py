"""Deribit (crypto options/futures) via the ``external/derbit`` submodule.

Public endpoints only -- no credentials needed.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing

import pandas as pd
import requests

from vendors.core import Vendor, dataset
from vendors.core.submodules import import_external


def _derbit():
    return import_external("derbit")


PUBLIC_URL = "https://www.deribit.com/api/v2/public"


def _public(method: str, params: dict) -> dict:
    """Direct public JSON-RPC GET, for endpoints the submodule doesn't wrap."""
    r = requests.get(f"{PUBLIC_URL}/{method}", params=params, timeout=30)
    r.raise_for_status()
    return r.json()["result"]


class DeribitVendor(Vendor):
    name = "deribit"
    description = "Deribit public REST/WebSocket API (crypto options & futures)"

    @dataset(key=["instrument_name"])
    def instruments(self, currency: str = "BTC", kind: str = "option", expired: bool = False) -> pd.DataFrame:
        """Instrument definitions (strike, expiry, tick size, ...) for a currency/kind."""
        return pd.DataFrame(_derbit().get_instruments(currency=currency, kind=kind, expired=expired))

    @dataset(key=["instrument_name", "creation_timestamp"])
    def book_summary(self, currency: str = "BTC", kind: str = "option") -> pd.DataFrame:
        """Top-of-book/mark/IV/open-interest snapshot for every instrument in one request."""
        df = pd.DataFrame(_derbit().get_book_summary_by_currency(currency=currency, kind=kind))
        if not df.empty:
            df.insert(0, "currency", currency)
        return df

    @dataset(key=["instrument_name", "timestamp"])
    def order_books(
        self,
        instruments: Sequence[str] | str | None = None,
        currency: str = "BTC",
        kind: str = "option",
        limit: int | None = 25,
    ) -> pd.DataFrame:
        """Full order-book snapshots incl. greeks, normalized by derbit.clean_order_book.

        Pass ``instruments`` explicitly, or a currency/kind (first ``limit``
        active instruments; one HTTP request each, so keep it modest).
        """
        d = _derbit()
        if instruments is None:
            names = [i["instrument_name"] for i in d.get_instruments(currency=currency, kind=kind)]
            instruments = names[:limit] if limit else names
        elif isinstance(instruments, str):
            instruments = [s.strip() for s in instruments.split(",") if s.strip()]
        rows = [d.clean_order_book(d.get_order_book(name)) for name in instruments]
        return pd.DataFrame(rows)

    @dataset(key=["trade_id"])
    def trades(
        self, currency: str = "BTC", kind: str = "option", instrument_name: str | None = None, count: int = 100
    ) -> pd.DataFrame:
        """Most recent trades for an instrument, or for a whole currency/kind."""
        d = _derbit()
        if instrument_name:
            res = d.get_last_trades_by_instrument(instrument_name, count=count)
        else:
            res = d.get_last_trades_by_currency(currency, count=count, kind=kind)
        return pd.DataFrame(res.get("trades", []))

    @dataset(key=["currency", "timestamp"])
    def historical_volatility(self, currency: str = "BTC") -> pd.DataFrame:
        """Deribit's hourly realized-volatility series."""
        raw = _derbit().get_historical_volatility(currency)
        df = pd.DataFrame(raw, columns=["timestamp", "volatility"])
        df.insert(0, "currency", currency)
        return df

    @dataset(key=["currency", "resolution", "timestamp"])
    def volatility_index(
        self, currency: str = "BTC", start=None, end=None, resolution: str = "1D"
    ) -> pd.DataFrame:
        """DVOL (30-day implied volatility index) OHLC candles; history starts 2021.

        ``resolution``: "1", "60", "3600", "43200" or "1D". ``start``/``end``
        take anything ``pd.Timestamp`` reads (default: the last 365 days). Pages
        backwards through Deribit's ``continuation`` cursor.
        """
        end_ms = int(pd.Timestamp(end or pd.Timestamp.now(tz="UTC")).timestamp() * 1000)
        start_ms = int(pd.Timestamp(start or pd.Timestamp(end_ms, unit="ms") - pd.Timedelta(days=365)).timestamp() * 1000)
        rows, cursor = [], end_ms
        while cursor and cursor > start_ms:
            res = _public("get_volatility_index_data", {
                "currency": currency, "start_timestamp": start_ms, "end_timestamp": cursor, "resolution": resolution,
            })
            rows += res.get("data", [])
            nxt = res.get("continuation")
            if not nxt or nxt >= cursor:
                break
            cursor = nxt
        df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close"])
        df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
        df.insert(0, "resolution", resolution)
        df.insert(0, "currency", currency)
        return df

    @dataset(key=["index_name", "timestamp"])
    def index_price(self, index_name: str = "btc_usd") -> pd.DataFrame:
        """Current index price (timestamped at fetch time, ms since epoch)."""
        res = _derbit().get_index_price(index_name)
        return pd.DataFrame([{"index_name": index_name, "timestamp": int(time.time() * 1000), **res}])

    async def stream(
        self, instruments: Sequence[str], update_types: Sequence[str] | None = None
    ) -> AsyncIterator[dict]:
        """Live ticker/book/trade messages, e.g. update_types=["ticker.100ms", "book.100ms"]."""
        async with aclosing(_derbit().stream_instrument_updates(list(instruments), list(update_types or []))) as feed:
            async for msg in feed:
                yield msg
