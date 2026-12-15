#!/usr/bin/env python3
"""Holt das aktuelle nonstop-Programm für Wien, ergänzt Filmdaten (TMDB, OMDb)
und schreibt data/data.json für die App.

Läuft täglich über GitHub Actions. Ohne API-Schlüssel läuft es trotzdem,
dann eben ohne Wertungen, Genres und Plakate.
"""
from __future__ import annotations

import difflib
import gzip
import io
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DEBUG = ROOT / "debug"
CACHE_FILE = DATA / "cache.json"
OUT_FILE = DATA / "data.json"
OVERRIDES_FILE = ROOT / "overrides.json"

BASE = "https://nonstopkino.at"
PROGRAM_URL = f"{BASE}/programm/"
TZ = ZoneInfo("Europe/Vienna")
REGION = "Wien"
REGIONS = ["Wien", "Kärnten", "Niederösterreich", "Oberösterreich", "Salzburg", "Steiermark", "Tirol", "Vorarlberg", "Burgenland"]

TMDB_KEY = os.environ.get("TMDB_API_KEY", "").strip()
OMDB_KEY = os.environ.get("OMDB_API_KEY", "").strip()
DUMP = (DEBUG / "DUMP").exists() or os.environ.get("DUMP_HTML") == "1"

FACTS_MAX_AGE = timedelta(days=14)
# Zeitbudget für Abfragen pro Lauf: was nicht fertig wird, holt der nächste Lauf nach (Zwischenspeicher)
BUDGET_SECONDS = int(os.environ.get("BUDGET_SECONDS", "720"))
T0 = time.monotonic()


def budget_left() -> bool:
    return time.monotonic() - T0 < BUDGET_SECONDS
TMDB_MAX_AGE = timedelta(days=14)
OMDB_MAX_AGE = timedelta(days=2)

UA = "NonstopKino/1.0 (privates, nicht-kommerzielles Projekt; github.com)"
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "de-AT,de;q=0.9"})

VERSION_RE = re.compile(r"(?<![A-Za-zÄÖÜäöü])(Om[a-zA-Z]{0,4}U|OV|OF|DF|DtF)(?![A-Za-zÄÖÜäöü])")
DATE_RE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(?!\d)")
TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
TIP_RE = re.compile(r"\b([A-ZÄÖÜ][a-zäöüß]+s Tipp)\b")
FIXED_TAGS = ["Film der Woche", "Festival", "Open Air", "Q&A", "Retrospektive", "Preview", "Nur für Mitglieder"]

KNOWN_CINEMAS = [
    "Actors Studio", "Admiral Kino", "Bellaria Kino", "Breitenseer Lichtspiele", "Burg Kino", "Burghofkino",
    "CineCenter", "De France", "Filmcasino", "Filmhaus", "Filmmuseum", "Gartenbaukino", "Haydn Kino",
    "Kino wie noch nie", "Metro Kinokulturhaus", "Schikaneder", "Stadtkino Wien", "Top Kino",
    "URANIA CEE🧡NEMA", "Votiv Kino",
]

COUNTRY_DE = {
    "US": "USA", "AT": "Österreich", "DE": "Deutschland", "CH": "Schweiz", "FR": "Frankreich", "IT": "Italien",
    "ES": "Spanien", "PT": "Portugal", "GB": "Großbritannien", "IE": "Irland", "BE": "Belgien", "NL": "Niederlande",
    "LU": "Luxemburg", "DK": "Dänemark", "SE": "Schweden", "NO": "Norwegen", "FI": "Finnland", "IS": "Island",
    "PL": "Polen", "CZ": "Tschechien", "SK": "Slowakei", "HU": "Ungarn", "SI": "Slowenien", "HR": "Kroatien",
    "RS": "Serbien", "BA": "Bosnien", "RO": "Rumänien", "BG": "Bulgarien", "GR": "Griechenland", "TR": "Türkei",
    "UA": "Ukraine", "RU": "Russland", "GE": "Georgien", "AM": "Armenien", "LT": "Litauen", "LV": "Lettland",
    "EE": "Estland", "IL": "Israel", "PS": "Palästina", "LB": "Libanon", "IR": "Iran", "IN": "Indien",
    "CN": "China", "HK": "Hongkong", "TW": "Taiwan", "JP": "Japan", "KR": "Südkorea", "TH": "Thailand",
    "PH": "Philippinen", "VN": "Vietnam", "ID": "Indonesien", "AU": "Australien", "NZ": "Neuseeland",
    "CA": "Kanada", "MX": "Mexiko", "BR": "Brasilien", "AR": "Argentinien", "CL": "Chile", "CO": "Kolumbien",
    "PE": "Peru", "CU": "Kuba", "EG": "Ägypten", "MA": "Marokko", "TN": "Tunesien", "DZ": "Algerien",
    "SN": "Senegal", "NG": "Nigeria", "ZA": "Südafrika", "KE": "Kenia", "ET": "Äthiopien", "SA": "Saudi-Arabien",
    "JO": "Jordanien", "QA": "Katar", "AE": "VAE", "MK": "Nordmazedonien", "XK": "Kosovo", "AL": "Albanien",
    "ME": "Montenegro", "CY": "Zypern", "MT": "Malta", "KZ": "Kasachstan", "MN": "Mongolei",
}


def log(*a):
    print(f"[{int(time.monotonic() - T0):4d}s]", *a, flush=True)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def sim(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def now_vienna() -> datetime:
    return datetime.now(TZ)


def iso_now() -> str:
    return now_vienna().isoformat(timespec="seconds")


def is_fresh(stamp: str | None, max_age: timedelta) -> bool:
    if not stamp:
        return False
    try:
        return now_vienna() - datetime.fromisoformat(stamp) < max_age
    except Exception:
        return False


def get(url: str, **kw) -> requests.Response:
    for attempt in range(2):
        try:
            r = S.get(url, timeout=(10, 25), **kw)
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if attempt == 1:
                raise
            log(f"  Wiederhole {url}: {e}")
            time.sleep(3)
    raise RuntimeError(url)


def dump(name: str, text: str):
    if DUMP:
        DEBUG.mkdir(exist_ok=True)
        (DEBUG / name).write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- nonstop

def movie_slug(href: str) -> str | None:
    m = re.search(r"/movies/([^/?#]+)/?", href or "")
    return m.group(1) if m else None


def cinema_names(soup: BeautifulSoup) -> list[str]:
    names = set(KNOWN_CINEMAS)
    sel = soup.find("select", attrs={"name": "venue"}) or soup.find("select", id="venue")
    for opt in (sel.find_all("option") if sel else []):
        t = opt.get_text(" ", strip=True)
        if t and opt.get("value") != "all" and len(t) < 60:
            names.add(t)
    return sorted(names, key=len, reverse=True)


def find_cinema(text: str, names: list[str]) -> str | None:
    for n in names:  # längste zuerst
        if n in text:
            return n
    return None


def infer_date(day: int, month: int, hh: int, mm: int) -> datetime:
    today = now_vienna()
    year = today.year
    cand = datetime(year, month, day, hh, mm, tzinfo=TZ)
    if cand < today - timedelta(days=60):
        cand = cand.replace(year=year + 1)
    elif cand > today + timedelta(days=300):
        cand = cand.replace(year=year - 1)
    return cand


def parse_card_text(text: str, names: list[str]) -> dict | None:
    text = re.sub(r"\s+", " ", text).strip()
    d = DATE_RE.search(text)
    t = TIME_RE.search(text, d.end() if d else 0) or TIME_RE.search(text)
    cinema = find_cinema(text, names)
    if not (d and t and cinema):
        return None
    region = None
    m = re.search(re.escape(cinema) + r"\s+(" + "|".join(REGIONS) + r")\b", text)
    if m:
        region = m.group(1)
    else:
        for r in REGIONS:
            if re.search(rf"\b{r}\b", text.replace(cinema, " ")):
                region = r
                break
    v = VERSION_RE.findall(text.replace(cinema, " "))
    tags = list(dict.fromkeys(TIP_RE.findall(text) + [tg for tg in FIXED_TAGS if tg in text]))
    dt = infer_date(int(d.group(1)), int(d.group(2)), int(t.group(1)), int(t.group(2)))
    return {
        "dt": dt.strftime("%Y-%m-%dT%H:%M"),
        "cinema": cinema,
        "region": region,
        "version": v[-1] if v else "",
        "tags": tags,
    }


_TEXT_MEMO: dict[int, str] = {}


def text_of(el) -> str:
    k = id(el)
    if k not in _TEXT_MEMO:
        _TEXT_MEMO[k] = el.get_text(" ", strip=True)
    return _TEXT_MEMO[k]


def climb_to_card(el, stop_pred, max_up=8, max_len=1500):
    """Vom Element nach oben, bis der Text Datum und Uhrzeit enthält.
    Bricht ab, sobald der Block zu groß wird (dann ist es keine einzelne Vorstellung mehr)."""
    cur = el
    for _ in range(max_up):
        if cur is None or cur.name in ("body", "html", "[document]"):
            return None
        txt = text_of(cur)
        if len(txt) > max_len:
            return None
        if stop_pred(txt):
            return cur
        cur = cur.parent
    return None


def has_datetime(txt: str) -> bool:
    return bool(DATE_RE.search(txt) and TIME_RE.search(txt))


def count_dates(txt: str) -> int:
    return len(DATE_RE.findall(txt))


HIGHLIGHT_TYPES = {"retrospective": "Retrospektive", "festival": "Festival", "q&a": "Q&A", "filmOfTheWeek": "Film der Woche", "openAir": "Open Air"}


def event_info(art) -> dict | None:
    """Liest eine Vorstellung aus einem <article class="event"> der nonstop-Seite."""
    normal = art.select_one(".date .normal")
    big = art.select_one(".date .big")
    ntext = normal.get_text(" ", strip=True) if normal else ""
    d = DATE_RE.search(ntext)
    t = TIME_RE.search(big.get_text(" ", strip=True) if big else ntext)
    wd = art.get("data-weekday") or ""
    if not t:
        return None
    if d:
        year = int(wd[:4]) if re.match(r"\d{4}-", wd) else None
        dt = infer_date(int(d.group(1)), int(d.group(2)), int(t.group(1)), int(t.group(2)))
        if year and dt.year != year and abs(dt.year - year) == 1 and dt.month in (1, 12):
            dt = dt.replace(year=year)
    elif re.match(r"\d{4}-\d{2}-\d{2}$", wd):
        y, m, dd = map(int, wd.split("-"))
        dt = datetime(y, m, dd, int(t.group(1)), int(t.group(2)), tzinfo=TZ)
    else:
        return None
    loc = art.select_one(".location")
    parts = list(loc.stripped_strings) if loc else []
    lang = art.select_one(".language abbr") or art.select_one(".language")
    tags = [h.get_text(" ", strip=True) for h in art.select(".highlight") if h.get_text(strip=True)]
    for ty in (art.get("data-highlight-types") or "").split(","):
        lab = HIGHLIGHT_TYPES.get(ty.strip())
        if lab and lab not in tags:
            tags.append(lab)
    site = art.select_one(".buttons a.button:not(.ics)") or art.find("a", string=re.compile(r"Website", re.I))
    ics = art.select_one("a.ics") or art.find("a", href=re.compile(r"feed/calendar"))
    return {
        "dt": dt.strftime("%Y-%m-%dT%H:%M"),
        "cinema": parts[0] if parts else "",
        "region": parts[1] if len(parts) > 1 else "",
        "locationSlug": art.get("data-location", ""),
        "version": (lang.get_text(strip=True) if lang else "") or art.get("data-language", ""),
        "tags": tags,
        "cinemaUrl": site["href"] if site and site.get("href") else "",
        "ics": urljoin(BASE, ics["href"]) if ics and ics.get("href") else "",
    }


def parse_program(html: str) -> tuple[list[dict], list[str]]:
    _TEXT_MEMO.clear()
    soup = BeautifulSoup(html, "lxml")
    names = cinema_names(soup)
    arts = soup.select("article.event")
    if arts:
        shows = []
        for art in arts:
            a = art.find("a", href=True)
            slug = movie_slug(a.get("data-original-link") or a["href"]) if a else None
            info = event_info(art) if slug else None
            if not info or not info["cinema"]:
                continue
            if info["locationSlug"] == "wien":
                info["region"] = "Wien"
            h = art.find(["h3", "h2", "h4"])
            img = art.select_one(".image img")
            info.update({
                "slug": slug,
                "href": urljoin(BASE, (a.get("data-original-link") or a["href"]).split("?")[0]),
                "title": h.get_text(" ", strip=True) if h else "",
                "poster": img.get("src", "") if img else "",
            })
            shows.append(info)
        return shows, names
    log("Hinweis: Seitenaufbau unbekannt, nutze Ersatz-Auslese.")
    return parse_program_fallback(soup, names), names


def parse_program_fallback(soup, names: list[str]) -> list[dict]:
    seen = set()
    shows = []
    for a in soup.find_all("a", href=True):
        slug = movie_slug(a["href"])
        if not slug:
            continue
        card = climb_to_card(a, has_datetime)
        if card is None or id(card) in seen:
            continue
        txt = text_of(card)
        if count_dates(txt) > 2:  # zu weit nach oben geklettert
            continue
        seen.add(id(card))
        info = parse_card_text(txt, names)
        if not info:
            continue
        info["slug"] = slug
        info["href"] = urljoin(BASE, a["href"].split("?")[0])
        title_el = card.find(["h2", "h3", "h4", "h5"]) or a
        info["title"] = title_el.get_text(" ", strip=True)
        ics = card.find("a", href=re.compile(r"feed/calendar"))
        site = card.find("a", string=re.compile(r"Website", re.I))
        info["ics"] = urljoin(BASE, ics["href"]) if ics else ""
        info["cinemaUrl"] = site["href"] if site else ""
        shows.append(info)
    return shows


def parse_movie_page(html: str, names: list[str]) -> dict:
    _TEXT_MEMO.clear()
    soup = BeautifulSoup(html, "lxml")
    sec = soup.select_one("section.film-description")
    if sec and sec.find("h1"):
        def val(cls):
            el = sec.select_one(f"p.{cls} .value")
            return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""
        yr = re.search(r"\d{4}", val("releaseYear"))
        du = re.search(r"\d{2,3}", val("duration"))
        desc = sec.select_one("p.description")
        facts = {
            "title": sec.find("h1").get_text(" ", strip=True),
            "year": int(yr.group(0)) if yr else None,
            "runtime": int(du.group(0)) if du else None,
            "director": val("director"),
            "cast": val("cast"),
            "language": val("spokenLanguages"),
            "description": desc.get_text(" ", strip=True) if desc else "",
            "sites": {},
            "ics": {},
        }
        for art in soup.select("article.event"):
            info = event_info(art)
            if not info or not info["cinema"]:
                continue
            if info["ics"]:
                facts["ics"][f'{info["dt"]}|{info["cinema"]}'] = info["ics"]
            if info["cinemaUrl"] and info["cinema"] not in facts["sites"]:
                facts["sites"][info["cinema"]] = info["cinemaUrl"]
        return facts
    h1 = soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    full = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    facts = {"title": title}
    m = re.search(r"\bJahr\s+(\d{4})\b", full)
    facts["year"] = int(m.group(1)) if m else None
    m = re.search(r"\bDauer\s+(\d{2,3})\s*min", full)
    facts["runtime"] = int(m.group(1)) if m else None
    m = re.search(r"\bVon\s+(.+?)\s+(?:Mit|Jahr|Dauer|Sprache)\b", full)
    facts["director"] = m.group(1).strip() if m and len(m.group(1)) < 120 else ""
    m = re.search(r"\bSprache\s+([A-ZÄÖÜ][\wäöüß/,\s-]{1,40}?)(?=\s+[A-ZÄÖÜ][a-zäöü]+\s|\s*$)", full)
    facts["language"] = m.group(1).strip() if m else ""
    desc = ""
    for p in soup.find_all("p"):
        t = p.get_text(" ", strip=True)
        if len(t) > len(desc) and len(t) > 120 and "Barrierefreiheit" not in t and "Cookies" not in t:
            desc = t
    facts["description"] = desc
    # Kino-Websites und Kalenderlinks der einzelnen Vorstellungen
    sites, ics = {}, {}
    for a in soup.find_all("a", href=re.compile(r"feed/calendar")):
        card = climb_to_card(a, has_datetime)
        if card is None:
            continue
        txt = text_of(card)
        if count_dates(txt) > 2:
            continue
        info = parse_card_text(txt, names)
        if not info:
            continue
        ics[f'{info["dt"]}|{info["cinema"]}'] = urljoin(BASE, a["href"])
        site = card.find("a", string=re.compile(r"Website", re.I))
        if site and info["cinema"] not in sites:
            sites[info["cinema"]] = site["href"]
    facts["sites"] = sites
    facts["ics"] = ics
    return facts


# ---------------------------------------------------------------- TMDB / OMDb

def tmdb(path: str, **params) -> dict:
    headers = {}
    if TMDB_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        params["api_key"] = TMDB_KEY
    r = get(f"https://api.themoviedb.org/3{path}", params=params, headers=headers)
    return r.json()


def title_variants(title: str) -> list[str]:
    out = [title]
    inner = re.findall(r"\(([^)]+)\)", title)
    base = re.sub(r"\s*\([^)]*\)", "", title).strip()
    base = re.sub(r"\s*[–-]\s*(Director.?s Cut|Extended Version|4K.*|Restaur.*)$", "", base, flags=re.I).strip()
    base = re.sub(r"^.+?[’']s\s+", "", base) if re.match(r"^[A-Z][\w.]+ [A-Z][\w.]+[’']s ", base) else base
    for v in [base, *inner]:
        v = v.strip()
        if v and not re.search(r"restaur|director|extended|fassung|4k", v, re.I) and v not in out:
            out.append(v)
    return out


def director_match(nonstop_dir: str, credits: dict) -> bool | None:
    if not nonstop_dir:
        return None
    ours = {norm(x).split(" ")[-1] for x in re.split(r",| und | & ", nonstop_dir) if norm(x)}
    theirs = {norm(c.get("name", "")).split(" ")[-1] for c in credits.get("crew", []) if c.get("job") == "Director"}
    if not theirs:
        return None
    return bool(ours & theirs)


def tmdb_details(tid: int) -> dict:
    return tmdb(f"/movie/{tid}", language="de-DE", append_to_response="credits,external_ids,videos",
                include_video_language="de,en,null")


def tmdb_match(facts: dict, title: str, alt_title: str = "") -> tuple[int | None, dict | None]:
    year = facts.get("year")
    cands = {}
    variants = title_variants(title)
    for v in title_variants(alt_title) if alt_title else []:
        if v not in variants:
            variants.append(v)
    for q in variants:
        for yr in ([year, None] if year else [None]):
            params = {"query": q, "language": "de-DE", "include_adult": "false"}
            if yr:
                params["year"] = yr
            try:
                res = tmdb("/search/movie", **params).get("results", [])[:8]
            except Exception as e:
                log(f"  TMDB-Suche fehlgeschlagen ({q}): {e}")
                continue
            for r in res:
                ry = int(r["release_date"][:4]) if r.get("release_date") else None
                s = max(sim(q, r.get("title", "")), sim(q, r.get("original_title", "")))
                score = s
                if year and ry:
                    dy = abs(year - ry)
                    score += 0.35 if dy == 0 else 0.2 if dy == 1 else -0.4 if dy > 2 else 0
                score += min(r.get("popularity", 0), 50) / 500
                if r["id"] not in cands or cands[r["id"]][0] < score:
                    cands[r["id"]] = (score, s)
            if cands and max(c[0] for c in cands.values()) > 1.3:
                break
    if not cands or max(c[0] for c in cands.values()) < 1.0:
        # zweiter Versuch mit englischen Titeln (z. B. "Your Name." statt deutschem Verleihtitel)
        for q in title_variants(title)[:2]:
            params = {"query": q, "language": "en-US", "include_adult": "false"}
            if year:
                params["year"] = year
            try:
                res = tmdb("/search/movie", **params).get("results", [])[:8]
            except Exception:
                continue
            for r in res:
                ry = int(r["release_date"][:4]) if r.get("release_date") else None
                s_ = max(sim(q, r.get("title", "")), sim(q, r.get("original_title", "")))
                score = s_ + (0.35 if year and ry == year else 0.2 if year and ry and abs(year - ry) == 1 else 0)
                score += min(r.get("popularity", 0), 50) / 500
                if r["id"] not in cands or cands[r["id"]][0] < score:
                    cands[r["id"]] = (score, s_)
    ranked = sorted(cands.items(), key=lambda kv: kv[1][0], reverse=True)[:3]
    best = None
    for tid, (score, s) in ranked:
        if s < 0.55:
            continue
        try:
            det = tmdb_details(tid)
        except Exception as e:
            log(f"  TMDB-Details fehlgeschlagen ({tid}): {e}")
            continue
        dm = director_match(facts.get("director", ""), det.get("credits", {}))
        total = score + (0.5 if dm else -0.6 if dm is False else 0)
        if best is None or total > best[0]:
            best = (total, tid, det)
        if dm:
            break
    if best and best[0] >= 0.9:
        return best[1], best[2]
    return None, None


def pick_trailer(det: dict) -> str:
    vids = [v for v in det.get("videos", {}).get("results", []) if v.get("site") == "YouTube" and v.get("type") in ("Trailer", "Teaser")]
    def rank(v):
        return (v.get("iso_639_1") == "de", v.get("type") == "Trailer", bool(v.get("official")))
    vids.sort(key=rank, reverse=True)
    return f"https://www.youtube.com/watch?v={vids[0]['key']}" if vids else ""


def origin_of(det: dict) -> tuple[str, list[str]]:
    prod = [c.get("iso_3166_1") for c in det.get("production_countries", []) if c.get("iso_3166_1")]
    orig = det.get("origin_country") or []
    countries = list(dict.fromkeys(orig + prod))
    if "AT" in orig or ("AT" in prod and det.get("original_language") == "de"):
        o = "at"
    elif "US" in orig or (prod[:1] == ["US"]):
        o = "us"
    elif not countries:
        o = ""
    else:
        o = "intl"
    return o, countries


def omdb(imdb_id: str) -> dict:
    r = get("https://www.omdbapi.com/", params={"apikey": OMDB_KEY, "i": imdb_id})
    j = r.json()
    if j.get("Response") == "False":
        raise RuntimeError(j.get("Error", "OMDb-Fehler"))
    def num(x, f=float):
        try:
            return f(str(x).replace(",", ""))
        except Exception:
            return None
    ratings = {r.get("Source"): r.get("Value") for r in (j.get("Ratings") or [])}
    rt = ratings.get("Rotten Tomatoes")
    return {
        "imdbRating": num(j.get("imdbRating")),
        "imdbVotes": num(j.get("imdbVotes"), int),
        "metascore": num(j.get("Metascore"), int),
        "rt": num(str(rt).rstrip("%"), int) if rt else None,
    }


# ---------------------------------------------------------------- IMDb-Wertungen

IMDB_RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"


def imdb_ratings(ids: set[str]) -> dict[str, tuple[float, int]]:
    """Aktuelle IMDb-Wertungen aus der täglich erneuerten IMDb-Datei
    (persönliche, nicht-kommerzielle Nutzung). Liefert {tt-ID: (Wertung, Stimmen)}."""
    if not ids:
        return {}
    log("Lade IMDb-Wertungsdatei …")
    r = S.get(IMDB_RATINGS_URL, timeout=(10, 120))
    r.raise_for_status()
    out = {}
    with gzip.open(io.BytesIO(r.content), "rt", encoding="utf-8") as fh:
        next(fh, None)  # Kopfzeile
        for line in fh:
            tid, _, rest = line.partition("\t")
            if tid in ids:
                rating, _, votes = rest.strip().partition("\t")
                try:
                    out[tid] = (float(rating), int(votes))
                except ValueError:
                    pass
    log(f"  {len(out)} von {len(ids)} Filmen mit aktueller IMDb-Wertung")
    return out


# ---------------------------------------------------------------- Demnächst

UPCOMING_WEEKS = 8
UPCOMING_MAX_AGE = timedelta(days=3)


def tmdb_discover_ids(lo: date, hi: date) -> dict[int, float]:
    """Kinostarts (regulär oder begrenzt) in Österreich und Deutschland im Zeitfenster."""
    ids: dict[int, float] = {}
    for region in ("AT", "DE"):
        page, total = 1, 1
        while page <= total and page <= 12:
            j = tmdb("/discover/movie", region=region, with_release_type="2|3", include_adult="false",
                     language="de-DE", sort_by="popularity.desc", page=page,
                     **{"release_date.gte": lo.isoformat(), "release_date.lte": hi.isoformat()})
            total = j.get("total_pages", 1) or 1
            for r in j.get("results", []):
                ids[r["id"]] = max(ids.get(r["id"], 0), r.get("popularity") or 0)
            page += 1
            time.sleep(0.1)
    return ids


def tmdb_upcoming_info(tid: int) -> dict:
    det = tmdb(f"/movie/{tid}", language="de-DE", append_to_response="external_ids,videos,release_dates",
               include_video_language="de,en,null")
    origin, countries = origin_of(det)
    rel = []
    for r in (det.get("release_dates") or {}).get("results") or []:
        if r.get("iso_3166_1") in ("AT", "DE"):
            for rd in r.get("release_dates") or []:
                if rd.get("type") in (2, 3) and rd.get("release_date"):
                    rel.append([r["iso_3166_1"], rd["type"], rd["release_date"][:10]])
    return {
        "title": det.get("title") or det.get("original_title") or "",
        "originalTitle": det.get("original_title", ""),
        "overview": det.get("overview", ""),
        "genres": [g["name"] for g in det.get("genres", [])],
        "runtime": det.get("runtime"),
        "year": int(det["release_date"][:4]) if det.get("release_date") else None,
        "poster": det.get("poster_path") or "",
        "imdbId": (det.get("external_ids") or {}).get("imdb_id") or det.get("imdb_id") or "",
        "trailer": pick_trailer(det),
        "origin": origin,
        "countries": countries,
        "rel": rel,
        "popularity": det.get("popularity") or 0,
        "lang": det.get("original_language") or "",
    }


# Starts, die in Wien praktisch nie im Abo-Kino laufen: Filme für Communitys aus Indien und der Türkei,
# Opern-, Ballett- und Konzertübertragungen
UPCOMING_SKIP_LANG = {"hi", "te", "ta", "ml", "kn", "pa", "bn", "mr", "gu", "ur", "tr"}
UPCOMING_SKIP_TITLE = re.compile(
    r"metropolitan opera|royal opera|royal ballet|\bRBO\b|philharmoniker|world tour|mitmach-kino|bolshoi|"
    r"national theatre live|silvesterkonzert", re.I)


def upcoming_relevant(info: dict, today: date) -> bool:
    if info.get("year") and info["year"] < today.year - 1:
        return False  # Wiederaufführung eines älteren Films
    if info.get("lang") in UPCOMING_SKIP_LANG:
        return False
    if not re.search(r"[A-Za-zÄÖÜäöüß]", info.get("title") or ""):
        return False  # kein deutscher oder lateinischer Titel
    if UPCOMING_SKIP_TITLE.search(info.get("title") or "") or UPCOMING_SKIP_TITLE.search(info.get("originalTitle") or ""):
        return False
    if (info.get("popularity") or 0) < 0.5:
        return False
    return True


def title_words(*titles: str) -> set:
    return {w for t in titles for w in norm(t or "").split() if len(w) >= 5}


def start_in_window(rel: list, lo: date, hi: date) -> tuple[str | None, str | None]:
    """Kinostart im Fenster: Österreich bevorzugt, sonst Deutschland.
    Hat Österreich einen regulären Start außerhalb des Fensters, wird nicht auf Deutschland ausgewichen."""
    a, b = lo.isoformat(), hi.isoformat()
    for country in ("AT", "DE"):
        t3 = [d for c, t, d in rel if c == country and t == 3]
        t2 = [d for c, t, d in rel if c == country and t == 2]
        inside = sorted(d for d in t3 if a <= d <= b)
        if inside:
            return inside[0], country
        if t3:
            return None, None
        inside = sorted(d for d in t2 if a <= d <= b)
        if inside:
            return inside[0], country
    return None, None


def build_upcoming(out_films: list, cache: dict) -> list:
    today = now_vienna().date()
    lo, hi = today + timedelta(days=1), today + timedelta(weeks=UPCOMING_WEEKS)
    up_cache: dict = cache.setdefault("upcoming", {})
    upcoming: dict[str, dict] = {}

    def from_nonstop(f: dict) -> dict:
        first = f["screenings"][0]
        return {**f, "start": first["dt"][:10], "startSrc": "nonstop",
                "nonstop": {"first": first["dt"], "cinema": first["cinema"], "preview": False}}

    def not_started(f: dict) -> bool:
        return bool(f["screenings"]) and f["screenings"][0]["dt"][:10] > today.isoformat()

    # 1) Neue Filme im nonstop-Programm, deren erste Wiener Vorstellung noch bevorsteht.
    #    Ältere Filme (Retrospektiven, Klassiker) und Sonderveranstaltungen ohne Filmdaten
    #    stehen ohnehin unter "Jetzt im Kino" und würden die Vorschau überladen.
    for f in out_films:
        if not not_started(f):
            continue
        if (f.get("year") or 0) < today.year - 1:
            continue
        if not f.get("tmdbId"):
            continue  # ohne Filmdaten meist Sonderveranstaltungen; echte Filme kommen über TMDB unten dazu
        upcoming[f["id"]] = from_nonstop(f)

    # 2) Kinostarts laut TMDB
    if TMDB_KEY:
        try:
            found = tmdb_discover_ids(lo, hi)
            log(f"Demnächst: {len(found)} Kinostarts bei TMDB gefunden")
        except Exception as e:
            found = {}
            log(f"Demnächst: TMDB-Suche fehlgeschlagen: {e}")
        now_by_tmdb = {f["tmdbId"]: f for f in out_films if f.get("tmdbId")}
        now_by_title: dict[str, list] = {}
        for f in out_films:
            for t in {norm(f["title"]), norm(f.get("originalTitle") or "")} - {""}:
                now_by_title.setdefault(t, []).append(f)

        def same_film(info: dict, start):
            """nonstop-Film zu einem TMDB-Eintrag: über die TMDB-Nummer, sonst über Titel und Jahr,
            sonst über ein gemeinsames Titelwort bei fast gleichem Starttermin (z. B. deutscher und englischer Titel)."""
            if tid in now_by_tmdb:
                return now_by_tmdb[tid]
            for t in {norm(info["title"]), norm(info["originalTitle"] or "")} - {""}:
                for f in now_by_title.get(t, []):
                    if f.get("tmdbId") and f["tmdbId"] != tid:
                        continue
                    if f.get("year") and info.get("year") and abs(f["year"] - info["year"]) > 1:
                        continue
                    return f
            if start:
                words = title_words(info["title"], info["originalTitle"])
                sd = date.fromisoformat(start)
                for f in out_films:
                    if f.get("tmdbId") or not not_started(f):
                        continue
                    if abs((date.fromisoformat(f["screenings"][0]["dt"][:10]) - sd).days) > 3:
                        continue
                    if words & title_words(f["title"], f.get("originalTitle")):
                        return f
            return None
        for tid in found:
            key = str(tid)
            c = up_cache.setdefault(key, {})
            if budget_left() and (not is_fresh(c.get("at"), UPCOMING_MAX_AGE) or "lang" not in (c.get("info") or {"lang": 0})):
                try:
                    c["info"] = tmdb_upcoming_info(tid)
                    c["at"] = iso_now()
                    time.sleep(0.1)
                except Exception as e:
                    log(f"  TMDB-Fehler (Demnächst {tid}): {e}")
            c["seenAt"] = iso_now()
            info = c.get("info")
            if not info:
                continue
            start, country = start_in_window(info["rel"], lo, hi)
            nf = same_film(info, start)
            if nf:
                if not not_started(nf):
                    continue  # läuft schon bei nonstop
                u = upcoming.get(nf["id"])
                if not u:
                    if not start:
                        continue
                    u = upcoming[nf["id"]] = from_nonstop(nf)  # z. B. Wiederaufführung eines Klassikers
                if not u.get("tmdbId"):
                    u["tmdbId"] = tid
                if start:
                    first = u["nonstop"]["first"][:10]
                    early = first < (date.fromisoformat(start) - timedelta(days=1)).isoformat()
                    if country == "AT":
                        # Preview: mehr als einen Tag vor dem österreichischen Start
                        u["start"], u["startSrc"] = start, country
                        u["nonstop"]["preview"] = early
                    elif not early:
                        u["start"], u["startSrc"] = start, country
                    # Nur deutsches Datum und nonstop spielt deutlich früher: dann zählt der nonstop-Termin
                u["popularity"] = found.get(tid, 0)
                continue
            if not start:
                continue
            if not upcoming_relevant(info, today):
                continue
            if not info["poster"] and not info["overview"]:
                continue
            if info.get("runtime") and info["runtime"] < 40:
                continue
            # OMDb (Metascore, Rotten Tomatoes) für kommende Filme
            imdb_id = info.get("imdbId")
            if OMDB_KEY and imdb_id and budget_left() and not is_fresh(c.get("omdbAt"), OMDB_MAX_AGE):
                try:
                    c["omdb"] = omdb(imdb_id)
                    c["omdbAt"] = iso_now()
                    time.sleep(0.2)
                except Exception as e:
                    c["omdbAt"] = iso_now()
                    log(f"  OMDb (Demnächst {tid}): {str(e).replace(OMDB_KEY, '***')[:120]}")
            om = c.get("omdb") or {}
            upcoming[f"tmdb-{tid}"] = {
                "id": f"tmdb-{tid}",
                "tmdbId": tid,
                "title": info["title"],
                "originalTitle": info["originalTitle"],
                "year": info["year"],
                "runtime": info["runtime"],
                "director": "",
                "genres": info["genres"],
                "origin": info["origin"],
                "countryNames": [COUNTRY_DE.get(x, x) for x in info["countries"]],
                "imdbId": imdb_id or "",
                "imdbRating": om.get("imdbRating"),
                "imdbVotes": om.get("imdbVotes"),
                "metascore": om.get("metascore"),
                "rt": om.get("rt"),
                "overview": info["overview"],
                "poster": f"https://image.tmdb.org/t/p/{{size}}{info['poster']}" if info["poster"] else "",
                "trailer": info["trailer"],
                "nonstopUrl": "",
                "screenings": [],
                "start": start,
                "startSrc": country,
                "nonstop": None,
                "popularity": found.get(tid, 0),
            }
        for key, c in list(up_cache.items()):
            if not is_fresh(c.get("seenAt"), timedelta(days=30)):
                del up_cache[key]

    items = sorted(upcoming.values(), key=lambda x: (x["start"], -(x.get("popularity") or 0), x["title"]))
    log(f"Demnächst: {len(items)} Filme, davon {sum(1 for x in items if x['nonstop'])} bei nonstop bestätigt")
    return items


# ---------------------------------------------------------------- Hauptablauf

def main() -> int:
    DATA.mkdir(exist_ok=True)
    cache = load_json(CACHE_FILE, {"films": {}})
    films_cache: dict = cache.setdefault("films", {})
    if cache.get("schema") != 2:
        log("Zwischenspeicher wird auf neues Format umgestellt.")
        for c in films_cache.values():
            c.pop("factsAt", None)
            if not c.get("tmdbId"):
                c.pop("tmdbAt", None)
        cache["schema"] = 2
    overrides = load_json(OVERRIDES_FILE, {})

    log("Lade Programm …")
    html = get(PROGRAM_URL).text
    dump("programm.html", html)
    shows, names = parse_program(html)
    log(f"  {len(shows)} Vorstellungen erkannt (alle Regionen)")
    vienna = [s for s in shows if s.get("region") == REGION]
    log(f"  davon {len(vienna)} in {REGION}")
    if not vienna:
        log("FEHLER: keine Wiener Vorstellungen erkannt, Seitenaufbau prüfen. data.json bleibt unverändert.")
        return 1

    by_slug: dict[str, dict] = {}
    for s in vienna:
        f = by_slug.setdefault(s["slug"], {"slug": s["slug"], "href": s["href"], "title": s["title"], "poster": s.get("poster", ""), "screenings": []})
        key = (s["dt"], s["cinema"], s["version"])
        if key not in {(x["dt"], x["cinema"], x["version"]) for x in f["screenings"]}:
            f["screenings"].append(s)
    log(f"  {len(by_slug)} verschiedene Filme in {REGION}")

    out_films = []
    cinema_sites: dict[str, str] = cache.setdefault("cinemaSites", {})
    dumped_movie = False

    budget_note = False
    for i, (slug, f) in enumerate(sorted(by_slug.items()), 1):
        c = films_cache.setdefault(slug, {})
        if not budget_left() and not budget_note:
            log(f"Zeitbudget erreicht bei Film {i}/{len(by_slug)}, Rest kommt beim nächsten Lauf.")
            budget_note = True
        if i % 10 == 0:
            log(f"  … {i}/{len(by_slug)} Filme")
            CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        ov = overrides.get(slug, {})

        # nonstop-Filmseite (Jahr, Regie, Beschreibung) – nur gelegentlich neu laden
        if budget_left() and (not is_fresh(c.get("factsAt"), FACTS_MAX_AGE) or not c.get("facts")):
            try:
                page = get(f["href"]).text
                if not dumped_movie:
                    dump("film.html", page)
                    dumped_movie = True
                facts = parse_movie_page(page, names)
                c["facts"] = {k: v for k, v in facts.items() if k not in ("sites", "ics")}
                c["ics"] = facts["ics"]
                c["factsAt"] = iso_now()
                cinema_sites.update({k: v for k, v in facts["sites"].items() if k not in cinema_sites})
                time.sleep(0.5)
            except Exception as e:
                log(f"  Filmseite {slug} nicht geladen: {e}")
        facts = c.get("facts", {})
        title = facts.get("title") or f["title"] or slug

        # TMDB
        if TMDB_KEY and not ov.get("skip") and budget_left():
            want = ov.get("tmdb")
            if want and c.get("tmdbId") != want:
                c.pop("tmdbAt", None)
            if not is_fresh(c.get("tmdbAt"), TMDB_MAX_AGE if c.get("tmdbId") else timedelta(days=1)):
                try:
                    if want:
                        tid, det = want, tmdb_details(want)
                    elif c.get("tmdbId"):
                        tid, det = c["tmdbId"], tmdb_details(c["tmdbId"])
                    else:
                        tid, det = tmdb_match(facts, title, f["title"] if f["title"] != title else "")
                    if tid and det:
                        origin, countries = origin_of(det)
                        c["tmdbId"] = tid
                        c["tmdb"] = {
                            "originalTitle": det.get("original_title", ""),
                            "overview": det.get("overview", ""),
                            "genres": [g["name"] for g in det.get("genres", [])],
                            "runtime": det.get("runtime"),
                            "year": int(det["release_date"][:4]) if det.get("release_date") else None,
                            "poster": det.get("poster_path") or "",
                            "imdbId": (det.get("external_ids") or {}).get("imdb_id") or det.get("imdb_id") or "",
                            "trailer": pick_trailer(det),
                            "origin": origin,
                            "countries": countries,
                        }
                        log(f"  TMDB ok: {title} → {det.get('title')} ({c['tmdb']['year']})")
                    else:
                        log(f"  TMDB kein Treffer: {title}")
                    c["tmdbAt"] = iso_now()
                    time.sleep(0.25)
                except Exception as e:
                    c["tmdbError"] = str(e)[:200]
                    log(f"  TMDB-Fehler {title}: {e}")
        tm = c.get("tmdb") or {}
        if ov.get("skip"):
            tm = {}

        # OMDb (IMDb-Wertung, Metascore)
        imdb_id = ov.get("imdb") or tm.get("imdbId")
        stale = not is_fresh(c.get("omdbAt"), OMDB_MAX_AGE) or "rt" not in (c.get("omdb") or {})
        if OMDB_KEY and imdb_id and budget_left() and stale:
            try:
                c["omdb"] = omdb(imdb_id)
                c["omdbAt"] = iso_now()
                c.pop("omdbError", None)
                time.sleep(0.2)
            except Exception as e:
                msg = str(e)
                if OMDB_KEY in msg:
                    msg = msg.replace(OMDB_KEY, "***")
                c["omdbError"] = msg[:200]
                cache["lastOmdbError"] = msg[:200]
                log(f"  OMDb-Fehler {title}: {msg}")
        om = (c.get("omdb") or {}) if imdb_id else {}

        screenings = []
        for s in sorted(f["screenings"], key=lambda x: x["dt"]):
            screenings.append({
                "dt": s["dt"],
                "cinema": s["cinema"],
                "version": s["version"],
                "tags": s["tags"],
                "cinemaUrl": s.get("cinemaUrl") or cinema_sites.get(s["cinema"], ""),
                "ics": s.get("ics") or (c.get("ics") or {}).get(f'{s["dt"]}|{s["cinema"]}', ""),
            })

        overview = tm.get("overview") or ""
        if not overview and facts.get("description"):
            d = facts["description"]
            overview = d if len(d) <= 420 else d[:400].rsplit(" ", 1)[0] + " …"
        film = {
            "id": slug,
            "tmdbId": c.get("tmdbId") if tm else None,
            "title": title,
            "originalTitle": tm.get("originalTitle", ""),
            "year": facts.get("year") or tm.get("year"),
            "runtime": facts.get("runtime") or tm.get("runtime"),
            "director": facts.get("director", ""),
            "genres": tm.get("genres", []),
            "origin": tm.get("origin", ""),
            "countryNames": [COUNTRY_DE.get(x, x) for x in tm.get("countries", [])],
            "imdbId": imdb_id or "",
            "imdbRating": om.get("imdbRating"),
            "imdbVotes": om.get("imdbVotes"),
            "metascore": om.get("metascore"),
            "rt": om.get("rt"),
            "overview": overview,
            "poster": f"https://image.tmdb.org/t/p/{{size}}{tm['poster']}" if tm.get("poster") else f.get("poster", ""),
            "trailer": tm.get("trailer", ""),
            "nonstopUrl": f["href"],
            "screenings": screenings,
        }
        out_films.append(film)

    # kommende Filme (nonstop-Previews und Kinostarts der nächsten Wochen)
    try:
        upcoming = build_upcoming(out_films, cache)
    except Exception as e:
        upcoming = []
        log(f"Demnächst fehlgeschlagen: {e}")

    # aktuelle IMDb-Wertungen direkt von IMDb (OMDb ist dafür oft veraltet)
    try:
        live = imdb_ratings({x["imdbId"] for x in out_films + upcoming if x["imdbId"]})
    except Exception as e:
        live = {}
        log(f"  IMDb-Wertungsdatei nicht geladen, nutze OMDb-Werte: {e}")
    for x in out_films + upcoming:
        if x["imdbId"] in live:
            x["imdbRating"], x["imdbVotes"] = live[x["imdbId"]]

    # alte Cache-Einträge (länger als 60 Tage nicht im Programm) aufräumen
    for slug, c in list(films_cache.items()):
        if slug in by_slug:
            c["seenAt"] = iso_now()
        elif not is_fresh(c.get("seenAt"), timedelta(days=60)):
            del films_cache[slug]

    out = {"generated": iso_now(), "region": REGION, "source": PROGRAM_URL, "films": out_films, "upcoming": upcoming}
    OUT_FILE.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")

    rated = sum(1 for x in out_films if x["imdbRating"] is not None)
    matched = sum(1 for x in out_films if x["genres"])
    log(f"Fertig: {len(out_films)} Filme, {sum(len(x['screenings']) for x in out_films)} Vorstellungen, "
        f"{matched} mit TMDB-Daten, {rated} mit IMDb-Wertung.")
    if not TMDB_KEY:
        log("Hinweis: TMDB_API_KEY fehlt, Filme ohne Genre/Plakat/Herkunft.")
    if not OMDB_KEY:
        log("Hinweis: OMDB_API_KEY fehlt, Filme ohne IMDb-Wertung/Metascore.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
