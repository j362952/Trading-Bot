"""Kurshistorie: eine Datei pro Symbol, inkrementell fortgeschrieben.

Speicherkonzept: data_cache/prices/{symbol}.csv hält die komplette
Tageshistorie ab HISTORY_START, egal welcher Zeitraum gerade angefragt
wird — Anfragen werden aus dieser einen Datei geschnitten. Neue
Handelstage werden angehängt statt alles neu zu laden.

Zwei Fallen beim Anhängen:
- Die letzte gespeicherte Kerze kann unfertig sein (Abruf während des
  Handels). Deshalb überlappt jeder Nachlade-Abruf um einige Tage und
  überschreibt sie.
- Yahoo-Kurse sind dividenden-/splitbereinigt: bei einem Split ändern sich
  auch die ALTEN Kurse. Weicht der Überlapp ab, wird sofort alles neu
  geladen (sonst stünden alte und neue Skala nebeneinander), spätestens
  einmal pro Woche ohnehin.

Der Zeitpunkt des Komplett-Downloads steht in {symbol}.full. Die
Erstellungszeit der CSV taugt dafür nicht: Windows gibt einer gelöschten
und sofort neu angelegten Datei die ALTE Erstellungszeit ("file
tunneling"), unter Linux/macOS ändert sie sich bei jedem Schreiben.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import pandas as pd

from ..config import DATA_CACHE_DIR
from .providers import fetch_daily

PRICE_CACHE_DIR = DATA_CACHE_DIR / "prices"
HISTORY_START = "2010-01-01"          # so weit zurück reicht unsere Historie
STALE_AFTER = timedelta(hours=12)     # danach neue Handelstage nachladen
FULL_REFRESH_AFTER = timedelta(days=7)  # danach komplett neu (Split-Korrekturen)
OVERLAP_ROWS = 5                      # so viele Kerzen werden erneut geholt
ADJUST_TOLERANCE = 1e-3               # größere Abweichung = Split/Dividende


def load_daily(symbol: str, start: str = "2015-01-01", end: str | None = None,
               max_age: timedelta = STALE_AFTER) -> pd.DataFrame:
    """Tageskerzen (OHLCV) für ein Symbol im angefragten Zeitraum.

    max_age: so alt darf der Cache höchstens sein (der Handelszyklus
    verlangt frischere Kurse als ein Backtest)."""
    df = _load_history(symbol, max_age)
    result = df.loc[start:end] if end else df.loc[start:]
    if result.empty:
        raise ValueError(f"Keine Kursdaten für {symbol!r} im Zeitraum ab {start}")
    return result.copy()


def _load_history(symbol: str, max_age: timedelta = STALE_AFTER) -> pd.DataFrame:
    cache_file = PRICE_CACHE_DIR / f"{symbol}.csv"
    if not cache_file.exists():
        return _full_fetch(symbol)

    df = pd.read_csv(cache_file, index_col=0, parse_dates=True)
    df = df[df.index.notna()]  # defekte Zeilen (leeres Datum) verwerfen
    if df.empty:
        return _full_fetch(symbol)

    now = datetime.now()
    if now - _last_full_fetch(symbol) > FULL_REFRESH_AFTER:
        try:
            return _full_fetch(symbol)
        except ValueError:
            return df  # Quelle down — alter Stand bleibt nutzbar

    modified = datetime.fromtimestamp(cache_file.stat().st_mtime)
    if now - modified > max_age:
        overlap = df.iloc[-OVERLAP_ROWS:]
        try:
            fresh = fetch_daily(symbol, start=overlap.index[0].date().isoformat())
        except ValueError:
            fresh = pd.DataFrame()  # Quelle down — alter Stand bleibt nutzbar
        if not fresh.empty:
            fresh = fresh[fresh.index.notna()]
            if _was_readjusted(overlap, fresh):
                try:
                    return _full_fetch(symbol)
                except ValueError:
                    return df  # lieber einen Tag alt als zwei Skalen gemischt
            df = pd.concat([df, fresh])
            df = df[~df.index.duplicated(keep="last")].sort_index()
        _write(cache_file, df)  # aktualisiert mtime, auch wenn nichts Neues kam
    return df


def _was_readjusted(old: pd.DataFrame, fresh: pd.DataFrame) -> bool:
    """Haben sich bereits abgeschlossene Kurse rückwirkend geändert?
    Die letzte alte Kerze zählt nicht mit — sie kann unfertig gewesen sein."""
    common = old.index[:-1].intersection(fresh.index)
    if common.empty:
        return False
    a, b = old.loc[common, "Close"], fresh.loc[common, "Close"]
    return bool(((b / a - 1).abs() > ADJUST_TOLERANCE).any())


def _last_full_fetch(symbol: str) -> datetime:
    stamp = PRICE_CACHE_DIR / f"{symbol}.full"
    try:
        return datetime.fromisoformat(stamp.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):  # Cache aus der Zeit vor dem Zeitstempel
        return datetime.min


def _full_fetch(symbol: str) -> pd.DataFrame:
    df = fetch_daily(symbol, HISTORY_START)
    _write(PRICE_CACHE_DIR / f"{symbol}.csv", df)
    (PRICE_CACHE_DIR / f"{symbol}.full").write_text(
        datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    return df


def _write(cache_file, df: pd.DataFrame) -> None:
    """Atomar schreiben: GUI und Aufgabenplanung teilen sich den Cache."""
    PRICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.tmp")
    df.to_csv(tmp)
    os.replace(tmp, cache_file)
