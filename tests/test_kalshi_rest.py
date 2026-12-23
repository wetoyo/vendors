"""Offline tests for the Kalshi vendor's REST datasets (settled_markets, candlesticks).

requests.get is monkeypatched; nothing touches the network.
"""

import pytest
import requests

pytestmark = pytest.mark.vendor("kalshi")


class Resp:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def json(self):
        return self.payload


def _candle(ts, bid, ask):
    return {
        "end_period_ts": ts,
        "open_interest": "10.00",
        "volume": "3.00",
        "price": {"close": None, "open": None},
        "yes_bid": {"close": bid, "open": bid},
        "yes_ask": {"close": ask, "open": ask},
    }


@pytest.fixture
def kalshi(tmp_path, monkeypatch):
    import vendors.kalshi as k

    calls = []

    def fake_get(url, params=None, timeout=None):
        path = url.split("/trade-api/v2/", 1)[1]
        calls.append((path, dict(params or {})))
        if path == "markets":
            if params.get("cursor") is None:
                return Resp({"markets": [{"ticker": "KXCPI-26NOV-T0.2", "result": "yes", "price_ranges": []}],
                             "cursor": "c1"})
            return Resp({"markets": [{"ticker": "KXCPI-26NOV-T0.3", "result": "no"}], "cursor": ""})
        if path == "historical/markets":
            return Resp({"markets": [{"ticker": "KXCPI-26NOV-T0.2", "result": "stale"},
                                     {"ticker": "CPI-22JAN-T0.5", "result": "no"}], "cursor": None})
        if path == "series/KXCPI/markets/KXCPI-26NOV-T0.2/candlesticks":
            return Resp({"candlesticks": [_candle(100, "0.4000", "0.4300")]})
        if path == "series/CPI/markets/CPI-22JAN-T0.5/candlesticks":
            return Resp({"error": "not found"}, status=404)
        if path == "historical/markets/CPI-22JAN-T0.5/candlesticks":
            return Resp({"candlesticks": [_candle(200, "0.1000", "0.1200"), _candle(260, "0.1100", "0.1300")]})
        raise AssertionError(path)

    monkeypatch.setattr(k.requests, "get", fake_get)
    monkeypatch.setattr(k.time, "sleep", lambda s: None)
    return k.KalshiVendor(data_dir=tmp_path), calls


def test_settled_markets_merges_live_and_historical(kalshi):
    v, calls = kalshi
    df = v.collect("settled_markets", series_ticker="KXCPI")
    assert sorted(df.ticker) == ["CPI-22JAN-T0.5", "KXCPI-26NOV-T0.2", "KXCPI-26NOV-T0.3"]
    # the live copy wins over the archived duplicate
    assert df.set_index("ticker").loc["KXCPI-26NOV-T0.2", "result"] == "yes"
    assert "price_ranges" not in df.columns
    assert calls[0] == ("markets", {"series_ticker": "KXCPI", "status": "settled", "limit": 1000})
    assert calls[1][1]["cursor"] == "c1"


def test_candlesticks_falls_back_to_historical_and_flattens(kalshi):
    v, calls = kalshi
    df = v.collect("candlesticks", tickers="KXCPI-26NOV-T0.2, CPI-22JAN-T0.5", start_ts=0, end_ts=999,
                   period_interval=60)
    assert df.ticker.tolist() == ["KXCPI-26NOV-T0.2", "CPI-22JAN-T0.5", "CPI-22JAN-T0.5"]
    assert df.yes_bid_close.tolist() == [0.40, 0.10, 0.11]
    assert df.yes_ask_close.tolist() == [0.43, 0.12, 0.13]
    assert df.volume.iloc[0] == 3.0 and df.open_interest.iloc[0] == 10.0
    assert df.price_close.isna().all()
    assert [c[0] for c in calls] == [
        "series/KXCPI/markets/KXCPI-26NOV-T0.2/candlesticks",
        "series/CPI/markets/CPI-22JAN-T0.5/candlesticks",
        "historical/markets/CPI-22JAN-T0.5/candlesticks",
    ]
    assert calls[0][1] == {"start_ts": 0, "end_ts": 999, "period_interval": 60}
    # re-collecting upserts on (ticker, end_period_ts) instead of duplicating
    v.collect("candlesticks", tickers="CPI-22JAN-T0.5", start_ts=0, end_ts=999)
    assert len(v.load("candlesticks")) == 3


def test_get_retries_429(monkeypatch):
    import vendors.kalshi as k

    replies = [Resp({}, status=429), Resp({"ok": 1})]
    monkeypatch.setattr(k.requests, "get", lambda url, params=None, timeout=None: replies.pop(0))
    monkeypatch.setattr(k.time, "sleep", lambda s: None)
    assert k.get("series") == {"ok": 1}
