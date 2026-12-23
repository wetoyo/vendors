"""Offline test for deribit.volatility_index (DVOL): paging and normalization, no network."""

import pytest

from vendors.core import get_vendor

# Needs only the vendors/deribit package, not the derbit submodule, so no vendor("deribit") mark.
pytest.importorskip("vendors.deribit")


def test_volatility_index_pages_back(monkeypatch):
    import vendors.deribit as d
    calls = []
    pages = [
        {"data": [[3000, 1, 2, 0.5, 1.5], [4000, 1.5, 2, 1, 1.8]], "continuation": 2500},
        {"data": [[1000, 1, 1, 1, 1], [2000, 1, 1, 1, 1.2], [3000, 1, 2, 0.5, 1.5]], "continuation": None},
    ]

    def fake_public(method, params):
        calls.append((method, params))
        return pages[len(calls) - 1]

    monkeypatch.setattr(d, "_public", fake_public)
    df = get_vendor("deribit").fetch("volatility_index", currency="ETH", start=0, end=pd_ts(5000))
    assert calls[0][0] == "get_volatility_index_data" and calls[1][1]["end_timestamp"] == 2500
    assert df["timestamp"].tolist() == [1000, 2000, 3000, 4000]
    assert set(df["currency"]) == {"ETH"} and df["close"].iloc[-1] == pytest.approx(1.8)


def pd_ts(ms):
    import pandas as pd
    return pd.Timestamp(ms, unit="ms", tz="UTC")
