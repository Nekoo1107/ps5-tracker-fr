"""Modèles de données du tracker PS5 France."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass(frozen=True)
class PS5Offer:
    source: str
    merchant: str
    title: str
    price_eur: Decimal
    url: str
    edition: str  # "digital" | "standard" | "pro" | "unknown"
    is_bundle: bool = False
    in_stock: bool = True
    condition: str = "neuf"  # "neuf" | "reconditionne" | "occasion"
    extra: str = ""
    direct_url: str = ""

    @property
    def product_url(self) -> str:
        return self.direct_url or self.url

    @property
    def is_digital(self) -> bool:
        return self.edition == "digital"

    @property
    def edition_label(self) -> str:
        base = {
            "digital": "PS5 Digital ⭐",
            "standard": "PS5 Standard (Lecteur)",
            "pro": "PS5 Pro",
            "unknown": "PS5",
        }.get(self.edition, "PS5")
        if self.is_bundle:
            return f"{base} [Pack/Bundle]"
        return base

    @property
    def dedup_key(self) -> str:
        norm_title = " ".join(self.title.lower().split())[:100]
        return f"{self.source}|{self.merchant.lower()}|{norm_title}"


@dataclass
class SourceResult:
    source: str
    label: str
    status: str  # "ok" | "blocked_antibot" | "http_error" | "error" | "skipped"
    offers: list[PS5Offer] = field(default_factory=list)
    total_scanned: int = 0
    note: str = ""
