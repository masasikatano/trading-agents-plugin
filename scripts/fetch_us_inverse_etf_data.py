#!/usr/bin/env python3
"""
US index-inverse ETF data fetcher for inverse-index-etf-us (TSE-listed).

Covers TSE-listed US-index inverse / double-inverse ETFs:
  2870  iFreeETF NASDAQ100ダブルインバース (NASDAQ100 -2x)
  2842  iFreeETF NASDAQ100インバース (NASDAQ100 -1x)
  2249  iFreeETF S&P500ダブルインバース (SP500 -2x)
  2238  iFreeETF S&P500インバース (SP500 -1x)

Usage:
  python scripts/fetch_us_inverse_etf_data.py --ticker 2870 --type technical --date 2026-11-22
  python scripts/fetch_us_inverse_etf_data.py --ticker 2870 --type underlying --date 2026-11-22
  python scripts/fetch_us_inverse_etf_data.py --ticker 2870 --type cost --date 2026-11-22
  python scripts/fetch_us_inverse_etf_data.py --ticker 2870 --type news --date 2026-11-22
  python scripts/fetch_us_inverse_etf_data.py --ticker 2870 --type macro --date 2026-11-22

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
    "2870": {"name": "iFreeETF NASDAQ100ダブルインバース",
             "underlying": "NASDAQ100", "leverage": -2, "expense_ratio": 0.825,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/2870-j.pdf"},
    "2842": {"name": "iFreeETF NASDAQ100インバース",
             "underlying": "NASDAQ100", "leverage": -1, "expense_ratio": 0.825,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/2842-j.pdf"},
    "2249": {"name": "iFreeETF S&P500ダブルインバース",
             "underlying": "SP500", "leverage": -2, "expense_ratio": 0.803,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/2249-j.pdf"},
    "2238": {"name": "iFreeETF S&P500インバース",
             "underlying": "SP500", "leverage": -1, "expense_ratio": 0.803,
             "expense_ratio_tax": "incl", "expense_verified": "2026-11-22",
             "factsheet": "https://www.jpx.co.jp/equities/products/etfs/leveraged-inverse/files/2238-j.pdf"},
}

# Index symbols with liquid-ETF fallbacks (flagged in output when a proxy is used).
UNDERLYING_YF = {"NASDAQ100": ["^NDX", "QQQ"], "SP500": ["^GSPC", "SPY"]}


NEWS_KEYWORDS = [
    "NASDAQ100", "ナスダック100", "S&P500", "ベア", "インバース",
    "nasdaq", "s&p 500", "bear market", "selloff", "FOMC", "利下げ",
]

TECHNICAL_NOTE = 'インバース型のため価格上昇=原指数下落。テクニカルの強気/弱気はETF価格に対するものであり、原指数とは逆方向である点に注意。'

DECAY_NOTES = {-2: '日次2倍リバランス型はボックス相場で減価する。原指数が往って来いでもETF価格は目減りするため、長期保有には向かず短期トレード・ヘッジ用途が前提。', -1: '日次-1倍連動型。-2倍より減価は小さいが、分配・コスト分の乖離は蓄積する。'}

NEWS_QUERIES = {'NASDAQ100': (['^NDX', 'QQQ', '{bare}.T'], None), 'SP500': (['^GSPC', 'SPY', '{bare}.T'], None)}

NEWS_FALLBACKS = {'NASDAQ100': ['NASDAQ 100', 'QQQ'], 'SP500': ['S&P 500', 'SPY']}

COVERAGE_NOTE = 'インバースETF自体の個別報道は少ないため、原指数（NASDAQ100/S&P500）と相場全体のヘッドラインを重視すること。'

MACRO_SYMBOLS = [('nasdaq100', ['^NDX', 'QQQ']), ('sp500', ['^GSPC', 'SPY']), ('nasdaq100_fut', ['NQ=F']), ('sp500_fut', ['ES=F']), ('vix', ['^VIX']), ('us10y', ['^TNX']), ('usd_jpy', ['JPY=X']), ('oil', ['CL=F'])]

MACRO_NOTE = 'インバースETFの買いシグナルは、原指数の下落・リスクオフ局面と表裏一体。原指数のトレンド転換（上昇再開）はETFの売りシグナルになる。米国立会時間と東証の時差による織り込みラグに注意。'

DEFAULT_UNDERLYING = 'NASDAQ100'

DEFAULT_SYMBOLS = ['^NDX']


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
