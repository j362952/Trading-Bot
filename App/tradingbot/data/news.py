"""Nachrichten je Aktie (Yahoo Finance, Ersatz: Google News) mit Append-only-Archiv.

Yahoo liefert nur die jüngsten ~10-20 Meldungen und kein Archiv. Deshalb
archiviert jeder Abruf die Schlagzeilen in data_cache/news/{symbol}.csv —
mit Zeitstempel, dedupliziert, nie überschrieben. So wächst mit jedem Lauf
eine eigene News-Historie, die spätere Backtests ohne Look-Ahead-Bias
erlaubt (man weiß, WANN eine Meldung bekannt wurde).

Liefert Yahoo nichts (kommt je nach yfinance-Version vor), springt der
RSS-Feed von Google News ein. FETCH_STATS zählt je Quelle Treffer und
Fehler, damit ein stiller Ausfall auffällt.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from collections import Counter

import pandas as pd
import requests

from ..config import DATA_CACHE_DIR

NEWS_CACHE_DIR = DATA_CACHE_DIR / "news"

COLUMNS = ["published", "title", "publisher", "link"]

GOOGLE_NEWS_URL = "https://news.google.com/rss/search"
# Titel, bei denen der Firmenname allein die falsche Firma trifft
GOOGLE_QUERY_OVERRIDES = {"MRK.DE": "Merck KGaA"}  # sonst: Merck & Co. (USA)

FETCH_STATS: Counter = Counter()  # z.B. {"yahoo": 12, "google": 3, "yahoo-error": 1}

log = logging.getLogger(__name__)


def load_news(symbol: str, max_age_days: int = 14) -> pd.DataFrame:
    """Frische News holen, ins Archiv mergen, die letzten max_age_days liefern."""
    fresh = _fetch_yahoo_news(symbol)
    if fresh.empty:
        fresh = _fetch_google_news(symbol, max_age_days)
    archive = _merge_into_archive(symbol, fresh)
    if archive.empty:
        return archive
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=max_age_days)
    return archive[archive["published"] >= cutoff].reset_index(drop=True)


def _fetch_yahoo_news(symbol: str) -> pd.DataFrame:
    try:
        import yfinance as yf

        items = yf.Ticker(symbol).news or []
    except Exception as exc:
        FETCH_STATS["yahoo-error"] += 1
        log.warning("%s: Yahoo-News fehlgeschlagen (%s)", symbol, exc)
        items = []
    rows = [row for item in items if (row := _normalize(item)) is not None]
    FETCH_STATS["yahoo"] += len(rows)
    return pd.DataFrame(rows, columns=COLUMNS)


def _company_name(symbol: str) -> str | None:
    """Firmenname aus dem Daten-Hub (nur lesend); None, wenn unbekannt."""
    import sqlite3

    from .hub import HUB_PATH

    try:
        conn = sqlite3.connect(f"file:{HUB_PATH.as_posix()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT name FROM companies WHERE symbol = ?",
                               (symbol,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def _fetch_google_news(symbol: str, max_age_days: int = 14) -> pd.DataFrame:
    name = GOOGLE_QUERY_OVERRIDES.get(symbol) or _company_name(symbol)
    query = f'"{name}"' if name else f"{symbol.split('.')[0]} stock"
    try:
        resp = requests.get(
            GOOGLE_NEWS_URL, timeout=20, headers={"User-Agent": "Mozilla/5.0"},
            params={"q": f"{query} when:{max_age_days}d", "hl": "en-US",
                    "gl": "US", "ceid": "US:en"})
        resp.raise_for_status()
        df = parse_google_rss(resp.content)
    except Exception as exc:
        FETCH_STATS["google-error"] += 1
        log.warning("%s: Google News fehlgeschlagen (%s)", symbol, exc)
        return pd.DataFrame(columns=COLUMNS)
    FETCH_STATS["google"] += len(df)
    return df


def parse_google_rss(xml: bytes | str) -> pd.DataFrame:
    """RSS von Google News → gemeinsames Schema. Google hängt den Verlag an
    den Titel ("Schlagzeile - Reuters"); das wird wieder abgetrennt."""
    rows = []
    for item in ET.fromstring(xml).iter("item"):
        title = (item.findtext("title") or "").strip()
        published = pd.to_datetime(item.findtext("pubDate"), utc=True, errors="coerce")
        if not title or pd.isna(published):
            continue
        publisher = (item.findtext("source") or "").strip()
        if publisher:
            title = title.removesuffix(f" - {publisher}").strip()
        rows.append({"published": published, "title": title, "publisher": publisher,
                     "link": (item.findtext("link") or "").strip()})
    return pd.DataFrame(rows, columns=COLUMNS)


def _normalize(item: dict) -> dict | None:
    """Bringt beide yfinance-News-Formate (alt: flach, neu: unter 'content')
    auf ein einheitliches Schema."""
    content = item.get("content") if isinstance(item.get("content"), dict) else item

    title = content.get("title")
    if not title:
        return None

    timestamp = content.get("pubDate") or item.get("providerPublishTime")
    if timestamp is None:
        return None
    if isinstance(timestamp, (int, float)):
        published = pd.Timestamp(timestamp, unit="s", tz="UTC")
    else:
        published = pd.Timestamp(timestamp)
        published = published.tz_localize("UTC") if published.tz is None else published.tz_convert("UTC")

    provider = content.get("provider")
    publisher = provider.get("displayName") if isinstance(provider, dict) else item.get("publisher", "")

    url = content.get("canonicalUrl")
    link = url.get("url") if isinstance(url, dict) else item.get("link", "")

    return {"published": published, "title": str(title).strip(), "publisher": publisher or "", "link": link or ""}


def _merge_into_archive(symbol: str, fresh: pd.DataFrame) -> pd.DataFrame:
    archive_file = NEWS_CACHE_DIR / f"{symbol}.csv"

    old = pd.DataFrame(columns=COLUMNS)
    if archive_file.exists():
        old = pd.read_csv(archive_file)
        # ISO8601: Zeitstempel mit und ohne Sekundenbruchteile dürfen gemischt sein
        old["published"] = pd.to_datetime(old["published"], utc=True, format="ISO8601")

    frames = [f for f in (old, fresh) if not f.empty]
    if not frames:
        return old
    merged = pd.concat(frames, ignore_index=True)
    merged = (
        merged.drop_duplicates(subset=["title"])
        .sort_values("published", ascending=False)
        .reset_index(drop=True)
    )

    NEWS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    merged.to_csv(archive_file, index=False)
    return merged
