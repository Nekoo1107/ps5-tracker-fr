# Tracker PS5 France (< 700 €, priorité Digital)

Surveille en continu les consoles **PlayStation 5 en France** (priorité **PS5 Digital**, tout modèle accepté sous **700 €** : Digital, Standard/Slim, Pro, Packs) sur les marchands directs, supermarchés/hypermarchés et agrégateurs français.

## Sources surveillées

- **HTTP direct (ultra-rapide, ~3 s)** :
  - **E.Leclerc** (`e.leclerc`)
  - **Auchan** (`auchan.fr`)
  - **LDLC** (`ldlc.com`)
  - **Materiel.net** (`materiel.net`)
  - **Electro Dépôt** (`electrodepot.fr`)
  - **ChocoBonPlan** (agrégateur temps réel : Carrefour, E.Leclerc, Auchan, Fnac, Darty, Boulanger, Amazon, Cdiscount, Micromania, Cultura…)
  - **Dealabs** (groupes PS5 + flux RSS temps réel : capture aussi les promos catalogues hypermarchés / fidélité Carrefour, Leclerc, Auchan, Intermarché, Super U…)
- **Navigateur Chrome via Playwright** (sans contournement de CAPTCHA ; si un site affiche un défi anti-bot, il est signalé proprement `blocked_antibot` sans bloquer le reste) :
  - **Carrefour**, **Amazon.fr**, **Cdiscount**, **PlayStation Direct FR**, **Idealo.fr** (comparateur multi-marchands)
  - Optionnels : **Boulanger**, **Fnac**, **Darty**, **Micromania**, **Cultura**, **Back Market**

## Filtrage intelligent

- Exclut automatiquement manettes DualSense, PlayStation Portal, PSVR2, lecteurs seuls, façades, jeux seuls, boîtes vides et consoles HS/pour pièces.
- Seuil configurable (`min_price_eur: 250`, `max_price_eur: 700`).
- Trie en priorité les **PS5 Digital ⭐**, puis par prix croissant.
- Déduplication **SQLite** (`ps5_tracker/data/ps5_alerts.sqlite3`) : n'alerte qu'une seule fois par offre, et ré-alerte si le prix baisse.

## Lancement rapide

Depuis la racine du projet (`Scrapper location`) :

```bash
# Scan complet à blanc (sans envoyer d'alertes)
.venv/bin/python -m ps5_tracker.tracker --dry-run

# Scan ultra-rapide HTTP uniquement (~3 secondes, sans lancer Chrome)
.venv/bin/python -m ps5_tracker.tracker --no-browser --dry-run

# Surveillance continue toutes les 15 minutes (avec alertes)
.venv/bin/python -m ps5_tracker.tracker --loop 15

# Changer le budget ou filtrer Digital uniquement
.venv/bin/python -m ps5_tracker.tracker --max-price 650 --digital-only --dry-run

# Inclure aussi les annonces en rupture / expirées (pour voir les tarifs actuels)
.venv/bin/python -m ps5_tracker.tracker --all-stock --dry-run
```

## Alertes

Le tracker active par défaut les **notifications macOS natives** (avec son) et prend en charge automatiquement les clés dans `.env` (à la racine ou dans `ps5_tracker/.env`) :

```bash
# Telegram (même format que le tracker location)
TELEGRAM_BOT_TOKEN="123456789:ABC..."
TELEGRAM_CHAT_ID="123456789"

# Optionnel : Discord Webhook
# DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."

# Optionnel : Pushover
# PUSHOVER_USER_KEY="u..."
# PUSHOVER_API_TOKEN="a..."
```

Tester les notifications :

```bash
.venv/bin/python -m ps5_tracker.tracker --test-notify
```

## Lancer 24h/24 (GitHub Actions)

Le workflow [.github/workflows/ps5-tracker.yml](../.github/workflows/ps5-tracker.yml) est déployé sur le dépôt public **`Nekoo1107/ps5-tracker-fr`** : il se déclenche toutes les 30 minutes (`:07` et `:37`) et boucle pendant **28 minutes** avec un scan **toutes les 60 secondes**, 24h/24, même Mac éteint (13 fiches exactes `watchlist` + **PlayStation Direct FR** en DOM réel + E.Leclerc, Auchan, LDLC, Materiel.net, Electro Dépôt, ChocoBonPlan, Dealabs), avec cache SQLite anti-doublon et alertes Telegram incluant le **lien direct de la page produit**.

## Lancer en arrière-plan sur Mac

```bash
nohup .venv/bin/python -u -m ps5_tracker.tracker --loop 10 > ps5_tracker/tracker.log 2>&1 &
```
