import os
import json
import random
import sqlite3
import requests
from flask import Flask, render_template, request, jsonify, Response
from google import genai
from google.genai import types

app = Flask(__name__)

# Configurazione API da Variabili d'Ambiente (Railway / Render)
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

TMDB_BASE = "https://api.themoviedb.org/3"
IMG_POSTER = "https://image.tmdb.org/t/p/w500"
IMG_BACKDROP = "https://image.tmdb.org/t/p/w1280"

# --- GESTIONE DATABASE (PostgreSQL su Cloud / SQLite in locale) ---
USE_POSTGRES = DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")
if USE_POSTGRES:
    import psycopg2
    from psycopg2.extras import RealDictCursor


def get_db():
    if USE_POSTGRES:
        url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
        return psycopg2.connect(url)
    conn = sqlite3.connect("nichia.db")
    conn.row_factory = sqlite3.Row
    return conn


def db_execute(query, params=(), fetch=None):
    conn = get_db()
    try:
        if USE_POSTGRES:
            query = query.replace("?", "%s")
            cur = conn.cursor(cursor_factory=RealDictCursor)
        else:
            cur = conn.cursor()
        cur.execute(query, params)
        result = None
        if fetch == "all":
            result = [dict(r) for r in cur.fetchall()]
        elif fetch == "one":
            row = cur.fetchone()
            result = dict(row) if row else None
        conn.commit()
        cur.close()
        return result
    finally:
        conn.close()


def init_db():
    db_execute("""
        CREATE TABLE IF NOT EXISTS watched (
            tmdb_id INTEGER NOT NULL,
            media_type TEXT NOT NULL,
            title TEXT NOT NULL,
            poster_path TEXT,
            year TEXT,
            rating TEXT NOT NULL,
            watched_by TEXT DEFAULT 'both',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tmdb_id, media_type)
        )
    """)
    db_execute("""
        CREATE TABLE IF NOT EXISTS couple_rooms (
            code TEXT PRIMARY KEY,
            deck_json TEXT NOT NULL,
            p1_likes TEXT DEFAULT '[]',
            p2_likes TEXT DEFAULT '[]',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)


init_db()


# --- PWA ASSETS (Logo Proposta 1, Manifest, Service Worker) ---
LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" rx="112" fill="#0B0A0A"/>
  <rect x="24" y="24" width="464" height="464" rx="92" fill="none" stroke="#E84A27" stroke-width="14" stroke-opacity="0.35"/>
  <circle cx="256" cy="256" r="168" fill="none" stroke="#E84A27" stroke-width="18"/>
  <circle cx="256" cy="256" r="136" fill="none" stroke="#F3EFE6" stroke-width="4" stroke-opacity="0.22" stroke-dasharray="14 10"/>
  <path d="M188 336V176L324 336V176" fill="none" stroke="#F3EFE6" stroke-width="34" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="372" cy="140" r="22" fill="#E84A27"/>
</svg>"""


@app.route("/icon.svg")
def pwa_icon():
    return Response(LOGO_SVG, mimetype="image/svg+xml")


@app.route("/manifest.json")
def pwa_manifest():
    manifest = {
        "name": "Nichia Cinematic!",
        "short_name": "Nichia!",
        "description": "Il tuo Sommelier cinematografico Boutique Noir",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0B0A0A",
        "theme_color": "#0B0A0A",
        "orientation": "portrait",
        "icons": [
            {
                "src": "/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable"
            }
        ]
    }
    return jsonify(manifest)


@app.route("/sw.js")
def pwa_sw():
    sw_code = """
    self.addEventListener('install', (e) => { self.skipWaiting(); });
    self.addEventListener('activate', (e) => { e.waitUntil(clients.claim()); });
    self.addEventListener('fetch', (e) => { e.respondWith(fetch(e.request)); });
    """
    return Response(sw_code, mimetype="application/javascript")


# --- HELPER TMDB ---
def tmdb_get(endpoint, params=None):
    if not TMDB_API_KEY:
        raise ValueError("TMDB_API_KEY non configurata nelle variabili d'ambiente.")
    p = {"api_key": TMDB_API_KEY, "language": "it-IT"}
    if params:
        p.update(params)
    r = requests.get(f"{TMDB_BASE}{endpoint}", params=p, timeout=10)
    r.raise_for_status()
    return r.json()


def format_tmdb_item(item, forced_type=None, ai_reason=None):
    mtype = forced_type or item.get("media_type") or ("tv" if "first_air_date" in item else "movie")
    title = item.get("title") or item.get("name") or "Senza titolo"
    date = item.get("release_date") or item.get("first_air_date") or ""
    year = date[:4] if date else ""
    poster = f"{IMG_POSTER}{item['poster_path']}" if item.get("poster_path") else ""
    backdrop = f"{IMG_BACKDROP}{item['backdrop_path']}" if item.get("backdrop_path") else ""
    return {
        "tmdb_id": item["id"],
        "media_type": mtype,
        "title": title,
        "year": year,
        "overview": item.get("overview") or "Nessuna trama disponibile in italiano.",
        "vote": round(float(item.get("vote_average") or 0), 1),
        "poster": poster,
        "backdrop": backdrop,
        "ai_reason": ai_reason or ""
    }


def get_watched_map():
    rows = db_execute("SELECT * FROM watched ORDER BY created_at DESC", fetch="all")
    return {f"{r['media_type']}_{r['tmdb_id']}": r for r in rows}, rows


def is_excluded_for_viewer(watched_row, viewer):
    if not watched_row or watched_row["rating"] not in ("loved", "ok", "disliked"):
        return False
    wb = watched_row.get("watched_by") or "both"
    if viewer == "both":
        # Se guardiamo insieme, escludi tutto ciò che ha visto uno dei due o entrambi
        return True
    if viewer == "me":
        return wb in ("me", "both")
    if viewer == "her":
        return wb in ("her", "both")
    return True


def resolve_ai_recommendations(ai_list, watched_map, viewer="both", exclude_titles=None):
    results = []
    seen_keys = set()
    excl_lower = {t.lower().strip() for t in (exclude_titles or [])}

    for rec in ai_list:
        title = rec.get("title", "").strip()
        mtype = rec.get("media_type", "movie")
        if mtype not in ("movie", "tv"):
            mtype = "movie"
        year = str(rec.get("year", "")).strip()
        reason = rec.get("reason", "")
        if not title or title.lower() in excl_lower:
            continue
        try:
            search_params = {"query": title}
            if year.isdigit():
                search_params["year" if mtype == "movie" else "first_air_date_year"] = year
            data = tmdb_get(f"/search/{mtype}", search_params)
            candidates = data.get("results") or []
            if not candidates and year:
                data = tmdb_get(f"/search/{mtype}", {"query": title})
                candidates = data.get("results") or []
            if not candidates:
                continue
            best = candidates[0]
            key = f"{mtype}_{best['id']}"
            if key in seen_keys:
                continue
            w = watched_map.get(key)
            if is_excluded_for_viewer(w, viewer):
                continue
            formatted = format_tmdb_item(best, forced_type=mtype, ai_reason=reason)
            if formatted["title"].lower() in excl_lower or not formatted["poster"]:
                continue
            seen_keys.add(key)
            formatted["user_rating"] = w["rating"] if w else None
            formatted["watched_by"] = w["watched_by"] if w else "both"
            results.append(formatted)
        except Exception:
            continue
    return results


# --- HELPER GEMINI ---
def ask_gemini_json(prompt):
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY non configurata nelle variabili d'ambiente.")
    client = genai.Client(api_key=GEMINI_API_KEY)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.85
        )
    )
    raw = (response.text or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1]
        if raw.endswith("```"):
            raw = raw[:-3]
    return json.loads(raw.strip())


def build_user_taste_context(rows, viewer="both", exclude_titles=None):
    relevant = [r for r in rows if is_excluded_for_viewer(r, viewer)]
    loved = [f"{r['title']} ({r['year']})" for r in relevant if r["rating"] == "loved"][:40]
    ok = [f"{r['title']} ({r['year']})" for r in relevant if r["rating"] == "ok"][:40]
    disliked = [f"{r['title']} ({r['year']})" for r in relevant if r["rating"] == "disliked"][:30]
    all_seen = loved + ok + disliked + list(exclude_titles or [])
    return (
        f"FILM/SERIE ADORATI: {', '.join(loved) if loved else 'Nessuno ancora'}.\n"
        f"FILM/SERIE NON PIACIUTI: {', '.join(disliked) if disliked else 'Nessuno ancora'}.\n"
        f"LISTA NERA (GIÀ VISTI O APPENA SCARTATI - NON CONSIGLIARLI MAI): {', '.join(all_seen) if all_seen else 'Nessuno ancora'}."
    )


# --- ROTTE WEB & API ---
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/trending")
def api_trending():
    try:
        mtype = request.args.get("type", "all")
        if mtype not in ("all", "movie", "tv"):
            mtype = "all"
        data = tmdb_get(f"/trending/{mtype}/week")
        watched_map, _ = get_watched_map()
        items = []
        for raw in data.get("results", []):
            if raw.get("media_type") == "person":
                continue
            item = format_tmdb_item(raw, forced_type=None if mtype == "all" else mtype)
            key = f"{item['media_type']}_{item['tmdb_id']}"
            if key in watched_map:
                item["user_rating"] = watched_map[key]["rating"]
                item["watched_by"] = watched_map[key]["watched_by"]
            if item["poster"]:
                items.append(item)
        return jsonify({"items": items[:18]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"items": []})
    try:
        data = tmdb_get("/search/multi", {"query": q})
        watched_map, _ = get_watched_map()
        items = []
        for raw in data.get("results", []):
            if raw.get("media_type") not in ("movie", "tv"):
                continue
            item = format_tmdb_item(raw)
            key = f"{item['media_type']}_{item['tmdb_id']}"
            if key in watched_map:
                item["user_rating"] = watched_map[key]["rating"]
                item["watched_by"] = watched_map[key]["watched_by"]
            if item["poster"]:
                items.append(item)
        return jsonify({"items": items[:18]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/details/<media_type>/<int:tmdb_id>")
def api_details(media_type, tmdb_id):
    if media_type not in ("movie", "tv"):
        return jsonify({"error": "Tipo non valido"}), 400
    try:
        details = tmdb_get(f"/{media_type}/{tmdb_id}", {"append_to_response": "videos,watch/providers,credits"})
        item = format_tmdb_item(details, forced_type=media_type)
        item["genres"] = [g["name"] for g in details.get("genres", [])]
        if media_type == "movie":
            item["runtime"] = f"{details.get('runtime')} min" if details.get("runtime") else "N/D"
        else:
            seasons = details.get("number_of_seasons")
            item["runtime"] = f"{seasons} stagion{'e' if seasons == 1 else 'i'}" if seasons else "Serie TV"

        cast = details.get("credits", {}).get("cast",
