"""Attendance site location: read a point however HR has it, and find a far-away place.

parse_point / parse_coord read what Google Maps gives: "22.5726, 88.3639", 22°34'21.4"N 88°21'50"E,
or a Google Maps link. find_places also opens the short share links (maps.app.goo.gl) and searches
an address on OpenStreetMap (free, no key). Nothing here saves anything.
"""
import logging
import re
from urllib.parse import parse_qs, unquote_plus, urljoin, urlsplit

import requests

from app.utils.runtime_store import hit_rate

log = logging.getLogger(__name__)

SEARCH_URL = "https://nominatim.openstreetmap.org/search"
ADDRESS_URL = "https://nominatim.openstreetmap.org/reverse"
HEADERS = {"User-Agent": "erp-attendance-sites/1.0", "Accept-Language": "en"}
TIMEOUT = 8

_NUM = r"[+\-−]?\d{1,3}(?:\.\d+)?"
_BODY = rf"({_NUM})\s*[°º]?\s*(?:(\d{{1,2}}(?:\.\d+)?)\s*['′’]\s*)?(?:(\d{{1,2}}(?:\.\d+)?)\s*(?:[\"″”]|'')\s*)?"
_BEFORE = re.compile(rf"([NSEW])\s*{_BODY}", re.I)         # N 22.57
_AFTER = re.compile(rf"{_BODY}([NSEW])?", re.I)            # 22.57 N, 22°34'21"N, 22.57
_LABEL = re.compile(r"\b(?:latitude|longitude|lat|long|lng|lon)\b\s*[:=]?", re.I)
_PAIR = rf"({_NUM})\s*,\s*({_NUM})"
_URL = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)*(?:google\.(?:com|co\.in)|goo\.gl)/\S*", re.I)
# only these are ever opened, checked again at every redirect
_GOOGLE = re.compile(r"(?:(?:www|maps|consent)\.)?google\.(?:com|co\.in)|(?:maps\.app\.)?goo\.gl", re.I)


def _in_range(lat, lng):
    return -90 <= lat <= 90 and -180 <= lng <= 180


def _one(text):
    """(value, hemisphere letter or None) of one coordinate, or None."""
    m = _BEFORE.fullmatch(text)
    if m:
        hemi, deg, mins, secs = m.groups()
    else:
        m = _AFTER.fullmatch(text)
        if not m:
            return None
        deg, mins, secs, hemi = m.groups()
    deg = float(deg.replace("−", "-"))
    mins, secs, hemi = float(mins or 0), float(secs or 0), (hemi or "").upper() or None
    if mins >= 60 or secs >= 60 or (hemi and deg < 0):
        return None
    value = abs(deg) + mins / 60 + secs / 3600
    return (-value if deg < 0 or hemi in ("S", "W") else value), hemi


def parse_coord(value, axis):
    """One latitude ("lat") or longitude ("lng") as a number, or None when it is not one."""
    got = _one(_LABEL.sub(" ", str(value if value is not None else "")).strip(" ,;\t\r\n"))
    if not got or (got[1] and got[1] not in ("NS" if axis == "lat" else "EW")):
        return None
    return got[0] if abs(got[0]) <= (90 if axis == "lat" else 180) else None


def _pair(text):
    text = _LABEL.sub(" ", text).strip(" ,;()\t\r\n")
    # try every place the two halves can meet: a comma, a space, or right after N / S / E / W
    for m in re.finditer(r"\s*[,;/]\s*|\s+|(?<=[NSEW])(?=\s*[\d+\-−])", text, re.I):
        a, b = _one(text[:m.start()].strip()), _one(text[m.end():].strip())
        if not a or not b:
            continue
        if bool(a[1]) != bool(b[1]):
            continue
        if a[1] and (a[1] in "EW") == (b[1] in "EW"):
            continue
        lat, lng = (b[0], a[0]) if a[1] and a[1] in "EW" else (a[0], b[0])
        if _in_range(lat, lng):
            return lat, lng
    return None


def _from_url(url):
    """The point inside a Google Maps link: the pin first, the middle of the screen last."""
    parts = urlsplit(url)
    text = unquote_plus(url)
    pins = re.findall(rf"!3d({_NUM})!4d({_NUM})", text)
    found = [pins[-1]] if pins else []
    query = parse_qs(parts.query)
    for key in ("q", "query", "ll", "destination", "center"):
        for v in query.get(key, []):
            m = re.fullmatch(rf"(?:loc:)?\s*{_PAIR}\s*", v)
            if m:
                found.append(m.groups())
    found += re.findall(rf"/(?:search|place|dir)/(?:[^/]*/)?{_PAIR}", text)
    found += re.findall(rf"@{_PAIR}", text)
    for a, b in found:
        lat, lng = float(a.replace("−", "-")), float(b.replace("−", "-"))
        if _in_range(lat, lng):
            return lat, lng
    # consent page: the real link is inside ?continue=
    inner = (query.get("continue") or [None])[0]
    return _from_url(inner) if inner and inner != url else None


def _link_in(text):
    m = _URL.search(text)
    if not m:
        return None
    url = m.group(0)
    return url if url.lower().startswith("http") else "https://" + url


def parse_point(text):
    """(lat, lng) written in the text, or None. Never goes to the internet."""
    text = str(text or "").strip()
    link = _link_in(text)
    return _from_url(link) if link else _pair(text)


def _open_link(url):
    """Follow a share link to the full one. Returns (point or None, place name or None)."""
    for _ in range(6):
        parts = urlsplit(url)
        if not _GOOGLE.fullmatch(parts.hostname or "") or parts.port or parts.username:
            return None, None
        point = _from_url(url)
        if point:
            return point, None
        r = requests.get("https://" + url.split("://", 1)[1], headers=HEADERS, timeout=TIMEOUT,
                         allow_redirects=False, stream=True)
        r.close()
        if not (r.is_redirect and r.headers.get("Location")):
            break
        url = urljoin(url, r.headers["Location"])
    text = unquote_plus(urlsplit(url).path)
    named = re.search(r"/maps/(?:place|search)/([^/@]+)", text)
    name = (parse_qs(urlsplit(url).query).get("q") or [named.group(1) if named else None])[0]
    return None, name


def _search(text):
    # the free map service allows about one search a second for the whole ERP
    allowed, _ = hit_rate("rl:site-search", 40, 60)
    if not allowed:
        raise ValueError("Too many searches. Please wait a minute and try again")
    r = requests.get(SEARCH_URL, headers=HEADERS, timeout=TIMEOUT,
                     params={"format": "jsonv2", "limit": 6, "countrycodes": "in", "q": text})
    r.raise_for_status()
    return [{"name": p.get("display_name") or text, "latitude": round(float(p["lat"]), 7),
             "longitude": round(float(p["lon"]), 7)} for p in r.json()]


def address_of(lat, lng):
    """The address of a point, or None. Sends only the point, rounded to about 10 m: never who it is."""
    allowed, _ = hit_rate("rl:site-search", 40, 60)
    if not allowed:
        return None
    try:
        r = requests.get(ADDRESS_URL, headers=HEADERS, timeout=TIMEOUT,
                         params={"format": "jsonv2", "zoom": 18, "lat": round(lat, 4), "lon": round(lng, 4)})
        r.raise_for_status()
        return (r.json().get("display_name") or "")[:500] or None
    except (requests.RequestException, ValueError, AttributeError) as e:
        log.warning("address lookup failed: %s", type(e).__name__)
        return None


def find_places(text):
    """[{name, latitude, longitude}] for coordinates, a Google Maps link or an address.
    Raises ValueError with a message for the user."""
    text = str(text or "").strip()
    if len(text) < 3 or len(text) > 2000:
        raise ValueError("Type an address, or paste a Google Maps link or coordinates")
    point, link = parse_point(text), _link_in(text)
    try:
        if not point and link:
            point, text = _open_link(link)
            if not point and not text:
                raise ValueError("This link has no location in it. In Google Maps, press and hold the place, "
                                 "then copy the numbers shown (for example 22.5726, 88.3639)")
        if point:
            return [{"name": None, "latitude": round(point[0], 7), "longitude": round(point[1], 7)}]
        found = _search(text[:200])
    except requests.RequestException as e:
        log.warning("site location lookup failed: %s", type(e).__name__)
        raise ValueError("The map service did not answer. Paste the coordinates, or click the place on the map")
    if not found:
        raise ValueError("Place not found. Try a nearby town or landmark, then click the exact spot on the map")
    return found
