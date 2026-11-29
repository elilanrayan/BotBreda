import json
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# ==========================================
# CONFIGURATION UTILISATEUR
# ==========================================
MIN_PRICE = 650           # Loyer minimum (€)
MAX_PRICE = 1150          # Loyer maximum (€) - marge autour de 1000 €
MAX_DISTANCE_KM = 2.5     # Distance max à vol d'oiseau de BUas (~8-10 min à vélo)
REQUIRE_FURNISHED = True  # True = uniquement meublé ("furnished" / "gemeubileerd")

# Coordonnées de BUas (Mgr. Hopmansstraat 2, 4817 JS Breda - Brabantpark)
BUAS_COORDS = (51.5914, 4.7931)

# Notifications (laisse vide pour afficher uniquement dans le terminal)
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

SEEN_FILE = Path("seen_listings.json")
GEOCACHE_FILE = Path("geocode_cache.json")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,nl;q=0.8",
}


@dataclass
class Listing:
    source: str
    title: str
    price: int
    address: str
    furnished: bool
    url: str
    distance_km: Optional[float] = None


# ==========================================
# UTILITAIRES (PRIX, DISTANCE, CACHE)
# ==========================================
def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return default
    return default


def save_json(path: Path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_price(text: str) -> Optional[int]:
    match = re.search(r"€\s*([\d.,]+)", text)
    if not match:
        return None
    raw = match.group(1)
    raw = re.sub(r"[.,]\d{2}$", "", raw)  # Retire les centimes (.00 / ,00)
    digits = re.sub(r"[^\d]", "", raw)    # Retire les séparateurs de milliers
    return int(digits) if digits else None


def haversine_km(coord1: Tuple[float, float], coord2: Tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, coord1)
    lat2, lon2 = map(math.radians, coord2)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return round(6371.0 * 2 * math.asin(math.sqrt(a)), 2)


def geocode_breda(address: str, cache: dict) -> Optional[Tuple[float, float]]:
    """Géocode une adresse/rue/code postal à Breda via OpenStreetMap (Nominatim)."""
    clean_query = f"{address}, Breda, Netherlands".strip(", ")
    if clean_query in cache:
        val = cache[clean_query]
        return tuple(val) if val else None

    try:
        time.sleep(1.1)  # Respecte la limite Nominatim (1 req/sec)
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": clean_query, "format": "json", "limit": 1},
            headers={"User-Agent": "BredaBUasStudioBot/1.0"},
            timeout=10,
        )
        data = resp.json()
        if data:
            coords = (float(data[0]["lat"]), float(data[0]["lon"]))
            cache[clean_query] = list(coords)
            save_json(GEOCACHE_FILE, cache)
            return coords
    except Exception as e:
        print(f"[Géocodage] Erreur pour '{clean_query}': {e}", flush=True)

    cache[clean_query] = None
    save_json(GEOCACHE_FILE, cache)
    return None


def is_furnished(text: str) -> bool:
    low = text.lower()
    if "unfurnished" in low or "niet gemeubileerd" in low or "kaal" in low:
        return False
    return any(kw in low for kw in ("furnished", "gemeubileerd", "meublé"))


def is_studio(text: str) -> bool:
    return "studio" in text.lower()


# ==========================================
# RÉCUPÉRATION HTML (PLAYWRIGHT + REPLI HTTP)
# ==========================================
def fetch_html_playwright(page, url: str, wait_ms: int = 3500) -> str:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(wait_ms)
        return page.content()
    except Exception as e:
        print(f"[Playwright] Échec sur {url}: {e}", flush=True)
        return ""


def fetch_html_http(url: str) -> str:
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        resp.raise_for_status()
        return resp.text
    except Exception as e:
        print(f"[HTTP] Échec sur {url}: {e}", flush=True)
        return ""


def get_page_html(page, url: str, wait_ms: int = 3500) -> str:
    html = fetch_html_playwright(page, url, wait_ms=wait_ms)
    if html:
        return html
    print(f"[Repli HTTP] Tentative directe sur {url}...", flush=True)
    return fetch_html_http(url)


# ==========================================
# SCRAPERS (PARARIUS & KAMERNET)
# ==========================================
def parse_pararius_html(html: str) -> List[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    results: List[Listing] = []

    for item in soup.select("section.listing-search-item"):
        full_text = item.get_text(" ", strip=True)
        link_el = item.select_one("a.listing-search-item__link--title")
        if not link_el or not link_el.get("href"):
            continue

        title = link_el.get_text(strip=True)
        href = urljoin("https://www.pararius.com", link_el["href"])

        if not is_studio(title) and not is_studio(href):
            continue

        price_el = item.select_one(".listing-search-item__price")
        price = parse_price(price_el.get_text(" ", strip=True) if price_el else full_text)
        if price is None:
            continue

        sub_el = item.select_one(".listing-search-item__sub-title")
        address = sub_el.get_text(" ", strip=True) if sub_el else title

        results.append(
            Listing(
                source="Pararius",
                title=title,
                price=price,
                address=address,
                furnished=is_furnished(full_text),
                url=href,
            )
        )
    return results


def parse_kamernet_html(html: str, base_url: str) -> List[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    results: List[Listing] = []
    seen_urls = set()

    for link_el in soup.select('a[href*="/for-rent/studio-breda/"]'):
        href = urljoin("https://kamernet.nl", link_el["href"].split("?")[0])
        if href in seen_urls or href.rstrip("/") == base_url.rstrip("/"):
            continue

        card = link_el.find_parent(["article", "div"])
        full_text = card.get_text(" ", strip=True) if card else link_el.get_text(" ", strip=True)

        price = parse_price(full_text)
        if price is None:
            continue

        seen_urls.add(href)
        slug_parts = [p for p in href.split("/") if p]
        street_guess = slug_parts[-2].replace("-", " ").title() if len(slug_parts) >= 2 else "Breda"
        title = link_el.get_text(" ", strip=True) or f"Studio {street_guess}"

        results.append(
            Listing(
                source="Kamernet",
                title=title[:80],
                price=price,
                address=street_guess,
                furnished=is_furnished(full_text),
                url=href,
            )
        )
    return results


# ==========================================
# NOTIFICATIONS
# ==========================================
def send_notifications(listing: Listing):
    dist_str = f"{listing.distance_km} km de BUas" if listing.distance_km is not None else "Distance inconnue"
    furn_str = "Meublé" if listing.furnished else "Non précisé / Gestoffeerd"

    msg = (
        f"🏠 **Nouveau studio à Breda ({listing.source})**\n"
        f"**Titre :** {listing.title}\n"
        f"**Loyer :** {listing.price} €/mois\n"
        f"**Adresse :** {listing.address} ({dist_str})\n"
        f"**État :** {furn_str}\n"
        f"**Lien :** {listing.url}"
    )

    print("\n" + "=" * 50, flush=True)
    print(msg.replace("**", ""), flush=True)
    print("=" * 50, flush=True)

    if DISCORD_WEBHOOK_URL:
        try:
            requests.post(DISCORD_WEBHOOK_URL, json={"content": msg}, timeout=10)
        except Exception as e:
            print(f"[Discord] Erreur d'envoi: {e}", flush=True)

    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": msg.replace("**", ""),
                    "disable_web_page_preview": False,
                },
                timeout=10,
            )
        except Exception as e:
            print(f"[Telegram] Erreur d'envoi: {e}", flush=True)


# ==========================================
# EXÉCUTION UNIQUE
# ==========================================
def run_check():
    seen_urls = set(load_json(SEEN_FILE, []))
    geocache = load_json(GEOCACHE_FILE, {})
    all_listings: List[Listing] = []

    pararius_url = "https://www.pararius.com/apartments/breda"
    kamernet_url = "https://kamernet.nl/en/for-rent/studio-breda"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=HTTP_HEADERS["User-Agent"],
            locale="en-US",
        )
        page = context.new_page()

        print(f"[{time.strftime('%H:%M:%S')}] Scan de Pararius...", flush=True)
        html_pararius = get_page_html(page, pararius_url, wait_ms=3000)
        pararius_items = parse_pararius_html(html_pararius) if html_pararius else []
        print(f"[{time.strftime('%H:%M:%S')}] Pararius : {len(pararius_items)} studio(s) détecté(s).", flush=True)

        print(f"[{time.strftime('%H:%M:%S')}] Scan de Kamernet...", flush=True)
        html_kamernet = get_page_html(page, kamernet_url, wait_ms=4000)
        kamernet_items = parse_kamernet_html(html_kamernet, kamernet_url) if html_kamernet else []
        print(f"[{time.strftime('%H:%M:%S')}] Kamernet : {len(kamernet_items)} studio(s) détecté(s).", flush=True)

        browser.close()

    all_listings.extend(pararius_items)
    all_listings.extend(kamernet_items)

    new_matches = 0
    for listing in all_listings:
        if listing.url in seen_urls:
            continue

        if not (MIN_PRICE <= listing.price <= MAX_PRICE):
            continue

        if REQUIRE_FURNISHED and not listing.furnished:
            continue

        coords = geocode_breda(listing.address, geocache)
        if coords:
            listing.distance_km = haversine_km(BUAS_COORDS, coords)
            if listing.distance_km > MAX_DISTANCE_KM:
                continue

        seen_urls.add(listing.url)
        new_matches += 1
        send_notifications(listing)

    save_json(SEEN_FILE, sorted(seen_urls))
    print(
        f"[{time.strftime('%H:%M:%S')}] Terminé ({len(all_listings)} scannés, {new_matches} nouveau(x) match(s)).",
        flush=True,
    )


if __name__ == "__main__":
    print(
        f"Bot démarré (passe unique) | Budget: {MIN_PRICE}-{MAX_PRICE} € | Max {MAX_DISTANCE_KM} km de BUas",
        flush=True,
    )
    run_check()
