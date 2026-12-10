"""Scrapers multi-sources pour trouver une PS5 < 700 € en France.

Combine :
- Sources HTTP directes ultra-rapides (E.Leclerc, Auchan, LDLC, Materiel.net,
  Electro Dépôt, PlayStation Direct FR, ChocoBonPlan, Dealabs)
- Sources navigateur Chrome via Playwright (Carrefour, Amazon.fr, Cdiscount, Idealo,
  et marchands optionnels Fnac/Darty/Boulanger/Micromania/Cultura/Back Market)

Respecte strictement les protections anti-bot : aucun contournement de CAPTCHA.
En cas de blocage anti-bot/CAPTCHA, la source est marquée `blocked_antibot` proprement.
"""
from __future__ import annotations

import html as html_lib
import json
import os
import re
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

from .classifier import (
    detect_condition,
    detect_edition,
    detect_in_stock,
    is_official_seller,
    is_ps5_console,
    parse_eur_price,
    parse_numeric_price,
)
from .models import PS5Offer, SourceResult

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

HTTP_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}

ANTIBOT_MARKERS = (
    "just a moment",
    "un instant…",
    "un instant...",
    "attention required",
    "access denied",
    "geo.captcha-delivery.com",
    "please verify you are a human",
    "verify you are human",
    "robot check",
    "are you a robot",
    "challenge-platform",
    "cf-browser-verification",
)

KNOWN_MERCHANTS = [
    ("carrefour", "Carrefour"),
    ("leclerc", "E.Leclerc"),
    ("auchan", "Auchan"),
    ("intermarche", "Intermarché"),
    ("intermarché", "Intermarché"),
    ("super u", "Système U"),
    ("courses u", "Système U"),
    ("hyper u", "Système U"),
    ("fnac", "Fnac"),
    ("darty", "Darty"),
    ("boulanger", "Boulanger"),
    ("amazon", "Amazon.fr"),
    ("cdiscount", "Cdiscount"),
    ("micromania", "Micromania"),
    ("cultura", "Cultura"),
    ("ldlc", "LDLC"),
    ("materiel.net", "Materiel.net"),
    ("electro depot", "Electro Dépôt"),
    ("electro dépôt", "Electro Dépôt"),
    ("playstation direct", "PlayStation Direct"),
    ("direct.playstation", "PlayStation Direct"),
    ("back market", "Back Market"),
    ("conforama", "Conforama"),
    ("but", "But"),
    ("ubaldi", "Ubaldi"),
    ("rue du commerce", "Rue du Commerce"),
]


class BlockedError(Exception):
    """Levée lorsqu'un site renvoie un défi anti-bot / CAPTCHA."""


def _ssl_context() -> ssl.SSLContext:
    cafile = "/etc/ssl/cert.pem" if os.path.exists("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


def _strip_tags(fragment: str) -> str:
    clean = re.sub(r"<script.*?</script>|<style.*?</style>", " ", fragment, flags=re.S | re.I)
    clean = re.sub(r"<[^>]+>", " ", clean)
    return re.sub(r"\s+", " ", html_lib.unescape(clean)).strip()


def _is_antibot_page(text: str, status: int = 200) -> bool:
    low = text.lower()
    if status in (403, 429, 503) and len(text) < 60_000:
        return True
    if len(text) < 60_000:
        for marker in ANTIBOT_MARKERS:
            if marker in low:
                return True
    title_m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    if title_m:
        t = title_m.group(1).strip().lower()
        if any(k in t for k in ("just a moment", "un instant", "access denied", "robot check", "attention required")):
            return True
    return False


def http_get(url: str, timeout: int = 15, retries: int = 1) -> str:
    req = urllib.request.Request(url, headers=HTTP_HEADERS)
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                if _is_antibot_page(raw, resp.status):
                    raise BlockedError("Page protégée par anti-bot / CAPTCHA")
                return raw
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read(4000).decode("utf-8", errors="ignore")
            except Exception:
                pass
            if exc.code in (403, 429, 503) or _is_antibot_page(body, exc.code):
                raise BlockedError(f"HTTP {exc.code} (anti-bot)") from exc
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                import time
                time.sleep(0.6)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _guess_merchant_from_text(text: str, default: str) -> str:
    low = text.lower()
    for needle, label in KNOWN_MERCHANTS:
        if re.search(rf"\b{re.escape(needle)}\b", low):
            return label
    return default


def _resolve_redirect_url(url: str, timeout: int = 8) -> str:
    """Résout un lien court vers l'URL directe de la page produit marchand si possible."""
    if not url:
        return url
    try:
        req = urllib.request.Request(url, headers=HTTP_HEADERS, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            final_url = resp.geturl()
            if final_url and final_url.startswith("http"):
                return final_url
    except Exception:
        pass
    return url


def _build_offer(
    *,
    source: str,
    merchant: str,
    title: str,
    price_eur: Decimal | None,
    url: str,
    in_stock: bool,
    cfg: dict[str, Any],
    extra: str = "",
    direct_url: str = "",
) -> PS5Offer | None:
    if price_eur is None:
        return None
    min_price = Decimal(str(cfg.get("min_price_eur", 250)))
    max_price = Decimal(str(cfg.get("max_price_eur", 700)))
    ok, _ = is_ps5_console(title, price_eur=price_eur, min_price=min_price, max_price=max_price)
    if not ok:
        return None
    if cfg.get("only_in_stock", True) and not in_stock:
        return None
    if cfg.get("only_official_seller", True) and not is_official_seller(merchant, title=title):
        return None
    condition = detect_condition(title, extra)
    if cfg.get("exclude_used", False) and condition == "occasion":
        return None
    edition, is_bundle = detect_edition(title)
    return PS5Offer(
        source=source,
        merchant=merchant,
        title=" ".join(title.split()),
        price_eur=price_eur.quantize(Decimal("0.01")),
        url=url,
        edition=edition,
        is_bundle=is_bundle,
        in_stock=in_stock,
        condition=condition,
        extra=extra,
        direct_url=direct_url or url,
    )


def _extract_jsonld_offers(
    html_text: str,
    *,
    source: str,
    default_merchant: str,
    base_url: str,
    cfg: dict[str, Any],
) -> tuple[list[PS5Offer], int]:
    """Extraction générique Schema.org JSON-LD (Product / ItemList / Offer)."""
    offers: list[PS5Offer] = []
    scanned = 0
    scripts = re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html_text, re.S | re.I)

    def walk(node: Any) -> None:
        nonlocal scanned
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        if "@graph" in node:
            walk(node["@graph"])
        if "itemListElement" in node:
            walk(node["itemListElement"])
        if "hasVariant" in node:
            walk(node["hasVariant"])
        if "item" in node and isinstance(node["item"], dict):
            walk(node["item"])

        ntype = str(node.get("@type", "")).lower()
        if "product" in ntype:
            name = str(node.get("name", "")).strip()
            prod_url = urljoin(base_url, str(node.get("url") or node.get("@id") or base_url))
            raw_offers = node.get("offers")
            if isinstance(raw_offers, dict):
                raw_offers = [raw_offers]
            elif not isinstance(raw_offers, list):
                raw_offers = []
            for ro in raw_offers:
                if not isinstance(ro, dict):
                    continue
                scanned += 1
                price = parse_numeric_price(ro.get("price") or ro.get("lowPrice"))
                avail = str(ro.get("availability", ""))
                in_stock = detect_in_stock(avail) if avail else True
                seller = ro.get("seller")
                merchant = default_merchant
                if isinstance(seller, dict) and seller.get("name"):
                    merchant = str(seller["name"]).strip()
                offer_url = urljoin(base_url, str(ro.get("url") or prod_url))
                built = _build_offer(
                    source=source,
                    merchant=merchant,
                    title=name,
                    price_eur=price,
                    url=offer_url,
                    in_stock=in_stock,
                    cfg=cfg,
                )
                if built:
                    offers.append(built)

    for raw in scripts:
        try:
            data = json.loads(raw.strip())
            walk(data)
        except Exception:
            continue
    return offers, scanned


# ---------------------------------------------------------------------------
# 1. SCRAPERS HTTP DIRECTS (ultra-rapides, sans navigateur)
# ---------------------------------------------------------------------------


def scrape_leclerc(cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.e.leclerc/cat/consoles-ps5"
    try:
        raw = http_get(url)
    except BlockedError as exc:
        return SourceResult("leclerc", "E.Leclerc", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("leclerc", "E.Leclerc", "error", note=str(exc))

    text = html_lib.unescape(raw)
    cards = re.split(r"data-product-card(?:\s|>)", text)[1:]
    offers: list[PS5Offer] = []
    scanned = 0

    for card in cards:
        chunk = card[:6000]
        href_m = re.search(r'href="(/fp/[^"]+)"', chunk)
        title_m = re.search(r'data-product-card-title[^>]*title="([^"]+)"', chunk) or re.search(
            r'title="([^"]{10,})"', chunk
        )
        if not href_m or not title_m:
            continue
        rel_url, title = href_m.group(1), title_m.group(1)

        scanned += 1
        # Ignorer les prix barrés ("Prix barré") et chercher le prix courant
        clean_chunk = re.sub(r'<div[^>]+price-striked[^>]*>.*?</div>', " ", chunk, flags=re.S)
        # Leclerc affiche souvent "649" et ",99€" dans deux spans séparés
        price_m = re.search(r'class="eFswq"[^>]*>\s*([\d\s\u00a0\u202f]+)\s*</span>.*?(\d{2})\s*€', clean_chunk, re.S)
        if price_m:
            whole = re.sub(r"[\s\u00a0\u202f]+", "", price_m.group(1))
            price = parse_numeric_price(f"{whole}.{price_m.group(2)}")
        else:
            price = parse_eur_price(_strip_tags(clean_chunk))

        plain = _strip_tags(chunk)
        in_stock = detect_in_stock(plain)
        built = _build_offer(
            source="leclerc",
            merchant="E.Leclerc",
            title=title,
            price_eur=price,
            url=urljoin("https://www.e.leclerc", rel_url),
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            offers.append(built)

    return SourceResult("leclerc", "E.Leclerc", "ok", offers=offers, total_scanned=scanned)


def scrape_auchan(cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.auchan.fr/recherche?text=console+ps5"
    try:
        raw = http_get(url)
    except BlockedError as exc:
        return SourceResult("auchan", "Auchan", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("auchan", "Auchan", "error", note=str(exc))

    text = html_lib.unescape(raw)
    articles = re.findall(r"<article[^>]*product-thumbnail[^>]*>.*?</article>", text, re.S)
    offers: list[PS5Offer] = []
    scanned = 0

    for art in articles:
        scanned += 1
        href_m = re.search(r'href="(/[^"]+/pr-[^"]+)"', art)
        if not href_m:
            href_m = re.search(r'href="([^"]+)"', art)
        href = urljoin("https://www.auchan.fr", href_m.group(1)) if href_m else url

        title_m = re.search(r'<p[^>]*class="[^"]*product-thumbnail__description[^"]*"[^>]*>(.*?)</p>', art, re.S)
        if title_m:
            title = _strip_tags(title_m.group(1))
        else:
            alt_m = re.search(r'alt="([^"]{10,})"', art)
            title = alt_m.group(1) if alt_m else _strip_tags(art)[:140]

        plain = _strip_tags(art)
        # Prendre le premier prix avant un éventuel prix barré ou /pce
        price = parse_eur_price(plain)
        seller_m = re.search(r"Vendu par\s+([A-Za-z0-9À-ÿ ._-]{2,40})", plain)
        merchant = f"Auchan ({seller_m.group(1).strip()})" if seller_m and seller_m.group(1).strip().lower() != "auchan" else "Auchan"
        in_stock = detect_in_stock(plain)

        built = _build_offer(
            source="auchan",
            merchant=merchant,
            title=title,
            price_eur=price,
            url=href,
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            offers.append(built)

    return SourceResult("auchan", "Auchan", "ok", offers=offers, total_scanned=scanned)


def scrape_ldlc(cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.ldlc.com/recherche/console%20ps5/"
    try:
        raw = http_get(url)
    except BlockedError as exc:
        return SourceResult("ldlc", "LDLC", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("ldlc", "LDLC", "error", note=str(exc))

    text = html_lib.unescape(raw)
    items = re.findall(r'<li[^>]*class="pdt-item"[^>]*>.*?</li>', text, re.S)
    offers: list[PS5Offer] = []
    scanned = 0

    for item in items:
        scanned += 1
        title_m = re.search(r'<h3[^>]*class="title-3"[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', item, re.S)
        if not title_m:
            continue
        href = urljoin("https://www.ldlc.com", title_m.group(1))
        title = _strip_tags(title_m.group(2))
        plain = _strip_tags(item)
        price = parse_eur_price(plain)
        in_stock = detect_in_stock(plain)

        built = _build_offer(
            source="ldlc",
            merchant="LDLC",
            title=title,
            price_eur=price,
            url=href,
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            offers.append(built)

    return SourceResult("ldlc", "LDLC", "ok", offers=offers, total_scanned=scanned)


def scrape_materiel_net(cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.materiel.net/recherche/console%20ps5/"
    try:
        raw = http_get(url)
    except BlockedError as exc:
        return SourceResult("materiel_net", "Materiel.net", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("materiel_net", "Materiel.net", "error", note=str(exc))

    text = html_lib.unescape(raw)
    items = re.findall(r'<li[^>]*class="[^"]*c-products-list__item[^"]*"[^>]*>.*?</li>', text, re.S)
    offers: list[PS5Offer] = []
    scanned = 0

    for item in items:
        scanned += 1
        link_m = re.search(r'href="(https?://www\.materiel\.net/produit/[^"]+|/produit/[^"]+)"', item)
        title_m = re.search(r"<h[23][^>]*>(.*?)</h[23]>", item, re.S)
        href = urljoin("https://www.materiel.net", link_m.group(1)) if link_m else url
        title = _strip_tags(title_m.group(1)) if title_m else ""
        if not title:
            continue
        plain = _strip_tags(item)
        price = parse_eur_price(plain)
        in_stock = detect_in_stock(plain)

        built = _build_offer(
            source="materiel_net",
            merchant="Materiel.net",
            title=title,
            price_eur=price,
            url=href,
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            offers.append(built)

    return SourceResult("materiel_net", "Materiel.net", "ok", offers=offers, total_scanned=scanned)


def scrape_electrodepot(cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.electrodepot.fr/catalogsearch/result/?q=ps5"
    try:
        raw = http_get(url)
    except BlockedError as exc:
        return SourceResult("electrodepot", "Electro Dépôt", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("electrodepot", "Electro Dépôt", "error", note=str(exc))

    offers: list[PS5Offer] = []
    scanned = 0
    seen_urls: set[str] = set()

    # Electro Dépôt embarque initialProducts en JSON dans la page
    init_m = re.search(r'"initialProducts"\s*:\s*(\[.*?\])\s*,\s*"[a-zA-Z]', raw, re.S)
    if init_m:
        try:
            items = json.loads(init_m.group(1))
            for entry in items:
                item = entry.get("item", entry) if isinstance(entry, dict) else {}
                if not isinstance(item, dict):
                    continue
                scanned += 1
                title = str(item.get("name") or "").strip()
                if not title:
                    for attr in item.get("attributes", []):
                        if isinstance(attr, dict) and attr.get("attributeName") == "name":
                            vals = attr.get("vals") or []
                            if vals and isinstance(vals[0], dict):
                                title = str(vals[0].get("value", "")).strip()
                price = parse_numeric_price(item.get("price"))
                raw_url = str(item.get("url") or item.get("productUrl") or "").strip()
                prod_url = urljoin("https://www.electrodepot.fr", raw_url) if raw_url else url
                if prod_url in seen_urls and prod_url != url:
                    continue
                in_stock = detect_in_stock(json.dumps(item, ensure_ascii=False))
                built = _build_offer(
                    source="electrodepot",
                    merchant="Electro Dépôt",
                    title=title,
                    price_eur=price,
                    url=prod_url,
                    in_stock=in_stock,
                    cfg=cfg,
                )
                if built:
                    seen_urls.add(prod_url)
                    offers.append(built)
        except Exception:
            pass

    jl_offers, jl_scanned = _extract_jsonld_offers(
        raw, source="electrodepot", default_merchant="Electro Dépôt", base_url=url, cfg=cfg
    )
    offers.extend(o for o in jl_offers if o.url not in seen_urls)
    return SourceResult("electrodepot", "Electro Dépôt", "ok", offers=offers, total_scanned=scanned + jl_scanned)


def scrape_ps_direct_pw(page: Any, cfg: dict[str, Any], *, reload_only: bool = False) -> SourceResult:
    """PlayStation Direct FR via Chromium : active le filtre officiel Sony 'Exclure les articles en rupture de stock'."""
    url = "https://direct.playstation.com/fr-fr/hardware/ps5"
    try:
        if reload_only and "direct.playstation.com" in (page.url or ""):
            resp = page.reload(wait_until="domcontentloaded", timeout=15000)
            wait_ms = 2500
        else:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=20000)
            wait_ms = 3500
        status = resp.status if resp else 0
        page.wait_for_timeout(wait_ms)
        raw = page.content()
        if _is_antibot_page(raw, status):
            return SourceResult("ps_direct", "PlayStation Direct FR", "blocked_antibot", note=f"HTTP {status}")
        if status >= 400:
            return SourceResult("ps_direct", "PlayStation Direct FR", "error", note=f"HTTP {status}")
    except Exception as exc:
        return SourceResult("ps_direct", "PlayStation Direct FR", "error", note=str(exc))

    # Fermer la bannière cookies si elle bloque le clic sur le filtre
    try:
        for sel in (
            "button:has-text('Tout refuser')",
            "button:has-text('Tout accepter')",
            "button:has-text('Accepter')",
            "#_evidon-decline-button",
            "#onetrust-reject-all-handler",
        ):
            loc = page.locator(sel).first
            if loc.is_visible(timeout=400):
                loc.click(timeout=1500)
                page.wait_for_timeout(500)
                break
    except Exception:
        pass

    extract_js = """() => {
        const out = [];
        const seen = new Set();
        const anchors = Array.from(document.querySelectorAll('a[href*="/api/pdp-redirect/"], a[href*="/fr-fr/buy-consoles/"]'));
        for (const a of anchors) {
            let card = a.parentElement;
            if (card && !/€/.test(card.innerText || '') && card.parentElement && (card.parentElement.innerText || '').length < 900) {
                card = card.parentElement;
            }
            if (!card) continue;
            const text = (card.innerText || '').replace(/\\s+/g, ' ').trim();
            if (!text || text.length < 10 || text.length > 900) continue;
            if (!/playstation|ps5/i.test(text)) continue;
            const href = a.href || '';
            const idMatch = href.match(/id=([^&]+)/);
            const key = idMatch ? idMatch[1] : (href + '|' + text.slice(0, 60));
            if (seen.has(key)) continue;
            seen.add(key);

            const heading = card.querySelector('h1, h2, h3, h4, [class*="title"], [class*="name"]');
            const title = heading ? heading.innerText.replace(/\\s+/g, ' ').trim() : text.slice(0, 120);
            out.push({ title, text, href });
        }
        return out;
    }"""

    try:
        before_items = page.evaluate(extract_js)
    except Exception as exc:
        return SourceResult("ps_direct", "PlayStation Direct FR", "error", note=f"DOM before: {exc}")

    # Ouvrir le tiroir filtres si nécessaire puis activer "Exclure les articles en rupture de stock"
    filter_active = False
    try:
        toggle = page.get_by_text("Exclure les articles en rupture de stock", exact=False).first
        if not toggle.is_visible(timeout=1000):
            filt_btn = page.get_by_text("Filtrer", exact=False).first
            if filt_btn.is_visible(timeout=1000):
                filt_btn.click(timeout=2000)
                page.wait_for_timeout(800)

        if toggle.is_visible(timeout=1500):
            # Vérifier si la case/switch est déjà cochée
            already_checked = page.evaluate(
                """() => {
                    const labels = Array.from(document.querySelectorAll('label, span, div, button'));
                    const el = labels.find(e => /exclure les articles en rupture/i.test(e.innerText || ''));
                    if (!el) return false;
                    const box = el.closest('label, div, button') || el;
                    const inp = box.querySelector('input[type="checkbox"], [role="switch"], [role="checkbox"]');
                    if (inp) return !!(inp.checked || inp.getAttribute('aria-checked') === 'true');
                    return el.getAttribute('aria-checked') === 'true';
                }"""
            )
            if not already_checked:
                toggle.click(timeout=2500)
                page.wait_for_timeout(2800)
            filter_active = bool(
                page.evaluate(
                    """() => {
                        const labels = Array.from(document.querySelectorAll('label, span, div, button'));
                        const el = labels.find(e => /exclure les articles en rupture/i.test(e.innerText || ''));
                        if (!el) return false;
                        const box = el.closest('label, div, button') || el;
                        const inp = box.querySelector('input[type="checkbox"], [role="switch"], [role="checkbox"]');
                        if (inp) return !!(inp.checked || inp.getAttribute('aria-checked') === 'true');
                        return el.getAttribute('aria-checked') === 'true' || /rupture/i.test(window.location.search);
                    }"""
                )
            )
    except Exception:
        filter_active = False

    if not filter_active:
        return SourceResult(
            "ps_direct",
            "PlayStation Direct FR",
            "ok",
            offers=[],
            total_scanned=len(before_items),
            note=f"{len(before_items)} consoles vues mais filtre rupture non activé",
        )

    try:
        after_items = page.evaluate(extract_js)
    except Exception as exc:
        return SourceResult("ps_direct", "PlayStation Direct FR", "error", note=f"DOM after: {exc}")

    offers: list[PS5Offer] = []
    seen_titles: set[str] = set()
    for it in after_items:
        title = str(it.get("title") or "").strip()
        if not title or title in seen_titles:
            continue
        seen_titles.add(title)
        plain = str(it.get("text") or "")
        price = parse_eur_price(plain)
        prod_url = str(it.get("href") or url)
        # Filtre officiel Sony "Exclure les articles en rupture de stock" actif => produits restants en stock !
        in_stock = detect_in_stock(plain)
        built = _build_offer(
            source="ps_direct",
            merchant="PlayStation Direct FR",
            title=title,
            price_eur=price,
            url=url,
            in_stock=in_stock,
            cfg=cfg,
            direct_url=prod_url,
        )
        if built:
            offers.append(built)

    note = f"{len(before_items)} consoles -> {len(after_items)} en stock Sony (filtre officiel actif)"
    return SourceResult("ps_direct", "PlayStation Direct FR", "ok", offers=offers, total_scanned=len(before_items), note=note)


def scrape_chocobonplan(cfg: dict[str, Any]) -> SourceResult:
    """Agrégateur français spécialisé PS5 couvrant Carrefour, Leclerc, Auchan, Fnac, Amazon, etc."""
    url = "https://chocobonplan.com/bons-plans/c/console-ps5/?orderby=date"
    try:
        raw = http_get(url)
    except BlockedError as exc:
        return SourceResult("chocobonplan", "ChocoBonPlan (multi-marchands)", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("chocobonplan", "ChocoBonPlan (multi-marchands)", "error", note=str(exc))

    text = html_lib.unescape(raw)
    articles = re.findall(r"<article[^>]*>.*?</article>", text, re.S)
    offers: list[PS5Offer] = []
    scanned = 0
    max_age_days = int(cfg.get("max_deal_age_days", 7))
    today = date.today()

    for art in articles:
        scanned += 1
        expired = "price__promotion--expired" in art or "deal--expired" in art

        # Ignorer les vieux bons plans non marqués expirés (ex. "Posté il y a 6 mois")
        time_m = re.search(r'<time[^>]*datetime="(\d{4}-\d{2}-\d{2})', art)
        is_stale = False
        if time_m:
            try:
                posted = date.fromisoformat(time_m.group(1))
                if (today - posted).days > max_age_days:
                    is_stale = True
            except ValueError:
                pass
        if is_stale:
            expired = True

        price_m = re.search(r'class="price__promotion[^"]*"[^>]*>([^<]+)<', art)
        price = parse_eur_price(price_m.group(1)) if price_m else parse_eur_price(_strip_tags(art))

        title_m = re.search(r"<h[234][^>]*>(.*?)</h[234]>", art, re.S)
        title = _strip_tags(title_m.group(1)) if title_m else ""
        href_m = re.search(r'href="(https://chocobonplan\.com/bons-plans/[^"]+)"', art)
        href = href_m.group(1) if href_m else url
        visit_m = re.search(r'href="(https?://(?:chocobp\.com|[^"]*chocobonplan[^"]*)[^"]+)"[^>]*class="[^"]*visite', art) or re.search(
            r'href="(https://chocobp\.com/[^"]+)"', art
        )
        direct_link = visit_m.group(1) if visit_m else href

        sub_m = re.search(r'class="box-corner__subtitle"[^>]*>(.*?)</div>', art, re.S)
        sub_txt = _strip_tags(sub_m.group(1)).lstrip("@").strip() if sub_m else ""
        merchant = _guess_merchant_from_text(sub_txt or _strip_tags(art), sub_txt or "ChocoBonPlan")
        in_stock = not expired and detect_in_stock(_strip_tags(art))

        if in_stock and direct_link != href and "chocobp.com" in direct_link:
            direct_link = _resolve_redirect_url(direct_link)

        built = _build_offer(
            source="chocobonplan",
            merchant=merchant,
            title=title,
            price_eur=price,
            url=href,
            in_stock=in_stock,
            cfg=cfg,
            extra="expired" if expired else "",
            direct_url=direct_link,
        )
        if built:
            offers.append(built)

    return SourceResult(
        "chocobonplan",
        "ChocoBonPlan (Carrefour/Leclerc/Fnac/Amazon…)",
        "ok",
        offers=offers,
        total_scanned=scanned,
    )


def scrape_dealabs(cfg: dict[str, Any]) -> SourceResult:
    """Agrégateur Dealabs France (groupes PS5 + flux RSS nouveaux deals) couvrant tous les supermarchés/sites."""
    offers: list[PS5Offer] = []
    scanned = 0
    seen_urls: set[str] = set()
    errors: list[str] = []

    for group_url in (
        "https://www.dealabs.com/groupe/consoles-ps5",
        "https://www.dealabs.com/groupe/ps5",
    ):
        try:
            raw = http_get(group_url)
        except BlockedError as exc:
            errors.append(str(exc))
            continue
        except Exception as exc:
            errors.append(str(exc))
            continue

        text = html_lib.unescape(raw)
        for m in re.finditer(r'"title"\s*:\s*"([^"]{8,180})"\s*,\s*"titleSlug"\s*:\s*"([^"]+)"', text):
            scanned += 1
            ctx = text[max(0, m.start() - 500):m.end() + 1800]
            try:
                title = json.loads(f'"{m.group(1)}"')
            except Exception:
                title = m.group(1)
            slug = m.group(2)
            tid_m = re.search(r'"threadId"\s*:\s*(\d+)', ctx)
            tid = tid_m.group(1) if tid_m else ""
            deal_url = f"https://www.dealabs.com/bons-plans/{slug}-{tid}" if tid else group_url
            if deal_url in seen_urls:
                continue
            seen_urls.add(deal_url)
            direct_link = f"https://www.dealabs.com/visit/thread/{tid}" if tid else deal_url
            raw_link_m = re.search(r'"link"\s*:\s*"(https?:\\?/\\?/[^"]+)"', ctx)
            if raw_link_m:
                cand = raw_link_m.group(1).replace("\\/", "/")
                if "dealabs.com" not in cand:
                    direct_link = cand

            price_m = re.search(r'"price"\s*:\s*(\d+(?:\.\d+)?)', ctx)
            price = parse_numeric_price(price_m.group(1)) if price_m else parse_eur_price(title)
            exp_m = re.search(r'"isExpired"\s*:\s*(true|false)', ctx)
            is_expired = (exp_m and exp_m.group(1) == "true")
            pub_m = re.search(r'"(?:updatedAt|publishedAt)"\s*:\s*(\d{10})', ctx)
            if pub_m:
                age_days = (datetime.now(timezone.utc).timestamp() - int(pub_m.group(1))) / 86400.0
                if age_days > float(cfg.get("max_deal_age_days", 7)):
                    is_expired = True
            merch_m = re.search(r'"merchantName"\s*:\s*"([^"]+)"', ctx)
            merchant = merch_m.group(1) if merch_m else _guess_merchant_from_text(title, "Dealabs")

            built = _build_offer(
                source="dealabs",
                merchant=merchant,
                title=title,
                price_eur=price,
                url=deal_url,
                in_stock=not is_expired and detect_in_stock(title),
                cfg=cfg,
                direct_url=direct_link,
            )
            if built:
                offers.append(built)

    # Complément flux RSS temps réel Dealabs (capture les promos hypermarchés à la minute)
    try:
        rss_xml = http_get("https://www.dealabs.com/rss/new")
        root = ET.fromstring(rss_xml)
        for item in root.findall(".//item"):
            scanned += 1
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip().split("?")[0]
            desc = item.findtext("description") or ""
            if link in seen_urls:
                continue
            # Vérifier si un attribut pepper:merchant price existe
            price = None
            merchant = _guess_merchant_from_text(f"{title} {desc}", "Dealabs")
            for child in item:
                if child.tag.endswith("merchant"):
                    if child.attrib.get("price"):
                        price = parse_eur_price(child.attrib["price"]) or parse_numeric_price(child.attrib["price"])
                    if child.attrib.get("name"):
                        merchant = child.attrib["name"]
            if price is None:
                price = parse_eur_price(title) or parse_eur_price(desc)
            built = _build_offer(
                source="dealabs",
                merchant=merchant,
                title=title,
                price_eur=price,
                url=link or "https://www.dealabs.com/groupe/consoles-ps5",
                in_stock=detect_in_stock(f"{title} {desc}"),
                cfg=cfg,
            )
            if built:
                seen_urls.add(link)
                offers.append(built)
    except Exception as exc:
        errors.append(f"RSS: {exc}")

    if scanned == 0 and errors:
        return SourceResult("dealabs", "Dealabs (Carrefour/Leclerc/Auchan…)", "error", note="; ".join(errors[:2]))
    return SourceResult(
        "dealabs",
        "Dealabs (Carrefour/Leclerc/Auchan/Fnac…)",
        "ok",
        offers=offers,
        total_scanned=scanned,
    )


# ---------------------------------------------------------------------------
# 2. SCRAPERS PLAYWRIGHT / CHROME (sans aucun contournement CAPTCHA)
# ---------------------------------------------------------------------------


def _pw_fetch_page(page: Any, url: str, wait_ms: int = 1800) -> tuple[int, str]:
    resp = page.goto(url, wait_until="domcontentloaded", timeout=15000)
    status = resp.status if resp else 0
    page.wait_for_timeout(wait_ms)
    content = page.content()
    if _is_antibot_page(content, status):
        raise BlockedError(f"HTTP {status} — protégé anti-bot / CAPTCHA")
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    return status, content


def scrape_carrefour_pw(page: Any, cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.carrefour.fr/s?q=console+ps5"
    try:
        _, raw = _pw_fetch_page(page, url, wait_ms=2200)
    except BlockedError as exc:
        return SourceResult("carrefour", "Carrefour", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("carrefour", "Carrefour", "error", note=str(exc))

    text = html_lib.unescape(raw)
    offers, scanned = _extract_jsonld_offers(
        text, source="carrefour", default_merchant="Carrefour", base_url=url, cfg=cfg
    )
    seen_urls = {o.url for o in offers}

    # Cartes produit Carrefour (article / li product-grid-item)
    cards = re.findall(r'<article[^>]*class="[^"]*product-card[^"]*"[^>]*>.*?</article>', text, re.S)
    if not cards:
        cards = re.findall(r'<li[^>]*class="[^"]*product-grid-item[^"]*"[^>]*>.*?</li>', text, re.S)

    for card in cards:
        scanned += 1
        href_m = re.search(r'href="(/p/[^"]+)"', card)
        href = urljoin("https://www.carrefour.fr", href_m.group(1)) if href_m else url
        if href in seen_urls:
            continue
        title_m = re.search(r"<h[23][^>]*>(.*?)</h[23]>", card, re.S) or re.search(r'title="([^"]{10,})"', card)
        title = _strip_tags(title_m.group(1)) if title_m else _strip_tags(card)[:140]
        plain = _strip_tags(card)
        price = parse_eur_price(plain)
        in_stock = detect_in_stock(plain)
        built = _build_offer(
            source="carrefour",
            merchant="Carrefour",
            title=title,
            price_eur=price,
            url=href,
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            seen_urls.add(href)
            offers.append(built)

    return SourceResult("carrefour", "Carrefour", "ok", offers=offers, total_scanned=scanned)


def scrape_amazon_pw(page: Any, cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.amazon.fr/s?k=console+ps5+sony&i=videogames"
    try:
        _, raw = _pw_fetch_page(page, url, wait_ms=2200)
    except BlockedError as exc:
        return SourceResult("amazon", "Amazon.fr", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("amazon", "Amazon.fr", "error", note=str(exc))

    text = html_lib.unescape(raw)
    offers: list[PS5Offer] = []
    scanned = 0
    seen_asins: set[str] = set()

    chunks = re.split(r'data-component-type="s-search-result"', text)[1:]
    for chunk in chunks:
        block = chunk[:9000]
        asin_m = re.search(r'data-asin="([A-Z0-9]{10})"', block)
        asin = asin_m.group(1) if asin_m else ""
        if asin and asin in seen_asins:
            continue
        scanned += 1

        title_m = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.S)
        title = _strip_tags(title_m.group(1)) if title_m else ""
        if not title:
            continue

        # Prix principal Amazon (a-offscreen)
        offscreen_m = re.search(r'class="a-offscreen"[^>]*>([^<]*€[^<]*)<', block)
        if offscreen_m:
            price = parse_eur_price(offscreen_m.group(1))
        else:
            whole_m = re.search(r'class="a-price-whole"[^>]*>([\d\s\u00a0.,]+)<', block)
            frac_m = re.search(r'class="a-price-fraction"[^>]*>(\d{2})<', block)
            if whole_m:
                w = re.sub(r"[^\d]", "", whole_m.group(1))
                f = frac_m.group(1) if frac_m else "00"
                price = parse_numeric_price(f"{w}.{f}")
            else:
                price = parse_eur_price(_strip_tags(block))

        prod_url = f"https://www.amazon.fr/dp/{asin}" if asin else url
        plain = _strip_tags(block)
        in_stock = detect_in_stock(plain)

        built = _build_offer(
            source="amazon",
            merchant="Amazon.fr",
            title=title,
            price_eur=price,
            url=prod_url,
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            if asin:
                seen_asins.add(asin)
            offers.append(built)

    return SourceResult("amazon", "Amazon.fr", "ok", offers=offers, total_scanned=scanned)


def scrape_cdiscount_pw(page: Any, cfg: dict[str, Any]) -> SourceResult:
    url = "https://www.cdiscount.com/search/10/console+ps5.html"
    try:
        _, raw = _pw_fetch_page(page, url, wait_ms=2000)
    except BlockedError as exc:
        return SourceResult("cdiscount", "Cdiscount", "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult("cdiscount", "Cdiscount", "error", note=str(exc))

    text = html_lib.unescape(raw)
    articles = re.findall(r'<article[^>]*data-e2e="offer-item"[^>]*>.*?</article>', text, re.S)
    offers: list[PS5Offer] = []
    scanned = 0

    for art in articles:
        scanned += 1
        title_m = re.search(r"<h[234][^>]*>(.*?)</h[234]>", art, re.S)
        title = _strip_tags(title_m.group(1)) if title_m else ""
        if not title:
            alt_m = re.search(r'alt="([^"]{12,})"', art)
            title = alt_m.group(1) if alt_m else ""
        href_m = re.search(r'href="(https?://www\.cdiscount\.com/[^"]+\.html[^"]*|/[^"]+\.html[^"]*)"', art)
        href = urljoin("https://www.cdiscount.com", href_m.group(1)) if href_m else url
        plain = _strip_tags(art)
        price = parse_eur_price(plain)
        in_stock = detect_in_stock(plain)

        built = _build_offer(
            source="cdiscount",
            merchant="Cdiscount",
            title=title,
            price_eur=price,
            url=href,
            in_stock=in_stock,
            cfg=cfg,
        )
        if built:
            offers.append(built)

    return SourceResult("cdiscount", "Cdiscount", "ok", offers=offers, total_scanned=scanned)


def scrape_idealo_pw(page: Any, cfg: dict[str, Any]) -> SourceResult:
    """Comparateur Idealo.fr (PS5 Slim Digital + PS5 Slim Standard + PS5 Pro)."""
    product_pages = [
        ("Console Sony PlayStation 5 Slim Édition Numérique (Digital)", "https://www.idealo.fr/prix/208528152/sony-playstation-5-slim-ps5-slim-edition-numerique.html"),
        ("Console Sony PlayStation 5 Slim Standard", "https://www.idealo.fr/prix/203554865/sony-playstation-5-slim-ps5-slim.html"),
    ]
    offers: list[PS5Offer] = []
    scanned = 0
    blocked_count = 0
    seen_keys: set[str] = set()

    for fallback_title, url in product_pages:
        try:
            _, raw = _pw_fetch_page(page, url, wait_ms=2000)
        except BlockedError:
            blocked_count += 1
            continue
        except Exception:
            continue

        text = html_lib.unescape(raw)
        # 1. Offres individuelles de chaque marchand listé sur Idealo
        li_blocks = re.findall(r'<li[^>]*class="[^"]*productOffers-listItem\b[^"]*"[^>]*>.*?</li>', text, re.S)
        for li in li_blocks:
            scanned += 1
            price_m = re.search(r'class="[^"]*productOffers-listItemOfferPrice[^"]*"[^>]*>(.*?)</a>', li, re.S)
            price = parse_eur_price(_strip_tags(price_m.group(1))) if price_m else parse_eur_price(_strip_tags(li))
            shop_m = re.search(r'data-shop-name="([^"]+)"', li) or re.search(r'class="[^"]*productOffers-listItemOfferShopV2LogoImage[^"]*"[^>]*alt="([^"]+)"', li)
            merchant = shop_m.group(1).strip() if shop_m else _guess_merchant_from_text(_strip_tags(li), "Idealo.fr")
            title_m = re.search(r'class="[^"]*productOffers-listItemTitle[^"]*"[^>]*>(.*?)</a>', li, re.S)
            title = _strip_tags(title_m.group(1)) if title_m else fallback_title
            if "ps5" not in title.lower() and "playstation 5" not in title.lower():
                title = f"{fallback_title} — {title}"

            built = _build_offer(
                source="idealo",
                merchant=merchant,
                title=title,
                price_eur=price,
                url=url,
                in_stock=detect_in_stock(_strip_tags(li)),
                cfg=cfg,
            )
            if built and built.dedup_key not in seen_keys:
                seen_keys.add(built.dedup_key)
                offers.append(built)

        # 2. Fallback JSON-LD AggregateOffer / Variants
        jl_offers, jl_scanned = _extract_jsonld_offers(
            text, source="idealo", default_merchant="Idealo.fr", base_url=url, cfg=cfg
        )
        scanned += jl_scanned
        for o in jl_offers:
            if o.dedup_key not in seen_keys:
                seen_keys.add(o.dedup_key)
                offers.append(o)

    if blocked_count == len(product_pages):
        return SourceResult("idealo", "Idealo.fr (comparateur)", "blocked_antibot", note="Protégé anti-bot")
    return SourceResult("idealo", "Idealo.fr (comparateur multi-marchands)", "ok", offers=offers, total_scanned=scanned)


def scrape_generic_pw(page: Any, source: str, label: str, url: str, cfg: dict[str, Any]) -> SourceResult:
    """Scraper Playwright générique (JSON-LD + cartes HTML) pour Boulanger, Fnac, Darty, Micromania, Cultura, Back Market."""
    try:
        _, raw = _pw_fetch_page(page, url, wait_ms=2000)
    except BlockedError as exc:
        return SourceResult(source, label, "blocked_antibot", note=str(exc))
    except Exception as exc:
        return SourceResult(source, label, "error", note=str(exc))

    text = html_lib.unescape(raw)
    offers, scanned = _extract_jsonld_offers(
        text, source=source, default_merchant=label, base_url=url, cfg=cfg
    )
    seen_urls = {o.url for o in offers}

    # Extraction de secours sur <article> / <li> contenant "PS5" ou "PlayStation 5" et "€"
    for card in re.findall(r"<article[^>]*>.*?</article>", text, re.S):
        plain = _strip_tags(card)
        if "€" not in plain or ("ps5" not in plain.lower() and "playstation 5" not in plain.lower()):
            continue
        scanned += 1
        title_m = re.search(r"<h[234][^>]*>(.*?)</h[234]>", card, re.S)
        title = _strip_tags(title_m.group(1)) if title_m else plain[:140]
        href_m = re.search(r'href="([^"]+)"', card)
        href = urljoin(url, href_m.group(1)) if href_m else url
        if href in seen_urls:
            continue
        built = _build_offer(
            source=source,
            merchant=label,
            title=title,
            price_eur=parse_eur_price(plain),
            url=href,
            in_stock=detect_in_stock(plain),
            cfg=cfg,
        )
        if built:
            seen_urls.add(href)
            offers.append(built)

    return SourceResult(source, label, "ok", offers=offers, total_scanned=scanned)


def _check_exact_product_page(entry: dict[str, str], cfg: dict[str, Any]) -> PS5Offer | None:
    """Inspecte une fiche produit exacte avec signal positif d'achat + contrôle vendeur officiel."""
    url = entry["url"]
    expected_merchant = entry["merchant"]
    fallback_title = entry.get("title", "Console PS5")

    raw = http_get(url, timeout=12)
    text = html_lib.unescape(raw)
    only_official = bool(cfg.get("only_official_seller", True))

    # 1. Priorité au JSON-LD Schema.org (E.Leclerc, LDLC, Materiel.net…) :
    #    exige un signal positif explicite "schema.org/InStock" + vendeur officiel.
    scripts = re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', text, re.S | re.I)
    saw_jsonld_offer = False
    best_offer: PS5Offer | None = None

    for raw_j in scripts:
        if "product" not in raw_j.lower():
            continue
        try:
            data = json.loads(raw_j.strip())
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        for node in nodes:
            if not isinstance(node, dict) or "product" not in str(node.get("@type", "")).lower():
                continue
            title = str(node.get("name") or fallback_title).strip()
            raw_offers = node.get("offers")
            if isinstance(raw_offers, dict):
                raw_offers = [raw_offers]
            elif not isinstance(raw_offers, list):
                raw_offers = []
            for ro in raw_offers:
                if not isinstance(ro, dict):
                    continue
                otype = str(ro.get("@type", "")).lower()
                if otype == "aggregateoffer":
                    continue
                saw_jsonld_offer = True
                avail = str(ro.get("availability", ""))
                # Signal positif strict : doit explicitement dire InStock (ou LimitedAvailability / PreOrder)
                positive_stock = bool(re.search(r"(?:InStock|LimitedAvailability|PreOrder)", avail, re.I))
                if not positive_stock:
                    continue
                seller_obj = ro.get("seller")
                seller_name = (
                    str(seller_obj.get("name", "")).strip()
                    if isinstance(seller_obj, dict)
                    else expected_merchant
                )
                if only_official and not is_official_seller(seller_name, expected_merchant=expected_merchant, title=title):
                    continue
                price = parse_numeric_price(ro.get("price"))
                built = _build_offer(
                    source="watchlist",
                    merchant=seller_name or expected_merchant,
                    title=title,
                    price_eur=price,
                    url=url,
                    in_stock=True,
                    cfg=cfg,
                    direct_url=url,
                )
                if built and (best_offer is None or built.price_eur < best_offer.price_eur):
                    best_offer = built

    if saw_jsonld_offer:
        return best_offer

    # 2. Fallback HTML (ex. Auchan) : exige explicitement "Ajouter au panier" + "Vendu par <marchand>"
    plain = _strip_tags(text)
    has_add_to_cart = bool(re.search(r"\b(?:ajouter au panier|acheter maintenant)\b", plain, re.I))
    if not has_add_to_cart:
        return None

    # Sur Auchan, chaque offre affiche "Vendu par <vendeur> <prix €>"
    seller_prices = re.findall(
        r"Vendu(?:\s+et\s+exp[ée]di[ée])?\s+par\s+([A-Za-z0-9À-ÿ ._-]{2,35})\s+([\d\s\u00a0\u202f]{2,8}(?:[.,]\d{2})?\s*€)",
        plain,
        re.I,
    )
    for seller_raw, price_raw in seller_prices:
        seller_clean = seller_raw.strip()
        if only_official and not is_official_seller(seller_clean, expected_merchant=expected_merchant, title=fallback_title):
            continue
        price = parse_eur_price(price_raw)
        built = _build_offer(
            source="watchlist",
            merchant=seller_clean,
            title=fallback_title,
            price_eur=price,
            url=url,
            in_stock=True,
            cfg=cfg,
            direct_url=url,
        )
        if built and (best_offer is None or built.price_eur < best_offer.price_eur):
            best_offer = built
    return best_offer


def scrape_watchlist(cfg: dict[str, Any]) -> SourceResult:
    """Surveille directement les fiches produit exactes (bouton Ajouter au panier / InStock + vendeur officiel)."""
    watchlist: list[dict[str, str]] = cfg.get("watchlist", [])
    if not watchlist:
        return SourceResult("watchlist", "Pages produit exactes", "skipped", note="Liste vide")

    offers: list[PS5Offer] = []
    scanned = 0
    errors = 0
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(watchlist))) as pool:
        futs = {pool.submit(_check_exact_product_page, entry, cfg): entry for entry in watchlist}
        for fut in concurrent.futures.as_completed(futs):
            scanned += 1
            try:
                off = fut.result()
                if off:
                    offers.append(off)
            except Exception:
                errors += 1

    note = f"{errors} fiche(s) en erreur" if errors else f"{scanned} fiches vérifiées (vendeur officiel + InStock)"
    return SourceResult("watchlist", "Pages produit exactes", "ok", offers=offers, total_scanned=scanned, note=note)


# Registre complet des sources supportées
HTTP_SCRAPERS = {
    "watchlist": scrape_watchlist,
    "leclerc": scrape_leclerc,
    "auchan": scrape_auchan,
    "ldlc": scrape_ldlc,
    "materiel_net": scrape_materiel_net,
    "electrodepot": scrape_electrodepot,
    "chocobonplan": scrape_chocobonplan,
    "dealabs": scrape_dealabs,
}

PW_DEDICATED_SCRAPERS = {
    "ps_direct": scrape_ps_direct_pw,
    "carrefour": scrape_carrefour_pw,
    "amazon": scrape_amazon_pw,
    "cdiscount": scrape_cdiscount_pw,
    "idealo": scrape_idealo_pw,
}

PW_GENERIC_SOURCES: dict[str, tuple[str, str]] = {
    "boulanger": ("Boulanger", "https://www.boulanger.com/evenement/ps5"),
    "fnac": ("Fnac", "https://www.fnac.com/SearchResult/ResultList.aspx?Search=console+ps5"),
    "darty": ("Darty", "https://www.darty.com/nav/recherche?text=console+ps5"),
    "micromania": ("Micromania", "https://www.micromania.fr/ps5-consoles.html"),
    "cultura": ("Cultura", "https://www.cultura.com/jeux-video-et-accessoires/playstation-5/consoles-ps5.html"),
    "backmarket": ("Back Market", "https://www.backmarket.fr/fr-fr/search?q=ps5"),
}

ALL_SOURCE_NAMES = list(HTTP_SCRAPERS.keys()) + list(PW_DEDICATED_SCRAPERS.keys()) + list(PW_GENERIC_SOURCES.keys())
