"""Engine-Zyklus gegen die Simulation: Verhalten bei Störungen.

Kein Netz: Kurse kommen aus einem Dict, Bot-DB und Paper-Konto liegen in
einem temporären Ordner.
"""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from tradingbot import botdb, engine as engine_mod
from tradingbot.broker import paper
from tradingbot.broker.base import Position
from tradingbot.engine import TradingEngine


def bars(prices, end=None, spread=0.01) -> pd.DataFrame:
    close = np.asarray(prices, dtype=float)
    idx = pd.bdate_range(end=end or pd.Timestamp.today().normalize(), periods=len(close))
    return pd.DataFrame({"Open": close, "High": close * (1 + spread),
                         "Low": close * (1 - spread), "Close": close, "Volume": 1}, index=idx)


UP = np.linspace(50, 100, 300)      # Aufwärtstrend → SMA-Crossover will halten


class EngineCase(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.data = {}

        def load(symbol, start="2015-01-01", end=None, **kw):
            if symbol not in self.data:
                raise ValueError(f"keine Daten für {symbol}")
            return self.data[symbol].copy()

        for p in (mock.patch.object(botdb, "DB_PATH", tmp / "bot.db"),
                  mock.patch.object(botdb, "DATA_CACHE_DIR", tmp),
                  mock.patch.object(paper, "DATA_CACHE_DIR", tmp, create=True),
                  mock.patch.object(paper, "STATE_FILE", tmp / "paper.json"),
                  mock.patch.object(engine_mod, "load_daily", load),
                  mock.patch("tradingbot.data.feeds.cycle_update", lambda *a, **k: None),
                  mock.patch("tradingbot.data.hub.connect", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def engine(self, broker=None, symbols=("AAA",), **settings) -> TradingEngine:
        cfg = {"universe": "manual", "watchlist": list(symbols), "strategy": "sma_cross",
               "strategy_params": {"fast": 5, "slow": 20}, "sentiment_enabled": False,
               "macro_filter": False, "risk": {"regime_sma": 0}, **settings}
        eng = TradingEngine(cfg, broker or paper.PaperBroker(100_000))
        self.addCleanup(eng.conn.close)
        return eng

    def held(self, eng) -> dict:
        return {p.symbol: p.quantity for p in eng.broker.positions()}

    def log(self, eng) -> str:
        return "\n".join(botdb.recent_events(eng.conn)["message"])


class CycleTest(EngineCase):
    def test_buys_in_uptrend_and_sets_stop(self):
        self.data["AAA"] = bars(UP)
        eng = self.engine()
        eng.run_cycle()
        self.assertIn("AAA", self.held(eng))
        self.assertLess(botdb.get_stops(eng.conn)["AAA"], 100)

    def test_data_outage_is_no_sell_signal(self):
        self.data = {"AAA": bars(UP), "BBB": bars(UP)}
        eng = self.engine(symbols=("AAA", "BBB"))
        eng.run_cycle()
        del self.data["AAA"]                       # Kursquelle für AAA fällt aus
        eng.run_cycle()
        self.assertEqual(set(self.held(eng)), {"AAA", "BBB"})
        self.assertIn("keine Kursdaten", self.log(eng))

    def test_one_failing_order_does_not_stop_the_cycle(self):
        self.data = {"AAA": bars(UP), "BBB": bars(UP)}
        eng = self.engine(symbols=("AAA", "BBB"))
        real = eng.broker.market_order

        def flaky(symbol, qty, price_hint=None):
            if symbol == "AAA":
                raise RuntimeError("abgelehnt")
            return real(symbol, qty, price_hint=price_hint)

        eng.broker.market_order = flaky
        eng.run_cycle()
        self.assertEqual(set(self.held(eng)), {"BBB"})

    def test_nan_close_does_not_poison_account(self):
        self.data["AAA"] = bars(UP)
        eng = self.engine()
        eng.run_cycle()
        self.data["AAA"].iloc[-1, self.data["AAA"].columns.get_loc("Close")] = np.nan
        eng.run_cycle()
        self.assertTrue(np.isfinite(eng.broker.equity()))

    def test_position_keeps_stop_after_universe_change(self):
        self.data = {"AAA": bars(UP), "BBB": bars(UP)}
        eng = self.engine()
        eng.run_cycle()
        eng.settings["watchlist"] = ["BBB"]
        eng.run_cycle()
        self.assertIn("AAA", self.held(eng))       # nicht überraschend verkauft …
        self.data["AAA"] = bars(np.append(UP[:-1], 60))
        eng.run_cycle()
        self.assertNotIn("AAA", self.held(eng))    # … aber der Stop greift noch

    def test_stale_prices_block_entries(self):
        self.data = {"AAA": bars(UP, end="2024-01-05"), "BBB": bars(UP)}
        eng = self.engine(symbols=("AAA", "BBB"))
        eng.run_cycle()
        self.assertEqual(set(self.held(eng)), {"BBB"})

    def test_budget_caps_total_investment(self):
        syms = [f"S{i}" for i in range(10)]
        self.data = {s: bars(UP, spread=0.0005) for s in syms}   # kleine ATR → große Positionen
        eng = self.engine(symbols=syms, strategies=[
            {"key": "sma_cross", "params": {"fast": 5, "slow": 20}, "budget": 0.3}],
            risk={"regime_sma": 0, "risk_per_trade": 1.0})
        eng.run_cycle()
        invested = 100_000 - eng.broker.cash()
        self.assertGreater(invested, 10_000)
        self.assertLessEqual(invested, 30_000)

    def test_sentiment_is_asked_last(self):
        """Titel, die ohnehin nicht gekauft werden, kosten keinen API-Aufruf."""
        self.data = {"AAA": bars(UP * 5000)}       # zu teuer → Stückzahl 0
        eng = self.engine(sentiment_enabled=True)
        with mock.patch.object(eng, "_sentiment_ok", return_value=True) as ask:
            eng.run_cycle()
        ask.assert_not_called()


class SplitTest(EngineCase):
    def test_split_is_not_a_crash(self):
        self.data["AAA"] = bars(UP)
        eng = self.engine()
        eng.run_cycle()
        qty, equity = self.held(eng)["AAA"], eng.broker.equity()
        stop = botdb.get_stops(eng.conn)["AAA"]
        self.data["AAA"] = bars(UP / 10)           # Yahoo rechnet ALLE Kurse um
        eng.run_cycle()
        self.assertEqual(self.held(eng)["AAA"], qty * 10)
        self.assertAlmostEqual(eng.broker.equity(), equity, delta=equity * 0.001)
        self.assertAlmostEqual(botdb.get_stops(eng.conn)["AAA"], stop / 10, places=4)


class KillSwitchTest(EngineCase):
    def crash(self, eng):
        botdb.set_meta(eng.conn, "peak_equity", "200000")

    def test_sells_everything_even_without_prices(self):
        self.data = {"AAA": bars(UP), "BBB": bars(UP)}
        eng = self.engine(symbols=("AAA", "BBB"))
        eng.run_cycle()
        del self.data["AAA"]
        self.crash(eng)
        eng.run_cycle()
        self.assertTrue(eng.kill_switch_active())
        self.assertEqual(self.held(eng), {})

    def test_retries_what_could_not_be_sold(self):
        self.data = {"AAA": bars(UP), "BBB": bars(UP)}
        eng = self.engine(symbols=("AAA", "BBB"))
        eng.run_cycle()
        self.crash(eng)
        real = eng.broker.market_order
        eng.broker.market_order = mock.Mock(side_effect=RuntimeError("Verbindung weg"))
        eng.run_cycle()
        self.assertTrue(eng.kill_switch_active())
        self.assertEqual(len(self.held(eng)), 2)
        eng.broker.market_order = real
        eng.run_cycle()
        self.assertEqual(self.held(eng), {})

    def test_missing_account_value_is_no_total_loss(self):
        self.data["AAA"] = bars(UP)
        eng = self.engine()
        eng.run_cycle()
        with mock.patch.object(eng.broker, "equity", return_value=0.0):
            eng.run_cycle()
        self.assertFalse(eng.kill_switch_active())
        self.assertIn("AAA", self.held(eng))

    def test_switching_accounts_resets_peak(self):
        self.data["AAA"] = bars(UP)
        self.engine().run_cycle()                  # Simulation mit 100.000
        small = paper.PaperBroker(5_000)
        small.reset(5_000)
        small.name = "Interactive Brokers (PAPER)"
        eng = self.engine(small)
        eng.run_cycle()
        self.assertFalse(eng.kill_switch_active())


class ScheduleTest(EngineCase):
    def test_only_one_cycle_at_a_time(self):
        self.data["AAA"] = bars(UP)
        eng = self.engine()
        self.assertTrue(botdb.acquire_cycle_lock(eng.conn))
        self.assertIn("übersprungen", eng.run_cycle())
        self.assertEqual(self.held(eng), {})
        botdb.release_cycle_lock(eng.conn)
        eng.run_cycle()
        self.assertIn("AAA", self.held(eng))
        self.assertTrue(botdb.acquire_cycle_lock(eng.conn))   # wieder freigegeben

    def test_cycle_slot(self):
        slot = engine_mod.cycle_slot
        self.assertIsNone(slot(datetime(2026, 1, 5, 22, 14), "1d"))
        self.assertEqual(slot(datetime(2026, 1, 5, 22, 15), "1d"),
                         slot(datetime(2026, 1, 5, 23, 59), "1d"))
        a = slot(datetime(2026, 1, 5, 10, 14, 59), "15 mins")
        b = slot(datetime(2026, 1, 5, 10, 15, 45), "15 mins")    # früher verpasst
        self.assertNotEqual(a, b)

    def test_reset_account_state(self):
        conn = botdb.connect()
        self.addCleanup(conn.close)
        for k in ("peak_equity", "owner_AAA", "cooldown_AAA", "ref_AAA", "last_cycle_slot"):
            botdb.set_meta(conn, k, "1")
        botdb.set_stop(conn, "AAA", 5)
        botdb.reset_account_state(conn)
        self.assertEqual(botdb.get_stops(conn), {})
        left = [r[0] for r in conn.execute("SELECT key FROM meta")]
        self.assertEqual(left, ["last_cycle_slot"])


class PaperBrokerTest(EngineCase):
    def test_cannot_sell_more_than_held(self):
        b = paper.PaperBroker(1000)
        with self.assertRaises(ValueError):
            b.market_order("AAA", -5, price_hint=10)


if __name__ == "__main__":
    unittest.main()
