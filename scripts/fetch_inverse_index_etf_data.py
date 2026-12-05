#!/usr/bin/env python3
"""
Japan index-inverse ETF data fetcher for inverse-index-etf-jp.

Covers TSE-listed inverse / double-inverse index ETFs:
  1360  日経平均ベア２倍上場投信 (N225 -2x)
  1356  ＴＯＰＩＸベア２倍上場投信 (TOPIX -2x)
  1366  iFreeETF 日経平均ダブルインバース・インデックス (N225 -2x)
  1456  iFreeETF 日経平均インバース・インデックス (N225 -1x)

Usage:
  python scripts/fetch_inverse_index_etf_data.py --ticker 1360 --type technical --date 2026-11-22
  python scripts/fetch_inverse_index_etf_data.py --ticker 1360 --type underlying --date 2026-11-22
  python scripts/fetch_inverse_index_etf_data.py --ticker 1360 --type cost --date 2026-11-22
  python scripts/fetch_inverse_index_etf_data.py --ticker 1360 --type news --date 2026-11-22
  python scripts/fetch_inverse_index_etf_data.py --ticker 1360 --type macro --date 2026-11-22

No API key required (yfinance only).
"""
import os
import sys
from datetime import date

from dotenv import load_dotenv

from market_data_utils import (
    ETF_LIGHT_SERIES,
    etf_cost,
    etf_macro_prices,
    etf_main,
    etf_news,
    etf_technical,
    etf_underlying,
    fetch_fred_macro,
)

load_dotenv()

FRED_API_KEY = os.getenv("FRED_API_KEY", "").strip()

import argparse
import math
import os
import sys
from datetime import date, timedelta

import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

from market_data_utils import (
    ETF_LIGHT_SERIES as LIGHT_SERIES,
    annualized_volatility as _annualized_volatility,
    compute_technicals,
    display_tse_ticker as display_ticker,
    dump_json,
    fetch_fred_macro,
    fetch_yahoo_news,
    make_indicator_summary,
    make_price_summary,
    matched_news_keywords,
    normalize_yfinance_news,
    price_lookback_pcts,
    rank_news_items,
    recent_closes,
    resolve_tse_ticker as resolve_ticker,
    safe,
    yf_history_first as _yf_history_first,
    yf_history_range as _yf_history,
)

load_dotenv()

FRED_API_KEY = os.getenv("FRED_API_KEY", "").strip()

# Static facts — expense_ratio is tax-inclusive, verified 2026-11-22 against
# JPX official docs (leveraged-inverse files). Re-verify if the issuer revises fees.
ETF_STATIC_FACTS = {
    "1360": {"name": "日経平均ベア２倍上場投信", "underlying": "N225",
             "leverage": -2, "expense_ratio": 0.825,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/1360-j.pdf"},
    "1356": {"name": "ＴＯＰＩＸベア２倍上場投信", "underlying": "TOPIX",
             "leverage": -2, "expense_ratio": 0.825,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/1356-j.pdf"},
    "1366": {"name": "iFreeETF 日経平均ダブルインバース・インデックス",
             "underlying": "N225", "leverage": -2, "expense_ratio": 0.825,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/1366-j.pdf"},
    "1456": {"name": "iFreeETF 日経平均インバース・インデックス",
             "underlying": "N225", "leverage": -1, "expense_ratio": 0.825,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/1456-j.pdf"},
}

# TOPIX has no reliable Yahoo index symbol (^TOPX is often empty);
# fall back to TOPIX-linked ETFs as a price proxy (flagged in output).
UNDERLYING_YF = {"N225": ["^N225"], "TOPIX": ["^TOPX", "1306.T", "1305.T"]}


NEWS_KEYWORDS = [
    "日経平均", "TOPIX", "トピックス", "ベア", "インバース",
    "nikkei", "topix", "bear market", "selloff", "日銀", "利上げ",
]

TECHNICAL_NOTE = 'インバース型のため価格上昇=原指数下落。テクニカルの強気/弱気はETF価格に対するものであり、原指数とは逆方向である点に注意。'

DECAY_NOTES = {-2: '日次2倍リバランス型はボックス相場で減価する。原指数が往って来いでもETF価格は目減りするため、長期保有には向かず短期トレード・ヘッジ用途が前提。', -1: '日次-1倍連動型。-2倍より減価は小さいが、分配・コスト分の乖離は蓄積する。'}

NEWS_QUERIES = {'N225': (['^N225', '1321.T', '{bare}.T'], None), 'TOPIX': (['^TOPX', '1306.T', '{bare}.T'], None)}

NEWS_FALLBACKS = {'N225': ['Nikkei 225 selloff'], 'TOPIX': ['Nikkei 225 selloff']}

COVERAGE_NOTE = 'インバースETF自体の個別報道は少ないため、原指数（日経平均/TOPIX）と相場全体のヘッドラインを重視すること。'

MACRO_SYMBOLS = [('nikkei225', ['^N225']), ('topix', ['^TOPX', '1306.T']), ('usd_jpy', ['JPY=X']), ('us10y', ['^TNX']), ('oil', ['CL=F'])]

MACRO_NOTE = 'インバースETFの買いシグナルは、原指数の下落・リスクオフ局面と表裏一体。日経平均のトレンド転換（上昇再開）はETFの売りシグナルになる。'

DEFAULT_UNDERLYING = 'N225'

DEFAULT_SYMBOLS = ['^N225']


def fetch_technical(ticker: str, as_of: date) -> dict:
    return etf_technical(ticker, as_of, note=TECHNICAL_NOTE)


def fetch_underlying(ticker: str, as_of: date) -> dict:
    return etf_underlying(ticker, as_of, static_facts=ETF_STATIC_FACTS,
                          underlying_yf=UNDERLYING_YF,
                          default_key=DEFAULT_UNDERLYING,
                          default_symbols=DEFAULT_SYMBOLS)


def fetch_cost(ticker: str, as_of: date) -> dict:
    return etf_cost(ticker, as_of, static_facts=ETF_STATIC_FACTS,
                    decay_notes=DECAY_NOTES)


def fetch_news(ticker: str, as_of: date) -> dict:
    return etf_news(ticker, as_of, static_facts=ETF_STATIC_FACTS,
                    default_key=DEFAULT_UNDERLYING,
                    news_queries=NEWS_QUERIES,
                    news_fallbacks=NEWS_FALLBACKS,
                    keywords=NEWS_KEYWORDS,
                    coverage_note=COVERAGE_NOTE)


def fetch_macro(as_of: date) -> dict:
    out = etf_macro_prices(as_of, MACRO_SYMBOLS)
    out["note"] = MACRO_NOTE
    # Lightweight macro for regime calls; degrades gracefully without FRED key.
    out["macro_outlook"] = fetch_fred_macro(
        FRED_API_KEY, realtime_end=as_of.isoformat(), series_ids=ETF_LIGHT_SERIES)
    return out


def main(argv: list[str] | None = None) -> int:
    return etf_main(argv, technical=fetch_technical,
                    underlying=fetch_underlying, cost=fetch_cost,
                    news=fetch_news,
                    macro=lambda ticker, as_of: fetch_macro(as_of))


if __name__ == "__main__":
    sys.exit(main())
