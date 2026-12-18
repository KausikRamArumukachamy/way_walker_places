"""Build Waywaker's offline place files from OpenStreetMap data.

Only the places the app needs are kept: cities, towns, villages, suburbs,
railway / metro / tram stations, bus stations and stops, airports and ferry
terminals. Everything else (roads, buildings, shops, houses) is dropped, so a
1.5 GB country download becomes a file of a few MB.

Commands
--------
  pack  <file.osm.pbf> --id india --cc IN --title India --out packs/
        One country file  ->  packs/india.db.gz  (downloaded inside the app)

  base  packs/ --out base.db.gz
        World file built from every pack: cities, towns, stations, airports,
        ferries and bus stations (no bus stops / villages). Shipped in the app.

  countries --out packs/ [--only india] [--shard 0/8]
        Download each country from Geofabrik, build its pack, delete the
        download. (GitHub Actions runs this in 8 parallel parts.)

  finish packs/
        Write packs/manifest.json and packs/base.db.gz from all packs.

Data (c) OpenStreetMap contributors, ODbL 1.0. The generated files are a
derived database and must stay under the ODbL.
"""

from __future__ import annotations

import argparse
import gzip
import json
import shutil
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import osmium
from scipy.spatial import cKDTree

import socket

# Build machines sometimes have a broken IPv6 route ("Network is
# unreachable"), so connect over IPv4 only.
_getaddrinfo = socket.getaddrinfo


def _ipv4_only(host, port, family=0, *args, **kwargs):
    return _getaddrinfo(host, port, socket.AF_INET, *args, **kwargs)


socket.getaddrinfo = _ipv4_only

SCHEMA_VERSION = 1
COORD_SCALE = 100_000  # lat/lon stored as integers, ~1 m precision

# Kind codes. Keep in sync with lib/services/place_db.dart (OfflineKind).
CITY, TOWN, VILLAGE, SUBURB, NEIGHBOURHOOD, HAMLET = 1, 2, 3, 4, 5, 6
RAIL, METRO, TRAM = 10, 11, 12
BUS_STATION, BUS_STOP = 20, 21
AIRPORT = 30
FERRY = 40

# Lower = more important. Ids are handed out in this order, so the most
# useful matches come first when a search has to stop early.
IMPORTANCE = {
    CITY: 0, RAIL: 1, METRO: 1, AIRPORT: 1, TOWN: 2, BUS_STATION: 2,
    FERRY: 2, TRAM: 3, SUBURB: 4, BUS_STOP: 5, VILLAGE: 6,
    NEIGHBOURHOOD: 7, HAMLET: 8,
}
BASE_KINDS = {CITY, TOWN, RAIL, METRO, BUS_STATION, AIRPORT, FERRY}
LOCALITY_KINDS = {SUBURB, NEIGHBOURHOOD, VILLAGE, HAMLET, TOWN, CITY}  # can be "near ..."
CITY_KINDS = {CITY, TOWN}

# Same name closer than this (metres) is treated as one place.
DEDUPE_M = {
    RAIL: 600, METRO: 400, TRAM: 150, BUS_STATION: 300, BUS_STOP: 200,
    # Cities/towns: the same city is often mapped twice, its centre and
    # another point (Nairobi's are 12 km apart).
    AIRPORT: 3000, FERRY: 300, CITY: 20000, TOWN: 8000, VILLAGE: 1000,
    SUBURB: 1000, NEIGHBOURHOOD: 500, HAMLET: 500,
}

GEOFABRIK_INDEX = "https://download.geofabrik.de/index-v1-nogeom.json"


# ----------------------------------------------------------------------------
# Text normalisation. lib/services/place_text.dart must do exactly the same.
# ----------------------------------------------------------------------------

_SPECIAL = {
    "ß": "ss", "æ": "ae", "œ": "oe", "ø": "o", "đ": "d", "ð": "d",
    "ł": "l", "þ": "th", "ı": "i", "ħ": "h", "ŧ": "t", "ŋ": "n",
}


def _fold_table() -> dict[str, str]:
    """Latin letters with accents -> plain letters (U+00C0..U+024F)."""
    table: dict[str, str] = {}
    for cp in range(0x00C0, 0x0250):
        ch = chr(cp).lower()
        if len(ch) != 1:
            continue
        if ch in _SPECIAL:
            table[ch] = _SPECIAL[ch]
            continue
        base = "".join(
            c for c in unicodedata.normalize("NFKD", ch)
            if not unicodedata.combining(c)
        )
        if base and base != ch and base.isascii() and base.isalnum():
            table[ch] = base
    return table


FOLD = _fold_table()


def _is_word_char(c: str) -> bool:
    return unicodedata.category(c)[0] in "LMN"


def tokens(text: str | None) -> list[str]:
    """Lower-case, strip accents, split into words."""
    if not text:
        return []
    out, cur = [], []
    for c in text.lower():
        c = FOLD.get(c, c)
        if all(_is_word_char(x) for x in c):
            cur.append(c)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out


# ----------------------------------------------------------------------------
# Reading OpenStreetMap data
# ----------------------------------------------------------------------------

@dataclass
class Item:
    name: str
    name_en: str | None
    kind: int
    lat: float
    lon: float
    alt: list[str] = field(default_factory=list)
    pop: int = 0


def classify(tags) -> int | None:
    g = tags.get
    place = g("place")
    if place in ("city",):
        return CITY
    if place in ("town",):
        return TOWN
    if place in ("village",):
        return VILLAGE
    if place in ("suburb", "quarter", "borough"):
        return SUBURB
    if place == "neighbourhood":
        return NEIGHBOURHOOD
    if place == "hamlet":
        return HAMLET

    railway = g("railway")
    station = g("station")
    pt = g("public_transport")
    if railway in ("station", "halt") or (pt == "station" and (
            g("train") == "yes" or g("subway") == "yes"
            or g("light_rail") == "yes" or g("monorail") == "yes")):
        if station in ("subway", "light_rail", "monorail") or g("subway") == "yes":
            return METRO
        return RAIL
    if railway == "tram_stop":
        return TRAM
    if g("amenity") == "bus_station" or (pt == "station" and g("bus") == "yes"):
        return BUS_STATION
    if g("highway") == "bus_stop" or (pt == "platform" and g("bus") == "yes"):
        return BUS_STOP
    if g("aeroway") == "aerodrome" and (g("iata") or g("icao")):
        kind = g("aerodrome:type")
        # Shared civil/military airports (Djibouti) are tagged both ways.
        if (g("military") or kind == "military") and kind not in (
                "international", "public", "regional"):
            return None
        return AIRPORT
    if g("amenity") == "ferry_terminal":
        return FERRY
    return None


FILTER_KEYS = (
    "place", "railway", "public_transport", "amenity", "highway", "aeroway",
)


def _names(tags, lang_keys: tuple[str, ...] = ()
           ) -> tuple[str | None, str | None, list[str]]:
    name = tags.get("name")
    en = tags.get("name:en") or tags.get("int_name")
    if not name:
        name, en = en, None
    if en == name:
        en = None
    alt = []
    for k in ALT_NAME_KEYS + lang_keys:
        v = tags.get(k)
        if v:
            alt.extend(x.strip() for x in v.split(";") if x.strip())
    # Station codes (NDLS, MAS) and airport codes (BLR). A plain "ref" is
    # only a code on railway stations; on bus stops it's a stop number.
    if tags.get("railway") or tags.get("train") == "yes":
        alt.extend(x.strip() for x in (tags.get("ref") or "").split(";")
                   if x.strip())
    return name, en, [a for a in dict.fromkeys(alt) if a != name and a != en]


# Other names that are searched (not shown).
ALT_NAME_KEYS = (
    "alt_name", "official_name", "short_name", "old_name",
    "loc_name", "nat_name", "reg_name",
    "railway:ref", "iata",
)

_ZH = ("name:zh", "name:zh-Hans", "name:zh-Hant", "name:zh-Latn-pinyin",
       "name:zh_pinyin", "name:zh-Latn")

# The languages people in each country type place names in, plus Latin
# spellings of non-Latin scripts (romaji, pinyin...). Read as extra search
# names so people can search in their own language or in English letters:
# கோயம்பேடு, 東京 / Tokyo, 서울 / Seoul.
LANGS: dict[str, tuple[str, ...]] = {
    "IN": tuple(f"name:{c}" for c in (
        "hi bn te mr ta ur gu kn ml or pa as mai sat ks ne kok sd doi mni "
        "brx sa lus kha tcy").split()),
    "LK": ("name:si", "name:ta"),
    "NP": ("name:ne", "name:ne-Latn"),
    "BD": ("name:bn", "name:bn-Latn"),
    "PK": ("name:ur", "name:pa"),
    "NZ": ("name:mi",),
    "CA": ("name:fr",),
    "US": ("name:es",),
    "GB": ("name:cy", "name:gd"),
    "IE": ("name:ga",),
    "QA": ("name:ar", "name:ar-Latn"), "AE": ("name:ar", "name:ar-Latn"),
    "OM": ("name:ar", "name:ar-Latn"), "BH": ("name:ar", "name:ar-Latn"),
    "KW": ("name:ar", "name:ar-Latn"), "SA": ("name:ar", "name:ar-Latn"),
    "JP": ("name:ja", "name:ja-Latn", "name:ja_rm", "name:ja-Hira",
           "name:ja_kana", "name:ja-Kana"),
    "CN": _ZH,
    "TW": _ZH,
    "HK": _ZH + ("name:zh-yue", "name:yue"),
    "KR": ("name:ko", "name:ko-Latn", "name:ko_rm", "name:ko-Hani"),
    "MN": ("name:mn", "name:mn-Latn"),
    "TH": ("name:th", "name:th-Latn"),
    "VN": ("name:vi",),
    "MY": ("name:ms", "name:zh", "name:ta"),
    "SG": ("name:ms", "name:zh", "name:ta"),
    "BN": ("name:ms",),
    "ID": ("name:id",),
    "PH": ("name:tl", "name:fil"),
    "CH": ("name:de", "name:fr", "name:it", "name:rm"),
    "BE": ("name:nl", "name:fr", "name:de"),
    "ES": ("name:es", "name:ca", "name:eu", "name:gl"),
    "FR": ("name:fr", "name:br", "name:oc"),
    "IT": ("name:it", "name:de"),
    "DE": ("name:de",), "AT": ("name:de",), "NL": ("name:nl", "name:fy"),
    "PT": ("name:pt",),
    # Next 30.
    "TR": ("name:tr", "name:ku"),
    "IL": ("name:he", "name:ar", "name:he-Latn"),
    "PS": ("name:ar", "name:he", "name:ar-Latn"),
    "IR": ("name:fa", "name:fa-Latn", "name:az", "name:ku"),
    "KZ": ("name:kk", "name:ru", "name:kk-Latn"),
    "KH": ("name:km", "name:km-Latn"),
    "MM": ("name:my", "name:my-Latn"),
    "LA": ("name:lo", "name:lo-Latn"),
    "BR": ("name:pt",),
    "AR": ("name:es",), "CO": ("name:es",), "CL": ("name:es",),
    "PE": ("name:es", "name:qu"),
    "EG": ("name:ar", "name:ar-Latn", "name:arz"),
    "MA": ("name:ar", "name:fr", "name:zgh", "name:ber", "name:ar-Latn"),
    "ZA": ("name:af", "name:zu", "name:xh", "name:st"),
    "NG": ("name:yo", "name:ha", "name:ig"),
    "KE": ("name:sw",),
    "RU": ("name:ru", "name:ru-Latn", "name:tt", "name:ba"),
    "UA": ("name:uk", "name:uk-Latn"),
    "GR": ("name:el", "name:el-Latn"),
    # Third 30.
    "ET": ("name:am", "name:om", "name:ti", "name:am-Latn"),
    "CD": ("name:fr", "name:ln", "name:sw"),
    "TZ": ("name:sw",), "UG": ("name:sw", "name:lg"),
    "DZ": ("name:ar", "name:fr", "name:kab", "name:ber", "name:ar-Latn"),
    "TN": ("name:ar", "name:fr", "name:ar-Latn"),
    "MU": ("name:fr", "name:mfe"),
    "UZ": ("name:uz", "name:uz-Cyrl", "name:ru"),
    "IQ": ("name:ar", "name:ku", "name:ckb", "name:ar-Latn"),
    "JO": ("name:ar", "name:ar-Latn"),
    "MV": ("name:dv", "name:dv-Latn"),
    "BT": ("name:dz", "name:dz-Latn"),
    "GE": ("name:ka", "name:ka-Latn", "name:ru"),
    "AZ": ("name:az", "name:ru"),
    "RS": ("name:sr", "name:sr-Latn"),
    "BG": ("name:bg", "name:bg-Latn"),
    "CY": ("name:el", "name:tr", "name:el-Latn"),
    "CU": ("name:es",), "DO": ("name:es",), "HT": ("name:fr", "name:ht"),
    "CR": ("name:es",), "EC": ("name:es", "name:qu"), "VE": ("name:es",),
    "UY": ("name:es",),
    "FJ": ("name:fj", "name:hif", "name:hi"),
    # Fourth 30.
    "MK": ("name:mk", "name:mk-Latn", "name:sq"),
    "BA": ("name:bs", "name:hr", "name:sr", "name:sr-Latn"),
    "ME": ("name:sr", "name:sr-Latn", "name:cnr"),
    "LU": ("name:lb", "name:fr", "name:de"),
    "MD": ("name:ro", "name:ru"),
    "MT": ("name:mt",),
    "BO": ("name:es", "name:qu", "name:ay"),
    "PY": ("name:es", "name:gn"),
    "GT": ("name:es",), "HN": ("name:es",), "SV": ("name:es",),
    "NI": ("name:es",), "PA": ("name:es",),
    "SN": ("name:fr", "name:wo"), "GM": ("name:wo",),
    "CI": ("name:fr",), "CM": ("name:fr",),
    "AO": ("name:pt",), "MZ": ("name:pt",),
    "MG": ("name:mg", "name:fr"),
    "ZW": ("name:sn", "name:nd"),
    "AF": ("name:ps", "name:fa", "name:prs", "name:ps-Latn", "name:fa-Latn"),
    "AM": ("name:hy", "name:hy-Latn", "name:ru"),
    "LB": ("name:ar", "name:fr", "name:ar-Latn"),
    "KG": ("name:ky", "name:ru", "name:ky-Latn"),
    "PG": ("name:tpi",),
}


# Europe has open borders: people cross from one country to the next and
# search in their own language ("Monaco di Baviera", "Múnich" for München).
# European packs are searchable in all of these.
EUROPE_LANGS = tuple(f"name:{c}" for c in (
    "en de fr it es pt nl pl cs sk hu ro bg el sv da fi nb no et lv lt sl "
    "hr sr bs mk sq ga mt is lb ca eu gl cy ru uk be tr "
    # Visitors from further away: only well-known places have these.
    "zh ja ko ar hi ta he fa").split())
EUROPE = set(
    "AD AL AT BA BE BG BY CH CY CZ DE DK EE ES FI FR GB GR HR HU IE IS IT "
    "LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS SE SI SK SM UA VA XK"
    # Partly in Europe, and Europeans travel there: "Moskau", "Estambul".
    " RU TR"
    .split())


def lang_keys(cc: list[str]) -> tuple[str, ...]:
    keys = [k for c in cc for k in LANGS.get(c, ())]
    if any(c in EUROPE for c in cc):
        keys += EUROPE_LANGS
    return tuple(dict.fromkeys(keys))


def _population(tags) -> int:
    v = (tags.get("population") or "").replace(",", "").replace(" ", "")
    return int(v) if v.isdigit() else 0


def read_pbf(path: Path, cc: list[str] = ()) -> list[Item]:
    langs = lang_keys(list(cc))
    items: list[Item] = []
    ways: list[tuple[str, str | None, int, list[str], list[int]]] = []
    need: set[int] = set()

    # Big places (airports, some stations and bus terminals) are often
    # mapped as relations (multipolygons) made of several ways.
    rels: list[tuple[str, str | None, int, list[str], list[int], int]] = []

    fp = (osmium.FileProcessor(
        str(path), osmium.osm.NODE | osmium.osm.WAY | osmium.osm.RELATION)
          .with_filter(osmium.filter.KeyFilter(*FILTER_KEYS)))
    for o in fp:
        kind = classify(o.tags)
        if kind is None:
            continue
        name, en, alt = _names(o.tags, langs)
        if not name:
            continue
        if o.is_node():
            if o.location.valid():
                items.append(Item(name, en, kind, o.location.lat,
                                  o.location.lon, alt, _population(o.tags)))
        elif o.is_relation():
            if o.tags.get("type") not in ("multipolygon", "site", None):
                continue
            members = [m.ref for m in o.members
                       if m.type == "w" and m.role in ("outer", "")]
            if members:
                rels.append((name, en, kind, alt, members[:20],
                             _population(o.tags)))
        else:
            refs = [n.ref for n in o.nodes]
            # A few points are enough for a centre.
            if len(refs) > 12:
                step = len(refs) // 12
                refs = refs[::step]
            ways.append((name, en, kind, alt, refs, _population(o.tags)))
            need.update(refs)

    if rels:
        # The member ways' points, a few per way.
        way_ids = {w for r in rels for w in r[4]}
        way_refs: dict[int, list[int]] = {}
        fp = (osmium.FileProcessor(str(path), osmium.osm.WAY)
              .with_filter(osmium.filter.IdFilter(way_ids)))
        for w in fp:
            refs = [n.ref for n in w.nodes]
            if len(refs) > 6:
                refs = refs[::len(refs) // 6]
            way_refs[w.id] = refs
        for name, en, kind, alt, members, pop in rels:
            refs = [n for w in members for n in way_refs.get(w, [])][:60]
            if refs:
                ways.append((name, en, kind, alt, refs, pop))
                need.update(refs)

    if ways:
        loc: dict[int, tuple[float, float]] = {}
        fp = (osmium.FileProcessor(str(path), osmium.osm.NODE)
              .with_filter(osmium.filter.IdFilter(need)))
        for n in fp:
            if n.location.valid():
                loc[n.id] = (n.location.lat, n.location.lon)
        for name, en, kind, alt, refs, pop in ways:
            pts = [loc[r] for r in refs if r in loc]
            if pts:
                lat = sum(p[0] for p in pts) / len(pts)
                lon = sum(p[1] for p in pts) / len(pts)
                items.append(Item(name, en, kind, lat, lon, alt, pop))
    return items


# ----------------------------------------------------------------------------
# Building a pack
# ----------------------------------------------------------------------------

def _xyz(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Points on a unit sphere, so KD-tree distance ~ real distance."""
    la, lo = np.radians(lat), np.radians(lon)
    return np.column_stack(
        (np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)))


EARTH_M = 6_371_000.0


def dedupe(items: list[Item]) -> list[Item]:
    """Drop repeats: both sides of a road, station node + station area..."""
    if not items:
        return items
    items.sort(key=lambda i: (IMPORTANCE[i.kind], i.kind))
    pts = _xyz(np.array([i.lat for i in items]), np.array([i.lon for i in items]))
    tree = cKDTree(pts)
    keep = np.ones(len(items), dtype=bool)
    norm = [" ".join(tokens(i.name)) for i in items]
    for idx, it in enumerate(items):
        if not keep[idx]:
            continue
        r = DEDUPE_M[it.kind] / EARTH_M
        for j in tree.query_ball_point(pts[idx], r):
            if j > idx and keep[j] and norm[j] == norm[idx] and (
                    items[j].kind == it.kind
                    or {items[j].kind, it.kind} <= {RAIL, METRO, TRAM}
                    or {items[j].kind, it.kind} <= {CITY, TOWN}):
                keep[j] = False
                if not it.name_en and items[j].name_en:
                    it.name_en = items[j].name_en
                # Keep the other copy's other-language names and codes.
                it.alt.extend(a for a in items[j].alt if a not in it.alt)
                it.pop = max(it.pop, items[j].pop)
    return [it for it, k in zip(items, keep) if k]


def _nearest(src: np.ndarray, targets: np.ndarray, max_m: float):
    if len(targets) == 0 or len(src) == 0:
        return np.full(len(src), -1), np.full(len(src), np.inf)
    d, i = cKDTree(targets).query(src, distance_upper_bound=max_m / EARTH_M)
    i = np.where(np.isfinite(d), i, -1)
    return i, d * EARTH_M


CAPITALS_FILE = Path(__file__).with_name("capitals.json")


def capital_flags(items: list[Item], pts: np.ndarray) -> np.ndarray:
    """Which city/town rows are national or territory capitals.

    capitals.json lists them (Natural Earth, public domain): a capital is
    the city or town within 15 km whose name shares a word with one of the
    capital's names ("Andorra" -> "Andorra la Vella"), else the nearest
    city or town within 3 km.
    """
    flags = np.zeros(len(items), dtype=bool)
    if not CAPITALS_FILE.exists():
        return flags
    caps = json.loads(CAPITALS_FILE.read_text(encoding="utf-8"))
    idx = np.array([k for k, it in enumerate(items) if it.kind in CITY_KINDS])
    if len(idx) == 0:
        return flags
    tree = cKDTree(pts[idx])
    for c in caps:
        q = _xyz(np.array([c["lat"]]), np.array([c["lon"]]))[0]
        near = tree.query_ball_point(q, 15000 / EARTH_M)
        if not near:
            continue
        words = {t for n in c["names"] for t in tokens(n)}
        dist = {j: float(np.linalg.norm(pts[idx[j]] - q)) * EARTH_M
                for j in near}
        named = [j for j in near
                 if words & (set(tokens(items[idx[j]].name))
                             | set(tokens(items[idx[j]].name_en)))]
        if named:
            best = min(named, key=lambda j: (items[idx[j]].kind, dist[j]))
        else:
            best = min(near, key=lambda j: dist[j])
            if dist[best] > 3000:
                continue
        flags[idx[best]] = True
    return flags


def write_db(path: Path, items: list[Item], meta: dict[str, str],
             cc_of: list[str | None] | None = None,
             searchable: list[bool] | None = None) -> None:
    """items must already be in final id order (id = index + 1)."""
    n = len(items)
    lat = np.array([i.lat for i in items])
    lon = np.array([i.lon for i in items])
    pts = _xyz(lat, lon)
    kinds = np.array([i.kind for i in items])

    # "near" = closest suburb/village (or town/city) within 5 km.
    # "city" = closest city within 30 km, else closest town within 15 km.
    loc_idx = np.where(np.isin(kinds, list(LOCALITY_KINDS - CITY_KINDS)))[0]
    city_idx = np.where(kinds == CITY)[0]
    town_idx = np.where(kinds == TOWN)[0]

    near_i, _ = _nearest(pts, pts[loc_idx], 5000)
    c_i, c_d = _nearest(pts, pts[city_idx], 30000)
    t_i, t_d = _nearest(pts, pts[town_idx], 15000)
    # Towns: the nearest city within 50 km, so the many towns of the same
    # name tell apart ("Dublin · Town · Hayward" / "... · Macon").
    tc_i, _ = _nearest(pts, pts[city_idx], 50000)
    # ...or, far from cities, the nearest other town within 30 km.
    tt_i = np.full(n, -1)
    if len(town_idx) > 1:
        d2, i2 = cKDTree(pts[town_idx]).query(
            pts[town_idx], k=2, distance_upper_bound=30000 / EARTH_M)
        for row, k in enumerate(town_idx):
            if np.isfinite(d2[row, 1]):
                tt_i[k] = town_idx[i2[row, 1]]
    # Among cities within 30 km, name the biggest one: an area between
    # Chennai and Tambaram is "Chennai".
    if len(city_idx):
        pops = np.array([items[c].pop for c in city_idx])
        ctree = cKDTree(pts[city_idx])
        for k, cand in enumerate(
                ctree.query_ball_point(pts, 30000 / EARTH_M)):
            if len(cand) > 1 and c_d[k] > 3000:  # right next to a city: keep it
                best = max(cand, key=lambda j: pops[j])
                if pops[best] > 0 and best != c_i[k]:
                    c_i[k] = best
                    c_d[k] = float(np.linalg.norm(
                        pts[k] - pts[city_idx[best]])) * EARTH_M

    # Capitals stand on their own, like cities: "Vaduz · Liechtenstein",
    # not "Vaduz · St. Gallen".
    capital = capital_flags(items, pts)

    def same_country(a: int, b: int) -> bool:
        return not cc_of or cc_of[a] is None or cc_of[a] == cc_of[b]

    near = [None] * n
    city = [None] * n
    for k in range(n):
        kind = items[k].kind
        if kind in (CITY,) or capital[k]:
            continue
        if kind not in LOCALITY_KINDS and near_i[k] >= 0:
            near[k] = int(loc_idx[near_i[k]]) + 1
        if kind == TOWN:
            # The label reads "Town · <label>, <town's country>", so it must
            # be in the same country.
            if tc_i[k] >= 0 and same_country(k, int(city_idx[tc_i[k]])):
                city[k] = int(city_idx[tc_i[k]]) + 1
            elif tt_i[k] >= 0 and same_country(k, int(tt_i[k])):
                city[k] = int(tt_i[k]) + 1
            continue
        # Prefer the city ("Chennai"), unless a town is much closer (big
        # cities pull from four times as far away as towns).
        has_c = c_i[k] >= 0 and city_idx[c_i[k]] != k
        has_t = t_i[k] >= 0 and town_idx[t_i[k]] != k
        if has_c and (not has_t or c_d[k] / 4 <= t_d[k]):
            city[k] = int(city_idx[c_i[k]]) + 1
        elif has_t:
            city[k] = int(town_idx[t_i[k]]) + 1
        if near[k] is not None and near[k] == city[k]:
            near[k] = None

    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.executescript("""
        PRAGMA page_size = 4096;
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
        CREATE TABLE places(
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          name_en TEXT,
          kind INTEGER NOT NULL,
          lat INTEGER NOT NULL,
          lon INTEGER NOT NULL,
          near INTEGER,
          city INTEGER,
          cc TEXT
        );
        CREATE TABLE tokens(
          tok TEXT NOT NULL,
          id INTEGER NOT NULL,
          PRIMARY KEY(tok, id)
        ) WITHOUT ROWID;
    """)
    db.executemany(
        "INSERT INTO places VALUES(?,?,?,?,?,?,?,?,?)",
        ((k + 1, it.name, it.name_en, it.kind,
          round(it.lat * COORD_SCALE), round(it.lon * COORD_SCALE),
          near[k], city[k], cc_of[k] if cc_of else None)
         for k, it in enumerate(items)))

    def tok_rows():
        for k, it in enumerate(items):
            if searchable is not None and not searchable[k]:
                continue
            words = set(tokens(it.name)) | set(tokens(it.name_en))
            for a in it.alt:
                words |= set(tokens(a))
            for w in words:
                yield (w, k + 1)
    db.executemany("INSERT OR IGNORE INTO tokens VALUES(?,?)", tok_rows())
    meta = dict(meta, schema=str(SCHEMA_VERSION), count=str(n))
    db.executemany("INSERT INTO meta VALUES(?,?)", meta.items())
    db.commit()
    db.execute("VACUUM")
    db.close()


def gzip_file(src: Path, dst: Path) -> None:
    with open(src, "rb") as f, gzip.open(dst, "wb", compresslevel=9) as g:
        shutil.copyfileobj(f, g)


# Geofabrik regions that hold several countries. Each country gets its own
# file, so people find "Qatar" or "Singapore" in the list and download only
# what they need: region -> {country code: (pack id, title)}.
SPLIT: dict[str, dict[str, tuple[str, str]]] = {
    # Geofabrik's "GCC States" also holds Saudi Arabia (not in its codes).
    "gcc-states": {
        "SA": ("saudi-arabia", "Saudi Arabia"),
        "AE": ("united-arab-emirates", "United Arab Emirates"),
        "QA": ("qatar", "Qatar"),
        "OM": ("oman", "Oman"),
        "BH": ("bahrain", "Bahrain"),
        "KW": ("kuwait", "Kuwait"),
    },
    "malaysia-singapore-brunei": {
        "MY": ("malaysia", "Malaysia"),
        "SG": ("singapore", "Singapore"),
        "BN": ("brunei", "Brunei"),
    },
    "israel-and-palestine": {
        "IL": ("israel", "Israel"),
        "PS": ("palestine", "Palestine"),
    },
    "haiti-and-domrep": {
        "DO": ("dominican-republic", "Dominican Republic"),
        "HT": ("haiti", "Haiti"),
    },
    "senegal-and-gambia": {
        "SN": ("senegal", "Senegal"),
        "GM": ("gambia", "Gambia"),
    },
    # Geofabrik's China also holds Hong Kong and Macau.
    "china": {
        "CN": ("china", "China"),
        "HK": ("hong-kong", "Hong Kong"),
        "MO": ("macau", "Macau"),
    },
    # The small Caribbean countries only exist inside "Central America".
    # Its bigger countries have their own Geofabrik files and are left out.
    "central-america": {
        "AG": ("antigua-and-barbuda", "Antigua and Barbuda"),
        "AI": ("anguilla", "Anguilla"),
        "AW": ("aruba", "Aruba"),
        "BB": ("barbados", "Barbados"),
        "BL": ("saint-barthelemy", "Saint Barthélemy"),
        "CW": ("curacao", "Curaçao"),
        "DM": ("dominica", "Dominica"),
        "GD": ("grenada", "Grenada"),
        "KN": ("saint-kitts-and-nevis", "Saint Kitts and Nevis"),
        "KY": ("cayman-islands", "Cayman Islands"),
        "LC": ("saint-lucia", "Saint Lucia"),
        "MF": ("saint-martin", "Saint Martin"),
        "MS": ("montserrat", "Montserrat"),
        "SX": ("sint-maarten", "Sint Maarten"),
        "TC": ("turks-and-caicos", "Turks and Caicos Islands"),
        "TT": ("trinidad-and-tobago", "Trinidad and Tobago"),
        "VC": ("saint-vincent-and-the-grenadines",
               "Saint Vincent and the Grenadines"),
        "VG": ("british-virgin-islands", "British Virgin Islands"),
    },
    "american-oceania": {
        "AS": ("american-samoa", "American Samoa"),
        "GU": ("guam", "Guam"),
        "MP": ("northern-mariana-islands", "Northern Mariana Islands"),
    },
    "guernsey-jersey": {
        "GG": ("guernsey", "Guernsey"),
        "JE": ("jersey", "Jersey"),
    },
    # Gibraltar, San Marino and Vatican City are inside Spain's and Italy's
    # Geofabrik files; each gets its own small file.
    "spain": {
        "ES": ("spain", "Spain"),
        "GI": ("gibraltar", "Gibraltar"),
    },
    "italy": {
        "IT": ("italy", "Italy"),
        "SM": ("san-marino", "San Marino"),
        "VA": ("vatican-city", "Vatican City"),
    },
    # Geofabrik's Indonesia also holds East Timor, which has its own file.
    "indonesia": {
        "ID": ("indonesia", "Indonesia"),
    },
}

# English titles where Geofabrik's name is French or out of date.
TITLES: dict[str, str] = {
    "comores": "Comoros",
    "swaziland": "Eswatini",
    "guyane": "French Guiana",
    "polynesie-francaise": "French Polynesia",
    "wallis-et-futuna": "Wallis and Futuna",
    "reunion": "Réunion",
    "east-timor": "Timor-Leste (East Timor)",
    "us-us-virgin-islands": "US Virgin Islands",
    "sao-tome-and-principe": "São Tomé and Príncipe",
}

# Geofabrik regions that are a country (or hold countries) but carry no
# country code in Geofabrik's list.
REGION_CODES: dict[str, list[str]] = {
    "kosovo": ["XK"],
    "comores": ["KM"],
    "isle-of-man": ["IM"],
    "bermuda": ["BM"],
    "falklands": ["FK"],
    "guadeloupe": ["GP"],
    "martinique": ["MQ"],
    "reunion": ["RE"],
    "mayotte": ["YT"],
    "central-america": [],  # codes come from SPLIT
    "american-oceania": [],
    "guernsey-jersey": [],
}

# Country borders for SPLIT (and their neighbours, so places of a country
# that isn't offered are left out). From Natural Earth (public domain),
# simplified to ~200 m.
BORDERS = Path(__file__).parent / "borders.geojson"


def country_of(items: list[Item], coast_km: float = 25) -> list[str | None]:
    """Country code of each place, from BORDERS. Places just off the coast
    (ports, ferry piers, small islands) go to the nearest country."""
    import shapely
    from shapely.geometry import shape

    feats = json.loads(BORDERS.read_text(encoding="utf-8"))["features"]
    geoms = [shape(f["geometry"]) for f in feats]
    codes = [f["properties"]["cc"] for f in feats]
    x = np.array([i.lon for i in items])
    y = np.array([i.lat for i in items])
    out: list[str | None] = [None] * len(items)
    left = np.ones(len(items), dtype=bool)
    for g, c in zip(geoms, codes):
        shapely.prepare(g)
        inside = left & shapely.contains_xy(g, x, y)
        for k in np.nonzero(inside)[0]:
            out[k] = c
        left &= ~inside
    rest = np.nonzero(left)[0]
    if len(rest):
        pts = shapely.points(x[rest], y[rest])
        dist = np.stack([shapely.distance(g, pts) for g in geoms])  # degrees
        best, km = dist.argmin(axis=0), dist.min(axis=0) * 111
        for k, b, d in zip(rest, best, km):
            if d <= coast_km:
                out[k] = codes[b]
    return out


# Splits of a country's own Geofabrik file: region -> that country. Natural
# Earth's borders can be ~2 km off (Gorizia, Irun, Melilla), so the country
# keeps places within MAIN_KEEP_KM of its border that would otherwise go
# to a neighbour; places in no country at all stay too. The small
# countries cut out of it keep exact borders.
SPLIT_MAIN = {"china": "CN", "spain": "ES", "italy": "IT", "indonesia": "ID"}
MAIN_KEEP_KM = 3


def _keep_near_border(items: list[Item], owner: list[str | None], main: str,
                      split_codes: set[str]) -> None:
    import shapely
    from shapely.geometry import shape

    feats = json.loads(BORDERS.read_text(encoding="utf-8"))["features"]
    geom = next(shape(f["geometry"]) for f in feats
                if f["properties"]["cc"] == main)
    idx = [k for k, o in enumerate(owner) if o not in split_codes]
    if not idx:
        return
    pts = shapely.points([items[k].lon for k in idx], [items[k].lat for k in idx])
    km = shapely.distance(geom, pts) * 111
    kept = 0
    for k, d in zip(idx, km):
        # No country at all (small islands Natural Earth leaves out, like
        # Indonesia's Masalembo): it came from this country's own file.
        if owner[k] is None or d <= MAIN_KEEP_KM:
            owner[k] = main
            kept += 1
    print(f"[split] {main}: kept {kept} places just over its border", flush=True)


def pack_ids(region_id: str) -> list[str]:
    """The pack file(s) a Geofabrik region becomes."""
    if region_id in SPLIT:
        return [pid for pid, _ in SPLIT[region_id].values()]
    return [region_id]


def build_pack(pbf: Path, pack_id: str, cc: list[str], title: str,
               out_dir: Path, osm_date: str = "") -> None:
    t0 = time.time()
    if pack_id in SPLIT:  # read every country's languages
        cc = list(dict.fromkeys([*cc, *SPLIT[pack_id]]))
    items = dedupe(read_pbf(pbf, cc))
    items.sort(key=lambda i: (IMPORTANCE[i.kind], i.name))
    if pack_id not in SPLIT:
        _write_pack(items, pack_id, cc, title, out_dir, osm_date, t0)
        return
    owner = country_of(items)
    if pack_id in SPLIT_MAIN:
        _keep_near_border(items, owner, SPLIT_MAIN[pack_id], set(SPLIT[pack_id]))
    for code, (pid, name) in SPLIT[pack_id].items():
        mine = [i for i, o in zip(items, owner) if o == code]
        _write_pack(mine, pid, [code], name, out_dir, osm_date, t0)
    left_out = sum(1 for o in owner if o not in SPLIT[pack_id])
    print(f"[split] {pack_id}: {left_out} places in other countries left out",
          flush=True)


def _write_pack(items: list[Item], pack_id: str, cc: list[str], title: str,
                out_dir: Path, osm_date: str, t0: float) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / f"{pack_id}.db"
    write_db(db_path, items, {
        "id": pack_id, "cc": ",".join(cc), "title": title,
        "osm_date": osm_date, "built": time.strftime("%Y-%m-%dT%H:%M"),
    })
    gz = out_dir / f"{pack_id}.db.gz"
    gzip_file(db_path, gz)
    counts: dict[int, int] = {}
    for i in items:
        counts[i.kind] = counts.get(i.kind, 0) + 1
    print(f"[pack] {pack_id}: {len(items)} places "
          f"{ {k: counts[k] for k in sorted(counts)} } "
          f"db={db_path.stat().st_size >> 10} KB gz={gz.stat().st_size >> 10} KB "
          f"in {time.time() - t0:.0f}s", flush=True)


# ----------------------------------------------------------------------------
# World base file
# ----------------------------------------------------------------------------

def build_base(pack_dir: Path, out_gz: Path) -> None:
    items: list[Item] = []
    ccs: list[str | None] = []
    for db_path in sorted(pack_dir.glob("*.db")):
        if db_path.name == "base.db":  # left over from an earlier run
            continue
        db = sqlite3.connect(db_path)
        cc = dict(db.execute("SELECT key, value FROM meta"))["cc"].split(",")
        # Multi-country packs: tag rows with the first code; country
        # detection only needs to find a pack containing that code.
        rows = db.execute(
            "SELECT id, name, name_en, kind, lat, lon FROM places WHERE kind IN (%s)"
            % ",".join(str(k) for k in BASE_KINDS | {SUBURB, VILLAGE}))
        for pid, name, en, kind, lat, lon in rows.fetchall():
            # Airport codes ("syd", "fra") work without the country file.
            codes = []
            if kind == AIRPORT:
                own = set(tokens(name)) | set(tokens(en or ""))
                codes = [t for (t,) in db.execute(
                    "SELECT tok FROM tokens WHERE id = ?", (pid,))
                    if len(t) == 3 and t.isascii() and t.isalpha()
                    and t not in own]
            items.append(Item(name, en, kind, lat / COORD_SCALE,
                              lon / COORD_SCALE, codes))
            ccs.append(cc[0])
        db.close()
    # Neighbouring country files overlap at the borders.
    order = sorted(range(len(items)),
                   key=lambda k: (IMPORTANCE[items[k].kind], items[k].name))
    items = [items[k] for k in order]
    ccs = [ccs[k] for k in order]
    pairs = list(zip(items, ccs))
    kept = dedupe([p[0] for p in pairs])
    kept_ids = {id(x) for x in kept}
    pairs = [p for p in pairs if id(p[0]) in kept_ids]

    # Villages/suburbs are only kept to say "near X" for stations; they are
    # not searchable in the base file (the country pack has them).
    final = [p for p in pairs if p[0].kind in BASE_KINDS]
    extra = [p for p in pairs if p[0].kind not in BASE_KINDS]
    if extra:
        fpts = _xyz(np.array([p[0].lat for p in final]),
                    np.array([p[0].lon for p in final]))
        epts = _xyz(np.array([p[0].lat for p in extra]),
                    np.array([p[0].lon for p in extra]))
        # keep only localities that are the nearest one to some station
        stations = [k for k, p in enumerate(final)
                    if p[0].kind not in CITY_KINDS]
        idx, _ = _nearest(fpts[stations], epts, 5000)
        wanted = sorted({int(i) for i in idx if i >= 0})
        extra = [extra[i] for i in wanted]
    allp = final + extra
    searchable = [True] * len(final) + [False] * len(extra)
    tmp = out_gz.with_suffix("")
    if tmp.suffix != ".db":
        tmp = out_gz.parent / "base.db"
    write_db(tmp, [p[0] for p in allp],
             {"id": "base", "built": time.strftime("%Y-%m-%d")},
             cc_of=[p[1] for p in allp], searchable=searchable)
    gzip_file(tmp, out_gz)
    print(f"[base] {len(final)} searchable + {len(extra)} helper places, "
          f"gz={out_gz.stat().st_size >> 10} KB", flush=True)


# ----------------------------------------------------------------------------
# Whole world (GitHub Actions)
# ----------------------------------------------------------------------------

def _codes(p: dict) -> list[str]:
    """Country codes of a Geofabrik region (a list, or one code as text)."""
    v = p.get("iso3166-1:alpha2") or []
    if isinstance(v, str):
        v = v.split(",")
    if not v and p.get("id") in REGION_CODES:
        v = REGION_CODES[p["id"]] or list(SPLIT.get(p["id"], {}))
    return [c.strip() for c in v if c.strip()]


def country_regions(index: dict) -> list[dict]:
    """Geofabrik regions that cover whole countries (no double counting)."""
    feats = [f["properties"] for f in index["features"]]
    byid = {p["id"]: p for p in feats}
    out = []
    for p in feats:
        if "iso3166-1:alpha2" not in p and p["id"] not in REGION_CODES:
            continue
        # Skip if a parent region already covers the same country.
        par, covered = p.get("parent"), False
        while par:
            pp = byid.get(par, {})
            if set(_codes(p)) <= set(_codes(pp)):
                covered = True
                break
            par = pp.get("parent")
        if not covered:
            out.append(p)
    return out


def _dated_urls(url: str, days: int = 7) -> list[str]:
    """Geofabrik's '-latest' link sometimes points at today's file before it
    is published (404). The dated files of the last few days are kept."""
    if not url.endswith("-latest.osm.pbf"):
        return []
    stem = url[: -len("latest.osm.pbf")]
    now = time.time()
    return [stem + time.strftime("%y%m%d", time.gmtime(now - d * 86400))
            + ".osm.pbf" for d in range(1, days + 1)]


UA = {"User-Agent": "waywaker-places-builder"}
# Geofabrik serves each connection slowly at times (~0.6 MB/s seen in
# December 2026: the USA's 12 GB then outlasts the build machine's time
# limit) and sometimes ends a download early. So big files come in
# pieces over a few connections; a piece that breaks resumes where it
# stopped, and the whole file is checked against Geofabrik's .md5.
DL_CONNECTIONS = 4
DL_PIECE = 64 << 20


def _resolve(url: str) -> tuple[str, int]:
    """The dated file '-latest' points at (stays the same while we
    download, so pieces can resume) and its size."""
    req = urllib.request.Request(url, headers=UA, method="HEAD")
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.geturl(), int(r.headers["Content-Length"])


def _get_piece(url: str, dst: Path, start: int, end: int,
               done: list[int], k: int) -> None:
    """Bytes start..end (inclusive) into dst at the same offset. done[k]
    counts the bytes already there, so a retry carries on from them."""
    for attempt in range(10):
        pos = start + done[k]
        if pos > end:
            return
        try:
            req = urllib.request.Request(
                url, headers={**UA, "Range": f"bytes={pos}-{end}"})
            with urllib.request.urlopen(req, timeout=120) as r, \
                    open(dst, "r+b") as f:
                if r.status != 206:
                    raise RuntimeError(f"no partial download (HTTP {r.status})")
                f.seek(pos)
                while pos <= end:
                    chunk = r.read(min(1 << 20, end + 1 - pos))
                    if not chunk:
                        raise RuntimeError("connection ended early")
                    f.write(chunk)
                    pos += len(chunk)
                    done[k] += len(chunk)
            return
        except Exception as e:  # noqa: BLE001
            print(f"  piece at {start >> 20} MB: {e}, retrying", flush=True)
            time.sleep(min(30 * (attempt + 1), 180))
    raise RuntimeError(f"piece at {start >> 20} MB failed")


def _md5_ok(url: str, dst: Path) -> bool:
    import hashlib
    try:
        req = urllib.request.Request(url + ".md5", headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r:
            want = r.read().decode().split()[0].lower()
    except Exception as e:  # noqa: BLE001
        print(f"  no checksum to compare ({e})", flush=True)
        return True
    h = hashlib.md5()
    with open(dst, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest() == want


def _fetch(url: str, dst: Path) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    real, size = _resolve(url)
    pieces = [(s, min(s + DL_PIECE, size) - 1) for s in range(0, size, DL_PIECE)]
    done = [0] * len(pieces)
    with open(dst, "wb") as f:
        f.truncate(size)
    t0, stop = time.time(), threading.Event()

    def report() -> None:
        while not stop.wait(300):
            got = sum(done)
            print(f"  {got >> 20} of {size >> 20} MB, "
                  f"{got / (time.time() - t0) / 1e6:.1f} MB/s", flush=True)

    threading.Thread(target=report, daemon=True).start()
    try:
        n = DL_CONNECTIONS if size > 4 * DL_PIECE else 1
        with ThreadPoolExecutor(n) as pool:
            for fut in [pool.submit(_get_piece, real, dst, s, e, done, k)
                        for k, (s, e) in enumerate(pieces)]:
                fut.result()
    finally:
        stop.set()
    if dst.stat().st_size != size or not _md5_ok(real, dst):
        raise RuntimeError("downloaded file is damaged (checksum differs)")
    print(f"  downloaded {size >> 20} MB in {time.time() - t0:.0f}s "
          f"({real.rsplit('/', 1)[-1]})", flush=True)


def download(url: str, dst: Path) -> None:
    # Geofabrik is a free service and sometimes busy (503, refused): keep
    # trying for about 40 minutes before giving up.
    for attempt in range(8):
        try:
            _fetch(url, dst)
            return
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"  download failed ({e}), retrying", flush=True)
                time.sleep(60 * (attempt + 1))
                continue
            for older in _dated_urls(url):
                try:
                    _fetch(older, dst)
                    print(f"  latest not ready, used {older}", flush=True)
                    return
                except urllib.error.HTTPError:
                    continue
            break
        except Exception as e:  # noqa: BLE001
            print(f"  download failed ({e}), retrying", flush=True)
            time.sleep(60 * (attempt + 1))
    raise RuntimeError(f"could not download {url}")


# Saved copy of Geofabrik's region list, for when its server refuses the
# build machines (it changes rarely). Refresh: python waypack.py regions
REGIONS_COPY = Path(__file__).parent / "regions.json"


def _load_index() -> dict:
    """Geofabrik's list of regions, or the saved copy if its server can't
    be reached."""
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                GEOFABRIK_INDEX,
                headers={"User-Agent": "waywaker-places-builder"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            print(f"  region list failed ({e}), retrying", flush=True)
            time.sleep(15 * (attempt + 1))
    if REGIONS_COPY.exists():
        print("  using the saved region list", flush=True)
        return json.loads(REGIONS_COPY.read_text(encoding="utf-8"))
    raise RuntimeError("could not load the Geofabrik region list")


def save_regions_copy() -> None:
    index = _load_index()
    slim = {"features": [{"properties": f["properties"]}
                         for f in index["features"]]}
    REGIONS_COPY.write_text(json.dumps(slim, ensure_ascii=False),
                            encoding="utf-8")
    print(f"[regions] {len(slim['features'])} saved", flush=True)


# Biggest Geofabrik downloads, largest first (roughly). Builds are split
# into shards by position, so these are spread out: no shard gets two of
# the first n, and the next n go the other way round (snake order).
BIG_REGIONS = [
    "us", "france", "germany", "russia", "canada", "italy", "japan", "poland",
    "united-kingdom", "brazil", "china", "indonesia", "india", "netherlands",
    "spain", "australia", "austria", "switzerland", "czech-republic",
    "mexico", "ukraine", "turkey", "philippines", "belgium", "argentina",
    "central-america", "south-africa", "sweden", "norway", "finland",
    "congo-democratic-republic", "colombia",
]


def shard_regions(regions: list[dict], i: int, n: int) -> list[dict]:
    """Regions shard i of n builds: the big ones dealt out in snake order
    (0..n-1, then n-1..0), the rest one by one."""
    rank = {rid: k for k, rid in enumerate(BIG_REGIONS)}
    big = sorted((r for r in regions if r["id"] in rank),
                 key=lambda r: rank[r["id"]])
    rest = [r for r in regions if r["id"] not in rank]
    mine = [r for k, r in enumerate(big)
            if (k % n if (k // n) % 2 == 0 else n - 1 - k % n) == i]
    return mine + rest[i::n]


def build_countries(out_dir: Path, work: Path, only: set[str] | None,
                    shard: tuple[int, int] = (0, 1)) -> None:
    """Download and build country packs. With shard (i, n) only every n-th
    country is built, so several machines can share the work."""
    out_dir.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    index = _load_index()
    regions = sorted(country_regions(index), key=lambda r: r["id"])
    if only:
        regions = [r for r in regions if r["id"] in only]
    i, n = shard
    regions = shard_regions(regions, i, n)
    for k, reg in enumerate(regions, 1):
        rid = reg["id"].replace("/", "-")
        print(f"[{k}/{len(regions)}] {rid}", flush=True)
        if all((out_dir / f"{p}.db.gz").exists() for p in pack_ids(rid)):
            continue
        pbf = work / f"{rid}.osm.pbf"
        download(reg["urls"]["pbf"], pbf)
        try:
            build_pack(pbf, rid, _codes(reg), TITLES.get(rid, reg["name"]),
                       out_dir)
        finally:
            pbf.unlink(missing_ok=True)  # never keep the big download


def finish(out_dir: Path) -> None:
    """Write manifest.json and base.db.gz from all packs in out_dir."""
    manifest = []
    for gz in sorted(out_dir.glob("*.db.gz")):
        if gz.name == "base.db.gz":
            continue
        db_path = gz.with_suffix("")
        if not db_path.exists():
            with gzip.open(gz, "rb") as g, open(db_path, "wb") as f:
                shutil.copyfileobj(g, f)
        con = sqlite3.connect(db_path)
        meta = dict(con.execute("SELECT key, value FROM meta"))
        con.close()
        manifest.append({
            "id": meta["id"],
            "title": meta["title"],
            "cc": meta["cc"].split(","),
            "built": meta["built"],
            "count": int(meta["count"]),
            "bytes": gz.stat().st_size,
            "db_bytes": db_path.stat().st_size,
        })
    build_base(out_dir, out_dir / "base.db.gz")
    (out_dir / "manifest.json").write_text(json.dumps({
        "schema": SCHEMA_VERSION,
        "built": time.strftime("%Y-%m-%d"),
        "attribution": "© OpenStreetMap contributors, ODbL 1.0",
        "packs": manifest,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[done] {len(manifest)} packs", flush=True)


# ----------------------------------------------------------------------------

def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("pack")
    a.add_argument("pbf", type=Path)
    a.add_argument("--id", required=True)
    a.add_argument("--cc", required=True, help="ISO codes, comma separated")
    a.add_argument("--title", required=True)
    a.add_argument("--out", type=Path, default=Path("packs"))

    b = sub.add_parser("base")
    b.add_argument("packs", type=Path)
    b.add_argument("--out", type=Path, default=Path("base.db.gz"))

    c = sub.add_parser("countries")
    c.add_argument("--out", type=Path, default=Path("packs"))
    c.add_argument("--work", type=Path, default=Path("work"))
    c.add_argument("--only", default="", help="e.g. india,goa")
    c.add_argument("--shard", default="0/1", help="i/n: build every n-th")

    e = sub.add_parser("finish")
    e.add_argument("packs", type=Path)

    sub.add_parser("regions", help="save a copy of the region list")
    d = sub.add_parser("dart-fold", help="print the Dart accent table")

    args = ap.parse_args(argv)
    if args.cmd == "pack":
        build_pack(args.pbf, args.id, args.cc.split(","), args.title, args.out)
    elif args.cmd == "base":
        build_base(args.packs, args.out)
    elif args.cmd == "countries":
        only = {x for x in args.only.split(",") if x} or None
        i, n = (int(x) for x in args.shard.split("/"))
        build_countries(args.out, args.work, only, (i, n))
    elif args.cmd == "finish":
        finish(args.packs)
    elif args.cmd == "regions":
        save_regions_copy()
    elif args.cmd == "dart-fold":
        body = ", ".join(
            f"0x{ord(k):04X}: '{v}'" for k, v in sorted(FOLD.items()))
        print(f"const Map<int, String> _fold = {{{body}}};")


if __name__ == "__main__":
    main(sys.argv[1:])
