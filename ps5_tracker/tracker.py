#!/usr/bin/env python3
"""Tracker PS5 France (< 700 €, priorité Digital) — multi-marchands & supermarchés.

Exemples :
  .venv/bin/python -m ps5_tracker.tracker --dry-run
  .venv/bin/python -m ps5_tracker.tracker --max-price 700 --loop 15
  .venv/bin/python -m ps5_tracker.tracker --no-browser --dry-run
  .venv/bin/python -m ps5_tracker.tracker --test-notify
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .models import PS5Offer, SourceResult
from .notifier import (
    fetch_telegram_chat_id,
    load_dotenv_files,
    send_offer_alert,
    send_test_notifications,
)
from .scrapers import (
    ALL_SOURCE_NAMES,
    HTTP_SCRAPERS,
    PW_DEDICATED_SCRAPERS,
    PW_GENERIC_SOURCES,
    USER_AGENT,
    scrape_generic_pw,
    scrape_ps_direct_pw,
)
from .storage import AlertStore

BASE_DIR = Path(__file__).resolve().parent
REPO_DIR = BASE_DIR.parent


def _launch_browser(playwright: Any, headless: bool) -> Any:
    """Lance Google Chrome local si présent sur macOS, sinon Chromium Playwright."""
    if os.path.exists("/Applications/Google Chrome.app"):
        try:
            return playwright.chromium.launch(headless=headless, channel="chrome")
        except Exception:
            pass
    return playwright.chromium.launch(headless=headless)


def _run_http_sources(sources: list[str], cfg: dict[str, Any]) -> list[SourceResult]:
    results: list[SourceResult] = []
    if not sources:
        return results
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(sources))) as pool:
        fut_map = {pool.submit(HTTP_SCRAPERS[s], cfg): s for s in sources}
        for fut in concurrent.futures.as_completed(fut_map):
            name = fut_map[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                results.append(SourceResult(name, name, "error", note=str(exc)))
    return results


def _run_browser_sources(sources: list[str], cfg: dict[str, Any]) -> list[SourceResult]:
    results: list[SourceResult] = []
    if not sources:
        return results
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [
            SourceResult(s, s, "skipped", note="Playwright non installé")
            for s in sources
        ]

    try:
        with sync_playwright() as p:
            browser = _launch_browser(p, headless=cfg.get("headless", True))
            context = browser.new_context(
                locale="fr-FR",
                timezone_id="Europe/Paris",
                viewport={"width": 1280, "height": 900},
                user_agent=USER_AGENT,
            )
            page = context.new_page()
            page.set_default_timeout(12000)
            page.set_default_navigation_timeout(12000)
            # Bloquer images/médias/polices pour accélérer le scan
            page.route(
                "**/*.{png,jpg,jpeg,gif,webp,svg,ico,woff,woff2,ttf,mp4,webm}",
                lambda route: route.abort(),
            )
            for name in sources:
                print(f"  [Chrome] Scan {name}...", flush=True)
                try:
                    if name in PW_DEDICATED_SCRAPERS:
                        res = PW_DEDICATED_SCRAPERS[name](page, cfg)
                    elif name in PW_GENERIC_SOURCES:
                        label, url = PW_GENERIC_SOURCES[name]
                        res = scrape_generic_pw(page, name, label, url, cfg)
                    else:
                        continue
                    results.append(res)
                except Exception as exc:
                    results.append(SourceResult(name, name, "error", note=str(exc)))
            context.close()
            browser.close()
    except Exception as exc:
        for name in sources:
            if not any(r.source == name for r in results):
                results.append(SourceResult(name, name, "error", note=f"Navigateur indisponible : {exc}"))
    return results


def _sort_offers(offers: list[PS5Offer], prefer_digital: bool = True) -> list[PS5Offer]:
    """Trie par priorité Digital (si activée), puis par prix croissant."""
    if prefer_digital:
        return sorted(offers, key=lambda o: (0 if o.is_digital else 1, o.price_eur, o.merchant))
    return sorted(offers, key=lambda o: (o.price_eur, o.merchant))


def run_scan(
    cfg: dict[str, Any],
    *,
    dry_run: bool = False,
    only_sources: list[str] | None = None,
    use_browser: bool | None = None,
    json_output: bool = False,
) -> tuple[list[SourceResult], list[PS5Offer]]:
    enabled = only_sources or cfg.get("enabled_sources", ALL_SOURCE_NAMES)
    browser_enabled = cfg.get("use_browser", True) if use_browser is None else use_browser

    http_list = [s for s in enabled if s in HTTP_SCRAPERS]
    pw_list = [s for s in enabled if s in PW_DEDICATED_SCRAPERS or s in PW_GENERIC_SOURCES]

    results: list[SourceResult] = []
    results.extend(_run_http_sources(http_list, cfg))

    if browser_enabled and pw_list:
        results.extend(_run_browser_sources(pw_list, cfg))
    elif pw_list:
        for s in pw_list:
            results.append(SourceResult(s, s, "skipped", note="Mode --no-browser"))

    # Ordonner les résultats dans l'ordre configuré
    order = {name: i for i, name in enumerate(enabled)}
    results.sort(key=lambda r: order.get(r.source, 999))

    # Agréger + dédupliquer les offres trouvées sur ce cycle
    seen: dict[str, PS5Offer] = {}
    digital_only = bool(cfg.get("digital_only", False))
    for res in results:
        for off in res.offers:
            if digital_only and not off.is_digital:
                continue
            existing = seen.get(off.dedup_key)
            if existing is None or off.price_eur < existing.price_eur:
                seen[off.dedup_key] = off

    prefer_digital = cfg.get("preferred_edition", "digital") == "digital"
    offers = _sort_offers(list(seen.values()), prefer_digital=prefer_digital)

    # Stockage SQLite & alertes
    db_path = Path(cfg.get("state_db", "ps5_tracker/data/ps5_alerts.sqlite3"))
    if not db_path.is_absolute():
        db_path = REPO_DIR / db_path
    store = AlertStore(db_path)
    max_price = Decimal(str(cfg.get("max_price_eur", 700)))
    enable_macos = bool(cfg.get("notify_macos", True))

    alerted_count = 0
    cooldown = cfg.get("realert_cooldown_minutes", 25.0)
    for off in offers:
        store.record_seen(off)
        should, prev_price = store.should_alert(off, realert_cooldown_minutes=cooldown)
        if not should:
            continue
        if not dry_run:
            channels = send_offer_alert(
                off,
                max_price=max_price,
                previous_price=prev_price,
                enable_macos=enable_macos,
            )
            store.record_alert(off)
            alerted_count += 1
            if not json_output:
                ch_str = ", ".join(channels) if channels else "terminal uniquement"
                print(f"🚨 ALERTE ENVOYÉE ({ch_str}) : {off.merchant} — {off.price_eur:.2f} € — {off.edition_label}")
    store.close()

    if json_output:
        payload = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "max_price_eur": float(max_price),
            "sources": [
                {
                    "source": r.source,
                    "label": r.label,
                    "status": r.status,
                    "scanned": r.total_scanned,
                    "matches": len(r.offers),
                    "note": r.note,
                }
                for r in results
            ],
            "offers": [
                {
                    "source": o.source,
                    "merchant": o.merchant,
                    "title": o.title,
                    "price_eur": float(o.price_eur),
                    "edition": o.edition,
                    "is_digital": o.is_digital,
                    "is_bundle": o.is_bundle,
                    "in_stock": o.in_stock,
                    "condition": o.condition,
                    "url": o.product_url,
                    "deal_url": o.url,
                }
                for o in offers
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_report(results, offers, max_price, dry_run=dry_run, alerted_count=alerted_count)

    return results, offers


def _print_report(
    results: list[SourceResult],
    offers: list[PS5Offer],
    max_price: Decimal,
    *,
    dry_run: bool,
    alerted_count: int,
) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n==================== SCAN PS5 FRANCE ({now}) ====================")
    print(f"Seuil : <= {max_price:.0f} € | Priorité : PS5 Digital ⭐ | Mode : {'DRY-RUN' if dry_run else 'ACTIF'}\n")

    print("État des sources :")
    for r in results:
        icon = {
            "ok": "✅",
            "blocked_antibot": "🛡️",
            "skipped": "⏭️",
            "http_error": "⚠️",
            "error": "❌",
        }.get(r.status, "•")
        extra = f" ({r.note})" if r.note else ""
        print(f"  {icon} {r.source:14s} | {r.status:15s} | analysés={r.total_scanned:3d} | <={max_price:.0f}€={len(r.offers):2d}{extra}")

    print(f"\nOffres PS5 trouvées <= {max_price:.0f} € ({len(offers)}) :")
    if not offers:
        print("  Aucune console PS5 en stock sous ce seuil sur ce scan.")
    else:
        for i, o in enumerate(offers, 1):
            star = "⭐ " if o.is_digital else "🎮 "
            stock = "En stock" if o.in_stock else "Rupture/Expiré"
            print(f"  {i:2d}. {star}{o.price_eur:6.2f} € | {o.merchant:22s} | {o.edition_label} | {stock} ({o.condition})")
            print(f"      {o.title[:110]}")
            print(f"      {o.product_url}")

    if not dry_run:
        print(f"\nAlertes déclenchées sur ce cycle : {alerted_count}")
    print("=================================================================\n")


def run_fast_session(
    cfg: dict[str, Any],
    *,
    sony_interval_sec: int = 20,
    full_interval_sec: int = 60,
    duration_minutes: float | None = 23.0,
    dry_run: bool = False,
    only_sources: list[str] | None = None,
) -> None:
    """Boucle haute vitesse : garde Chromium ouvert pour Sony Direct FR toutes les ~20 s
    et scanne tous les autres sites HTTP toutes les ~60 s."""
    enabled = only_sources or cfg.get("enabled_sources", ALL_SOURCE_NAMES)
    http_list = [s for s in enabled if s in HTTP_SCRAPERS]
    watch_sony = "ps_direct" in enabled

    db_path = Path(cfg.get("state_db", "ps5_tracker/data/ps5_alerts.sqlite3"))
    if not db_path.is_absolute():
        db_path = REPO_DIR / db_path
    store = AlertStore(db_path)
    max_price = Decimal(str(cfg.get("max_price_eur", 700)))
    enable_macos = bool(cfg.get("notify_macos", True))
    prefer_digital = cfg.get("preferred_edition", "digital") == "digital"
    digital_only = bool(cfg.get("digital_only", False))
    cooldown = cfg.get("realert_cooldown_minutes", 25.0)

    deadline = time.monotonic() + (duration_minutes * 60.0) if duration_minutes else None
    print(
        f"Mode haute vitesse : Sony Direct FR toutes les {sony_interval_sec}s | "
        f"tous les autres sites toutes les {full_interval_sec}s"
        + (f" pendant {duration_minutes:g} min" if duration_minutes else ""),
        flush=True,
    )

    pw_ctx = None
    browser = None
    context = None
    sony_page = None

    def _ensure_sony_page() -> Any:
        nonlocal pw_ctx, browser, context, sony_page
        if sony_page is not None:
            return sony_page
        from playwright.sync_api import sync_playwright

        pw_ctx = sync_playwright().start()
        browser = _launch_browser(pw_ctx, headless=cfg.get("headless", True))
        context = browser.new_context(
            locale="fr-FR",
            timezone_id="Europe/Paris",
            viewport={"width": 1280, "height": 900},
            user_agent=USER_AGENT,
        )
        sony_page = context.new_page()
        sony_page.set_default_timeout(15000)
        sony_page.set_default_navigation_timeout(15000)
        sony_page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,ico,woff,woff2,ttf,mp4,webm}",
            lambda route: route.abort(),
        )
        return sony_page

    def _close_browser() -> None:
        nonlocal pw_ctx, browser, context, sony_page
        for obj in (context, browser, pw_ctx):
            if obj is not None:
                try:
                    obj.close() if hasattr(obj, "close") else obj.stop()
                except Exception:
                    pass
        pw_ctx = browser = context = sony_page = None

    last_full_scan = 0.0
    tick = 0

    try:
        while True:
            tick += 1
            t0 = time.monotonic()
            cycle_results: list[SourceResult] = []
            do_full = (t0 - last_full_scan) >= full_interval_sec or tick == 1

            # Lancer le scan HTTP en parallèle du reload Sony Direct si c'est un cycle complet
            http_future = None
            pool = None
            if do_full and http_list:
                last_full_scan = t0
                pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                http_future = pool.submit(_run_http_sources, http_list, cfg)

            if watch_sony:
                try:
                    pg = _ensure_sony_page()
                    s_res = scrape_ps_direct_pw(pg, cfg, reload_only=(tick > 1))
                    cycle_results.append(s_res)
                except Exception as exc:
                    cycle_results.append(SourceResult("ps_direct", "PlayStation Direct FR", "error", note=str(exc)))
                    _close_browser()

            if http_future is not None:
                try:
                    cycle_results.extend(http_future.result(timeout=45))
                except Exception as exc:
                    cycle_results.append(SourceResult("http", "HTTP", "error", note=str(exc)))
                if pool is not None:
                    pool.shutdown(wait=False)

            seen: dict[str, PS5Offer] = {}
            for r in cycle_results:
                for off in r.offers:
                    if digital_only and not off.is_digital:
                        continue
                    prev = seen.get(off.dedup_key)
                    if prev is None or off.price_eur < prev.price_eur:
                        seen[off.dedup_key] = off

            offers = _sort_offers(list(seen.values()), prefer_digital=prefer_digital)
            alerted = 0
            for off in offers:
                store.record_seen(off)
                should, prev_price = store.should_alert(off, realert_cooldown_minutes=cooldown)
                if not should:
                    continue
                if not dry_run:
                    channels = send_offer_alert(
                        off,
                        max_price=max_price,
                        previous_price=prev_price,
                        enable_macos=enable_macos,
                    )
                    store.record_alert(off)
                    alerted += 1
                    ch_str = ", ".join(channels) if channels else "terminal"
                    print(f"🚨 ALERTE ENVOYÉE ({ch_str}) : {off.merchant} — {off.price_eur:.2f} € — {off.product_url}", flush=True)

            if do_full or offers or tick == 1:
                _print_report(cycle_results, offers, max_price, dry_run=dry_run, alerted_count=alerted)
            else:
                now = datetime.now().strftime("%H:%M:%S")
                s_summary = " | ".join(f"{r.source}:{r.status}({r.total_scanned}, <=700={len(r.offers)})" for r in cycle_results)
                print(f"[{now}] tick #{tick:02d} fast-check -> {s_summary}", flush=True)

            if deadline is not None and time.monotonic() >= deadline:
                print("Fin de session haute vitesse atteinte, arrêt propre.", flush=True)
                break

            elapsed = time.monotonic() - t0
            wait = max(3.0, sony_interval_sec - elapsed)
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 3.0:
                    print("Fin de session haute vitesse atteinte, arrêt propre.", flush=True)
                    break
                wait = min(wait, rem)
            time.sleep(wait)
    except KeyboardInterrupt:
        print("\nArrêt demandé.")
    finally:
        _close_browser()
        store.close()


def _interactive_setup_telegram() -> bool:
    """Assistant interactif en 2 étapes : colle le token -> récupère le chat_id -> écrit .env."""
    print("\n=== Configuration Telegram PS5 ===")
    token = input("1. Colle ton token @BotFather puis appuie sur Entrée : ").strip().strip("'\"")
    if not token or ":" not in token:
        print("Token invalide (il doit contenir ':').")
        return False

    chat_id = None
    try:
        chat_id = fetch_telegram_chat_id(token)
    except Exception as exc:
        print(f"Impossible de joindre Telegram avec ce token : {exc}")
        return False

    while not chat_id:
        input(
            "2. Ouvre ton bot dans Telegram, envoie-lui un message (ex: salut), "
            "puis appuie sur Entrée ici..."
        )
        try:
            chat_id = fetch_telegram_chat_id(token)
        except Exception as exc:
            print(f"Erreur Telegram : {exc}")
            return False
        if not chat_id:
            print("Aucun message reçu pour l'instant. Vérifie que tu as bien envoyé un message au bon bot.")

    env_path = REPO_DIR / ".env"
    existing_lines: list[str] = []
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(("TELEGRAM_BOT_TOKEN=", "TELEGRAM_CHAT_ID=")):
                continue
            existing_lines.append(line)
    existing_lines.append(f'TELEGRAM_BOT_TOKEN="{token}"')
    existing_lines.append(f'TELEGRAM_CHAT_ID="{chat_id}"')
    env_path.write_text("\n".join(existing_lines).strip() + "\n", encoding="utf-8")

    os.environ["TELEGRAM_BOT_TOKEN"] = token
    os.environ["TELEGRAM_CHAT_ID"] = chat_id
    print(f"\n✅ Enregistré dans {env_path} (chat_id={chat_id})")
    channels = send_test_notifications(enable_macos=True)
    print(f"✅ Message de test envoyé via : {', '.join(channels)}")
    return True


def main() -> None:
    load_dotenv_files([BASE_DIR / ".env", REPO_DIR / ".env"])

    parser = argparse.ArgumentParser(
        description="Tracker PS5 France (< 700 €, priorité Digital) sur marchands & supermarchés."
    )
    parser.add_argument(
        "--config",
        default=str(BASE_DIR / "config.json"),
        help="Chemin vers config.json (défaut: ps5_tracker/config.json)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Affiche les offres sans envoyer d'alertes")
    parser.add_argument("--max-price", type=float, help="Prix max en € (défaut: 700)")
    parser.add_argument("--min-price", type=float, help="Prix min en € pour filtrer les accessoires (défaut: 250)")
    parser.add_argument("--digital-only", action="store_true", help="Ne garder que les PS5 Digital")
    parser.add_argument("--all-stock", action="store_true", help="Inclure aussi les annonces en rupture / expirées")
    parser.add_argument("--no-browser", action="store_true", help="Mode rapide HTTP uniquement (sans Chrome)")
    parser.add_argument("--source", action="append", choices=ALL_SOURCE_NAMES, help="Limiter à une ou plusieurs sources")
    parser.add_argument("--loop", type=float, nargs="?", const=15.0, help="Boucle continue (intervalle en minutes, défaut 15)")
    parser.add_argument("--interval-seconds", type=int, help="Intervalle en secondes en mode boucle (ex: 60)")
    parser.add_argument("--fast-sony-seconds", type=int, help="Mode haute vitesse : garde Chromium ouvert et scanne Sony Direct toutes les N secondes (ex: 20)")
    parser.add_argument("--duration-minutes", type=float, help="Durée maximale de la boucle en minutes (ex: 23 pour GitHub Actions)")
    parser.add_argument("--json", action="store_true", help="Sortie JSON")
    parser.add_argument("--test-notify", action="store_true", help="Envoyer une alerte de test")
    parser.add_argument("--setup-telegram", action="store_true", help="Assistant simple pour configurer Telegram")

    args = parser.parse_args()

    if args.setup_telegram:
        ok = _interactive_setup_telegram()
        sys.exit(0 if ok else 1)

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"Erreur : fichier de config introuvable : {cfg_path}", file=sys.stderr)
        sys.exit(1)

    with open(cfg_path, encoding="utf-8") as f:
        cfg: dict[str, Any] = json.load(f)

    if args.test_notify:
        channels = send_test_notifications(enable_macos=bool(cfg.get("notify_macos", True)))
        print(f"Notification de test envoyée via : {', '.join(channels) if channels else 'aucun canal'}")
        sys.exit(0 if channels else 1)

    if args.max_price is not None:
        cfg["max_price_eur"] = args.max_price
    if args.min_price is not None:
        cfg["min_price_eur"] = args.min_price
    if args.digital_only:
        cfg["digital_only"] = True
    if args.all_stock:
        cfg["only_in_stock"] = False

    use_browser = False if args.no_browser else cfg.get("use_browser", True)

    if args.fast_sony_seconds is not None:
        run_fast_session(
            cfg,
            sony_interval_sec=max(10, int(args.fast_sony_seconds)),
            full_interval_sec=max(30, int(args.interval_seconds or 60)),
            duration_minutes=args.duration_minutes,
            dry_run=args.dry_run,
            only_sources=args.source,
        )
        return

    if args.loop is not None or args.interval_seconds is not None:
        if args.interval_seconds is not None:
            sleep_sec = max(15, int(args.interval_seconds))
            label = f"{sleep_sec} s"
        else:
            interval_min = args.loop if args.loop and args.loop > 0 else float(cfg.get("interval_minutes", 15))
            sleep_sec = max(15, int(interval_min * 60))
            label = f"{interval_min:g} min"
        deadline = time.monotonic() + (args.duration_minutes * 60.0) if args.duration_minutes else None
        dur_txt = f" pendant {args.duration_minutes:g} min" if args.duration_minutes else ""
        print(f"Mode surveillance continue : scan toutes les {label}{dur_txt} (Ctrl+C pour arrêter).", flush=True)
        while True:
            cycle_start = time.monotonic()
            try:
                run_scan(
                    cfg,
                    dry_run=args.dry_run,
                    only_sources=args.source,
                    use_browser=use_browser,
                    json_output=args.json,
                )
            except KeyboardInterrupt:
                print("\nArrêt demandé.")
                break
            except Exception as exc:
                print(f"Erreur durant le cycle : {exc}", file=sys.stderr, flush=True)

            if deadline is not None and time.monotonic() >= deadline:
                print("Durée de session atteinte, arrêt propre.", flush=True)
                break
            elapsed = time.monotonic() - cycle_start
            wait = max(5.0, sleep_sec - elapsed)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 5.0:
                    print("Durée de session atteinte, arrêt propre.", flush=True)
                    break
                wait = min(wait, remaining)
            try:
                time.sleep(wait)
            except KeyboardInterrupt:
                print("\nArrêt demandé.")
                break
    else:
        run_scan(
            cfg,
            dry_run=args.dry_run,
            only_sources=args.source,
            use_browser=use_browser,
            json_output=args.json,
        )


if __name__ == "__main__":
    main()
