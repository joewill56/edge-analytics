"""Search-engine-facing pages: plain server-rendered HTML that Google can read without running JavaScript.

Public pages never spend Odds API credits (they only read what is already cached) and never reveal the premium
predictions: they show team ratings, results, bookmaker-implied probabilities and the public track record.
"""
import json
import re
from datetime import datetime, timezone

import numpy as np
from flask import Blueprint, Response, abort, render_template, request

import db
import model
import odds_client
import track
from config import BING_SITE_VERIFICATION, CONTACT_EMAIL, CONTACT_URL, GOOGLE_SITE_VERIFICATION, LEAGUES, PUBLIC_URL
from features import implied_probs

bp = Blueprint("seo", __name__)
SITE = "Edge Analytics"
UPDATED = "1 December 2026"
HOME_TITLE = "Edge Analytics: Football Predictions, Probabilities & a Public Track Record"
HOME_DESC = ("Football match probabilities, over/under and both-teams-to-score estimates, bookmaker odds comparison and a public "
             "track record for the Premier League, La Liga, Bundesliga, Serie A, Ligue 1 and more.")


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


SLUGS = {slugify(v["name"]): k for k, v in LEAGUES.items()}
LEAGUE_LINKS = [(slugify(v["name"]), v["name"]) for v in LEAGUES.values()]

FAQ = [
    ("What is Edge Analytics?",
     "Edge Analytics is a football analytics site. It turns team strength ratings, recent form and goal models into match probabilities, "
     "and compares them with bookmaker odds. It is statistical analysis for information and entertainment, not a promise of winnings."),
    ("How accurate are the predictions?",
     "Every prediction is saved before kickoff and never edited. The Track record page shows all results, including the losses, with sample sizes. "
     "No prediction is guaranteed, and a high probability still loses regularly."),
    ("Is Edge Analytics free?",
     "Free visitors can open a limited number of matches each day. Premium plans of 2 weeks or 1 month unlock every match with no ads, "
     "and the monthly plan adds the complete analysis."),
    ("Which leagues are covered?",
     "Premier League, La Liga, Bundesliga, Serie A, Ligue 1, the England Championship, Scottish Premiership, Eredivisie, Primeira Liga and other European leagues."),
]


def origin():
    if PUBLIC_URL:
        return PUBLIC_URL
    proto = request.headers.get("X-Forwarded-Proto", "https" if request.is_secure else "http")
    return f"{proto}://{request.host}"


def _ld(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def base_ld(o):
    return [
        {"@context": "https://schema.org", "@type": "Organization", "name": SITE, "url": o, "logo": o + "/static/icon-512.png"},
        {"@context": "https://schema.org", "@type": "WebSite", "name": SITE, "url": o},
    ]


def breadcrumb(o, items):
    return {"@context": "https://schema.org", "@type": "BreadcrumbList",
            "itemListElement": [{"@type": "ListItem", "position": i + 1, "name": n, "item": o + p} for i, (n, p) in enumerate(items)]}


def ctx(path, title, description, jsonld=None, **kw):
    o = origin()
    return {"site": SITE, "origin": o, "canonical": o + path, "title": title, "description": description,
            "og_image": o + "/static/og-image.png", "gsv": GOOGLE_SITE_VERIFICATION, "bsv": BING_SITE_VERIFICATION,
            "jsonld": [_ld(x) for x in (jsonld or [])], "league_links": LEAGUE_LINKS,
            "contact_email": CONTACT_EMAIL, "contact_url": CONTACT_URL, "updated": UPDATED, **kw}


def home_context():
    o = origin()
    faq_ld = {"@context": "https://schema.org", "@type": "FAQPage",
              "mainEntity": [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in FAQ]}
    return {"seo": ctx("/", HOME_TITLE, HOME_DESC, base_ld(o) + [faq_ld], faq=FAQ)}


# ---------------- crawler files ----------------
@bp.get("/robots.txt")
def robots():
    body = ("User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /admin\nDisallow: /pay/\nDisallow: /ad-frame\n"
            f"\nSitemap: {origin()}/sitemap.xml\n")
    return Response(body, mimetype="text/plain")


INFO_PATHS = ["/about", "/responsible-gambling", "/privacy", "/terms", "/contact"]


@bp.get("/sitemap.xml")
def sitemap():
    o, today = origin(), datetime.now(timezone.utc).strftime("%Y-%m-%d")
    live = ["/", "/leagues", "/track-record"] + [f"/leagues/{s}" for s in SLUGS]
    rows = [f"<url><loc>{o}{p}</loc><lastmod>{today}</lastmod></url>" for p in live] + [f"<url><loc>{o}{p}</loc></url>" for p in INFO_PATHS]
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(rows) + "\n</urlset>\n"
    return Response(xml, mimetype="application/xml")


# ---------------- league pages ----------------
@bp.get("/leagues")
def leagues_index():
    o = origin()
    return render_template("leagues.html", **ctx(
        "/leagues", "Football League Team Ratings, Fixtures & Results | Edge Analytics",
        "Team strength ratings, upcoming fixtures with bookmaker-implied probabilities and recent results for every league Edge Analytics covers.",
        base_ld(o) + [breadcrumb(o, [("Home", "/"), ("Leagues", "/leagues")])]))


@bp.get("/leagues/<slug>")
def league_page(slug):
    sport = SLUGS.get(slug)
    if not sport:
        abort(404)
    name, code, o = LEAGUES[sport]["name"], LEAGUES[sport]["code"], origin()
    now, fixtures = datetime.now(timezone.utc), []
    for e in sorted(odds_client.cached_events(sport, max_age=172800) or [], key=lambda e: e["commence"]):  # cache only: no credits
        ko = datetime.fromisoformat(e["commence"].replace("Z", "+00:00"))
        if ko < now or not e.get("books"):
            continue
        market = np.mean([implied_probs(*b["odds"]) for b in e["books"]], axis=0)
        fixtures.append({"home": e["home"], "away": e["away"], "when": ko.strftime("%a %d %b, %H:%M UTC"), "iso": e["commence"],
                         "p": [round(float(x) * 100) for x in market], "books": len(e["books"])})
    try:
        ratings = model.ratings(code, 20) if model.is_trained(code) else []
    except Exception:
        ratings = []
    with db.conn() as c:
        results = c.execute("SELECT date, home, away, hg, ag FROM matches WHERE league=? ORDER BY date DESC LIMIT 10", (code,)).fetchall()
    title = f"{name} Predictions, Team Ratings, Fixtures & Results | Edge Analytics"
    desc = (f"{name} team strength ratings, upcoming fixtures with bookmaker-implied probabilities and recent results. "
            "Open the live app for model probabilities, goals markets and the public track record.")
    return render_template("league.html", **ctx(
        f"/leagues/{slug}", title, desc, base_ld(o) + [breadcrumb(o, [("Home", "/"), ("Leagues", "/leagues"), (name, f"/leagues/{slug}")])],
        name=name, slug=slug, sport=sport, fixtures=fixtures, ratings=ratings, results=results))


# ---------------- public track record ----------------
@bp.get("/track-record")
def track_page():
    o = origin()
    try:
        s = track.summary()
    except Exception:
        s = None
    return render_template("trackpage.html", **ctx(
        "/track-record", "Football Prediction Track Record: Every Result Published | Edge Analytics",
        "Every Edge Analytics prediction is saved before kickoff and settled from real results. See the hit rate, calibration, Brier score and breakdown by league and market, losses included.",
        base_ld(o) + [breadcrumb(o, [("Home", "/"), ("Track record", "/track-record")])], s=s))


# ---------------- information pages ----------------
INFO = {
    "/about": ("About Edge Analytics and How the Predictions Work", "How Edge Analytics builds football probabilities from team ratings, form and goal models, and why every result is published.",
        "About Edge Analytics and how it works", """
<p>Edge Analytics estimates the chances of football results. It is statistical analysis, not a tipster's opinion and not a promise of winnings.</p>
<h2>How a prediction is made</h2>
<ul><li><b>Team ratings.</b> Every team has an Elo-style strength rating that moves after each result.</li>
<li><b>Recent form.</b> Points, goals scored and goals conceded in the last five matches.</li>
<li><b>Goal models.</b> Two goal models estimate how many goals each team scores. From them we calculate the probability of each exact score, and from those the chances of results, over/under goals, both teams to score and handicaps, so every market agrees with every other.</li>
<li><b>Bookmaker odds.</b> We remove the bookmakers' margin to see the probabilities they imply, and blend them with our own estimate.</li></ul>
<h2>Honesty about accuracy</h2>
<p>Each prediction is saved before kickoff and never edited. The <a href="/track-record">track record</a> shows every settled prediction, including losses, with sample sizes, calibration and Brier score. Small samples can mislead, and the page says so.</p>
<h2>What we do not know</h2>
<p>The models do not know about injuries, suspensions, line-ups or motivation. Treat every number as an estimate.</p>"""),
    "/responsible-gambling": ("Responsible Gambling | Edge Analytics", "Edge Analytics is for people aged 18 and over. Predictions are estimates, never guarantees. How to stay in control.",
        "Responsible gambling", """
<p>Edge Analytics is for people aged 18 and over. It provides statistical estimates for information and entertainment. <b>Nothing here guarantees a result or a profit.</b></p>
<ul><li>Only stake money you can afford to lose, and never money needed for rent, food, fees or debts.</li>
<li>Do not chase losses. A high probability still loses often: a 75% chance fails one time in four.</li>
<li>Set a budget and a time limit before you start, and stick to them.</li>
<li>Take breaks. If betting stops being fun, stop.</li></ul>
<p>If gambling is causing problems for you or someone you know, talk to someone you trust and contact a local support service. International organisations include GamCare, BeGambleAware and Gamblers Anonymous.</p>
<p>Betting may be restricted or illegal where you live. You are responsible for following the laws of your country.</p>"""),
    "/privacy": ("Privacy Policy | Edge Analytics", "What Edge Analytics stores about you, why, and how to ask us to delete it.", "Privacy policy", """
<p>Last updated: {updated}.</p>
<h2>What we collect</h2>
<ul><li><b>On your device:</b> your language, currency, the matches you unlocked today and, if you subscribe, your premium code.</li>
<li><b>If you subscribe:</b> your email address and the payment reference. Payments are processed by Flutterwave. We never see or store your card details.</li>
<li><b>Technical data:</b> basic server logs such as IP address and browser type, used to run and protect the site.</li></ul>
<h2>Advertising</h2>
<p>Free visitors see ads from third-party ad networks, which may use cookies or similar technology to show and measure ads. Premium users see no ads.</p>
<h2>How we use it</h2>
<p>To run the site, deliver your premium access, send your code and receipts, prevent abuse and improve the service. We do not sell your personal data.</p>
<h2>Your choices</h2>
<p>To see or delete the data we hold about you, <a href="/contact">contact us</a> with the email you used. You can clear your browser storage at any time.</p>"""),
    "/terms": ("Terms of Use | Edge Analytics", "The rules for using Edge Analytics, premium access and refunds.", "Terms of use", """
<p>Last updated: {updated}. By using Edge Analytics you agree to these terms.</p>
<ul><li><b>Age and law.</b> You must be 18 or older and responsible for obeying the laws where you live.</li>
<li><b>Information only.</b> Predictions are statistical estimates for information and entertainment. They are not advice and not guarantees. We are not responsible for losses from decisions you make.</li>
<li><b>Premium plans.</b> A plan gives access for its stated period (2 weeks or 1 month) and does not renew automatically. Buying again extends your access.</li>
<li><b>Your code.</b> A premium code is personal. Sharing it may lead to it being replaced or cancelled.</li>
<li><b>Payment problems.</b> If you were charged but did not receive access, <a href="/contact">contact us</a> with your payment reference and we will fix it or refund you.</li>
<li><b>Acceptable use.</b> No scraping, reselling, or attempts to bypass the free limits or the premium access.</li>
<li><b>Changes.</b> We may change or stop features, prices or these terms. Continued use means you accept the changes.</li></ul>"""),
    "/contact": ("Contact Edge Analytics", "Contact Edge Analytics about payments, premium codes, privacy requests or feedback.", "Contact us", """
<p>Questions about payments, a premium code that did not arrive, your data, or feedback? Reach us here and include the email you used and your payment reference if you have one.</p>
{contact}"""),
}


def _info_view(path):
    title, desc, h1, body = INFO[path]
    o = origin()
    if path == "/contact":
        bits = []
        if CONTACT_EMAIL:
            bits.append(f'<p>Email: <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a></p>')
        if CONTACT_URL:
            bits.append(f'<p>Chat: <a href="{CONTACT_URL}" rel="noopener">{CONTACT_URL}</a></p>')
        body = body.replace("{contact}", "".join(bits) or "<p>Use the contact link on the main site.</p>")
    body = body.replace("{updated}", UPDATED)
    return render_template("info.html", **ctx(path, title, desc, base_ld(o) + [breadcrumb(o, [("Home", "/"), (h1, path)])], h1=h1, body=body))


for _p in INFO:
    bp.add_url_rule(_p, endpoint="info" + _p.replace("/", "_"), view_func=(lambda p=_p: _info_view(p)))
