"""Track record: locks predictions before kickoff, settles them from real results, reports honest statistics.

Every match can have a main pick (1, X, 2, 1X, X2, 12) plus the extra markets the site rates highest (Over/Under, GG ...).
All of them are recorded once, never edited, settled by their own market rules, and analysed (calibration, Brier score ...).

Storage: Postgres if DATABASE_URL is set (survives restarts, e.g. a free Neon database),
otherwise SQLite (fine locally; wiped on free Render restarts).
"""
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import db
import markets
import pipeline
import trackstats
from config import CODE_TO_SPORT, DATABASE_URL, DB_PATH, LEAGUES

log = logging.getLogger(__name__)

def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(sql, params=(), fetch=False, many=None):
    """Run one statement (or many) on whichever database is configured."""
    if DATABASE_URL:
        import psycopg2
        import psycopg2.extras
        con = psycopg2.connect(DATABASE_URL, connect_timeout=10)
        try:
            with con, con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                sql = sql.replace("?", "%s")
                if many is not None:
                    for row in many:
                        cur.execute(sql, row)
                    return None
                cur.execute(sql, params)
                return [dict(r) for r in cur.fetchall()] if fetch else None
        finally:
            con.close()
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        with con:
            if many is not None:
                con.executemany(sql, many)
                return None
            cur = con.execute(sql, params)
            return [dict(r) for r in cur.fetchall()] if fetch else None
    finally:
        con.close()


WIN = {"1": {"H"}, "X": {"D"}, "2": {"A"}, "1X": {"H", "D"}, "X2": {"D", "A"}, "12": {"H", "A"}}
MAIN_NAMES = {"1": "Home win", "X": "Draw", "2": "Away win", "1X": "Home or Draw", "X2": "Away or Draw", "12": "Home or Away"}
DUP_KEY = {"1X": "1x", "X2": "x2", "12": "12"}  # an extra market that is the same bet as the main pick is not counted twice
SCHEMAS = [
    """CREATE TABLE IF NOT EXISTS picks (
        event_id TEXT PRIMARY KEY, sport_key TEXT NOT NULL, league TEXT NOT NULL,
        home TEXT NOT NULL, away TEXT NOT NULL, home_fd TEXT NOT NULL, away_fd TEXT NOT NULL,
        commence TEXT NOT NULL, pick_code TEXT NOT NULL, pick_prob REAL NOT NULL, fair_odds REAL,
        market_prob REAL, p_home REAL, p_draw REAL, p_away REAL,
        odds_h REAL, odds_d REAL, odds_a REAL,
        created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        result TEXT, score TEXT, settled_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS market_picks (
        event_id TEXT NOT NULL, market_key TEXT NOT NULL, sport_key TEXT NOT NULL, league TEXT NOT NULL,
        home TEXT NOT NULL, away TEXT NOT NULL, home_fd TEXT NOT NULL, away_fd TEXT NOT NULL, commence TEXT NOT NULL,
        label TEXT NOT NULL, prob REAL NOT NULL, fair_odds REAL, created_at TEXT NOT NULL, model_version TEXT,
        status TEXT NOT NULL DEFAULT 'pending', score TEXT, settled_at TEXT,
        PRIMARY KEY (event_id, market_key))""",
    """CREATE TABLE IF NOT EXISTS cron_state (name TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS odds_cache (sport_key TEXT PRIMARY KEY, fetched REAL NOT NULL, remaining TEXT, payload TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS model_store (code TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (code, kind))""",
]
MIGRATIONS = [("picks", "xg_h", "REAL"), ("picks", "xg_a", "REAL"), ("picks", "model_version", "TEXT")]  # older databases
INDEXES = ["CREATE INDEX IF NOT EXISTS idx_picks_status ON picks (status)",
           "CREATE INDEX IF NOT EXISTS idx_mpicks_status ON market_picks (status)"]
PICK_COLS = ["event_id", "sport_key", "league", "home", "away", "home_fd", "away_fd", "commence",
             "pick_code", "pick_prob", "fair_odds", "market_prob", "p_home", "p_draw", "p_away",
             "odds_h", "odds_d", "odds_a", "created_at", "xg_h", "xg_a", "model_version"]
MPICK_COLS = ["event_id", "market_key", "sport_key", "league", "home", "away", "home_fd", "away_fd", "commence",
              "label", "prob", "fair_odds", "created_at", "model_version"]

_ready = False
_settle_lock = threading.Lock()
_last_ingest: dict = {}
_MASKS = None


def _ensure():
    global _ready
    if _ready:
        return
    for stmt in SCHEMAS:
        _run(stmt)
    for table, col, typ in MIGRATIONS:
        try:
            _run(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        except Exception:
            pass  # column already exists
    for stmt in INDEXES:
        _run(stmt)
    _ready = True


def storage_kind():
    if DATABASE_URL:
        return "postgres"
    return "temporary" if os.getenv("RENDER") else "local"


def state_get(name):
    _ensure()
    r = _run("SELECT value FROM cron_state WHERE name=?", (name,), fetch=True)
    return r[0]["value"] if r else None


def state_set(name, value):
    _ensure()
    _run("INSERT INTO cron_state (name, value) VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value=excluded.value",
         (name, str(value)), fetch=False)


def _masks():
    global _MASKS
    if _MASKS is None:
        _MASKS = {key: mask for _, key, _, mask in markets.binary_defs()}
    return _MASKS


def _model_version(code):
    try:
        import model
        return ((model.metrics(code) or {}).get("trained_at") or "")[:16] or None
    except Exception:
        return None


def record_picks(entries):
    """entries: [(item, sport_key, league_code, home_fd, away_fd)]. Records the main pick AND the top extra markets
    the first time a match is seen, only while kickoff is still in the future. Never overwrites anything."""
    _ensure()
    prow, mrow = [], []
    for item, sport_key, code, h_fd, a_fd in entries:
        pk, m = item.get("pick"), item.get("model")
        if not pk or not m or pk["code"] == "SKIP":
            continue
        try:
            kickoff = datetime.fromisoformat(item["commence"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if kickoff <= _now():
            continue  # never record after kickoff: no hindsight
        b, bl, mk, mv, now = item["best"], m["blend"], item.get("markets") or {}, _model_version(code), _iso(_now())
        xg = mk.get("xg") or (None, None)
        prow.append((item["id"], sport_key, code, item["home"], item["away"], h_fd, a_fd, item["commence"],
                     pk["code"], pk["prob"], pk["fair_odds"], pk.get("market_prob"), bl[0], bl[1], bl[2],
                     b[0]["odds"], b[1]["odds"], b[2]["odds"], now, xg[0], xg[1], mv))
        for t in mk.get("top") or []:
            if t["key"] == DUP_KEY.get(pk["code"]) or t["key"] not in _masks():
                continue
            mrow.append((item["id"], t["key"], sport_key, code, item["home"], item["away"], h_fd, a_fd, item["commence"],
                         t["label"], t["prob"], t.get("odds"), now, mv))
    if prow:
        _run(f"INSERT INTO picks ({','.join(PICK_COLS)}) VALUES ({','.join('?' * len(PICK_COLS))}) ON CONFLICT (event_id) DO NOTHING", many=prow)
    if mrow:
        _run(f"INSERT INTO market_picks ({','.join(MPICK_COLS)}) VALUES ({','.join('?' * len(MPICK_COLS))}) ON CONFLICT (event_id, market_key) DO NOTHING", many=mrow)
    return {"picks": len(prow), "markets": len(mrow)}


def _match_result(cache, league, home_fd, away_fd, ko):
    lo, hi = (ko - timedelta(days=1)).strftime("%Y-%m-%d"), (ko + timedelta(days=1)).strftime("%Y-%m-%d")
    key = (league, home_fd, away_fd, lo)
    if key not in cache:
        with db.conn() as c:
            cache[key] = c.execute("SELECT hg, ag, result FROM matches WHERE league=? AND home=? AND away=? AND date BETWEEN ? AND ?",
                                   (league, home_fd, away_fd, lo, hi)).fetchone()
    return cache[key]


def settle():
    """Settle every finished match from the free results files. Returns counts, or None if another settle is running."""
    if not _settle_lock.acquire(blocking=False):
        return None
    done = {"picks": 0, "markets": 0, "void": 0}
    try:
        _ensure()
        cutoff = _iso(_now() - timedelta(hours=3))
        pend = _run("SELECT * FROM picks WHERE status='pending' AND commence < ?", (cutoff,), fetch=True) or []
        mpend = _run("SELECT * FROM market_picks WHERE status='pending' AND commence < ?", (cutoff,), fetch=True) or []
        for code in {p["league"] for p in pend} | {p["league"] for p in mpend}:
            if time.time() - _last_ingest.get(code, 0) > 3600:  # free results refresh, at most hourly per league
                try:
                    pipeline.ingest_league(code, 1)
                except Exception as exc:
                    log.warning("result refresh failed for %s: %s", code, exc)
                _last_ingest[code] = time.time()
        cache, now = {}, _iso(_now())
        for p in pend:
            ko = datetime.fromisoformat(p["commence"].replace("Z", "+00:00"))
            r = _match_result(cache, p["league"], p["home_fd"], p["away_fd"], ko)
            if r:
                status = "won" if r[2] in WIN[p["pick_code"]] else "lost"
                _run("UPDATE picks SET status=?, result=?, score=?, settled_at=? WHERE event_id=?", (status, r[2], f"{r[0]}-{r[1]}", now, p["event_id"]))
                done["picks"] += 1
            elif _now() - ko > timedelta(days=10):  # postponed / never reported
                _run("UPDATE picks SET status='void', settled_at=? WHERE event_id=?", (now, p["event_id"]))
                done["void"] += 1
        for p in mpend:
            ko = datetime.fromisoformat(p["commence"].replace("Z", "+00:00"))
            r = _match_result(cache, p["league"], p["home_fd"], p["away_fd"], ko)
            mask = _masks().get(p["market_key"])
            if r and mask is not None:
                status = "won" if markets.outcome(mask, r[0], r[1]) else "lost"
                _run("UPDATE market_picks SET status=?, score=?, settled_at=? WHERE event_id=? AND market_key=?",
                     (status, f"{r[0]}-{r[1]}", now, p["event_id"], p["market_key"]))
                done["markets"] += 1
            elif not r and _now() - ko > timedelta(days=10):
                _run("UPDATE market_picks SET status='void', settled_at=? WHERE event_id=? AND market_key=?", (now, p["event_id"], p["market_key"]))
                done["void"] += 1
        state_set("last_settle", now)
    except Exception:
        log.exception("settle failed")
    finally:
        _settle_lock.release()
    return done


def settle_async():
    threading.Thread(target=settle, daemon=True).start()


def _league_name(code):
    return LEAGUES.get(CODE_TO_SPORT.get(code, ""), {}).get("name", code)


def summary():
    _ensure()
    picks = _run("SELECT * FROM picks ORDER BY commence DESC LIMIT 3000", fetch=True) or []
    mpicks = _run("SELECT * FROM market_picks ORDER BY commence DESC LIMIT 8000", fetch=True) or []
    by_event = {p["event_id"]: p for p in picks}
    settled_main = [p for p in picks if p["status"] in ("won", "lost")]
    settled_extra = [m for m in mpicks if m["status"] in ("won", "lost")]

    def pred(date, prob, won, league, market, version, kind):
        return {"date": date[:10], "prob": prob, "won": won, "league": league, "market": market, "version": version, "kind": kind}

    main_preds = [pred(p["commence"], p["pick_prob"], p["status"] == "won", _league_name(p["league"]),
                       f"{p['pick_code']} · {MAIN_NAMES[p['pick_code']]}", p.get("model_version"), "main") for p in settled_main]
    extra_preds = [pred(m["commence"], m["prob"], m["status"] == "won", _league_name(m["league"]), m["label"], m.get("model_version"), "extra")
                   for m in settled_extra]
    allp = main_preds + extra_preds

    overall = trackstats.block(allp)
    calib = trackstats.calibration(allp)
    leagues = trackstats.grouped(allp, lambda p: p["league"])
    market_rows = trackstats.grouped(allp, lambda p: p["market"])
    trend = trackstats.weekly(allp)
    versions = trackstats.grouped(allp, lambda p: p["version"] or "before versioning")
    first = min((p["date"] for p in allp), default=None)
    last = max((p["date"] for p in allp), default=None)

    singles = [r for r in settled_main if r["pick_code"] in ("1", "X", "2")]
    roi = None
    if singles:
        key = {"1": "odds_h", "X": "odds_d", "2": "odds_a"}
        profit = sum((r[key[r["pick_code"]]] - 1) if r["status"] == "won" else -1 for r in singles)
        roi = {"bets": len(singles), "roi": round(profit / len(singles), 4)}

    # recent settled predictions with the analysis that was recorded BEFORE the match. Pending ones stay hidden.
    recent = []
    for p in settled_main[:40]:
        recent.append({"kind": "main", "home": p["home"], "away": p["away"], "commence": p["commence"], "label": f"{p['pick_code']} · {MAIN_NAMES[p['pick_code']]}",
                       "prob": p["pick_prob"], "status": p["status"], "score": p["score"], "published": p["created_at"],
                       "probs": [p["p_home"], p["p_draw"], p["p_away"]], "xg": [p.get("xg_h"), p.get("xg_a")]})
    for m in settled_extra[:60]:
        base = by_event.get(m["event_id"]) or {}
        recent.append({"kind": "extra", "home": m["home"], "away": m["away"], "commence": m["commence"], "label": m["label"], "prob": m["prob"],
                       "status": m["status"], "score": m["score"], "published": m["created_at"],
                       "probs": [base.get("p_home"), base.get("p_draw"), base.get("p_away")], "xg": [base.get("xg_h"), base.get("xg_a")]})
    recent = sorted(recent, key=lambda r: r["commence"], reverse=True)[:50]

    def count(rows, status):
        return sum(1 for r in rows if r["status"] == status)

    counts = {"published": len(picks) + len(mpicks), "won": count(picks, "won") + count(mpicks, "won"),
              "lost": count(picks, "lost") + count(mpicks, "lost"), "void": count(picks, "void") + count(mpicks, "void"),
              "pending": count(picks, "pending") + count(mpicks, "pending")}
    return {"overall": overall, "main": trackstats.block(main_preds), "extra": trackstats.block(extra_preds), "counts": counts,
            "calibration": calib, "by_league": leagues, "by_market": market_rows[:20], "trend": trend, "by_version": versions,
            "range": {"from": first, "to": last}, "insights": trackstats.insights(overall, calib, leagues, market_rows, trend, first),
            "singles_roi": roi, "recent": recent, "storage": storage_kind(),
            "updated": state_get("last_cron") or state_get("last_settle"), "pending": counts["pending"]}
