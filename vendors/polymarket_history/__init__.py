"""Polymarket closed markets and price history over the public REST APIs. No key needed.

* ``closed_markets``: Gamma's market list (``gamma-api.polymarket.com``), one row
  per resolved market, with the YES/NO CLOB token ids split out and the
  resolved side read from ``outcomePrices``. Gamma's ``/markets`` refuses an
  ``offset`` past about 2,000, so this pages ``/markets/keyset`` with its
  ``after_cursor`` instead (same filters, up to 100 rows a page).
* ``price_history``: the data API's ``/v2/prices-history`` for one CLOB token.
  The CLOB ``/prices-history`` and data-api v1 endpoints that the
  ``polymarket`` vendor's submodule used now answer HTTP 410.

Notes on ``price_history`` (checked against the live API, 2026-12-13):

* Each point is the price sampled at ``timestamp`` (Polymarket's mid or last
  trade, not a touchable quote). Daily points sit at 00:00 UTC and match the
  12-hour points at the same instant, so they are snapshots, not closes of the
  day that follows.
* Old markets keep only coarse history: below 4-hour buckets they often return
  nothing. Use ``bucket_seconds=86400`` (or 43200/21600/14400) for backtests.
* The last point of a query can have ``resolution_seconds == 0``. That is the
  token's price *now* (for a resolved market, 0 or 1), stamped with the
  query's end time, not a bucket: a window ending in May can carry June's
  settlement price. It leaks the outcome, so ``price_history`` drops it unless
  ``include_now=True``.
* ``start``/``end`` windows may span at most 15 days; longer ranges are split
  into 15-day chunks here.

Kept apart from the ``polymarket`` vendor because that one needs the
``prediction_market_scraper`` submodule; this one only needs ``requests``.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from numbers import Real

import pandas as pd
import requests

from vendors.core import Vendor, dataset

GAMMA_URL = "https://gamma-api.polymarket.com"
DATA_URL = "https://data-api.polymarket.com"
MAX_RETRIES = 6
MAX_PER_SEC = 5.0
WINDOW_SECONDS = 15 * 86400  # longest start..end span /v2/prices-history accepts


class _RateLimiter:
    """At most ``per_sec`` requests a second across threads."""

    def __init__(self, per_sec: float):
        self.gap, self.lock, self.next = 1.0 / per_sec, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + self.gap
        time.sleep(max(0.0, t - now))


_limiter = _RateLimiter(MAX_PER_SEC)


def get(url: str, params: dict | None = None):
    """Polite GET: <= 5 requests/s, exponential backoff on 429 and 5xx."""
    for attempt in range(MAX_RETRIES):
        _limiter.wait()
        try:
            r = requests.get(url, params=params, timeout=30)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == MAX_RETRIES - 1:
                raise
            time.sleep(0.5 * 2**attempt)
            continue
        if (r.status_code == 429 or r.status_code >= 500) and attempt < MAX_RETRIES - 1:
            time.sleep(0.5 * 2**attempt)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


def _ts(value) -> int:
    """Unix seconds from an int, an ISO string or a datetime."""
    if isinstance(value, Real):  # includes numpy ints, which pd.Timestamp would read as nanoseconds
        return int(value)
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.timestamp())


def _iso(value) -> str:
    """Gamma's date filters want ISO-8601 with a zone."""
    if isinstance(value, Real):
        return datetime.fromtimestamp(int(value), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_list(x) -> list:
    """Gamma sends ``outcomes``, ``outcomePrices`` and ``clobTokenIds`` as JSON text."""
    if x is None:
        return []
    if isinstance(x, list):
        return x
    try:
        v = json.loads(x)
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def resolved_side(outcome_prices) -> str | None:
    """``"yes"`` if the first outcome paid 1, ``"no"`` if the second did, else None (unresolved/50-50)."""
    p = [_num(v) for v in _json_list(outcome_prices)]
    if len(p) != 2 or None in p:
        return None
    if p[0] == 1.0 and p[1] == 0.0:
        return "yes"
    if p[0] == 0.0 and p[1] == 1.0:
        return "no"
    return None


def market_row(m: dict) -> dict:
    outcomes = _json_list(m.get("outcomes"))
    tokens = _json_list(m.get("clobTokenIds"))
    events = m.get("events") or []
    ev = events[0] if events and isinstance(events[0], dict) else {}
    return {
        "id": str(m.get("id")),
        "condition_id": m.get("conditionId"),
        "question": m.get("question"),
        "slug": m.get("slug"),
        "start_date": m.get("startDate"),
        "end_date": m.get("endDate"),
        "closed_time": m.get("closedTime"),
        "volume_num": _num(m.get("volumeNum")),
        "outcomes": json.dumps(outcomes),
        "outcome_prices": json.dumps(_json_list(m.get("outcomePrices"))),
        "yes_token": str(tokens[0]) if len(tokens) > 0 else None,
        "no_token": str(tokens[1]) if len(tokens) > 1 else None,
        "is_yes_no": [str(o).lower() for o in outcomes] == ["yes", "no"],
        "resolved": resolved_side(m.get("outcomePrices")),
        "event_slug": ev.get("slug"),
        "event_id": str(ev["id"]) if ev.get("id") is not None else None,
        "event_title": ev.get("title"),
        "neg_risk": bool(m.get("negRisk")) if m.get("negRisk") is not None else None,
        "group_item_title": m.get("groupItemTitle"),
        "fees_enabled": m.get("feesEnabled"),
        "uma_resolution_status": m.get("umaResolutionStatus"),
    }


def history_rows(token_id: str, points: list[dict], bucket_seconds: int) -> list[dict]:
    return [{
        "token_id": str(token_id),
        "timestamp": int(p["timestamp"]),
        "time": datetime.fromtimestamp(int(p["timestamp"]), tz=timezone.utc),
        "price": _num(p.get("price")),
        "resolution_seconds": p.get("resolution_seconds"),
        "bucket_seconds": int(bucket_seconds),
    } for p in points]


class PolymarketHistoryVendor(Vendor):
    name = "polymarket_history"
    description = "Polymarket closed markets (Gamma) and token price history (data-api v2), public"

    @dataset(key=["id"])
    def closed_markets(
        self,
        end_date_min=None,
        end_date_max=None,
        volume_num_min: float | None = None,
        order: str | None = None,
        ascending: bool | None = None,
        limit: int = 100,
        max_pages: int = 1000,
    ) -> pd.DataFrame:
        """Closed markets with YES/NO token ids and the resolved side (``yes``/``no``/None).

        ``end_date_min``/``end_date_max``: ISO dates or unix seconds.
        ``order``: a Gamma field such as ``endDate`` or ``volumeNum``.
        ``limit`` is per page (Gamma caps it at 100).
        """
        params: dict = {"closed": "true", "limit": int(min(limit, 100))}
        if end_date_min is not None:
            params["end_date_min"] = _iso(end_date_min)
        if end_date_max is not None:
            params["end_date_max"] = _iso(end_date_max)
        if volume_num_min is not None:
            params["volume_num_min"] = volume_num_min
        if order:
            params["order"] = order
        if ascending is not None:
            params["ascending"] = "true" if str(ascending).lower() in ("1", "true", "yes") else "false"
        rows, cursor = [], None
        for _ in range(int(max_pages)):
            p = dict(params)
            if cursor:
                p["after_cursor"] = cursor
            d = get(f"{GAMMA_URL}/markets/keyset", p)
            rows += [market_row(m) for m in d.get("markets", [])]
            cursor = d.get("next_cursor")
            if not cursor or not d.get("markets"):
                break
        df = pd.DataFrame(rows)
        return df.drop_duplicates("id", keep="last").reset_index(drop=True) if not df.empty else df

    @dataset(key=["token_id", "bucket_seconds", "timestamp"])
    def price_history(
        self,
        token_id: str,
        interval: str | None = "max",
        bucket_seconds: int = 86400,
        start=None,
        end=None,
        limit: int = 1000,
        max_pages: int = 100,
        include_now: bool = False,
    ) -> pd.DataFrame:
        """Price points for one CLOB token (comma list allowed): token_id, timestamp, price.

        Give ``start`` (and optionally ``end``; unix seconds or ISO) instead of
        ``interval`` for a range; it is fetched in 15-day windows.
        ``include_now``: keep the ``resolution_seconds == 0`` point, which is the
        price at query time stamped with the window's end (see module docstring).
        """
        rows: list[dict] = []
        for tok in [t.strip() for t in str(token_id).split(",") if t.strip()]:
            if start is not None:
                s = _ts(start)
                e = _ts(end) if end is not None else int(time.time())
                windows = []
                while s < e:
                    windows.append({"start": s, "end": min(s + WINDOW_SECONDS, e)})
                    s += WINDOW_SECONDS
            else:
                windows = [{"interval": interval or "max"}]
            for w in windows:
                base = {"tokenId": tok, "bucketSeconds": int(bucket_seconds), "limit": int(limit), **w}
                cursor = None
                for _ in range(int(max_pages)):
                    p = dict(base)
                    if cursor:
                        p["cursor"] = cursor
                    d = get(f"{DATA_URL}/v2/prices-history", p)
                    rows += history_rows(tok, d.get("data") or [], bucket_seconds)
                    pg = d.get("pagination") or {}
                    cursor = pg.get("next_cursor")
                    if not pg.get("has_more") or not cursor:
                        break
        df = pd.DataFrame(rows, columns=["token_id", "timestamp", "time", "price",
                                         "resolution_seconds", "bucket_seconds"])
        if not include_now:
            df = df[df["resolution_seconds"] != 0]
        if df.empty:
            return df.reset_index(drop=True)
        # Adjacent 15-day windows share their edge point; keep one.
        return (df.drop_duplicates(["token_id", "timestamp", "resolution_seconds"], keep="last")
                .sort_values(["token_id", "timestamp"]).reset_index(drop=True))
