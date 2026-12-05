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
# Generic TSE-listed ETF fetchers (inverse / leverage skills share these)
#
# Per-skill config (static facts, keywords, query tables, notes) stays in
# each script; only the analysis logic is shared here.
# ---------------------------------------------------------------------------

def etf_technical(ticker: str, as_of, *, note: str,
                  history_days: int = 520) -> dict:
    """Technical block shared by the TSE-listed ETF fetchers."""
    from datetime import timedelta as _td
    yf_ticker = display_tse_ticker(ticker)
    end = as_of + _td(days=1)
    start = as_of - _td(days=history_days)
    hist = yf_history_range(resolve_tse_ticker(ticker), start, end)
    if hist.empty or "Close" not in hist.columns:
        return {"error": f"No price data for {ticker}"}
    hist = hist.dropna(subset=["Close"])
    indicators = compute_technicals(hist)
    close = hist["Close"]
    hi_52 = safe(close.tail(252).max())
    lo_52 = safe(close.tail(252).min())
    last = safe(close.iloc[-1])
    return {
        "ticker": yf_ticker,
        "as_of": as_of.isoformat(),
        "last_trading_day": close.index[-1].date().isoformat(),
        "price": make_price_summary(close),
        "indicators": make_indicator_summary(indicators),
        "recent_closes": recent_closes(close),
        "range_52w": {"high": hi_52, "low": lo_52,
                      "off_high_pct": safe((last / hi_52 - 1) * 100) if last and hi_52 else None,
                      "off_low_pct": safe((last / lo_52 - 1) * 100) if last and lo_52 else None},
        "annualized_volatility_pct": annualized_volatility(close),
        "note": note,
    }


def etf_underlying(ticker: str, as_of, *, static_facts: dict,
                   underlying_yf: dict, default_key: str,
                   default_symbols: list) -> dict:
    """Underlying-index trend + 20-day tracking check vs the ETF."""
    from datetime import timedelta as _td
    bare = display_tse_ticker(ticker)
    facts = (static_facts or {}).get(bare, {})
    underlying = facts.get("underlying", default_key)
    leverage = facts.get("leverage")
    u_symbols = underlying_yf.get(underlying) or list(default_symbols)
    end = as_of + _td(days=1)
    start = as_of - _td(days=520)
    u_ticker, u_hist = yf_history_first(u_symbols, start, end)
    e_hist = yf_history_range(resolve_tse_ticker(ticker), start, end)
    out: dict = {
        "ticker": bare,
        "as_of": as_of.isoformat(),
        "underlying": underlying,
        "underlying_yf": u_ticker,
        "leverage": leverage,
    }
    if u_ticker != u_symbols[0]:
        out["underlying_proxy_note"] = (
            f"指数シンボル {u_symbols[0]} が取得できないため {u_ticker} をプロキシに使用（ETF分配・コスト分の誤差あり）")
    if u_hist.empty:
        out["error"] = f"No underlying data for {u_ticker}"
        return out
    u_close = u_hist["Close"].dropna()
    out["underlying_price"] = make_price_summary(u_close)
    if "Volume" in u_hist.columns:
        vol = u_hist["Volume"].dropna()
        if not vol.empty:
            out["underlying_price"]["volume_last"] = safe(vol.iloc[-1])
            out["underlying_price"]["volume_avg_20"] = safe(vol.tail(20).mean())
    out["underlying_indicators"] = make_indicator_summary(compute_technicals(u_hist))
    out["underlying_recent_closes"] = recent_closes(u_close)
    out["underlying_trend"] = {
        "vs_20d_pct": safe((u_close.iloc[-1] / u_close.iloc[-21] - 1) * 100) if len(u_close) > 21 else None,
        "vs_60d_pct": safe((u_close.iloc[-1] / u_close.iloc[-61] - 1) * 100) if len(u_close) > 61 else None,
    }
    # Tracking check: compare ETF 20-day return vs leverage * underlying 20-day return.
    if not e_hist.empty and leverage:
        e_close = e_hist["Close"].dropna()
        common = u_close.index.intersection(e_close.index)
        if len(common) > 21:
            u_ret = u_close.loc[common].iloc[-1] / u_close.loc[common].iloc[-21] - 1
            e_ret = e_close.loc[common].iloc[-1] / e_close.loc[common].iloc[-21] - 1
            out["tracking_20d"] = {
                "underlying_ret_pct": safe(u_ret * 100),
                "etf_ret_pct": safe(e_ret * 100),
                "expected_etf_ret_pct": safe(u_ret * leverage * 100),
                "deviation_pp": safe((e_ret - u_ret * leverage) * 100),
                "note": "乖離が大きい場合は減価・コスト・分配の影響。マイナス方向への乖離蓄積は長期保有の不利を示す。",
            }
    return out


def etf_cost(ticker: str, as_of, *, static_facts: dict,
             decay_notes: dict) -> dict:
    """Structural cost view: expense, leverage decay warning, distributions."""
    from datetime import date as _d
    from datetime import timedelta as _td
    bare = display_tse_ticker(ticker)
    facts = (static_facts or {}).get(bare)
    out: dict = {"ticker": bare, "as_of": as_of.isoformat()}
    if facts:
        out["static_facts"] = {**facts, "note": "信託報酬は税込・JPX公表資料で確認済み（expense_verified参照）"}
    try:
        info = yf.Ticker(resolve_tse_ticker(ticker)).info or {}
    except Exception:
        info = {}
    fallback_expense = (facts or {}).get("expense_ratio")
    if info.get("annualReportExpenseRatio") is not None:
        out["expense_ratio_pct"] = info.get("annualReportExpenseRatio")
        out["expense_ratio_source"] = "yfinance"
    else:
        out["expense_ratio_pct"] = fallback_expense
        out["expense_ratio_source"] = "fallback_static"
    out["aum"] = info.get("totalAssets")
    # 気配は取得時点のスナップショット。過去基準日との比較ではなく目安として扱うこと。
    bid, ask = safe(info.get("bid")), safe(info.get("ask"))
    if bid and ask and ask > 0:
        out["quote"] = {"bid": bid, "ask": ask,
                        "spread_bps": safe((ask - bid) / ask * 10000),
                        "bid_size": info.get("bidSize"), "ask_size": info.get("askSize"),
                        "quote_status": "OK",
                        "note": "取得時点のスナップショットであり、基準日時点の気配ではない"}
    else:
        out["quote"] = {"quote_status": "QUOTE_STALE",
                        "note": "板情報なし — 指値運用前提。寄り付きの気配で確認すること。"}
    e_hist = yf_history_range(resolve_tse_ticker(ticker),
                              as_of - _td(days=10), as_of + _td(days=1))
    price_last = safe(e_hist["Close"].dropna().iloc[-1]) if not e_hist.empty and "Close" in e_hist.columns and not e_hist["Close"].dropna().empty else None
    out["price_last"] = price_last
    # yfinance `info` は取得時点のスナップショットであり、過去基準日の比較には使えない。
    # 基準日が直近(今日から3日以内)の場合のみ同日値として参照し、それ以外は評価外とする。
    if (_d.today() - as_of).days <= 3:
        prev_close = safe(info.get("previousClose"))
        nav = safe(info.get("navPrice"))
        stale = prev_close is not None and price_last is not None and abs(prev_close - price_last) / price_last > 0.02
        out["nav_vs_price"] = {"previousClose": prev_close,
                               "nav": nav,
                               "price_last_history": price_last,
                               "stale": stale,
                               "nav_status": "STALE_OR_MISSING" if (nav is None or stale) else "OK"}
    else:
        out["nav_vs_price"] = {"nav_status": "NOT_APPLICABLE",
                               "note": ("プレミアム/ディスカウントは日次NAV時系列が無料ソースにないため評価外。"
                                        "寄り付きの気配で確認すること。")}
    out["yield_ttm_pct"] = safe((info.get("trailingAnnualDividendYield") or 0) * 100)
    leverage = (facts or {}).get("leverage")
    if leverage in (decay_notes or {}):
        out["decay_warning"] = decay_notes[leverage]
    return out


def etf_news(ticker: str, as_of, *, static_facts: dict, default_key: str,
             news_queries: dict, news_fallbacks: dict, keywords: list,
             coverage_note: str) -> dict:
    """News block: per-underlying queries, ranked selection, keyword hits."""
    bare = display_tse_ticker(ticker)
    facts = (static_facts or {}).get(bare, {})
    key = facts.get("underlying", default_key)
    # Unknown underlying falls back to the default key's queries instead
    # of raising KeyError (the old per-script else-branch behaviour).
    queries = [q.format(bare=bare)
               for q in news_queries.get(key, news_queries[default_key])]
    fallback_queries = news_fallbacks.get(key, [])
    seen: dict = {}
    for q in queries:
        for item in normalize_yfinance_news(fetch_yahoo_news(q, count=10)):
            seen[item.get("link") or item.get("title")] = item
    if not seen:
        for q in fallback_queries:
            for item in normalize_yfinance_news(fetch_yahoo_news(q, count=10)):
                seen[item.get("link") or item.get("title")] = item
    items = rank_news_items(list(seen.values()), bare, keywords)
    kw = matched_news_keywords(items, keywords)
    return {
        "ticker": bare,
        "as_of": as_of.isoformat(),
        "status": "OK" if items else "NO_COVERAGE",
        "news": items,
        "direct_coverage_count": sum(1 for i in items if bare in (i.get("title") or "")),
        "matched_keywords": kw,
        "coverage_note": coverage_note,
    }


def etf_macro_prices(as_of, symbols: list, *, days: int = 120) -> dict:
    """Price snapshot block shared by the ETF macro fetchers."""
    from datetime import timedelta as _td
    end = as_of + _td(days=1)
    start = as_of - _td(days=days)
    out: dict = {"as_of": as_of.isoformat()}
    for name, syms in symbols:
        sym, h = yf_history_first(syms, start, end)
        if h.empty:
            out[name] = {"error": f"No data for {sym}"}
            continue
        c = h["Close"].dropna()
        out[name] = {
            "last": safe(c.iloc[-1]),
            "last_day": c.index[-1].date().isoformat(),
            **price_lookback_pcts(c),
        }
    return out


def etf_main(argv, *, technical, underlying, cost, news, macro) -> int:
    """CLI entry point shared by the TSE-listed ETF fetchers.

    Fetchers take (ticker, as_of); macro takes (as_of) and is adapted
    by each script with a lambda.
    """
    import argparse
    import sys
    from datetime import date as _d
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticker", required=True)
    ap.add_argument("--type", required=True,
                    choices=["technical", "underlying", "cost", "news", "macro"])
    ap.add_argument("--date", required=True)
    args = ap.parse_args(argv)
    as_of = _d.fromisoformat(args.date)
    fetchers = {"technical": technical, "underlying": underlying,
                "cost": cost, "news": news, "macro": macro}
    print(dump_json(fetchers[args.type](args.ticker, as_of)))
    return 0


# ---------------------------------------------------------------------------
# Shared ETF fetcher parts (TSE-listed ETF scripts + bond-etf-analysis)
# ---------------------------------------------------------------------------

def resolve_tse_ticker(ticker: str, extra_map: dict | None = None) -> str:
    """Map a user-supplied ticker to the yfinance symbol.

    Bare numeric tickers gain a `.T` suffix; `TYO:` prefixes are stripped.
    Alphanumeric TSE codes (e.g. 237A) need an explicit entry in extra_map.
    """
    t = (ticker or "").strip().upper()
    if extra_map and t in extra_map:
        return extra_map[t]
    if t.endswith(".T"):
        return t
    if t.startswith("TYO:"):
        t = t[4:]
    if t.isdigit():
        return f"{t}.T"
    return t


def display_tse_ticker(ticker: str) -> str:
    """Bare ticker for reports (strip `.T` / `TYO:`, e.g. 237A.T -> 237A)."""
    t = (ticker or "").strip().upper()
    if t.endswith(".T"):
        t = t[:-2]
    if t.startswith("TYO:"):
        t = t[4:]
    return t


def yf_history_range(ticker: str, start, end) -> "pd.DataFrame":
    """yfinance OHLCV history with a tz-naive index; empty frame on failure."""
    try:
        hist = yf.Ticker(ticker).history(start=start.isoformat(),
                                         end=end.isoformat())
    except Exception:
        return pd.DataFrame()
    if hist.empty:
        return pd.DataFrame()
    hist.index = pd.to_datetime(hist.index).tz_localize(None)
    return hist


def yf_history_first(symbols: list, start, end) -> tuple:
    """First symbol with usable Close history (proxy fallback support)."""
    for sym in symbols:
        hist = yf_history_range(sym, start, end)
        if not hist.empty and "Close" in hist.columns \
                and not hist["Close"].dropna().empty:
            return sym, hist
    return symbols[0], pd.DataFrame()


def annualized_volatility(close: "pd.Series", window: int = 60):
    """Annualized volatility (%) over a rolling window of daily returns."""
    rets = close.pct_change().dropna()
    if len(rets) < 20:
        return None
    return safe(rets.tail(window).std() * math.sqrt(252) * 100)


def price_lookback_pcts(close: "pd.Series") -> dict:
    """20-day / 60-day return (%) vs the latest close (ETF macro blocks)."""
    if close is None or len(close) == 0:
        return {"vs_20d_pct": None, "vs_60d_pct": None}
    last = float(close.iloc[-1])
    out = {}
    for key, n in (("vs_20d_pct", 21), ("vs_60d_pct", 61)):
        out[key] = safe((last / float(close.iloc[-n]) - 1) * 100) \
            if len(close) > n and float(close.iloc[-n]) else None
    return out


def rank_news_items(items: list, bare: str, keywords: list,
                    limit: int = 15) -> list:
    """Rank news so the ETF's own stories and keyword hits come first.

    Score is `(direct, hits)`: title contains the bare ticker, then the
    number of keyword hits. Stable for scoreless items (keeps query order).
    """
    def _relevance(item) -> tuple:
        text = ((item.get("title") or "") + " "
                + (item.get("summary") or "")).lower()
        hits = sum(1 for k in keywords if k.lower() in text)
        direct = 1 if bare in (item.get("title") or "") else 0
        return (direct, hits)

    return sorted(items, key=_relevance, reverse=True)[:limit]


def matched_news_keywords(items: list, keywords: list) -> list:
    """Keywords appearing anywhere in the selected news items."""
    return [k for k in keywords if any(
        k.lower() in ((i.get("title") or "") + (i.get("summary") or ""))
        .lower() for i in items)]


# Regime-detection subset for inverse/leverage ETF macro blocks.
ETF_LIGHT_SERIES = ["DGS2", "DGS10", "T10Y2Y", "T10YIE", "DFII10", "VIXCLS",
                    "BAMLH0A0HYM2", "BAMLC0A0CM",
                    "CPIAUCSL", "CPILFESL", "UNRATE", "PAYEMS"]


def fred_level_series(api_key, series_id: str, realtime_end=None,
                      limit: int = 400) -> list:
    """ALFRED level series as [(date, value)] newest-first (bond `fred` block).

    Dedupe rule matches `_fred_observations`: newest vintage wins per period.
    """
    obs = _fred_observations(series_id, api_key, realtime_end, limit=limit)
    return [(o["date"], o["value"]) for o in obs]


def fred_bp_changes(pairs: list) -> dict:
    """Level + 1m/3m/1y bp changes from a `fred_level_series` result."""
    if not pairs:
        return {}
    latest_date, latest = pairs[0]

    def _lookback(days: int):
        from datetime import datetime as _dt
        try:
            ref = _dt.fromisoformat(latest_date).date() - _timedelta(days=days)
        except Exception:
            return None
        for d, v in pairs:  # newest first
            try:
                if _dt.fromisoformat(d).date() <= ref:
                    return safe((latest - v) * 100)  # pp -> bp
            except Exception:
                continue
        return None

    return {
        "latest": safe(latest),
        "date": latest_date,
        "change_1m_bp": _lookback(30),
        "change_3m_bp": _lookback(91),
        "change_1y_bp": _lookback(365),
    }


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
