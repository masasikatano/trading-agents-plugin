#!/usr/bin/env python3
"""Shared utilities for market-data fetch scripts."""
import json
import math
from datetime import date as _date
from datetime import timedelta as _timedelta

import pandas as pd
import requests
import yfinance as yf


def safe(val):
    """Convert a scalar to a rounded float, treating NaN/Inf as None."""
    try:
        f = float(val)
        return None if math.isnan(f) or math.isinf(f) else round(f, 2)
    except (TypeError, ValueError):
        return None


def compute_technicals(df):
    """Compute technical indicator series from an OHLCV DataFrame.

    `df` must have columns: Close, High, Low, Volume.
    Returns a dict of pandas Series.
    """
    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    ema10 = close.ewm(span=10).mean()
    sma50 = close.rolling(50).mean()
    sma200 = close.rolling(200).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))
    rsi = rsi.fillna(100)

    ema12 = close.ewm(span=12).mean()
    ema26 = close.ewm(span=26).mean()
    macd = ema12 - ema26
    signal = macd.ewm(span=9).mean()

    sma20 = close.rolling(20).mean()
    std20 = close.rolling(20).std()
    boll_upper = sma20 + 2 * std20
    boll_lower = sma20 - 2 * std20

    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low - close.shift()).abs(),
    ], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()

    return {
        "ema10": ema10,
        "sma50": sma50,
        "sma200": sma200,
        "rsi14": rsi,
        "macd": macd,
        "macd_signal": signal,
        "sma20": sma20,
        "std20": std20,
        "boll_upper": boll_upper,
        "boll_lower": boll_lower,
        "atr14": atr,
        "52w_high": close.rolling(252).max(),
        "52w_low": close.rolling(252).min(),
    }


def make_price_summary(close):
    """Return the price block used by both US and JP technical fetchers."""
    prev_close = float(close.iloc[-2]) if len(close) >= 2 else None
    return {
        "current": safe(close.iloc[-1]),
        "prev_close": safe(prev_close) if prev_close is not None else None,
        "change_pct": safe((float(close.iloc[-1]) / prev_close - 1) * 100)
        if prev_close is not None and prev_close != 0
        else None,
        "52w_high": safe(close.rolling(252).max().iloc[-1]),
        "52w_low": safe(close.rolling(252).min().iloc[-1]),
    }


def make_indicator_summary(indicators):
    """Return the indicators block from a compute_technicals() result."""
    return {
        "ema10": safe(indicators["ema10"].iloc[-1]),
        "sma50": safe(indicators["sma50"].iloc[-1]),
        "sma200": safe(indicators["sma200"].iloc[-1]),
        "rsi14": safe(indicators["rsi14"].iloc[-1]),
        "macd": safe(indicators["macd"].iloc[-1]),
        "macd_signal": safe(indicators["macd_signal"].iloc[-1]),
        "macd_hist": safe(indicators["macd"].iloc[-1] - indicators["macd_signal"].iloc[-1]),
        "boll_upper": safe(indicators["boll_upper"].iloc[-1]),
        "boll_mid": safe(indicators["sma20"].iloc[-1]),
        "boll_lower": safe(indicators["boll_lower"].iloc[-1]),
        "atr14": safe(indicators["atr14"].iloc[-1]),
    }


def recent_closes(close, n=10):
    """Return the last n closes as {YYYY-MM-DD: price}."""
    return {
        row.date().isoformat(): safe(val)
        for row, val in close.tail(n).items()
    }


def fetch_yahoo_news(query: str, count: int = 15) -> list:
    """Fetch Yahoo Finance news, falling back to the legacy search endpoint.

    yfinance's Ticker.news uses Yahoo's /xhr/ncp endpoint, which currently
    returns 404 (empty news). The legacy /v1/finance/search endpoint still
    works and is reachable via yf.Search. For tickers Yahoo's search does not
    index by symbol (e.g. Tokyo ".T" tickers), fall back to the company name.
    """
    try:
        news = yf.Ticker(query).news
        if news:
            return news
    except Exception:
        pass
    try:
        news = yf.Search(query, news_count=count).news or []
        if news:
            return news
    except Exception:
        pass
    try:
        info = yf.Ticker(query).info or {}
        name = info.get("shortName") or info.get("longName")
        if name:
            return yf.Search(name, news_count=count).news or []
    except Exception:
        pass
    return []


def normalize_yfinance_news(news):
    """Normalize yfinance news items to a common schema."""
    items = []
    for n in (news or [])[:15]:
        items.append({
            "title": n.get("content", {}).get("title") or n.get("title", ""),
            "summary": n.get("content", {}).get("summary") or n.get("summary", ""),
            "publisher": n.get("content", {}).get("provider", {}).get("displayName") or n.get("publisher", ""),
        })
    return items


def statement_to_dict(df):
    """Convert a yfinance quarterly statement DataFrame to a compact dict."""
    if df is None or df.empty:
        return {}
    out = {}
    for col in df.columns[:2]:
        label = col.date().isoformat() if hasattr(col, "date") else str(col)
        out[label] = {
            str(idx): (safe(v) if isinstance(v, float) else v)
            for idx, v in df[col].items()
            if v is not None and not (isinstance(v, float) and math.isnan(v))
        }
    return out


def dump_json(obj, indent=2):
    return json.dumps(obj, indent=indent, default=str)


# ---------------------------------------------------------------------------
# FRED macro indicators (shared by bond / US / inverse / JP skills)
#
# Every figure carries its reference period and the date it became known
# (known_as_of, from ALFRED realtime_start) so prompts can cite both and
# refuse to cite figures that lack either. realtime_end is capped at the
# analysis date (--date) to prevent look-ahead: only values published on
# or before that date are returned.

FRED_OBS_URL = "https://api.stlouisfed.org/fred/series/observations"
FRED_RELEASE_DATES_URL = "https://api.stlouisfed.org/fred/release/dates"

# kind: "index" (level series: MoM/QoQ + YoY in %), "pct" (percent series:
# MoM + YoY in pp), "rate" (rate/spread series: bp changes vs 1m/3m/1y).
US_MACRO_SERIES = {
    # Growth
    "GDPC1": {"label": "Real GDP", "kind": "index", "freq": "quarterly",
              "revisions": True},
    # Labor
    "PAYEMS": {"label": "Nonfarm payrolls", "kind": "index", "freq": "monthly",
               "revisions": True},
    "UNRATE": {"label": "Unemployment rate", "kind": "pct", "freq": "monthly"},
    "CES0500000003": {"label": "Avg hourly earnings", "kind": "index",
                     "freq": "monthly"},
    # Inflation
    "CPIAUCSL": {"label": "CPI", "kind": "index", "freq": "monthly"},
    "CPILFESL": {"label": "Core CPI", "kind": "index", "freq": "monthly"},
    "PCEPI": {"label": "PCE", "kind": "index", "freq": "monthly"},
    "PCEPILFE": {"label": "Core PCE", "kind": "index", "freq": "monthly"},
    # Policy
    "DFEDTARU": {"label": "Fed target range upper", "kind": "rate",
                 "freq": "daily"},
    "DFEDTARL": {"label": "Fed target range lower", "kind": "rate",
                 "freq": "daily"},
    "DFF": {"label": "Effective fed funds rate", "kind": "rate",
            "freq": "daily"},
    "SOFR": {"label": "SOFR", "kind": "rate", "freq": "daily"},
    # Curve
    "DGS2": {"label": "2Y Treasury", "kind": "rate", "freq": "daily"},
    "DGS10": {"label": "10Y Treasury", "kind": "rate", "freq": "daily"},
    "DGS30": {"label": "30Y Treasury", "kind": "rate", "freq": "daily"},
    "T10Y2Y": {"label": "2s10s spread (T10Y2Y)", "kind": "rate",
               "freq": "daily"},
    "DFII10": {"label": "10Y TIPS (real yield)", "kind": "rate",
               "freq": "daily"},
    "T10YIE": {"label": "10Y breakeven inflation", "kind": "rate",
               "freq": "daily"},
    # Credit
    "BAMLH0A0HYM2": {"label": "HY OAS", "kind": "rate", "freq": "daily"},
    "BAMLC0A0CM": {"label": "IG OAS", "kind": "rate", "freq": "daily"},
    # Volatility
    "VIXCLS": {"label": "VIX", "kind": "index", "freq": "daily"},
}

# Release calendar: FRED release_id per next_releases key. FOMC has no FRED
# release and is always left to a Gap: declaration in the prompt.
RELEASE_IDS = {"cpi": 10, "payrolls": 50, "pce": 54, "gdp": 53}

# Japanese real-economy series usable via FRED (probed 2026-12-05).
# JPNCPIALLMINMEI is discontinued (values missing since 2024-01 vintage)
# and intentionally absent here — do not re-add it without re-probing.
JP_MACRO_SERIES = {
    "JPNRGDPEXP": {"label": "Japan real GDP", "kind": "index",
                   "freq": "quarterly"},
    "LRUNTTTTJPM156S": {"label": "Japan unemployment rate", "kind": "pct",
                        "freq": "monthly"},
}


def _fred_observations(series_id, api_key, realtime_end=None, limit=1500):
    """Return raw ALFRED observations (newest first) for one series.

    realtime_start is always sent alongside realtime_end: omitting it
    makes FRED span vintages back to 1776, which exceeds the API's
    vintage-date cap and fails with HTTP 400.
    """
    params = {
        "series_id": series_id,
        "api_key": api_key,
        "file_type": "json",
        "sort_order": "desc",
        "limit": limit,
    }
    if realtime_end:
        params["realtime_end"] = realtime_end
        try:
            params["realtime_start"] = (
                _date.fromisoformat(realtime_end) - _timedelta(days=800)
            ).isoformat()
        except Exception:
            pass
    try:
        resp = requests.get(FRED_OBS_URL, params=params, timeout=30)
        resp.raise_for_status()
        obs = resp.json().get("observations", [])
    except Exception:
        return []
    # ALFRED returns one row per (period, vintage): the same period appears
    # multiple times and same-date rows are NOT ordered by vintage, so keep
    # the row with the newest realtime_start per period.
    best = {}
    for o in obs:
        v = o.get("value")
        if v in (".", "", None) or not o.get("date"):
            continue
        try:
            val = float(v)
        except (TypeError, ValueError):
            continue
        rs = (o.get("realtime_start") or "")[:10] or ""
        prev = best.get(o["date"])
        if prev is None or rs > prev[1]:
            best[o["date"]] = (val, rs)
    out = [{"date": d, "value": val, "known_as_of": rs or None}
           for d, (val, rs) in best.items()]
    out.sort(key=lambda r: r["date"], reverse=True)
    return out


def _obs_on_or_before(obs, ref_date, days):
    """Find the first observation dated on/before ref_date minus days."""
    from datetime import datetime as _dt
    try:
        ref = _dt.fromisoformat(ref_date).date() - _timedelta(days=days)
    except Exception:
        return None
    for o in obs:  # newest first
        try:
            if _dt.fromisoformat(o["date"]).date() <= ref:
                return o
        except Exception:
            continue
    return None


def _describe_series(series_id, cfg, api_key, realtime_end):
    """Build one indicator entry with period + known_as_of + changes."""
    obs = _fred_observations(series_id, api_key, realtime_end)
    if not obs:
        return {"label": cfg["label"], "available": False}
    latest = obs[0]
    entry = {
        "label": cfg["label"],
        "available": True,
        "latest": round(latest["value"], 3),
        "period": latest["date"],
        "known_as_of": latest["known_as_of"],
    }
    kind = cfg["kind"]
    if kind == "index" and len(obs) >= 2:
        prev = obs[1]
        if prev["value"]:
            entry["prev"] = round(prev["value"], 3)
            entry["change_prev_pct"] = round(
                (latest["value"] / prev["value"] - 1) * 100, 2)
            if series_id == "PAYEMS":
                # Practitioners read payrolls as thousands of jobs gained/lost.
                entry["change_prev_level"] = round(
                    latest["value"] - prev["value"], 1)
            if cfg.get("freq") == "quarterly":
                entry["change_qoq_ann_pct"] = round(
                    ((latest["value"] / prev["value"]) ** 4 - 1) * 100, 2)
        yoy = _obs_on_or_before(obs, latest["date"], 365)
        if yoy and yoy["value"]:
            entry["yoy_pct"] = round(
                (latest["value"] / yoy["value"] - 1) * 100, 2)
            entry["yoy_period"] = yoy["date"]
    elif kind == "pct":
        prev = obs[1] if len(obs) >= 2 else None
        if prev:
            entry["change_prev_pp"] = round(latest["value"] - prev["value"], 2)
        yoy = _obs_on_or_before(obs, latest["date"], 365)
        if yoy:
            entry["change_yoy_pp"] = round(latest["value"] - yoy["value"], 2)
            entry["yoy_period"] = yoy["date"]
    elif kind == "rate":
        for key, days in (("change_1m_bp", 30), ("change_3m_bp", 91),
                          ("change_1y_bp", 365)):
            ref = _obs_on_or_before(obs, latest["date"], days)
            if ref is not None and ref.get("value") is not None:
                entry[key] = round((latest["value"] - ref["value"]) * 100, 1)
            else:
                entry[key] = None
    if cfg.get("revisions"):
        rev = _revision_vs_prior_vintage(
            series_id, latest, api_key, realtime_end)
        if rev is not None:
            entry["prior_release"] = rev["prior_release"]
            entry["revision"] = rev["revision"]
    return entry


def _revision_vs_prior_vintage(series_id, latest, api_key, realtime_end):
    """Compare the latest period's value against the previously published
    vintage (ALFRED), so payroll/GDP revisions are visible."""
    known = latest.get("known_as_of")
    if not known:
        return None
    try:
        prior_end = (_date.fromisoformat(known) - _timedelta(days=1)
                     ).isoformat()
    except Exception:
        return None
    if realtime_end and prior_end > realtime_end:
        return None
    for o in _fred_observations(series_id, api_key, prior_end):
        if o["date"] == latest["date"]:
            return {
                "prior_release": round(o["value"], 3),
                "revision": round(latest["value"] - o["value"], 3),
            }
    return None


def fetch_fred_macro(api_key, realtime_end=None, series_ids=None,
                     series_defs=None):
    """Fetch the shared US macro block via FRED/ALFRED.

    realtime_end caps the vintage (pass the analysis --date). Returns a
    dict with "series", "fred_available", "fred_warning" and a "spread_2s10s"
    note recording whether T10Y2Y or DGS10-DGS2 was used.
    """
    defs = series_defs if series_defs is not None else US_MACRO_SERIES
    empty = {
        "series": {},
        "fred_available": False,
        "fred_warning": "FRED_API_KEY missing or FRED request failed; "
                        "US macro indicators skipped.",
        "spread_2s10s": None,
    }
    if not (api_key or "").strip():
        return empty
    ids = list(series_ids) if series_ids else list(defs)
    series = {}
    for sid in ids:
        cfg = defs.get(sid)
        if not cfg:
            continue
        try:
            series[sid] = _describe_series(sid, cfg, api_key, realtime_end)
        except Exception:
            series[sid] = {"label": cfg["label"], "available": False}
    if not any(s.get("available") for s in series.values()):
        return empty
    spread = None
    t10y2y = series.get("T10Y2Y") or {}
    if t10y2y.get("available"):
        spread = {"method": "T10Y2Y", "value_bp": round(
            (t10y2y.get("latest") or 0) * 100, 1),
            "period": t10y2y.get("period"),
            "known_as_of": t10y2y.get("known_as_of")}
    else:
        d2 = series.get("DGS2") or {}
        d10 = series.get("DGS10") or {}
        if d2.get("available") and d10.get("available"):
            spread = {"method": "DGS10 minus DGS2",
                      "value_bp": round(
                          (d10["latest"] - d2["latest"]) * 100, 1),
                      "period": d10.get("period"),
                      "known_as_of": d10.get("known_as_of")}
    return {
        "series": series,
        "fred_available": True,
        "fred_warning": None,
        "spread_2s10s": spread,
    }


def fetch_next_releases(api_key, as_of=None, horizon_days=120):
    """Return the next release date per key for CPI/payrolls/PCE/GDP.

    Uses fred/release/dates with a future realtime window. Keys with no
    upcoming date posted are omitted (the prompt declares them as Gap:).
    FOMC has no FRED release and is never included here.
    """
    out = {}
    if not (api_key or "").strip():
        return out
    try:
        start = as_of or _date.today().isoformat()
        end = (_date.fromisoformat(start) + _timedelta(days=horizon_days)
               ).isoformat()
    except Exception:
        return out
    for key, rid in RELEASE_IDS.items():
        try:
            resp = requests.get(
                FRED_RELEASE_DATES_URL,
                params={"api_key": api_key, "file_type": "json",
                        "release_id": rid, "limit": 5, "sort_order": "asc",
                        "realtime_start": start, "realtime_end": end,
                        "include_release_dates_with_no_data": "true"},
                timeout=30)
            resp.raise_for_status()
            dates = resp.json().get("release_dates", [])
            if dates and dates[0].get("date"):
                out[key] = dates[0]["date"]
        except Exception:
            continue
    return out
