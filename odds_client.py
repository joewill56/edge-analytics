"""Live odds from The Odds API (free tier: 500 credits/month). Cached to save quota."""
import difflib
import json
import re
import time
from datetime import datetime, timezone

import requests

import track
from config import ODDS_API_KEY, ODDS_CACHE_TTL, ODDS_CREDIT_RESERVE, ODDS_REGIONS, ODDS_USER_FETCH_CAP

URL = "https://api.the-odds-api.com/v4/sports/{sport}/odds/"
_cache: dict = {}  # fast memory layer in front of the persistent database cache


class OddsError(Exception):
    pass


ALIASES = {
    "manchester united": "Man United", "manchester city": "Man City", "tottenham hotspur": "Tottenham",
    "newcastle united": "Newcastle", "nottingham forest": "Nott'm Forest", "wolverhampton wanderers": "Wolves",
    "brighton and hove albion": "Brighton", "west ham united": "West Ham", "leeds united": "Leeds",
    "leicester city": "Leicester", "luton town": "Luton", "atletico madrid": "Ath Madrid",
    "athletic bilbao": "Ath Bilbao", "real betis": "Betis", "real sociedad": "Sociedad",
    "borussia dortmund": "Dortmund", "bayer leverkusen": "Leverkusen",
    "borussia monchengladbach": "M'gladbach", "paris saint germain": "Paris SG", "inter milan": "Inter",
    "ac milan": "Milan", "as roma": "Roma", "olympique marseille": "Marseille", "olympique lyonnais": "Lyon",
    "eintracht frankfurt": "Ein Frankfurt", "fc koln": "FC Koln", "1 fc heidenheim": "Heidenheim",
    "rayo vallecano": "Vallecano", "celta vigo": "Celta", "espanyol": "Espanol", "rc strasbourg": "Strasbourg",
}


def _norm(s: str) -> str:
    s = s.lower().replace("é", "e").replace("ü", "u").replace("ö", "o").replace("í", "i").replace("ó", "o")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\b(fc|afc|cf|sc|ac|as|ss|us|1)\b", " ", s) if s.strip() not in ALIASES else s
    return re.sub(r"\s+", " ", s).strip()


def resolve_team(name: str, known: list[str]):
    """Map an Odds-API team name to the football-data name used in training."""
    if not known:
        return None
    if name in known:
        return name
    key = name.lower().replace("é", "e").replace("ü", "u").replace("ö", "o")
    key = re.sub(r"[^a-z0-9 ]", " ", key)
    key = re.sub(r"\s+", " ", key).strip()
    if key in ALIASES and ALIASES[key] in known:
        return ALIASES[key]
    norm_known = {_norm(k): k for k in known}
    n = _norm(name)
    if n in norm_known:
        return norm_known[n]
    hit = difflib.get_close_matches(n, list(norm_known), n=1, cutoff=0.6)
    return norm_known[hit[0]] if hit else None


def _parse_event(e: dict):
    home, away = e["home_team"], e["away_team"]
    books = []
    for b in e.get("bookmakers", []):
        m = next((m for m in b.get("markets", []) if m["key"] == "h2h"), None)
        if not m:
            continue
        px = {o["name"]: o["price"] for o in m["outcomes"]}
        if home in px and away in px and "Draw" in px:
            books.append({"book": b["title"], "odds": [px[home], px["Draw"], px[away]]})
    if not books:
        return None
    return {"id": e["id"], "home": home, "away": away, "commence": e["commence_time"], "books": books}


def _store(sport):
    """Latest odds we hold for a league: memory first, then the persistent database. Never calls the API."""
    hit = _cache.get(sport)
    if hit:
        return hit
    try:
        track._ensure()
        rows = track._run("SELECT fetched, remaining, payload FROM odds_cache WHERE sport_key=?", (sport,), fetch=True)
    except Exception:
        return None
    if not rows:
        return None
    hit = {"t": float(rows[0]["fetched"]), "events": json.loads(rows[0]["payload"]), "remaining": rows[0]["remaining"]}
    _cache[sport] = hit
    return hit


def _meta(hit):
    return {"remaining": hit.get("remaining"), "fetched_at": datetime.fromtimestamp(hit["t"], timezone.utc).isoformat()}


def age_seconds(sport):
    hit = _store(sport)
    return None if not hit else time.time() - hit["t"]


def cached_events(sport_key: str, max_age=None):
    """Events already held for this league (even if a little old), or None. Never spends credits."""
    hit = _store(sport_key)
    if not hit:
        return None
    return hit["events"] if time.time() - hit["t"] < (ODDS_CACHE_TTL * 2 if max_age is None else max_age) else None


def _credits_low():
    try:
        rem = track.state_get("credits_remaining")
        return rem is not None and ODDS_CREDIT_RESERVE > 0 and int(float(rem)) < ODDS_CREDIT_RESERVE
    except Exception:
        return False


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def get_odds(sport_key: str, force: bool = False, fetch: bool = True, source: str = "user"):
    """Odds for a league. The ONLY place that spends Odds API credits, and it is deliberately frugal:
    * odds younger than ODDS_CACHE_TTL are served from the cache, which survives restarts (it lives in the database)
    * fetch=False never calls the API (search, SEO pages, unlocks)
    * visitors' page views may trigger only ODDS_USER_FETCH_CAP fetches a day, and none when credits run low
    * if the API fails or credits are short, the last odds we have are shown instead of an error
    source: "user" (a page view) | "cron" (scheduler) | "admin" (owner pressing refresh)."""
    hit = _store(sport_key)
    fresh = bool(hit) and time.time() - hit["t"] < ODDS_CACHE_TTL
    if hit and not force and (fresh or not fetch):
        return hit["events"], _meta(hit)
    if not fetch and not hit:
        raise OddsError("Odds for this league have not been loaded yet. Please check back soon.")
    if not ODDS_API_KEY:
        if hit:
            return hit["events"], _meta(hit)
        raise OddsError("ODDS_API_KEY is not set. Get a free key at the-odds-api.com and add it to Render's Environment settings.")
    if source == "user" and not force:
        used = int(float(track.state_get("user_fetch:" + _today()) or 0))
        if _credits_low() or used >= ODDS_USER_FETCH_CAP:
            if hit:
                return hit["events"], _meta(hit)
            raise OddsError("Odds for this league are not loaded yet. They refresh automatically, please check back soon.")
    try:
        r = requests.get(URL.format(sport=sport_key), timeout=20,
                         params={"apiKey": ODDS_API_KEY, "regions": ODDS_REGIONS, "markets": "h2h", "oddsFormat": "decimal"})
    except requests.RequestException:
        if hit:
            return hit["events"], _meta(hit)
        raise OddsError("Could not reach the odds service.")
    if r.status_code == 401:
        raise OddsError("Odds API rejected the key (401).")
    if r.status_code != 200:
        if hit:
            return hit["events"], _meta(hit)
        raise OddsError("Odds API quota exhausted (429)." if r.status_code == 429 else f"Odds API error ({r.status_code}).")
    events = [ev for ev in (_parse_event(e) for e in r.json()) if ev]
    remaining = r.headers.get("x-requests-remaining")
    hit = {"t": time.time(), "events": events, "remaining": remaining}
    _cache[sport_key] = hit
    try:  # persist, so a restart never makes us buy the same odds again
        track._run("INSERT INTO odds_cache (sport_key, fetched, remaining, payload) VALUES (?,?,?,?) "
                   "ON CONFLICT (sport_key) DO UPDATE SET fetched=excluded.fetched, remaining=excluded.remaining, payload=excluded.payload",
                   (sport_key, hit["t"], remaining, json.dumps(events)), fetch=False)
        if remaining is not None:
            track.state_set("credits_remaining", remaining)
        if source == "user":
            track.state_set("user_fetch:" + _today(), int(float(track.state_get("user_fetch:" + _today()) or 0)) + 1)
    except Exception:
        pass
    return events, _meta(hit)
