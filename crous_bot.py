"""
Crous Paris bot
- Checks trouverunlogement.lescrous.fr (all Île-de-France), arpej.fr, logement.smerra.fr (Fac-Habitat + Logifac)
  and monlogementetudiant.beta.gouv.fr (all Île-de-France)
- Alerts only when a residence becomes available (no repeats when its room count changes)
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
# Crous search area: all of Ile-de-France (west_north_east_south)
SEARCH_URL = os.environ.get(
    "SEARCH_URL",
    "https://trouverunlogement.lescrous.fr/tools/48/search"
    "?bounds=1.4462_49.2415_3.5592_48.1203",
)
MLE_URL = os.environ.get(
    "MLE_URL",
    "https://monlogementetudiant.beta.gouv.fr/trouver-un-logement-etudiant?bbox=1.4462,48.1203,3.5592,49.2415",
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
        r.encoding = "utf-8"  # the Crous site doesn't declare it -> accents/€ came out garbled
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
    """All of Ile-de-France. Results come sorted by availability, so stop after the first page
    that contains a residence with no free room."""
    all_offers = []
    sep = "&" if "?" in MLE_URL else "?"
    for page in range(1, 26):
        url = MLE_URL + (f"{sep}page={page}" if page > 1 else "")
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        known = {x["id"] for x in all_offers}
        offers = [o for o in parse_mle_page(r.text) if o["id"] not in known]
        if not offers:
            break
        all_offers.extend(offers)
        if any(o["available"] <= 0 for o in offers):
            break
    return all_offers


FAC_URL = os.environ.get("FAC_URL", "https://logement.smerra.fr/ville/paris/")


def parse_fac_page(html):
    """logement.smerra.fr city page: Fac-Habitat + Logifac residences, with a status badge
    ('Dispo immédiate', 'Dispo à venir', 'Complet')."""
    soup = BeautifulSoup(html, "html.parser")
    offers = []
    for card in soup.select("div.card-logement"):
        link = card.select_one("a[href]")
        name = card.select_one("[data-residence-name]")
        if not link or not name:
            continue
        addr_el = link.select_one("p")
        address = addr_el.get_text(" ", strip=True) if addr_el else ""
        price_el = card.select_one("p.text-sm span.font-semibold")
        price = parse_price(price_el.get_text()) if price_el else None
        status = ""
        for p in card.select("p"):
            t = p.get_text(" ", strip=True)
            if re.search(r"(?i)dispo|complet", t):
                status = t
        offers.append(
            {
                "id": card.get("data-residence-id") or link["href"].rstrip("/").split("/")[-1],
                "name": name.get_text(strip=True),
                # "36 Allée Eric Chabeur, 75013, Paris" -> keep "75013 Paris" style for the city
                "address": address,
                "city": (lambda x: f"{x[-1]} ({x[-2]})" if len(x) >= 2 else address)([y.strip() for y in address.split(",")]),
                "status": status,
                "available": 1 if re.search(r"(?i)imm[ée]diate", status) else 0,
                "price_text": f"{price:.0f} €" if price is not None else "",
                "price": price,
                "url": link["href"],
            }
        )
    return offers


def fetch_fac():
    r = requests.get(FAC_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return parse_fac_page(r.text)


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
    signature = "v3|" + "|".join(sorted(o["key"] for o in ranked))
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
        place = o.get("city") or o.get("address", "")
        flag = "🚨 " if (is_paris(place)) else ""
        price = re.sub(r"(?i)^(à partir de|dès)\s*", "", o["price_text"])
        item = (
            f"{i}. {flag}{o['name']} ({place}) – {price} – INSTA {f('INSTA')} km · En Place {f('En Place')} km – {o['site']}\n"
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


def _norm(t):
    import unicodedata
    t = unicodedata.normalize("NFD", (t or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def same_key(o):
    """Same residence listed on two sites (e.g. Fac-Habitat + MonLogementEtudiant + ARPEJ)."""
    name = _norm(re.sub(r"(?i)fac-habitat|logifac|r[ée]sidence|\(.*?\)", " ", o["name"]))
    place = o.get("city") or o.get("address", "")
    city = _norm(re.sub(r"\(.*?\)|\d+", " ", place.split(",")[-1]))
    city = re.sub(r"\s+sur\s+seine$", "", city)  # "saint ouen sur seine" == "saint ouen"
    return f"{name}|{city}"


SOURCE_ORDER = {"Crous": 0, "ARPEJ": 1, "Fac-Habitat": 2, "MonLogementEtudiant": 3}
REALERT_HOURS = 12  # don't alert again for the same residence within this time


def main():
    import time
    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    cache = json.loads(GEO_FILE.read_text()) if GEO_FILE.exists() else {}
    available = []  # everything available now
    counts = {}

    # ---- Site 1: Crous (Ile-de-France) ----
    try:
        offers, total = fetch_all()
    except Exception as e:  # site down or blocked
        print("Crous error:", e)
        offers, total = [], 0
    print(f"Crous: site says {total} housing(s); parsed {len(offers)} card(s).")
    if total > 0 and not offers:
        if not seen.get("_layout_warning_sent"):
            notify(
                "Crous bot : mise à jour nécessaire",
                "Le site Crous a changé de présentation, le bot n'arrive plus à lire les annonces.",
                SEARCH_URL, priority=3, tags="warning",
            )
            seen["_layout_warning_sent"] = True
    else:
        seen.pop("_layout_warning_sent", None)
    counts["Crous"] = total
    for o in offers:
        if o["price"] is not None and o["price"] <= MAX_PRICE:
            o["site"], o["key"] = "Crous", f"crous|{o['id']}"
            available.append(o)

    # ---- Other sites ----
    def add(site, fetch, keep=lambda o: True):
        try:
            got = fetch()
            counts[site] = len(got)
            print(f"{site}: {len(got)} residence(s) read.")
            for o in got:
                if o["available"] <= 0 or o["price"] is None or o["price"] > MAX_PRICE or not keep(o):
                    continue
                o["site"], o["key"] = site, f"{site.lower()}|{o['id']}"
                available.append(o)
        except Exception as e:
            counts[site] = "erreur"
            print(f"{site} error:", e)

    add("ARPEJ", fetch_arpej, keep=lambda o: not (ARPEJ_SKIP_JEUNES_ACTIFS and "jeunes actifs" in o["name"].lower()))
    add("Fac-Habitat", fetch_fac)
    add("MonLogementEtudiant", fetch_mle)

    # Same residence on two sites -> keep one (Crous, ARPEJ, Fac-Habitat before MonLogementEtudiant)
    uniq = {}
    for o in sorted(available, key=lambda x: SOURCE_ORDER.get(x["site"], 9)):
        uniq.setdefault(same_key(o), o)
    available = list(uniq.values())

    add_distances(available, cache)

    # ---- Alerts: only when a residence BECOMES available (not when its room count changes) ----
    now = time.time()
    first_run = "_prev_available" not in seen
    prev = set(seen.get("_prev_available", []))
    last = seen.setdefault("_last_alert", {})
    new = []
    for o in available:
        if o["key"] in prev or first_run:
            continue
        if now - last.get(o["key"], 0) < REALERT_HOURS * 3600:
            continue
        new.append(o)
    # ntfy shows the newest on top -> send the farthest first so the nearest ends up on top
    for o in sorted(new, key=lambda x: x["score"], reverse=True):
        place = o.get("city") or o.get("address", "")
        dispo = f"{o['available']} logement(s) disponible(s)\n" if o.get("available", 0) > 1 else ""
        details = (" - ".join(o.get("details", [])[:3]) + "\n") if o["site"] == "Crous" else ""
        msg = (
            f"{o['name']} – {place}\n{o['price_text']} / mois\n{dispo}{details}"
            f"{dist_line(o)}\nSite : {o['site']}\nTouche cette notification pour voir et réserver vite !"
        )
        if is_paris(place):
            notify(f"🚨 PARIS – {o['site']} – {o['name']} – {o['price_text']}", msg, o["url"], priority=5)
        else:
            notify(f"🏠 {o['site']} – {place} – {o['price_text']}", msg, o["url"], priority=3)
        last[o["key"]] = now
        print("NEW:", o["site"], o["name"], place, o["price_text"], dist_line(o), o["url"])
    if not new:
        print("Nothing newly available.")
    # forget old alert times (> 7 days)
    for k in [k for k, t in last.items() if now - t > 7 * 86400]:
        del last[k]
    seen["_prev_available"] = sorted(o["key"] for o in available)

    send_list(available, seen)

    # Manual test run -> always send a "bot OK" notification
    if os.environ.get("TEST_NOTIFY") == "true":
        best = sorted(available, key=lambda x: x["score"])[:1]
        top = f" Le plus proche : {best[0]['name']} ({dist_line(best[0])[2:]})." if best else ""
        sites = " · ".join(f"{k} : {v}" for k, v in counts.items())
        notify(
            "✅ Crous bot fonctionne",
            f"Lu : {sites}. {len(available)} résidence(s) dispo à {MAX_PRICE:.0f} € ou moins.{top} "
            "Tu recevras une alerte dès qu'une nouvelle se libère.",
            SEARCH_URL, priority=3, tags="white_check_mark",
        )

    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=2))
    GEO_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
