"""Tests unitaires pour le tracker PS5 France."""
from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from ps5_tracker.classifier import (
    detect_condition,
    detect_edition,
    detect_in_stock,
    is_official_seller,
    is_ps5_console,
    parse_eur_price,
)
from ps5_tracker.models import PS5Offer
from ps5_tracker.storage import AlertStore
from ps5_tracker.tracker import _sort_offers


class TestPriceParser(unittest.TestCase):
    def test_french_formats(self) -> None:
        self.assertEqual(parse_eur_price("599,99 €"), Decimal("599.99"))
        self.assertEqual(parse_eur_price("599€99"), Decimal("599.99"))
        self.assertEqual(parse_eur_price("599 €"), Decimal("599.00"))
        self.assertEqual(parse_eur_price("1 049,00€"), Decimal("1049.00"))
        self.assertEqual(parse_eur_price("1,232.90 €"), Decimal("1232.90"))
        self.assertEqual(parse_eur_price("€649,99"), Decimal("649.99"))
        self.assertIsNone(parse_eur_price("Prix non communiqué"))


class TestClassifier(unittest.TestCase):
    def test_accepts_valid_consoles_under_700(self) -> None:
        cases = [
            ("Console PlayStation 5 Édition Numérique (Modèle - Slim) (PS5)", Decimal("599.99"), "digital", False),
            ("Sony PlayStation 5 Slim Digital Edition + Fortnite Flowering Chaos", Decimal("549.99"), "digital", True),
            ("Console PS5 Standard Châssis E 1 To", Decimal("649.00"), "standard", False),
            ("Pack Console PS5 Slim + Manette sans fil DualSense", Decimal("669.99"), "unknown", True),
            ("Console PlayStation 5 Pro 2 To", Decimal("699.99"), "pro", False),
        ]
        for title, price, expected_ed, expected_bundle in cases:
            ok, reason = is_ps5_console(title, price_eur=price)
            self.assertTrue(ok, f"Devrait accepter {title!r} ({reason})")
            ed, bundle = detect_edition(title)
            self.assertEqual(ed, expected_ed, f"Edition attendue pour {title!r}")
            self.assertEqual(bundle, expected_bundle, f"Bundle attendu pour {title!r}")

    def test_rejects_accessories_portal_vr_broken_and_over_budget(self) -> None:
        rejected = [
            ("SONY Console PlayStation Portal Lecteur à distance", Decimal("249.99")),
            ("Manette sans fil DualSense PS5 Blanche", Decimal("69.99")),
            ("Casque de Réalité Virtuelle pour PlayStation 5 - Sony PlayStation VR2", Decimal("349.00")),
            ("Lecteur de disque Ultra HD Blu-Ray pour console PS5 Slim", Decimal("119.99")),
            ("Façades pour console PS5 Slim Cobalt", Decimal("299.00")),
            ("Console PS5 Digital HS pour pièces", Decimal("280.00")),
            ("Boîte vide console PlayStation 5 Slim", Decimal("260.00")),
            ("Console Nintendo Switch 2", Decimal("399.00")),
            ("Console PlayStation 5 Slim Édition Numérique", Decimal("899.00")),
        ]
        for title, price in rejected:
            ok, _ = is_ps5_console(title, price_eur=price)
            self.assertFalse(ok, f"Devrait rejeter {title!r} à {price} €")

    def test_stock_and_condition(self) -> None:
        self.assertTrue(detect_in_stock("En stock - Livraison demain"))
        self.assertFalse(detect_in_stock("Dispo web : Rupture"))
        self.assertFalse(detect_in_stock("Actuellement indisponible"))
        self.assertFalse(detect_in_stock("https://schema.org/OutOfStock"))
        self.assertEqual(detect_condition("Console PS5 Slim reconditionnée"), "reconditionne")
        self.assertEqual(detect_condition("Console PS5 occasion"), "occasion")
        self.assertEqual(detect_condition("Console PS5 Slim Digital"), "neuf")

    def test_official_seller_filter(self) -> None:
        self.assertTrue(is_official_seller("E.Leclerc", expected_merchant="E.Leclerc"))
        self.assertTrue(is_official_seller("Auchan", expected_merchant="Auchan"))
        self.assertTrue(is_official_seller("LDLC", expected_merchant="LDLC"))
        self.assertTrue(is_official_seller("Amazon.fr"))
        self.assertFalse(is_official_seller("Jeux Video Du Net", expected_merchant="E.Leclerc"))
        self.assertFalse(is_official_seller("Multishop", expected_merchant="Auchan"))
        self.assertFalse(is_official_seller("Auchan (Multishop)"))
        self.assertFalse(is_official_seller("Amazon.fr", title="Console PS5 Digital (vendeur tiers)"))


class TestStoreAndSorting(unittest.TestCase):
    def test_dedup_and_price_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = AlertStore(Path(tmp) / "test.sqlite3")
            o1 = PS5Offer("leclerc", "E.Leclerc", "Console PS5 Slim Digital", Decimal("599.99"), "https://x/1", "digital")
            self.assertEqual(store.should_alert(o1), (True, None))
            store.record_alert(o1)
            self.assertEqual(store.should_alert(o1), (False, Decimal("599.99")))

            o2 = PS5Offer("leclerc", "E.Leclerc", "Console PS5 Slim Digital", Decimal("549.99"), "https://x/1", "digital")
            self.assertEqual(store.should_alert(o2), (True, Decimal("599.99")))
            store.record_alert(o2)
            # Simule une 2ème vague 30 min plus tard au même prix -> doit ré-alerter
            store.conn.execute("UPDATE alerts SET sent_at = datetime('now', '-30 minutes')")
            store.conn.commit()
            self.assertEqual(store.should_alert(o2, realert_cooldown_minutes=25.0), (True, None))
            store.close()

    def test_digital_priority_sorting(self) -> None:
        std = PS5Offer("a", "Auchan", "PS5 Standard", Decimal("549.00"), "https://a", "standard")
        dig = PS5Offer("b", "Carrefour", "PS5 Digital", Decimal("599.00"), "https://b", "digital")
        dig_cheap = PS5Offer("c", "E.Leclerc", "PS5 Digital", Decimal("499.00"), "https://c", "digital")
        ordered = _sort_offers([std, dig, dig_cheap], prefer_digital=True)
        self.assertEqual([o.merchant for o in ordered], ["E.Leclerc", "Carrefour", "Auchan"])


if __name__ == "__main__":
    unittest.main()
