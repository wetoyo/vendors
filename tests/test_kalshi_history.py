"""Offline tests for kalshi_history: HTTP is monkeypatched; tier fallback and candle flattening are real."""

import pytest
import requests

from vendors.core import get_vendor

pytestmark = pytest.mark.vendor("kalshi_history")

LIVE_CANDLE = {"end_period_ts": 1796832000, "volume_fp": "31.02", "open_interest_fp": "30.02",
               "price": {"close_dollars": "0.5400", "mean_dollars": "0.5029"},
               "yes_ask": {"close_dollars": "0.5400"}, "yes_bid": {"close_dollars": "0.5300"}}
HIST_CANDLE = {"end_period_ts": 1749481200, "volume": "0.00", "open_interest": "12.00",
               "price": {"close": None, "mean": None},
               "yes_ask": {"close": "0.1200"}, "yes_bid": {"close": "0.0600"}}


def _http_error(code):
    resp = requests.Response()
    resp.status_code = code
    return requests.HTTPError(response=resp)


@pytest.fixture
def fake(monkeypatch):
    import vendors.kalshi_history as kh
    seen = []
    pages = {None: {"events": [{"event_ticker": "KXHIGHNY-26DEC11"}], "cursor": "c1"},
             "c1": {"events": [{"event_ticker": "KXHIGHNY-26DEC10"}], "cursor": ""}}

    def fake_get(path, params=None):
        seen.append((path, dict(params or {})))
        if path == "/events":
            return pages[(params or {}).get("cursor")]
        if path == "/markets":
            if params["event_ticker"] == "NEW-1":
                return {"markets": [{"ticker": "NEW-1-A", "result": "yes"}]}
            return {"markets": []}
        if path == "/historical/markets":
            return {"markets": [{"ticker": "OLD-1-A", "result": "no"}]}
        if path.startswith("/series/"):
            if "OLD" in path:
                raise _http_error(404)
            return {"candlesticks": [LIVE_CANDLE]}
        if path.startswith("/historical/markets/"):
            return {"candlesticks": [HIST_CANDLE]}
        raise AssertionError(path)

    monkeypatch.setattr(kh, "get", fake_get)
    return seen


def test_events_follow_cursor(fake):
    df = get_vendor("kalshi_history").fetch("events", series_ticker="KXHIGHNY")
    assert list(df["event_ticker"]) == ["KXHIGHNY-26DEC11", "KXHIGHNY-26DEC10"]
    assert fake[1][1]["cursor"] == "c1"


def test_markets_fall_back_to_historical(fake):
    v = get_vendor("kalshi_history")
    assert v.fetch("markets", event_ticker="NEW-1")["tier"].tolist() == ["live"]
    old = v.fetch("markets", event_ticker="OLD-1")
    assert old["tier"].tolist() == ["historical"] and old["result"].tolist() == ["no"]


def test_candles_live_and_historical_shapes(fake):
    v = get_vendor("kalshi_history")
    live = v.fetch("candlesticks", ticker="NEW-1-A", start="2026-12-09", end="2026-12-11")
    assert live.loc[0, "yes_ask_close"] == 0.54 and live.loc[0, "volume"] == pytest.approx(31.02)
    assert fake[-1][0] == "/series/NEW/markets/NEW-1-A/candlesticks"
    old = v.fetch("candlesticks", ticker="OLD-1-A", start=1749400000, end=1749600000)
    assert old.loc[0, "yes_bid_close"] == 0.06 and old.loc[0, "price_close"] is None
    assert fake[-1][0] == "/historical/markets/OLD-1-A/candlesticks"
    assert fake[-1][1]["start_ts"] == 1749400000


def test_get_retries_429(monkeypatch):
    import vendors.kalshi_history as kh
    codes = iter([429, 200])

    class R:
        def __init__(self, c): self.status_code = c
        def raise_for_status(self): pass
        def json(self): return {"ok": True}

    monkeypatch.setattr(kh.requests, "get", lambda *a, **k: R(next(codes)))
    monkeypatch.setattr(kh.time, "sleep", lambda s: None)
    assert kh.get("/x") == {"ok": True}


def test_series_markets_merges_tiers(monkeypatch):
    import vendors.kalshi_history as kh
    seen = []

    def fake_get(path, params=None):
        seen.append((path, dict(params)))
        if path == "/historical/markets":
            return {"markets": [{"ticker": "S-1", "result": "no"}, {"ticker": "S-2", "result": "yes"}], "cursor": ""}
        if path == "/markets":
            return {"markets": [{"ticker": "S-2", "result": "yes"}, {"ticker": "S-3", "result": "no"}], "cursor": ""}
        raise AssertionError(path)

    monkeypatch.setattr(kh, "get", fake_get)
    df = get_vendor("kalshi_history").fetch("series_markets", series_ticker="S")
    assert df["ticker"].tolist() == ["S-1", "S-2", "S-3"]
    assert df.set_index("ticker").loc["S-2", "tier"] == "live"
    assert seen[1][1]["status"] == "settled" and seen[0][1]["series_ticker"] == "S"


def test_batch_chunks_respect_caps():
    from vendors.kalshi_history import batch_chunks

    tickers = [f"T{i}" for i in range(250)]
    # 61 one-minute periods: 10000 // 61 = 163, capped at 100 tickers per request
    chunks = batch_chunks(tickers, 0, 3600, 1)
    assert [len(c) for c in chunks] == [100, 100, 50]
    # 361 periods: at most 27 tickers per request so 27 * 361 stays under 10000
    chunks = batch_chunks(tickers[:60], 0, 6 * 3600, 1)
    assert max(len(c) for c in chunks) * 361 <= 10_000
    assert sum(len(c) for c in chunks) == 60


def test_batch_candlesticks_flattens_and_chunks(monkeypatch):
    import vendors.kalshi_history as kh

    calls = []

    def fake_get(path, params=None):
        assert path == "/markets/candlesticks"
        calls.append(params)
        return {"markets": [{"market_ticker": t, "candlesticks": [LIVE_CANDLE] if t != "EMPTY" else []}
                            for t in params["market_tickers"].split(",")]}

    monkeypatch.setattr(kh, "get", fake_get)
    tickers = ["EMPTY"] + [f"KXINXU-A-T{i}" for i in range(120)]
    df = get_vendor("kalshi_history").fetch("batch_candlesticks", tickers=tickers,
                                            start=1796832000 - 3600, end=1796832000, period_interval=1)
    assert len(calls) == 2 and calls[0]["period_interval"] == 1
    assert len(df) == 120 and "EMPTY" not in set(df["ticker"])
    row = df.iloc[0]
    assert row["yes_bid_close"] == 0.53 and row["yes_ask_close"] == 0.54 and row["volume"] == 31.02


def test_ts_reads_numpy_ints_as_seconds():
    import numpy as np

    from vendors.kalshi_history import _ts

    assert _ts(np.int64(1765000000)) == _ts(1765000000) == 1765000000
