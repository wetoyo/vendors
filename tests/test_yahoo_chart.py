"""Offline test for yahoo.chart (direct v8 chart API, no yfinance needed)."""

import pandas as pd
import pytest

pytest.importorskip("vendors.yahoo")

from vendors import get_vendor  # noqa: E402

PAYLOAD = {"chart": {"result": [{
    "meta": {"symbol": "SPY"},
    "timestamp": [1700000000, 1700086400, 1700172800],
    "indicators": {"quote": [{"open": [1.0, 2.0, 3.0], "high": [1.5, 2.5, 3.5], "low": [0.5, 1.5, 2.5],
                              "close": [1.2, None, 3.2], "volume": [10, 20, 30]}],
                   "adjclose": [{"adjclose": [1.1, None, 3.1]}]},
    "events": {"dividends": {"1700090000": {"amount": 0.5, "date": 1700090000}}},
}]}}


def test_yahoo_chart_parses_bars_and_dividends(tmp_path, monkeypatch):
    from vendors.yahoo import chart

    calls = []

    def fake_get(ticker, interval, range_, start, end):
        calls.append((ticker, interval, range_))
        return PAYLOAD

    monkeypatch.setattr(chart, "get_chart", fake_get)
    v = get_vendor("yahoo", data_dir=tmp_path)
    df = v.fetch("chart", tickers="spy,^tnx", interval="60m", range="730d")
    assert calls == [("SPY", "60m", "730d"), ("^TNX", "60m", "730d")]
    spy = df[df.ticker == "SPY"].reset_index(drop=True)
    assert len(spy) == 2  # the bar with no close is dropped
    assert spy.close.tolist() == [1.2, 3.2]
    assert spy.adjclose.tolist() == [1.1, 3.1]
    # The dividend lands on the bar containing its ex-date (the dropped middle bar), so none here...
    assert spy.dividend.sum() == 0.0
    assert (spy.interval == "60m").all()
    assert spy.time.iloc[0] == pd.Timestamp(1700000000, unit="s", tz="UTC")


def test_parse_chart_assigns_dividend_to_its_bar():
    from vendors.yahoo.chart import parse_chart

    p = {"chart": {"result": [{**PAYLOAD["chart"]["result"][0],
                               "indicators": {"quote": [{"open": [1, 2, 3], "high": [1, 2, 3], "low": [1, 2, 3],
                                                         "close": [1.0, 2.0, 3.0], "volume": [1, 1, 1]}]}}]}}
    df = parse_chart("spy", p, "1d")
    assert df.dividend.tolist() == [0.0, 0.5, 0.0]
    assert df.adjclose.tolist() == [1.0, 2.0, 3.0]  # no adjclose block -> close


def test_parse_chart_empty():
    from vendors.yahoo.chart import parse_chart

    assert parse_chart("x", {"chart": {"result": None}}, "1d").empty
