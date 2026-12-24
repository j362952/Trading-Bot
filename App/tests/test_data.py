"""Datenschicht ohne Netz: Kurs-Cache, News-Quellen, Kalender-Feeds, Gate."""

import os
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd

from tradingbot import config, macro
from tradingbot.data import feeds, hub, intraday, news, prices
from tradingbot.strategies.meanrev import rsi


def series(values, end="2026-03-06"):
    idx = pd.bdate_range(end=end, periods=len(values), name="Date")
    v = np.asarray(values, dtype=float)
    return pd.DataFrame({"Open": v, "High": v, "Low": v, "Close": v, "Volume": 1}, index=idx)


class PriceCacheTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.source = series(range(100, 120))
        self.calls = []

        def fetch(symbol, start, end=None):
            self.calls.append(start)
            df = self.source.loc[start:]
            if df.empty:
                raise ValueError("keine Daten")
            return df.copy()

        for p in (mock.patch.object(prices, "PRICE_CACHE_DIR", self.dir),
                  mock.patch.object(prices, "fetch_daily", fetch)):
            p.start()
            self.addCleanup(p.stop)
        prices.load_daily("X", start="2020-01-01")
        self.calls.clear()

    def age(self, hours=13):
        t = time.time() - hours * 3600
        os.utime(self.dir / "X.csv", (t, t))

    def test_unfinished_candle_is_replaced(self):
        final = self.source.copy()
        final.iloc[-1, 3] = 150.0                       # Schluss weicht vom Zwischenstand ab
        self.source = pd.concat([final, series([151], end="2026-03-09")])
        self.age()
        df = prices.load_daily("X", start="2020-01-01")
        self.assertEqual(list(df["Close"].iloc[-2:]), [150.0, 151.0])

    def test_split_triggers_full_reload(self):
        self.source = pd.concat([self.source, series([120], end="2026-03-09")]) / 10
        self.age()
        df = prices.load_daily("X", start="2020-01-01")
        self.assertLess(df["Close"].pct_change().abs().max(), 0.05)   # kein Sprung
        self.assertIn(prices.HISTORY_START, self.calls)

    def test_no_weekly_reload_loop(self):
        """Der Komplett-Download darf sich nicht bei jedem Aufruf wiederholen."""
        (self.dir / "X.full").write_text("2020-01-01T00:00:00")
        prices.load_daily("X", start="2020-01-01")
        prices.load_daily("X", start="2020-01-01")
        self.assertEqual(self.calls, [prices.HISTORY_START])

    def test_max_age(self):
        self.age(hours=1)
        prices.load_daily("X", start="2020-01-01")
        self.assertEqual(self.calls, [])
        prices.load_daily("X", start="2020-01-01", max_age=timedelta(minutes=30))
        self.assertEqual(len(self.calls), 1)


RSS = b"""<rss><channel>
<item><title>SAP raises outlook - Reuters</title><link>http://x/1</link>
<pubDate>Tue, 13 Oct 2026 08:00:00 GMT</pubDate><source url="r">Reuters</source></item>
<item><title>No date</title><source url="r">Reuters</source></item>
</channel></rss>"""


class NewsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        p = mock.patch.object(news, "NEWS_CACHE_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def test_parse_google_rss(self):
        df = news.parse_google_rss(RSS)
        self.assertEqual(list(df["title"]), ["SAP raises outlook"])
        self.assertEqual(str(df["published"].iloc[0]), "2026-10-13 08:00:00+00:00")

    def test_google_steps_in_when_yahoo_is_empty(self):
        resp = SimpleNamespace(content=RSS, raise_for_status=lambda: None)
        with mock.patch.object(news, "_fetch_yahoo_news",
                               return_value=pd.DataFrame(columns=news.COLUMNS)), \
                mock.patch.object(news.requests, "get", return_value=resp) as get:
            news.load_news("MRK.DE", max_age_days=100_000)
        self.assertIn("Merck KGaA", get.call_args.kwargs["params"]["q"])
        self.assertEqual(len(pd.read_csv(self.dir / "MRK.DE.csv")), 1)

    def test_mixed_timestamp_precision(self):
        (self.dir / "X.csv").write_text(
            "published,title,publisher,link\n2026-10-14 12:00:00+00:00,a,,\n"
            "2026-10-14 12:00:00.123+00:00,b,,\n")
        out = news._merge_into_archive("X", pd.DataFrame(columns=news.COLUMNS))
        self.assertEqual(len(out), 2)


class FeedsTest(unittest.TestCase):
    def test_calendars_are_fetched(self):
        with mock.patch.object(hub, "HUB_PATH", Path(tempfile.mkdtemp()) / "hub.db"):
            conn = hub.connect(migrate=False)
            self.addCleanup(conn.close)
            with mock.patch.object(feeds, "get_api_key", return_value="k"), \
                    mock.patch("tradingbot.data.fmpapi.fmp_get", side_effect=[
                        [{"symbol": "AAPL", "date": "2026-10-30"}],
                        [{"date": "2026-10-28", "country": "US", "event": "FOMC",
                          "impact": "High"}]]):
                self.assertEqual(feeds.update_earnings(conn, ["AAPL"]), 1)
                self.assertEqual(feeds.update_events(conn), 1)


class IntradayTest(unittest.TestCase):
    def test_sources_are_aligned_to_utc(self):
        ny = pd.DatetimeIndex(["2026-01-05 09:30"], tz="America/New_York")
        df = intraday._utc_naive(pd.DataFrame({"Close": [1.0]}, index=ny))
        self.assertEqual(df.index[0], pd.Timestamp("2026-01-05 14:30"))
        self.assertIsNone(df.index.tz)


class IndicatorTest(unittest.TestCase):
    def test_rsi_without_losses_is_100(self):
        self.assertEqual(rsi(pd.Series(range(1, 20), dtype=float), 2).iloc[-1], 100.0)

    def test_macro_warmup_abstains(self):
        idx = pd.bdate_range("2020-01-01", periods=30)
        up = pd.Series(np.linspace(100, 110, 30), index=idx)
        self.assertTrue(macro.risk_on_series(closes={"SPY": up}).all())


class ConfigTest(unittest.TestCase):
    def test_changed_key_replaces_our_own_export_only(self):
        with mock.patch.dict(os.environ, {"TIINGO_API_KEY": "vom-nutzer"}), \
                mock.patch.dict(config._exported, clear=True):
            os.environ.pop("FMP_API_KEY", None)
            config._export_keys_to_env({"fmp_api_key": "alt", "tiingo_api_key": "gui"})
            config._export_keys_to_env({"fmp_api_key": "neu", "tiingo_api_key": "gui"})
            self.assertEqual(os.environ["FMP_API_KEY"], "neu")
            self.assertEqual(os.environ["TIINGO_API_KEY"], "vom-nutzer")


class FredBlockedTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(feeds, "_fred_csv_blocked_until", 0.0),):
            p.start()
            self.addCleanup(p.stop)

    def test_blocked_fred_is_asked_only_for_the_first_series(self):
        error = feeds.requests.ConnectionError("blockiert")
        with mock.patch.object(feeds.requests, "get", side_effect=error) as get:
            for name in ("FEDFUNDS", "DGS2", "T10Y2Y"):
                with self.assertRaises(Exception):
                    feeds._fred_csv(name)
        self.assertEqual(get.call_count, 2)  # zwei Versuche, danach Pause

    def test_missing_series_does_not_block_the_others(self):
        error = feeds.requests.HTTPError("404")
        with mock.patch.object(feeds.requests, "get", side_effect=error) as get:
            for name in ("GIBTS_NICHT", "DGS2"):
                with self.assertRaises(Exception):
                    feeds._fred_csv(name)
        self.assertEqual(get.call_count, 4)


if __name__ == "__main__":
    unittest.main()
