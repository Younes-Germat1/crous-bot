"""
Crous Paris bot
- Checks trouverunlogement.lescrous.fr and monlogementetudiant.beta.gouv.fr (Paris)
  and arpej.fr (all Île-de-France ARPEJ residences)
- Sorts everything by distance to INSTA (Paris 5) and En Place (Paris 11)
- Sends the full list, nearest first, as one ntfy notification when it changes
- Keeps only offers at or below MAX_PRICE
- Sends a phone notification with ntfy for every NEW offer
- Remembers what it already sent in seen.json
"""

import json
import os
import re
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ---------- Settings (change these if you want) ----------
MAX_PRICE = float(os.environ.get("MAX_PRICE", "600"))
# Paris map area (west_north_east_south)
SEARCH_URL = os.environ.get(
    "SEARCH_URL",
    "https://trouverunlogement.lescrous.fr/tools/48/search"
    "?bounds=2.224122_48.902156_2.4697602_48.8155755",
)
MLE_URL = os.environ.get(
    "MLE_URL",
    "https://monlogementetudiant.beta.gouv.fr/trouver-un-logement-etudiant/ville/paris",
)
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")  # set as a GitHub secret
# ----------------------------------------------------------

BASE = "https://trouverunlogement.lescrous.fr"
SEEN_FILE = Path(__file__).with_name("seen.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "fr-FR,fr;q=0.9",
}


def parse_price(text):
    """'476,89 €' -> 476.89"""
    m = re.search(r"(\d[\d\s  ]*(?:[.,]\d+)?)", text or "")
    if not m:
        return None
    num = re.sub(r"[\s  ]", "", m.group(1)).replace(",", ".")
    try:
        return float(num)
    except ValueError:
        return None


def parse_page(html):
    """Return (offers, total_announced) from one search results page."""
    soup = BeautifulSoup(html, "html.parser")
    offers = []
    for card in soup.select("div.fr-card"):
        link = card.select_one("h3.fr-card__title a")
        if not link:
            continue
        href = link.get("href", "")
        badge = card.select_one(".fr-badge")
        details = [li.get_text(" ", strip=True) for li in card.select("li.fr-card__detail")]
        desc = card.select_one(".fr-card__desc")
        offers.append(
            {
                "id": href.rstrip("/").split("/")[-1],
                "name": link.get_text(strip=True),
                "address": desc.get_text(" ", strip=True) if desc else "",
                "details": details,
                "price_text": badge.get_text(strip=True) if badge else "",
                "price": parse_price(badge.get_text() if badge else ""),
                "url": BASE + href if href.startswith("/") else href,
            }
        )

    total = 0
    if not soup.find(string=re.compile("Aucun logement trouvé")):
        h2 = soup.find("h2", string=re.compile(r"logements? trouvés?"))
        if h2:
            m = re.search(r"(\d+)", h2.get_text())
            total = int(m.group(1)) if m else 0
    return offers, total


def fetch_all():
    """Fetch every results page for the search."""
    all_offers, total, page = [], 0, 1
    while page <= 20:
        sep = "&" if "?" in SEARCH_URL else "?"
        url = SEARCH_URL + (f"{sep}page={page}" if page > 1 else "")
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        offers, page_total = parse_page(r.text)
        total = max(total, page_total)
        if not offers:
            break
        new_ids = {o["id"] for o in all_offers}
        offers = [o for o in offers if o["id"] not in new_ids]
        if not offers:
            break
        all_offers.extend(offers)
        page += 1
    return all_offers, total


MLE_BASE = "https://monlogementetudiant.beta.gouv.fr"


def parse_mle_page(html):
    """monlogementetudiant.beta.gouv.fr: residences with a real availability count."""
    soup = BeautifulSoup(html, "html.parser")
    offers = []
    for card in soup.select('div.fr-card[id^="accomodation-"]'):
        link = card.select_one(".fr-card__title a")
        if not link:
            continue
        desc = card.select_one(".fr-card__desc")
        desc_text = desc.get_text(" ", strip=True) if desc else ""
        m = re.search(r"(\d+)\s*Disponibilit", desc_text, re.I)
        available = int(m.group(1)) if m else 0
        price_badge = card.select_one(".fr-card__header .fr-badge")
        price_text = price_badge.get_text(" ", strip=True) if price_badge else ""
        place = card.select_one(".fr-tag")
        href = link.get("href", "")
        offers.append(
            {
                "id": card.get("id", "").replace("accomodation-", ""),
                "name": link.get_text(strip=True),
                "address": place.get_text(strip=True) if place else "",
                "details": [desc_text.split(str(available))[0].strip()] if desc_text else [],
                "available": available,
                "price_text": price_text,
                "price": parse_price(price_text),
                "url": MLE_BASE + href if href.startswith("/") else href,
            }
        )
    return offers


def fetch_mle():
    all_offers = []
    for page in range(1, 6):
        url = MLE_URL + (f"?page={page}" if page > 1 else "")
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        offers = [o for o in parse_mle_page(r.text) if o["id"] not in {x["id"] for x in all_offers}]
        if not offers:
            break
        all_offers.extend(offers)
    return all_offers


ARPEJ_URL = os.environ.get("ARPEJ_URL", "https://www.arpej.fr/fr/nos-residences/")
# Which ARPEJ region to watch (exact title on the site). Empty = all of France.
ARPEJ_REGION = os.environ.get("ARPEJ_REGION", "Île-de-France")
# Skip the "partie Pour Jeunes Actifs" residences (they are for workers, not students)
ARPEJ_SKIP_JEUNES_ACTIFS = os.environ.get("ARPEJ_SKIP_JEUNES_ACTIFS", "true") == "true"


def parse_arpej_page(html):
    """arpej.fr/fr/nos-residences/: every residence with its city, price and free rooms."""
    soup = BeautifulSoup(html, "html.parser")
    offers = []
    for region in soup.select("div.residences-index__region"):
        title = region.select_one(".residences-index__region-title")
        region_name = title.find(string=True, recursive=False).strip() if title else ""
        if ARPEJ_REGION and region_name.lower() != ARPEJ_REGION.lower():
            continue
        for city in region.select("li.residences-index__city"):
            city_el = city.select_one(".residences-index__city-name")
            city_name = city_el.get_text(strip=True) if city_el else ""
            for item in city.select("li.residences-index__item"):
                link = item.select_one("a")
                if not link:
                    continue
                meta = " ".join(m.get_text(" ", strip=True) for m in item.select(".residences-index__meta"))
                meta = re.sub(r"\s+", " ", meta)
                price_m = re.search(r"dès\s*([\d\s.,]+)\s*€", meta)
                avail_m = re.search(r"(\d+)\s*disponibles?", meta)
                href = link.get("href", "")
                price = parse_price(price_m.group(1)) if price_m else None
                offers.append(
                    {
                        "id": href.rstrip("/").split("/")[-1],
                        "name": link.get_text(strip=True),
                        "address": city_name,
                        "available": int(avail_m.group(1)) if avail_m else 0,
                        "price_text": f"dès {price:.0f} €" if price is not None else "",
                        "price": price,
                        "url": href,
                    }
                )
    return offers


def fetch_arpej():
    r = requests.get(ARPEJ_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return parse_arpej_page(r.text)


def is_paris(place):
    """True for 'Paris', 'Paris 18', '75018 Paris'... (not 'Cormeilles-en-Parisis')."""
    return bool(re.search(r"\bparis\b", (place or "").lower())) or bool(re.match(r"\s*75\d{3}", place or ""))


def notify(title, message, click_url=None, priority=5, tags="house", actions=None):
    """Send a phone notification through ntfy (JSON = accents and € work)."""
    payload = {
        "topic": NTFY_TOPIC,
        "title": title,
        "message": message,
        "priority": priority,  # 5 = max (alarm), 3 = normal
        "tags": [tags],
    }
    if click_url:
        payload["click"] = click_url
    if actions:
        payload["actions"] = actions
    if not NTFY_TOPIC:
        print("[no NTFY_TOPIC set] would send:", json.dumps(payload, ensure_ascii=False))
        return
    r = requests.post("https://ntfy.sh/", json=payload, timeout=30)
    print("ntfy:", r.status_code)


# ---------- Distance to INSTA and En Place ----------
PLACES = {
    "INSTA": (48.844841, 2.35455),      # 17 rue Linné, 75005 Paris
    "En Place": (48.858293, 2.388571),  # 13 rue de Mont-Louis, 75011 Paris
}
GEO_FILE = Path(__file__).with_name("geocache.json")


def km(a, b):
    """Straight-line distance in km."""
    from math import asin, cos, radians, sin, sqrt
    lat1, lon1, lat2, lon2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * asin(sqrt(h))


def geocode(text):
    """Address -> (lat, lon) with the French government geocoder."""
    if not text:
        return None
    for url in ("https://data.geopf.fr/geocodage/search", "https://api-adresse.data.gouv.fr/search/"):
        try:
            r = requests.get(url, params={"q": text[:200], "limit": 1}, timeout=15)
            feats = r.json().get("features") or []
            if feats:
                lon, lat = feats[0]["geometry"]["coordinates"]
                return [lat, lon]
        except Exception:
            continue
    return None


def coords_for(o, cache):
    """GPS point of an offer: from its page (ARPEJ / MonLogementEtudiant), else geocode the address."""
    key = o["url"] or o["name"]
    if key in cache:
        return cache[key]
    pt = None
    try:
        html = requests.get(o["url"], headers=HEADERS, timeout=20).text
        la = re.search(r'latitude\\?"\s*:\s*\\?"?(-?\d+\.\d+)', html)
        lo = re.search(r'longitude\\?"\s*:\s*\\?"?(-?\d+\.\d+)', html)
        if la and lo:
            pt = [float(la.group(1)), float(lo.group(1))]
    except Exception:
        pass
    if pt is None:
        pt = geocode(o.get("address") or "") or geocode(f"{o['name']} {o.get('address', '')}")
    if pt is not None:
        cache[key] = pt
    return pt


def add_distances(offers, cache):
    for o in offers:
        pt = coords_for(o, cache)
        o["dist"] = {n: km(pt, p) for n, p in PLACES.items()} if pt else None
        o["score"] = sum(o["dist"].values()) if o["dist"] else 9999


def dist_line(o):
    if not o.get("dist"):
        return "📍 Distance inconnue"
    return "📍 " + " · ".join(f"{n} {d:.1f} km".replace(".", ",") for n, d in o["dist"].items())


def send_list(offers, seen):
    """One ntfy notification with everything available, nearest to INSTA + En Place first,
    each with its link. Sent only when the list changes."""
    ranked = sorted(offers, key=lambda x: x["score"])
    signature = "v2|" + "|".join(f"{o['site']}:{o['id']}:{o.get('available', '')}" for o in ranked)
    if signature == seen.get("_list_signature"):
        return
    seen["_list_signature"] = signature
    if not ranked:
        return
    footer = "\n\nDistances à vol d'oiseau vers INSTA (Paris 5) et En Place (Paris 11)."
    lines = []
    for i, o in enumerate(ranked, 1):
        d = o.get("dist") or {}
        f = lambda n: f"{d[n]:.1f}".replace(".", ",") if n in d else "?"
        flag = "🚨 " if (is_paris(o.get("address")) or o["site"] == "Crous") else ""
        price = re.sub(r"(?i)^(à partir de|dès)\s*", "", o["price_text"])
        item = (
            f"{i}. {flag}{o['name']} ({o['address']}) – {price} – INSTA {f('INSTA')} km · En Place {f('En Place')} km – {o['site']}\n"
            f"👉 {o['url']}"
        )
        # ntfy messages must stay under 4096 bytes
        if len(("\n\n".join(lines + [item]) + footer).encode()) > 3900:
            lines.append(f"… et {len(ranked) - i + 1} autre(s) plus loin")
            break
        lines.append(item)
    # Buttons to open the 3 nearest directly
    actions = [
        {"action": "view", "label": f"{n}. {o['name']}"[:40], "url": o["url"], "clear": False}
        for n, o in enumerate(ranked[:3], 1)
    ]
    notify(
        f"📋 {len(ranked)} logement(s) dispo – du plus proche au plus loin",
        "\n\n".join(lines) + footer,
        priority=3,
        tags="clipboard",
        actions=actions,
    )


def main():
    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    cache = json.loads(GEO_FILE.read_text()) if GEO_FILE.exists() else {}
    available = []  # everything available now (for the list)
    pending = []    # new ones to notify

    # ---- Site 1: Crous ----
    try:
        offers, total = fetch_all()
    except Exception as e:  # site down or blocked
        print("Crous error:", e)
        offers, total = [], 0
    print(f"Site says {total} housing(s); parsed {len(offers)} card(s).")

    # Safety: the site shows results but the bot can't read them -> layout changed
    if total > 0 and not offers:
        if not seen.get("_layout_warning_sent"):
            notify(
                "Crous bot : mise à jour nécessaire",
                "Le site Crous a changé de présentation, le bot n'arrive plus à lire les annonces.",
                SEARCH_URL,
                priority=3,
                tags="warning",
            )
            seen["_layout_warning_sent"] = True
        offers = []
    else:
        seen.pop("_layout_warning_sent", None)

    cheap = [o for o in offers if o["price"] is not None and o["price"] <= MAX_PRICE]
    for o in cheap:
        o["site"] = "Crous"
        available.append(o)
        key = f"{o['id']}|{o['price_text']}"
        if key not in seen:
            pending.append((o, key, "Crous", "ouvrir le logement et réserver vite !"))

    # ---- Site 2: monlogementetudiant.beta.gouv.fr ----
    mle_ok = 0
    try:
        mle = fetch_mle()
        print(f"MonLogementEtudiant: {len(mle)} residence(s) read.")
        mle_ok = len(mle)
        for o in mle:
            if o["available"] <= 0 or o["price"] is None or o["price"] > MAX_PRICE:
                continue
            o["site"] = "MonLogementEtudiant"
            available.append(o)
            key = f"mle|{o['id']}|{o['available']}"
            if key not in seen:
                pending.append((o, key, "Logement étudiant", "voir la résidence et faire ta demande vite !"))
    except Exception as e:
        print("MonLogementEtudiant error:", e)

    # ---- Site 3: ARPEJ ----
    arpej_ok = 0
    try:
        arpej = fetch_arpej()
        print(f"ARPEJ: {len(arpej)} residence(s) read.")
        arpej_ok = len(arpej)
        for o in arpej:
            if ARPEJ_SKIP_JEUNES_ACTIFS and "jeunes actifs" in o["name"].lower():
                continue
            if o["available"] <= 0 or o["price"] is None or o["price"] > MAX_PRICE:
                continue
            o["site"] = "ARPEJ"
            available.append(o)
            key = f"arpej|{o['id']}|{o['available']}"
            if key not in seen:
                pending.append((o, key, "ARPEJ", "voir la résidence et réserver vite !"))
    except Exception as e:
        print("ARPEJ error:", e)

    # ---- Distances + alerts, nearest first ----
    add_distances(available, cache)
    # ntfy shows the newest on top -> send the farthest first so the nearest ends up on top
    for o, key, label, action in sorted(pending, key=lambda x: x[0]["score"], reverse=True):
        dispo = f"{o['available']} logement(s) disponible(s)\n" if o.get("available") else ""
        details = (" - ".join(o.get("details", [])[:3]) + "\n") if o.get("site") == "Crous" else ""
        msg = (
            f"{o['name']} – {o['address']}\n{o['price_text']} / mois\n{dispo}{details}"
            f"{dist_line(o)}\nTouche cette notification pour {action}"
        )
        if is_paris(o["address"]) or o["site"] == "Crous":
            notify(f"🚨 PARIS – {label} – {o['name']} – {o['price_text']}", msg, o["url"], priority=5)
        else:
            notify(f"🏠 {label} – {o['address']} – {o['price_text']}", msg, o["url"], priority=3)
        seen[key] = o["name"]
        print("NEW:", o["site"], o["name"], o["address"], o["price_text"], dist_line(o), o["url"])
    if not pending:
        print(f"Nothing new at or below {MAX_PRICE:.0f} EUR.")

    send_list(available, seen)

    # Manual test run -> always send a "bot OK" notification
    if os.environ.get("TEST_NOTIFY") == "true":
        best = sorted(available, key=lambda x: x["score"])[:1]
        top = f" Le plus proche : {best[0]['name']} ({dist_line(best[0])[2:]})." if best else ""
        notify(
            "✅ Crous bot fonctionne",
            f"Crous Paris : {total} logement(s) affiché(s), {len(cheap)} à {MAX_PRICE:.0f} € ou moins. "
            f"MonLogementEtudiant : {mle_ok} résidence(s) lue(s). "
            f"ARPEJ : {arpej_ok} résidence(s) lue(s). "
            f"{len(available)} dispo en tout.{top} "
            "Tu recevras une alerte dès qu'un nouveau apparaît.",
            SEARCH_URL,
            priority=3,
            tags="white_check_mark",
        )

    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=2))
    GEO_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
