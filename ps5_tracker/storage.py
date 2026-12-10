"""Persistance SQLite anti-doublon et historique des prix PS5."""
from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

from .models import PS5Offer


class AlertStore:
    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                key TEXT PRIMARY KEY,
                price TEXT NOT NULL,
                merchant TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                edition TEXT NOT NULL,
                sent_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                price TEXT NOT NULL,
                merchant TEXT NOT NULL,
                edition TEXT NOT NULL,
                in_stock INTEGER NOT NULL,
                seen_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def get_last_alert(self, offer: PS5Offer) -> tuple[Decimal, float] | None:
        """Retourne (prix, age_en_minutes) de la dernière alerte pour cette offre."""
        row = self.conn.execute(
            "SELECT price, (julianday('now') - julianday(sent_at)) * 1440.0 FROM alerts WHERE key = ?",
            (offer.dedup_key,),
        ).fetchone()
        if not row:
            return None
        return Decimal(row[0]), float(row[1] or 0.0)

    def get_last_alerted_price(self, offer: PS5Offer) -> Decimal | None:
        info = self.get_last_alert(offer)
        return info[0] if info else None

    def should_alert(
        self,
        offer: PS5Offer,
        *,
        realert_cooldown_minutes: float | None = 25.0,
    ) -> tuple[bool, Decimal | None]:
        """Retourne (True, previous_price) si nouvelle offre, baisse de prix, ou nouvelle vague après cooldown."""
        info = self.get_last_alert(offer)
        if info is None:
            return True, None
        old_price, age_min = info
        if offer.price_eur < old_price:
            return True, old_price
        if realert_cooldown_minutes is not None and age_min >= realert_cooldown_minutes:
            return True, None
        return False, old_price

    def record_alert(self, offer: PS5Offer) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO alerts (key, price, merchant, title, url, edition, sent_at)
            VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                offer.dedup_key,
                f"{offer.price_eur:.2f}",
                offer.merchant,
                offer.title,
                offer.url,
                offer.edition,
            ),
        )
        self.conn.commit()

    def record_seen(self, offer: PS5Offer) -> None:
        self.conn.execute(
            """
            INSERT INTO price_history (key, price, merchant, edition, in_stock, seen_at)
            VALUES (?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                offer.dedup_key,
                f"{offer.price_eur:.2f}",
                offer.merchant,
                offer.edition,
                1 if offer.in_stock else 0,
            ),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
