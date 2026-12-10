"""Alertes multi-canaux : Telegram, Discord, Pushover et notification macOS native."""
from __future__ import annotations

import html
import json
import os
import platform
import ssl
import subprocess
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import PS5Offer


def load_dotenv_files(paths: list[Path]) -> None:
    """Charge les variables d'environnement depuis un ou plusieurs fichiers .env."""
    for p in paths:
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.removeprefix("export ").strip()
            v = v.strip().strip("'\"")
            if k and k not in os.environ:
                os.environ[k] = v


def make_ssl_context() -> ssl.SSLContext:
    cafile = "/etc/ssl/cert.pem" if os.path.exists("/etc/ssl/cert.pem") else None
    return ssl.create_default_context(cafile=cafile)


def fetch_telegram_chat_id(token: str) -> str | None:
    """Récupère automatiquement le dernier chat_id ayant parlé au bot."""
    req = Request(f"https://api.telegram.org/bot{token}/getUpdates", method="GET")
    with urlopen(req, timeout=15, context=make_ssl_context()) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        return None
    for update in reversed(data.get("result", [])):
        for key in ("message", "edited_message", "channel_post"):
            msg = update.get(key)
            if isinstance(msg, dict) and isinstance(msg.get("chat"), dict):
                cid = msg["chat"].get("id")
                if cid is not None:
                    return str(cid)
    return None


def notify_telegram(html_message: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    payload = urlencode(
        {
            "chat_id": chat_id,
            "text": html_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        }
    ).encode("utf-8")
    req = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        method="POST",
    )
    with urlopen(req, timeout=15, context=make_ssl_context()) as resp:
        resp.read()


def notify_discord(content: str) -> None:
    webhook = os.environ["DISCORD_WEBHOOK_URL"]
    payload = json.dumps({"content": content}).encode("utf-8")
    req = Request(
        webhook,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "PS5TrackerFR/1.0",
        },
        method="POST",
    )
    with urlopen(req, timeout=15, context=make_ssl_context()) as resp:
        resp.read()


def notify_pushover(title: str, message: str, url: str = "") -> None:
    data = {
        "token": os.environ["PUSHOVER_API_TOKEN"],
        "user": os.environ["PUSHOVER_USER_KEY"],
        "title": title,
        "message": message,
        "priority": "1",
    }
    if url:
        data["url"] = url
    req = Request(
        "https://api.pushover.net/1/messages.json",
        data=urlencode(data).encode("utf-8"),
        method="POST",
    )
    with urlopen(req, timeout=15, context=make_ssl_context()) as resp:
        resp.read()


def notify_macos(title: str, subtitle: str, message: str) -> None:
    if platform.system() != "Darwin":
        return
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'display notification "{esc(message)}" '
        f'with title "{esc(title)}" '
        f'subtitle "{esc(subtitle)}" sound name "Glass"'
    )
    subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def send_offer_alert(
    offer: PS5Offer,
    max_price: Decimal,
    previous_price: Decimal | None = None,
    enable_macos: bool = True,
) -> list[str]:
    """Envoie l'alerte sur tous les canaux configurés. Retourne la liste des canaux envoyés."""
    sent_channels: list[str] = []

    badge = "⭐ PRIORITÉ PS5 DIGITAL" if offer.is_digital else "🎮 PS5 SOUS LE SEUIL"
    if previous_price is not None:
        price_line = f"💶 Prix : <b>{offer.price_eur:.2f} €</b> (baisse depuis {previous_price:.2f} €)"
        plain_price = f"{offer.price_eur:.2f} € (au lieu de {previous_price:.2f} €)"
    else:
        price_line = f"💶 Prix : <b>{offer.price_eur:.2f} €</b> (seuil &lt; {max_price:.0f} €)"
        plain_price = f"{offer.price_eur:.2f} €"

    stock_str = "✅ En stock" if offer.in_stock else "⚠️ Stock à vérifier"
    cond_str = {"neuf": "Neuf", "reconditionne": "Reconditionné", "occasion": "Occasion"}.get(
        offer.condition, offer.condition
    )

    product_link = offer.product_url
    extra_link_tg = (
        f"\n📄 <a href=\"{html.escape(offer.url, quote=True)}\">Fiche bon plan ({html.escape(offer.source)})</a>"
        if offer.url and offer.url != product_link
        else ""
    )
    tg_msg = (
        f"🚨 <b>{badge}</b>\n\n"
        f"🏪 Marchand : <b>{html.escape(offer.merchant)}</b>\n"
        f"📦 Modèle : <b>{html.escape(offer.edition_label)}</b> ({cond_str})\n"
        f"{price_line}\n"
        f"📊 Statut : {stock_str}\n"
        f"📝 {html.escape(offer.title[:160])}\n\n"
        f"🛒 <b>Page produit :</b>\n"
        f"<a href=\"{html.escape(product_link, quote=True)}\">{html.escape(product_link)}</a>"
        f"{extra_link_tg}"
    )

    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        try:
            notify_telegram(tg_msg)
            sent_channels.append("telegram")
        except Exception as exc:
            print(f"[ALERTE] Échec Telegram : {exc}")

    if os.environ.get("DISCORD_WEBHOOK_URL"):
        discord_msg = (
            f"🚨 **{badge}** — **{offer.merchant}**\n"
            f"💶 **{plain_price}** | {offer.edition_label} ({cond_str}) | {stock_str}\n"
            f"📝 {offer.title[:160]}\n"
            f"🛒 Page produit : {product_link}"
        )
        try:
            notify_discord(discord_msg)
            sent_channels.append("discord")
        except Exception as exc:
            print(f"[ALERTE] Échec Discord : {exc}")

    if os.environ.get("PUSHOVER_USER_KEY") and os.environ.get("PUSHOVER_API_TOKEN"):
        try:
            notify_pushover(
                f"{badge} - {plain_price}",
                f"{offer.merchant} : {offer.title[:140]}",
                url=product_link,
            )
            sent_channels.append("pushover")
        except Exception as exc:
            print(f"[ALERTE] Échec Pushover : {exc}")

    if enable_macos and platform.system() == "Darwin":
        try:
            notify_macos(
                f"{badge} — {offer.price_eur:.2f} €",
                f"{offer.merchant} ({offer.edition_label})",
                offer.title[:120],
            )
            sent_channels.append("macos")
        except Exception as exc:
            print(f"[ALERTE] Échec notif macOS : {exc}")

    return sent_channels


def send_test_notifications(enable_macos: bool = True) -> list[str]:
    sent: list[str] = []
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        notify_telegram(
            "🎮 <b>Test réussi — Tracker PS5 France</b>\n\n"
            "Tu recevras ici les alertes dès qu'une PS5 (priorité Digital, sinon toute PS5) "
            "passe sous <b>700 €</b> en France."
        )
        sent.append("telegram")
    if os.environ.get("DISCORD_WEBHOOK_URL"):
        notify_discord("🎮 **Test réussi — Tracker PS5 France** (< 700 €, priorité Digital)")
        sent.append("discord")
    if os.environ.get("PUSHOVER_USER_KEY") and os.environ.get("PUSHOVER_API_TOKEN"):
        notify_pushover("Test Tracker PS5 France", "Alertes PS5 < 700 € activées !")
        sent.append("pushover")
    if enable_macos and platform.system() == "Darwin":
        notify_macos("Test Tracker PS5 France", "Alertes activées", "Priorité PS5 Digital, tout < 700 €")
        sent.append("macos")
    return sent
