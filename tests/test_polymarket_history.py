"""Offline tests for polymarket_history: HTTP is monkeypatched; paging, parsing and windowing are real."""

import json

import pandas as pd
import pytest

from vendors.core import get_vendor

pytestmark = pytest.mark.vendor("polymarket_history")

YES_TOK, NO_TOK = "1111", "2222"


def _market(mid, prices, outcomes=("Yes", "No"), event_slug="ev-1"):
    return {"id": mid, "conditionId": f"0x{mid}", "question": f"Will {mid} happen by June 30?",
            "slug": f"m-{mid}", "endDate": "2025-06-30T12:00:00Z", "closedTime": "2025-07-01 03:00:00+00",
            "volumeNum": 123456.5, "outcomes": json.dumps(list(outcomes)),
            "outcomePrices": json.dumps(prices), "clobTokenIds": json.dumps([YES_TOK + mid, NO_TOK + mid]),
            "negRisk": True, "events": [{"id": 9, "slug": event_slug, "title": "Event"}]}


@pytest.fixture
def fake(monkeypatch):
    import vendors.polymarket_history as ph
    seen = []
    pages = {None: {"markets": [_market("1", ["1", "0"]), _market("2", ["0", "1"])], "next_cursor": "c1"},
             "c1": {"markets": [_market("3", ["0.5", "0.5"], event_slug=None),
                                _market("4", ["1", "0"], outcomes=("Celtics", "Knicks"))], "next_cursor": None}}

    def fake_get(url, params=None):
        params = dict(params or {})
        seen.append((url, params))
        if url.endswith("/markets/keyset"):
            return pages[params.get("after_cursor")]
        if url.endswith("/v2/prices-history"):
            if "interval" in params:
                if params.get("cursor") is None:
                    return {"data": [{"timestamp": 100, "price": 0.2, "resolution_seconds": 86400}],
                            "pagination": {"has_more": True, "next_cursor": "p2"}}
                return {"data": [{"timestamp": 86500, "price": 0.25, "resolution_seconds": 86400},
                                 {"timestamp": 99999, "price": 1.0, "resolution_seconds": 0}],
                        "pagination": {"has_more": False, "next_cursor": None}}
            s, e = params["start"], params["end"]
            return {"data": [{"timestamp": s, "price": 0.3, "resolution_seconds": 86400},
                             {"timestamp": e, "price": 0.0, "resolution_seconds": 0}],
                    "pagination": {"has_more": False}}
        raise AssertionError(url)

    monkeypatch.setattr(ph, "get", fake_get)
    return seen


def test_closed_markets_pages_keyset_and_parses(fake):
    df = get_vendor("polymarket_history").fetch(
        "closed_markets", end_date_min="2024-01-01", end_date_max=1735689600, volume_num_min=50000,
        order="endDate", ascending=True)
    assert df["id"].tolist() == ["1", "2", "3", "4"]
    assert df["resolved"].tolist()[:2] == ["yes", "no"] and pd.isna(df["resolved"][2])
    assert df["resolved"][3] == "yes"
    r = df.set_index("id")
    assert r.loc["1", "yes_token"] == "11111" and r.loc["1", "no_token"] == "22221"
    assert r.loc["1", "event_slug"] == "ev-1" and pd.isna(r.loc["3", "event_slug"])
    assert bool(r.loc["1", "is_yes_no"]) and not bool(r.loc["4", "is_yes_no"])
    assert r.loc["2", "volume_num"] == 123456.5 and r.loc["2", "condition_id"] == "0x2"
    first = fake[0][1]
    assert first["closed"] == "true" and first["end_date_min"] == "2024-01-01T00:00:00Z"
    assert first["end_date_max"] == "2025-01-01T00:00:00Z" and first["ascending"] == "true"
    assert first["volume_num_min"] == 50000 and first["order"] == "endDate" and first["limit"] == 100
    assert fake[1][1]["after_cursor"] == "c1"


def test_price_history_follows_cursor_and_drops_now_point(fake):
    v = get_vendor("polymarket_history")
    df = v.fetch("price_history", token_id="tok", bucket_seconds=86400)
    assert df["timestamp"].tolist() == [100, 86500] and df["price"].tolist() == [0.2, 0.25]
    assert set(df.columns) >= {"token_id", "timestamp", "price", "time"}
    assert fake[0][1]["interval"] == "max" and fake[0][1]["bucketSeconds"] == 86400
    assert fake[1][1]["cursor"] == "p2"
    now = v.fetch("price_history", token_id="tok", include_now=True)
    assert now["timestamp"].tolist() == [100, 86500, 99999]


def test_price_history_start_end_is_split_into_15_day_windows(fake):
    day = 86400
    df = get_vendor("polymarket_history").fetch("price_history", token_id="a,b", start=0, end=40 * day)
    calls = [p for u, p in fake]
    assert [(c["start"], c["end"]) for c in calls[:3]] == [(0, 15 * day), (15 * day, 30 * day), (30 * day, 40 * day)]
    assert all("interval" not in c for c in calls) and len(calls) == 6
    assert sorted(df["token_id"].unique()) == ["a", "b"]
    assert (df["resolution_seconds"] != 0).all()
    assert df[df["token_id"] == "a"]["timestamp"].tolist() == [0, 15 * day, 30 * day]


def test_get_retries_429_and_5xx(monkeypatch):
    import vendors.polymarket_history as ph
    codes = iter([429, 503, 200])
    sleeps = []

    class R:
        def __init__(self, c): self.status_code = c
        def raise_for_status(self): pass
        def json(self): return {"ok": True}

    monkeypatch.setattr(ph.requests, "get", lambda *a, **k: R(next(codes)))
    monkeypatch.setattr(ph.time, "sleep", lambda s: sleeps.append(s))
    assert ph.get("https://x/y") == {"ok": True}
    assert [s for s in sleeps if s >= 0.5] == [0.5, 1.0]


def test_resolved_side():
    from vendors.polymarket_history import resolved_side
    assert resolved_side('["1", "0"]') == "yes"
    assert resolved_side(["0", "1"]) == "no"
    assert resolved_side('["0.5", "0.5"]') is None
    assert resolved_side(None) is None and resolved_side("garbage") is None


def test_ts_reads_numpy_ints_as_seconds():
    import numpy as np

    from vendors.polymarket_history import _ts

    assert _ts(np.int64(1765000000)) == _ts(1765000000) == 1765000000
