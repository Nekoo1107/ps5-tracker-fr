"""Filtrage strict des consoles PS5, extraction de prix EUR et détection d'édition."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation


def normalize_text(text: str) -> str:
    """Minuscule sans accents et espaces normalisés."""
    cleaned = unicodedata.normalize("NFKD", text or "")
    cleaned = "".join(ch for ch in cleaned if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", cleaned.lower()).strip()


# Formats courants : "599,99 €", "599€99", "599 €", "1 049,00€", "1,232.90 €", "599.99 EUR"
_PRICE_PATTERNS = [
    re.compile(r"(\d{1,2}[,\s\u00a0\u202f]\d{3})\.(\d{2})\s*(?:€|eur\b)", re.I),
    re.compile(r"(\d{1,2}[\s\u00a0\u202f]?\d{3}|\d{2,4})\s*€\s*(\d{2})\b"),
    re.compile(r"(\d{1,2}[\s\u00a0\u202f]?\d{3}|\d{2,4})[.,](\d{2})\s*(?:€|eur\b)", re.I),
    re.compile(r"(\d{1,2}[\s\u00a0\u202f]?\d{3}|\d{2,4})\s*(?:€|eur\b)", re.I),
    re.compile(r"(?:€|eur)\s*(\d{1,2}[\s\u00a0\u202f]?\d{3}|\d{2,4})(?:[.,](\d{2}))?", re.I),
]


def parse_eur_price(text: str) -> Decimal | None:
    """Extrait le premier prix en euros plausible d'une chaîne."""
    if not text:
        return None
    s = text.replace("\u00a0", " ").replace("\u202f", " ").replace("&nbsp;", " ").replace("&euro;", "€")
    for pat in _PRICE_PATTERNS:
        m = pat.search(s)
        if not m:
            continue
        whole = re.sub(r"[\s,]+", "", m.group(1))
        cents = m.group(2) if m.lastindex and m.lastindex >= 2 and m.group(2) else "00"
        try:
            val = Decimal(f"{whole}.{cents}")
            if Decimal("1") <= val <= Decimal("9999"):
                return val
        except InvalidOperation:
            continue
    return None


def parse_numeric_price(raw: object) -> Decimal | None:
    """Parse un prix numérique (JSON-LD, API JSON, float, str)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float, Decimal)):
        try:
            val = Decimal(str(raw))
            return val.quantize(Decimal("0.01")) if val > 0 else None
        except InvalidOperation:
            return None
    s = str(raw).strip()
    if "€" in s or "eur" in s.lower():
        return parse_eur_price(s)
    s_clean = re.sub(r"[\s\u00a0\u202f]", "", s).replace(",", ".")
    m = re.search(r"(\d+(?:\.\d{1,2})?)", s_clean)
    if not m:
        return None
    try:
        val = Decimal(m.group(1)).quantize(Decimal("0.01"))
        return val if val > 0 else None
    except InvalidOperation:
        return None


_PS5_MENTION_RE = re.compile(r"\b(?:ps\s*5|playstation\s*5)\b", re.I)

_HARD_EXCLUDE_RE = re.compile(
    r"\b("
    r"portal|remote player|lecteur a distance|"
    r"ps\s*vr|psvr|vr\s*2|casque vr|"
    r"boite vide|carton vide|emballage seul|emballage vide|"
    r"pour pieces|hors service|en panne|cassee|defectueuse|non fonctionnel|ne s'allume|"
    r"carte cadeau|playstation store|psn|abonnement|ps plus|playstation plus|"
    r"reparation|reparer|devis|location|louer"
    r")\b",
    re.I,
)

_ACCESSORY_PREFIX_RE = re.compile(
    r"^(?:"
    r"manette|dualsense|casque|ecouteurs|pulse|chargeur|station de|socle|support|"
    r"facade|coque|cover|faceplate|skin|sticker|housse|sac|sacoche|mallette|valise|"
    r"volant|pedalier|cockpit|siege|fauteuil|chaise|bureau|"
    r"cable|adaptateur|telecommande|camera|micro|microphone|"
    r"ssd|disque dur|memoire|cle usb|"
    r"lecteur de disque|lecteur blu[- ]?ray|disc drive|"
    r"jeu\b|jeux\b|steelbook|collector sans|figurine|guide|"
    r"ventilateur|refroidisseur|station refroidissement|"
    r"kit\b|pack accessoires|pack manette|pack gaming|"
    r"ecran|moniteur|tv\b|televiseur|barre de son"
    r")\b",
    re.I,
)

_FOR_PS5_ACCESSORY_RE = re.compile(
    r"\b(?:"
    r"pour (?:console )?(?:ps\s*5|playstation\s*5)|"
    r"compatible (?:avec )?(?:ps\s*5|playstation\s*5)|"
    r"accessoire[s]? (?:pour )?(?:ps\s*5|playstation\s*5)|"
    r"lecteur de disque (?:ultra hd )?(?:blu[- ]?ray )?pour|"
    r"facade[s]? (?:de )?(?:console )?(?:ps\s*5|playstation\s*5)|"
    r"coque[s]? (?:de )?(?:console )?(?:ps\s*5|playstation\s*5)|"
    r"socle (?:vertical )?(?:pour )?(?:ps\s*5|playstation\s*5)|"
    r"support (?:mural|vertical|horizontal)? ?(?:pour )?(?:ps\s*5|playstation\s*5)|"
    r"station de (?:re)?charge|"
    r"manette (?:sans fil )?dualsense|"
    r"casque[- ]?micro|"
    r"disque dur (?:externe|interne)|ssd (?:interne|externe|nvme|m\.?2)"
    r")\b",
    re.I,
)

_CONSOLE_POSITIVE_RE = re.compile(
    r"\b(?:"
    r"console\s+(?:sony\s+)?(?:ps\s*5|playstation\s*5)|"
    r"console\s+de\s+salon\s+(?:sony\s+)?(?:ps\s*5|playstation\s*5)|"
    r"(?:pack|bundle)\s+(?:console\s+)?(?:sony\s+)?(?:ps\s*5|playstation\s*5)|"
    r"(?:sony\s+)?(?:ps\s*5|playstation\s*5)\s+(?:slim|pro|digital|numerique|standard|chassis|edition|825\s*go|1\s*to|2\s*to|avec lecteur|sans lecteur|disc)"
    r")\b",
    re.I,
)

_OUT_OF_STOCK_RE = re.compile(
    r"\b("
    r"outofstock|out of stock|rupture|indisponible|epuise|epuisee|expire|expiree|"
    r"sold out|plus en stock|stock epuise|bientot disponible|non disponible|"
    r"temporairement en rupture|actuellement indisponible"
    r")\b",
    re.I,
)


def is_ps5_console(
    title: str,
    price_eur: Decimal | None = None,
    min_price: Decimal = Decimal("250"),
    max_price: Decimal = Decimal("700"),
) -> tuple[bool, str]:
    """Vérifie strictement si l'annonce correspond à une vraie console PS5 dans la fourchette."""
    norm = normalize_text(title)
    if not norm:
        return False, "titre_vide"
    if not _PS5_MENTION_RE.search(norm):
        return False, "pas_ps5"
    if _HARD_EXCLUDE_RE.search(norm):
        return False, "exclu_strict"
    if _ACCESSORY_PREFIX_RE.search(norm):
        return False, "prefixe_accessoire"
    if _FOR_PS5_ACCESSORY_RE.search(norm):
        # Exception : "Console PS5 Slim + Manette sans fil DualSense" contient manette DualSense
        # mais commence bien par Console/Pack PS5.
        if not re.match(r"^(?:sony\s+)?(?:console|pack|bundle|ps\s*5|playstation\s*5)\b", norm):
            return False, "accessoire_pour_ps5"
        if re.search(r"\b(?:pour console ps\s*5|pour ps\s*5|compatible ps\s*5|lecteur de disque pour)\b", norm):
            return False, "accessoire_pour_ps5"

    # Doit ressembler à une console (ou au moins nommer la console PS5 sans être un jeu)
    has_positive = bool(_CONSOLE_POSITIVE_RE.search(norm))
    if not has_positive:
        # Cas court type "Sony PlayStation 5" ou "PS5 825Go"
        short_console = bool(re.match(r"^(?:sony\s+)?(?:console\s+)?(?:playstation\s*5|ps\s*5)(?:\s|$|-|\+|/)", norm))
        if not short_console:
            return False, "pas_console_confirmee"

    if price_eur is not None:
        if price_eur < min_price:
            return False, f"prix_trop_bas({price_eur})"
        if price_eur > max_price:
            return False, f"prix_trop_haut({price_eur})"

    return True, "ok"


def detect_edition(title: str) -> tuple[str, bool]:
    """Retourne (edition, is_bundle) : edition dans {'digital', 'standard', 'pro', 'unknown'}."""
    norm = normalize_text(title)

    is_bundle = bool(
        re.search(
            r"\b(?:pack|bundle|jeu inclus|2 manettes|double manette|2eme manette|"
            r"fortnite|astro bot|fc\s*2[4567]|fifa|ea sports|call of duty|spider[- ]?man|"
            r"god of war|gta|horizon|nba\s*2k|cobalt star|gran turismo|ghost of|"
            r"helldivers|elden ring|assassin|final fantasy)\b|\+",
            norm,
        )
    )

    if re.search(r"\b(?:ps\s*5|playstation\s*5)\s+pro\b|\bpro\b.*\b2\s*to\b", norm):
        return "pro", is_bundle

    if re.search(
        r"\b(?:digital|numerique|sans lecteur|edition numerique|digital edition|chassis e\b.*\b(?:digital|numerique|825))\b",
        norm,
    ):
        return "digital", is_bundle

    if re.search(
        r"\b(?:standard|avec lecteur|lecteur de disque|lecteur blu[- ]?ray|disc edition|edition standard|chassis d)\b",
        norm,
    ):
        return "standard", is_bundle

    return "unknown", is_bundle


def detect_condition(title: str, extra: str = "") -> str:
    norm = normalize_text(f"{title} {extra}")
    if re.search(r"\b(?:reconditionne|reconditionnee|refurbished|remis a neuf|seconde vie|back market)\b", norm):
        return "reconditionne"
    if re.search(r"\b(?:occasion|d'occasion|seconde main|used)\b", norm):
        return "occasion"
    return "neuf"


def detect_in_stock(text: str) -> bool:
    """Retourne False si un marqueur clair de rupture/expiration est présent."""
    if not text:
        return True
    norm = normalize_text(text)
    return not bool(_OUT_OF_STOCK_RE.search(norm))


OFFICIAL_SELLERS = {
    "amazon",
    "amazon.fr",
    "auchan",
    "auchan.fr",
    "boulanger",
    "carrefour",
    "cdiscount",
    "cultura",
    "darty",
    "e.leclerc",
    "electro depot",
    "fnac",
    "intermarche",
    "ldlc",
    "leclerc",
    "materiel.net",
    "micromania",
    "playstation direct",
    "playstation direct fr",
    "sony",
    "systeme u",
    "chocobonplan",
    "dealabs",
}

_THIRD_PARTY_HINT_RE = re.compile(
    r"\b(?:vendeur tiers|marketplace|vendeurs tiers|partenaire marketplace)\b",
    re.I,
)


def is_official_seller(seller_name: str, expected_merchant: str = "", title: str = "") -> bool:
    """Vérifie que l'offre provient d'une enseigne officielle et non d'un vendeur tiers marketplace."""
    if _THIRD_PARTY_HINT_RE.search(normalize_text(title)):
        return False
    norm_seller = normalize_text(seller_name)
    if not norm_seller:
        return False
    # Format "Auchan (Multishop)" -> vendeur tiers entre parenthèses
    if "(" in norm_seller and ")" in norm_seller:
        return False
    if expected_merchant:
        norm_exp = normalize_text(expected_merchant)
        if norm_exp in norm_seller or norm_seller in norm_exp:
            return True
    return norm_seller in OFFICIAL_SELLERS

