"""Trading-Engine: ein Zyklus = Daten → Signale → Risk-Checks → Orders.

Dieselbe Logik wie im Portfolio-Backtest, nur gegen einen echten Broker:
1. Kurse der Watchlist laden (Tagesdaten: Yahoo-Cache; Intraday: IBKR)
2. Strategie(n) rechnen die Ziel-Positionen (letzte abgeschlossene Kerze) —
   auch mehrere parallel, jede mit eigenem Kapital-Budget (GUI_KONZEPT.md)
3. Risk-Schicht: Kill-Switch → Trailing-Stops → Exits → Regime-Filter
   → Sentiment-Gate → Positionsgröße
4. Jede Entscheidung (auch jedes NEIN) landet begründet in der Bot-DB

Die Engine ist zustandsarm: Positionen kommen vom Broker, Stop-Level,
Peak-Equity und Positions-Eigentümer (welche Strategie hält was) aus der
Bot-DB — ein Neustart ändert am Verhalten nichts.
"""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Callable

import numpy as np
import pandas as pd

from . import botdb
from .broker.base import Broker, Fill, OrderPending
from .data import load_daily
from .risk import RiskConfig, atr, position_size
from .strategies import STRATEGIES, make_strategy, position_matrix


MAX_BAR_AGE_DAYS = 5                       # ältere Kurse → keine neuen Käufe
FRESH_PRICES = timedelta(minutes=30)       # im Zyklus nie mit altem Cache handeln
INTERVAL_MINUTES = {"1 hour": 60, "15 mins": 15, "5 mins": 5}


def cycle_slot(now, interval: str, run_at: str = "22:15") -> str | None:
    """Kennung des fälligen Zyklus oder None. Jede Kennung wird genau einmal
    ausgeführt: je Tag (ab run_at) bzw. je Intraday-Abschnitt."""
    minutes = INTERVAL_MINUTES.get(interval)
    if minutes:
        slot = (now.hour * 60 + now.minute) // minutes
        return f"{now.date().isoformat()}#{slot}"
    return now.date().isoformat() if now.strftime("%H:%M") >= run_at else None


def _completed(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Intraday: die noch laufende Kerze abschneiden (sie kann ihr Signal bis
    zum Schluss noch ändern). Index = Kerzenbeginn in UTC ohne Zeitzone."""
    minutes = INTERVAL_MINUTES.get(interval)
    if not minutes or len(df) < 2:
        return df
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    return df if df.index[-1] + pd.Timedelta(minutes=minutes) <= now else df.iloc[:-1]


def resolve_symbols(settings: dict) -> list[str]:
    """Aktienquelle auflösen: Universums-Key (Index/Watchlist-Datei) oder
    manuelle Watchlist aus den Einstellungen."""
    key = settings.get("universe", "manual")
    if key in (None, "", "manual"):
        return list(settings.get("watchlist", []))
    from .data.universe import load_universe

    return list(load_universe(key)["symbol"])


def resolve_strategies(settings: dict) -> list[tuple[str, object, float]]:
    """Konfigurierte Strategien als [(key, Instanz, Budget 0–1)].

    settings["strategies"] (Liste mit key/params/budget) hat Vorrang;
    leer = die einzelne settings["strategy"] mit Budget 1.0. Budgets > 1
    in Summe werden proportional herunterskaliert.
    """
    entries = settings.get("strategies") or [{
        "key": settings.get("strategy", "sma_cross"),
        "params": settings.get("strategy_params", {}),
        "budget": 1.0,
    }]
    result = []
    for e in entries:
        key = e.get("key")
        if key not in STRATEGIES:
            continue
        strat = make_strategy(STRATEGIES[key], e.get("params", {}))
        result.append([key, strat, max(0.0, float(e.get("budget", 1.0)))])
    total = sum(b for _, _, b in result)
    if total > 1.0001 and total > 0:
        result = [[k, s, b / total] for k, s, b in result]
    return [tuple(r) for r in result] or [("sma_cross",
                                           make_strategy(STRATEGIES["sma_cross"], {}), 1.0)]


class TradingEngine:
    def __init__(self, settings: dict, broker: Broker,
                 status: Callable[[str], None] | None = None):
        self.settings = settings
        self.broker = broker
        self.risk = RiskConfig.from_dict(settings.get("risk", {}))
        self.conn = botdb.connect()
        self._status = status or (lambda msg: None)
        self._pending: set[str] = set()  # Symbole mit laufenden Orders

    # ------------------------------------------------------------ Helfer

    def _log(self, message: str, level: str = "info") -> None:
        botdb.log_event(self.conn, message, level)
        self._status(message)

    def _load_bars(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        interval = self.settings.get("interval", "1d")
        bars = {}
        for symbol in symbols:
            try:
                if interval == "1d":
                    df = load_daily(symbol, start="2018-01-01", max_age=FRESH_PRICES)
                else:
                    # Intraday: IBKR (falls verbunden) → Yahoo → Tiingo → FMP
                    from .data.intraday import load_intraday

                    df = load_intraday(symbol, interval, broker=self.broker)
                # Yahoo liefert vereinzelt Zeilen ohne Schlusskurs — ein NaN
                # als letzter Kurs würde Stops und Kill-Switch blind machen
                df = df[df["Close"] > 0]
                if df.empty:
                    raise ValueError("keine gültigen Schlusskurse")
                bars[symbol] = df
            except Exception as exc:
                self._log(f"{symbol}: keine Kursdaten ({exc})", "warn")
        return bars

    def _held(self, symbols: list[str] | None = None) -> dict[str, float]:
        """Vom Bot verwaltete Positionen: Titel der Aktienquelle UND alles, was
        der Bot selbst gekauft hat — sonst verlören Positionen nach einem
        Wechsel der Aktienquelle Stop und Ausstieg. Andere Positionen im
        Konto (von Hand gekauft) bleiben unberührt."""
        tracked = set(symbols if symbols is not None else resolve_symbols(self.settings))
        return {p.symbol: p.quantity for p in self.broker.positions()
                if p.quantity > 0 and (
                    p.symbol in tracked
                    or botdb.get_meta(self.conn, f"owner_{p.symbol}"))}

    def _order(self, symbol: str, qty: float, price: float) -> Fill | None:
        """Order senden. Ein Fehler bei EINEM Titel darf den Zyklus nicht
        abbrechen (sonst blieben z.B. die übrigen Stops ungeprüft)."""
        side = "KAUF" if qty > 0 else "VERKAUF"
        try:
            return self.broker.market_order(symbol, qty, price_hint=price)
        except OrderPending as exc:
            self._pending.add(symbol)
            self._log(f"{symbol}: {side} wartet — {exc}", "warn")
        except Exception as exc:
            self._log(f"{symbol}: {side} fehlgeschlagen ({exc})", "error")
        return None

    def _sell_all(self, symbol: str, qty: float, price: float, reason: str) -> bool:
        """True = vollständig verkauft."""
        if symbol in self._pending:
            self._log(f"{symbol}: Verkauf ({reason}) übersprungen — Order läuft bereits")
            return False
        fill = self._order(symbol, -qty, price)
        if fill is None:
            return False
        botdb.log_order(self.conn, symbol, fill.quantity, fill.price,
                        fill.commission, reason)
        sold = abs(fill.quantity)
        self._log(f"{symbol}: VERKAUF {sold:g} Stk @ {fill.price:.2f} ({reason})")
        if sold < qty - 1e-9:  # Rest bleibt unter Stop und Eigentümer
            self._log(f"{symbol}: nur {sold:g} von {qty:g} Stk verkauft", "warn")
            return False
        botdb.clear_stop(self.conn, symbol)
        for key in ("owner", "ref"):
            botdb.set_meta(self.conn, f"{key}_{symbol}", "")
        return True

    def _fallback_price(self, symbol: str) -> float:
        """Kurs für Notverkäufe, wenn keine frischen Daten da sind."""
        if hasattr(self.broker, "last_price"):
            return self.broker.last_price(symbol) or 0.0
        return next((p.avg_price for p in self.broker.positions() if p.symbol == symbol), 0.0)

    def _liquidate(self, held: dict[str, float], last_close: dict[str, float]) -> list[str]:
        """Kill-Switch-Verkauf; liefert die Titel, die noch nicht weg sind."""
        left = [s for s, qty in held.items()
                if not self._sell_all(s, qty, last_close.get(s) or self._fallback_price(s),
                                      "kill-switch")]
        botdb.set_meta(self.conn, "kill_pending", "1" if left else "")
        if left:
            self._log(f"Kill-Switch: noch nicht verkauft: {', '.join(left)} — "
                      f"neuer Versuch im nächsten Zyklus", "error")
        return left

    def _adjust_for_corporate_actions(self, held: dict[str, float],
                                      bars: dict[str, pd.DataFrame]) -> bool:
        """Splits/Dividenden: Yahoo rechnet die ALTEN Kurse rückwirkend um, das
        gespeicherte Stop-Level (und die Stückzahl der Simulation) aber nicht.
        Ein 10:1-Split sähe sonst aus wie ein Kurssturz um 90 %.

        Vergleich desselben Tages: Schlusskurs damals gemerkt vs. heute
        geliefert. True, wenn sich Stückzahlen geändert haben."""
        changed = False
        stops = botdb.get_stops(self.conn)
        for symbol in held:
            df = bars.get(symbol)
            if df is None or len(df) < 2:
                continue
            ref = botdb.get_meta(self.conn, f"ref_{symbol}") or ""
            if ref:
                day, _, old = ref.partition("|")
                day = pd.Timestamp(day)
                ratio = float(df["Close"].loc[day]) / float(old) if day in df.index else 1.0
                if math.isfinite(ratio) and ratio > 0 and abs(ratio - 1) > 1e-3:
                    if symbol in stops:
                        botdb.set_stop(self.conn, symbol, stops[symbol] * ratio)
                    if not 0.8 < ratio < 1.25 and hasattr(self.broker, "apply_split"):
                        self.broker.apply_split(symbol, ratio)
                        changed = True
                        self._log(f"{symbol}: Aktiensplit erkannt (Faktor {1 / ratio:g})", "warn")
            self._remember_reference(symbol, df)
        return changed

    def _remember_reference(self, symbol: str, df: pd.DataFrame) -> None:
        """Vergleichskurs für die Split-Erkennung (vorletzte Kerze = sicher
        abgeschlossen)."""
        if len(df) >= 2:
            botdb.set_meta(self.conn, f"ref_{symbol}",
                           f"{df.index[-2].isoformat()}|{float(df['Close'].iloc[-2])}")

    # ------------------------------------------------------------ Zyklus

    def kill_switch_active(self) -> bool:
        return botdb.get_meta(self.conn, "killed") == "1"

    def reset_kill_switch(self) -> None:
        botdb.set_meta(self.conn, "killed", "0")
        botdb.set_meta(self.conn, "kill_pending", "")
        botdb.set_meta(self.conn, "peak_equity", "0")
        self._log("Kill-Switch manuell zurückgesetzt", "warn")

    def close(self) -> None:
        self.conn.close()

    def run_cycle(self) -> str:
        if not botdb.acquire_cycle_lock(self.conn):
            self._log("Zyklus übersprungen: ein anderer Zyklus läuft bereits", "warn")
            return "Anderer Zyklus läuft — übersprungen."
        try:
            return self._run_cycle()
        finally:
            botdb.release_cycle_lock(self.conn)

    def _run_cycle(self) -> str:
        self._pending = set(self.broker.open_order_symbols())
        if self.kill_switch_active():
            if botdb.get_meta(self.conn, "kill_pending"):
                try:
                    symbols = resolve_symbols(self.settings)
                except Exception:
                    symbols = []  # dann zumindest alles, was der Bot gekauft hat
                left = self._liquidate(self._held(symbols), {})
                return ("Kill-Switch aktiv — Restverkauf läuft noch." if left
                        else "Kill-Switch aktiv — Restpositionen verkauft.")
            self._log("Zyklus verweigert: Kill-Switch ist aktiv "
                      "(Reset nur manuell nach Analyse)", "warn")
            return "Kill-Switch aktiv — keine Aktion."

        try:
            symbols = resolve_symbols(self.settings)
        except Exception as exc:
            self._log(f"Aktienquelle nicht ladbar: {exc}", "error")
            return "Aktienquelle nicht ladbar."
        if not symbols:
            return "Aktienquelle ist leer."
        self._log(f"Zyklus über {len(symbols)} Titel "
                  f"(Quelle: {self.settings.get('universe', 'manual')}, "
                  f"Intervall {self.settings.get('interval', '1d')})")
        self._status("Lade Kursdaten …")
        orphans = [s for s in self._held(symbols) if s not in set(symbols)]
        if orphans:
            self._log(f"Nicht mehr in der Aktienquelle, nur noch Stop aktiv: "
                      f"{', '.join(orphans)}", "warn")
        all_bars = self._load_bars(symbols + orphans)
        # Signale nur über die Aktienquelle — Altbestände sollen Rankings nicht verändern
        bars = {s: df for s, df in all_bars.items() if s not in orphans}
        if not bars:
            return "Keine Kursdaten — Zyklus abgebrochen."

        # Daten-Hub-Feeds (Quotes; 1× täglich Makro/Earnings/Events) —
        # Fehler dürfen den Zyklus nie blockieren
        try:
            from .data import feeds, hub

            feeds.cycle_update(hub.connect(), list(bars), self._status)
        except Exception as exc:
            self._log(f"Hub-Feeds übersprungen ({exc})", "warn")

        # Strategien (eine oder mehrere parallel mit Kapital-Budgets)
        strategies = resolve_strategies(self.settings)
        desired_by: dict[str, pd.Series] = {}
        interval = self.settings.get("interval", "1d")
        signal_bars = {s: _completed(df, interval) for s, df in bars.items()}
        for key, strategy, budget in strategies:
            m = position_matrix(strategy, signal_bars)
            desired_by[key] = m.iloc[-1]  # Signal der letzten abgeschlossenen Kerze
        # kombiniert: ein Titel ist gewünscht, wenn IRGENDEINE Strategie ihn will
        desired = pd.concat(desired_by.values(), axis=1).max(axis=1)

        last_close = {s: float(df["Close"].iloc[-1]) for s, df in all_bars.items()}
        last_atr = {s: float(atr(df, self.risk.atr_n).iloc[-1]) for s, df in all_bars.items()}

        held = self._held(symbols)
        if interval == "1d" and self._adjust_for_corporate_actions(held, all_bars):
            held = self._held(symbols)

        # Paper-Broker: Positionen mit frischen Kursen bewerten
        if hasattr(self.broker, "mark_price"):
            for s, p in last_close.items():
                self.broker.mark_price(s, p)

        equity = self.broker.equity()
        if not math.isfinite(equity) or equity <= 0:
            self._log(f"Kontowert unplausibel ({equity}) — Zyklus abgebrochen", "error")
            return "Kontowert unplausibel — keine Aktion."

        # ---- Kill-Switch (Peak-Equity überlebt Neustarts in der Bot-DB)
        # Der Peak gilt je Konto: nach einem Wechsel Simulation ↔ IBKR würde
        # der alte Peak einen Drawdown vortäuschen und alles verkaufen
        account = botdb.get_meta(self.conn, "peak_broker")
        if account and account != self.broker.name:
            self._log(f"Konto gewechselt ({account} → {self.broker.name}) — "
                      f"Peak-Equity beginnt neu", "warn")
            botdb.set_meta(self.conn, "peak_equity", "0")
        botdb.set_meta(self.conn, "peak_broker", self.broker.name)
        peak = max(float(botdb.get_meta(self.conn, "peak_equity", "0")), equity)
        botdb.set_meta(self.conn, "peak_equity", str(peak))
        if peak > 0 and equity / peak - 1 < -self.risk.max_drawdown:
            botdb.set_meta(self.conn, "killed", "1")  # zuerst sperren, dann verkaufen
            self._log(f"KILL-SWITCH: Drawdown {equity / peak - 1:.1%} "
                      f"überschreitet {self.risk.max_drawdown:.0%} — alles wird verkauft, "
                      f"Bot deaktiviert", "error")
            self._liquidate(held, last_close)
            botdb.log_equity(self.conn, self.broker.equity(), self.broker.cash())
            return "KILL-SWITCH ausgelöst — Bot deaktiviert."

        # ---- Trailing-Stops
        stops = botdb.get_stops(self.conn)
        for symbol, qty in list(held.items()):
            price, a = last_close.get(symbol), last_atr.get(symbol)
            if price is None:
                self._log(f"{symbol}: im Bestand, aber keine Kursdaten — Stop und "
                          f"Signal heute nicht prüfbar", "warn")
                continue
            level = stops.get(symbol, 0.0)
            if a and not np.isnan(a):
                level = max(level, price - self.risk.atr_stop_mult * a)
                botdb.set_stop(self.conn, symbol, level)
            if price < level:
                if self._sell_all(symbol, qty, price, "trailing-stop"):
                    held.pop(symbol)
                until = (pd.Timestamp.today().normalize()
                         + pd.Timedelta(days=int(self.risk.cooldown_days * 1.5)))
                botdb.set_meta(self.conn, f"cooldown_{symbol}", until.date().isoformat())

        # ---- Strategie-Exits: die BESITZENDE Strategie entscheidet über den
        # Ausstieg; unbekannter Besitzer (Altbestand) → kombiniertes Signal
        for symbol, qty in list(held.items()):
            # ohne Kurse kein Signal: ein Datenausfall ist kein Verkaufsgrund
            if symbol not in last_close or symbol in self._pending or symbol in orphans:
                continue
            owner = botdb.get_meta(self.conn, f"owner_{symbol}") or ""
            sig = (desired_by[owner].get(symbol, 0) if owner in desired_by
                   else desired.get(symbol, 0))
            if sig <= 0:
                reason = f"signal:{owner}" if owner in desired_by else "signal"
                if self._sell_all(symbol, qty, last_close[symbol], reason):
                    held.pop(symbol)

        # ---- Regime-Filter für neue Käufe
        regime_allows = True
        if self.risk.regime_sma > 0:
            try:
                rdf = load_daily(self.risk.regime_symbol, start="2018-01-01")
                sma = rdf["Close"].rolling(self.risk.regime_sma).mean().iloc[-1]
                regime_allows = bool(rdf["Close"].iloc[-1] > sma)
            except Exception as exc:
                self._log(f"Regime-Filter ohne Daten ({exc}) — Käufe erlaubt", "warn")
        if not regime_allows:
            self._log(f"Regime-Filter: {self.risk.regime_symbol} unter "
                      f"{self.risk.regime_sma}-Tage-Schnitt — keine neuen Käufe")

        # ---- Makro-Ampel (VIX, Kreditrisiko, Index-Trend) für neue Käufe
        if regime_allows and self.settings.get("macro_filter", True):
            try:
                from .macro import current_status

                macro = current_status()
                if not macro.pop("risk_on", True):
                    regime_allows = False
                    detail = ", ".join(f"{k}: {v}" for k, v in macro.items())
                    self._log(f"Makro-Ampel ROT ({detail}) — keine neuen Käufe")
            except Exception as exc:
                self._log(f"Makro-Ampel ohne Daten ({exc}) — Käufe erlaubt", "warn")

        # ---- Ereignis-Blackout (Fed/CPI/Arbeitsmarkt): heute keine Einstiege
        if regime_allows and self.settings.get("event_blackout", False):
            try:
                from .macro import high_impact_event_today

                event = high_impact_event_today()
                if event:
                    regime_allows = False
                    self._log(f"Ereignis-Blackout: heute {event} — keine neuen Käufe")
            except Exception:
                pass

        # ---- Einstiege: je Strategie mit ihrem Kapital-Budget; die zuerst
        # konfigurierte Strategie hat bei knappen Positions-Slots Vorrang
        if regime_allows:
            # IBKR aktualisiert den Barbestand verzögert — eigene Käufe dieses
            # Zyklus deshalb selbst abziehen
            cash = self.broker.cash()
            newest = max(df.index[-1] for df in bars.values())
            for key, _, budget in strategies:
                sub_desired = desired_by[key]
                invested = sum(qty * last_close.get(s, 0.0) for s, qty in held.items()
                               if botdb.get_meta(self.conn, f"owner_{s}") == key)
                entries = [s for s in symbols
                           if sub_desired.get(s, 0) > 0 and s not in held
                           and s in last_close and s not in self._pending]
                for symbol in entries:
                    if len(held) >= self.risk.max_positions:
                        self._log(f"{symbol}: Einstieg ausgelassen — Limit "
                                  f"{self.risk.max_positions} Positionen erreicht")
                        continue
                    cool = botdb.get_meta(self.conn, f"cooldown_{symbol}")
                    if cool and cool >= pd.Timestamp.today().date().isoformat():
                        self._log(f"{symbol}: Einstieg ausgelassen — Abkühlphase nach "
                                  f"Stop-Out (bis {cool})")
                        continue
                    if newest - bars[symbol].index[-1] > pd.Timedelta(days=MAX_BAR_AGE_DAYS):
                        self._log(f"{symbol}: Kurse veraltet (letzter Tag "
                                  f"{bars[symbol].index[-1].date()}) — kein Kauf", "warn")
                        continue
                    price, a = last_close[symbol], last_atr.get(symbol, np.nan)
                    qty = position_size(equity * budget, price, a, self.risk)
                    if qty <= 0:
                        self._log(f"{symbol}: Positionsgröße 0 (Kurs/ATR/Limits/"
                                  f"Budget {budget:.0%}) — kein Kauf")
                        continue
                    # Puffer für Slippage und Gebühren
                    cost = qty * price * 1.002 + max(1.0, 0.005 * qty)
                    if cost > min(cash, self.broker.cash()):
                        self._log(f"{symbol}: nicht genug Bargeld für {qty} Stk — kein Kauf")
                        continue
                    if budget < 1 and invested + cost > equity * budget:
                        self._log(f"{symbol}: Budget von {key} ({budget:.0%}) "
                                  f"ausgeschöpft — kein Kauf")
                        continue
                    # zuletzt, weil nur diese Prüfung Netz-/API-Aufrufe kostet
                    if not self._sentiment_ok(symbol):
                        continue
                    fill = self._order(symbol, qty, price)
                    if fill is None:
                        if symbol in self._pending:  # Ausführung folgt → Eigentümer merken
                            botdb.set_meta(self.conn, f"owner_{symbol}", key)
                            cash -= cost
                        continue
                    qty = fill.quantity
                    cash -= qty * fill.price + fill.commission
                    invested += qty * fill.price
                    botdb.log_order(self.conn, symbol, fill.quantity, fill.price,
                                    fill.commission, f"signal:{key}")
                    if a and not np.isnan(a):
                        botdb.set_stop(self.conn, symbol,
                                       fill.price - self.risk.atr_stop_mult * a)
                    botdb.set_meta(self.conn, f"owner_{symbol}", key)
                    self._remember_reference(symbol, bars[symbol])
                    held[symbol] = qty
                    self._log(f"{symbol}: KAUF {qty:g} Stk @ {fill.price:.2f} "
                              f"({key}, Budget {budget:.0%}, "
                              f"Risiko {self.risk.risk_per_trade:.1%}, "
                              f"Stop {self.risk.atr_stop_mult:g}×ATR)")

        if hasattr(self.broker, "mark_price"):
            for s, p in last_close.items():
                self.broker.mark_price(s, p)
        botdb.log_equity(self.conn, self.broker.equity(), self.broker.cash())
        summary = (f"Zyklus fertig: {len(held)} Positionen, "
                   f"Equity {self.broker.equity():,.0f}")
        self._log(summary)
        return summary

    def _sentiment_ok(self, symbol: str) -> bool:
        if not self.settings.get("sentiment_enabled", False):
            return True
        days = int(self.settings.get("sentiment_days", 7))
        backend = self.settings.get("sentiment_backend", "finbert")
        try:
            from .sentiment import history

            score = history.current_sentiment(symbol, days=days, backend=backend)
        except Exception as exc:
            self._log(f"{symbol}: Sentiment nicht verfügbar ({exc}) — Gate offen", "warn")
            return True
        if score is None:
            return True  # keine News = neutral
        used = history.last_backend.get(symbol, backend)
        if used != backend:
            self._log(f"{symbol}: Sentiment-Backend {backend} nicht verfügbar — "
                      f"Fallback {used}", "warn")
        if score < float(self.settings.get("sentiment_min", -0.2)):
            why = ""
            try:  # Claude liefert Begründungen: die negativste Meldung ins Log
                worst = history.recent_scored(symbol, days=days, backend=used).iloc[0]
                why = f" — z.B. \"{str(worst['title'])[:80]}\""
                if isinstance(worst.get("reason"), str) and worst["reason"]:
                    why += f" ({worst['reason']})"
            except Exception:
                pass
            self._log(f"{symbol}: Einstieg blockiert — News-Sentiment {score:+.2f} ({used}) "
                      f"unter Schwelle {self.settings.get('sentiment_min')}{why}")
            return False
        return True
