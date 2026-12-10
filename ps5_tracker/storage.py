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

    def get_last_alerted_price(self, offer: PS5Offer) -> Decimal | None:
        row = self.conn.execute(
            "SELECT price FROM alerts WHERE key = ?",
            (offer.dedup_key,),
        ).fetchone()
        return Decimal(row[0]) if row else None

    def should_alert(self, offer: PS5Offer) -> tuple[bool, Decimal | None]:
        """Retourne (True, previous_price) si nouvelle offre ou baisse de prix."""
        old = self.get_last_alerted_price(offer)
        if old is None:
            return True, None
        if offer.price_eur < old:
            return True, old
        return False, old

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
