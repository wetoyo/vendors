"""Yahoo's v8 chart API called directly, without yfinance.

yfinance is often rate-limited (HTTP 429) from cloud hosts while the plain chart endpoint
still answers, and the endpoint also serves intraday bars (60m for about two years,
shorter intervals for weeks) and dividend events. Only ``requests`` is needed.
"""

from __future__ import annotations

import time

import pandas as pd
import requests

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")


def get_chart(ticker: str, interval: str = "1d", range_: str | None = None,
              start: int | None = None, end: int | None = None, retries: int = 5) -> dict:
    """Raw chart JSON. Give ``range_`` (e.g. "730d", "max") or ``start``/``end`` unix seconds."""
    params: dict = {"interval": interval, "events": "div,splits"}
    if range_:
        params["range"] = range_
    else:
        params["period1"] = int(start if start is not None else 0)
        params["period2"] = int(end if end is not None else 9999999999)
    wait = 2.0
    for attempt in range(retries):
        r = requests.get(URL.format(ticker), params=params, headers={"User-Agent": UA}, timeout=60)
        if (r.status_code == 429 or r.status_code >= 500) and attempt < retries - 1:
            time.sleep(wait)
            wait *= 2
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


def parse_chart(ticker: str, payload: dict, interval: str) -> pd.DataFrame:
    """One row per bar: ticker, time (UTC bar start), OHLCV, adjclose, dividend, interval.

    ``open/high/low/close`` are split-adjusted but not dividend-adjusted; ``adjclose`` (daily
    and longer intervals only) is the total-return close; ``dividend`` is the cash amount on
    its ex-date bar, else 0.
    """
    res = (payload.get("chart") or {}).get("result") or []
    if not res or not res[0].get("timestamp"):
        return pd.DataFrame()
    res = res[0]
    ts = pd.to_datetime(res["timestamp"], unit="s", utc=True)
    q = res["indicators"]["quote"][0]
    df = pd.DataFrame({"ticker": ticker.upper(), "time": ts})
    for k in ("open", "high", "low", "close", "volume"):
        df[k] = pd.to_numeric(pd.Series(q.get(k, [None] * len(ts))), errors="coerce").to_numpy()
    adj = res["indicators"].get("adjclose")
    df["adjclose"] = (pd.to_numeric(pd.Series(adj[0]["adjclose"]), errors="coerce").to_numpy()
                      if adj else df["close"].to_numpy())
    df["dividend"] = 0.0
    for ev in ((res.get("events") or {}).get("dividends") or {}).values():
        when = pd.Timestamp(int(ev["date"]), unit="s", tz="UTC")
        i = ts.searchsorted(when, side="right") - 1  # the bar that contains the ex-date
        if 0 <= i < len(df):
            df.loc[i, "dividend"] += float(ev["amount"])
    df["interval"] = interval
    return df.dropna(subset=["close"]).drop_duplicates(["ticker", "time"], keep="last").reset_index(drop=True)
