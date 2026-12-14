import os
import json
import time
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

# Modelli di riserva in caso di 503 / 429
GEMINI_FALLBACK_MODELS = [
    GEMINI_MODEL,
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

TMDB_BASE = "https://api.themoviedb.org/3"
IMG_POSTER = "https://image.tmdb.org/t/p/w500"
IMG_BACKDROP = "https://image.tmdb.org/t/p/w1280"

# Mappa Provider Italia (TMDB ID)
IT_PROVIDER_IDS = {
    "Netflix": 8,
    "Amazon Prime Video": 119,
    "Disney+": 337,
    "NOW / Sky": 39,
    "Apple TV+": 350,
    "RaiPlay": 222,
    "Paramount+": 531,
}

# Cache 24h in memoria per "La Chicca di Stasera"
HERO_CACHE = {"ts": 0, "item": None}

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
    db_execute("""
        CREATE TABLE IF NOT EXISTS user_prefs (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    # Migrazioni sicure per colonne V3.0 su DB già esistenti
    migrations = [
        "ALTER TABLE watched ADD COLUMN note TEXT DEFAULT ''",
        "ALTER TABLE watched ADD COLUMN score INTEGER DEFAULT 0",
        "ALTER TABLE watched ADD COLUMN is_match INTEGER DEFAULT 0",
        "ALTER TABLE watched ADD COLUMN genres_text TEXT DEFAULT ''",
        "ALTER TABLE watched ADD COLUMN runtime_min INTEGER DEFAULT 0",
    ]
    for q in migrations:
        try:
            db_execute(q)
        except Exception:
            pass


init_db()


# --- PWA ASSETS (Logo N! Boutique Noir, Manifest, Service Worker) ---
LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs>
    <linearGradient id="beam" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#FF5E36"/>
      <stop offset="100%" stop-color="#D93211"/>
    </linearGradient>
    <radialGradient id="glow" cx="55%" cy="50%" r="55%">
      <stop offset="0%" stop-color="#E84A27" stop-opacity="0.28"/>
      <stop offset="100%" stop-color="#0B0A0A" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="512" height="512" rx="112" fill="#0D0B0B"/>
  <rect width="512" height="512" rx="112" fill="url(#glow)"/>
  <rect x="14" y="14" width="484" height="484" rx="100" fill="none" stroke="#F3EFE6" stroke-opacity="0.24" stroke-width="10"/>
  <polygon points="104,108 168,108 310,398 128,398" fill="url(#beam)"/>
  <path d="M126 392V120H174L266 306V120H310V392H264L170 202V392H126Z" fill="#F3EFE6"/>
  <polygon points="348,144 416,162 406,386 346,386" fill="#E84A27" fill-opacity="0.22"/>
  <polygon points="346,140 398,140 388,296 356,296" fill="url(#beam)"/>
  <circle cx="372" cy="356" r="28" fill="url(#beam)"/>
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
                "src": "/icon.svg?v=3",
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


def get_saved_platforms():
    row = db_execute("SELECT value FROM user_prefs WHERE key = 'platforms'", fetch="one")
    if not row:
        return []
    try:
        return json.loads(row["value"])
    except Exception:
        return []


def is_excluded_for_viewer(watched_row, viewer):
    if not watched_row or watched_row["rating"] not in ("loved", "ok", "disliked"):
        return False
    wb = watched_row.get("watched_by") or "both"
    if viewer == "both":
        return True
    if viewer == "me":
        return wb in ("me", "both")
    if viewer == "her":
        return wb in ("her", "both")
    return True


def enrich_with_watched(item, watched_map):
    key = f"{item['media_type']}_{item['tmdb_id']}"
    if key in watched_map:
        w = watched_map[key]
        item["user_rating"] = w["rating"]
        item["watched_by"] = w.get("watched_by") or "both"
        item["is_match"] = w.get("is_match") or 0
        item["note"] = w.get("note") or ""
        item["score"] = w.get("score") or 0
    return item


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
            enrich_with_watched(formatted, watched_map)
            results.append(formatted)
        except Exception:
            continue
    return results


# --- HELPER GEMINI ANTI-503 / RETRY + FALLBACK ---
def ask_gemini_json(prompt):
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY non configurata nelle variabili d'ambiente.")
    client = genai.Client(api_key=GEMINI_API_KEY)

    tried = []
    last_err = None
    for model_name in dict.fromkeys(GEMINI_FALLBACK_MODELS):
        if not model_name:
            continue
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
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
            except Exception as e:
                last_err = e
                msg = str(e)
                # Se 503 o 429 riprova dopo breve pausa, poi passa al modello di riserva
                if any(code in msg for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded")):
                    time.sleep(1.2)
                    continue
                else:
                    # 404 o modello non disponibile: passa subito al prossimo modello
                    break
        tried.append(model_name)

    raise RuntimeError(f"I server AI sono momentaneamente sovraccarichi. Riprova tra qualche secondo. (Dettaglio: {last_err})")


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


def tmdb_fallback_deck(mood, media_type, watched_map):
    mood_low = mood.lower()
    genre_id = "53"
    if "dramma" in mood_low:
        genre_id = "18"
    elif "commedia" in mood_low or "brillante" in mood_low or "crime" in mood_low:
        genre_id = "80" if "crime" in mood_low else "35"
    elif "sorprend" in mood_low:
        genre_id = ""

    params = {"sort_by": "vote_average.desc", "vote_count.gte": 400, "page": random.randint(1, 3)}
    if genre_id:
        params["with_genres"] = genre_id
    data = tmdb_get(f"/discover/{media_type}", params)
    deck = []
    for raw in data.get("results", []):
        item = format_tmdb_item(raw, forced_type=media_type, ai_reason="Selezionato dal catalogo TMDB per il mood scelto.")
        key = f"{media_type}_{item['tmdb_id']}"
        if not is_excluded_for_viewer(watched_map.get(key), "both") and item["poster"]:
            deck.append(item)
        if len(deck) >= 10:
            break
    return deck


# --- ROTTE WEB & API ---
@app.route("/")
def index():
    return render_template("index.html")


# --- PREFERENZE ABBONAMENTI ---
@app.route("/api/prefs", methods=["GET"])
def api_prefs_get():
    return jsonify({"platforms": get_saved_platforms()})


@app.route("/api/prefs", methods=["POST"])
def api_prefs_save():
    b = request.json or {}
    platforms = b.get("platforms", [])
    db_execute("""
        INSERT INTO user_prefs (key, value) VALUES ('platforms', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
    """, (json.dumps(platforms),))
    return jsonify({"status": "saved", "platforms": platforms})


# --- DASHBOARD SU MISURA (HERO + WATCHLIST + PERCHÉ AVETE ADORATO) ---
@app.route("/api/dashboard")
def api_dashboard():
    try:
        watched_map, rows = get_watched_map()
        loved_rows = [r for r in rows if r["rating"] == "loved"]
        watchlist_rows = [r for r in rows if r["rating"] == "watchlist" or r.get("is_match") == 1][:12]

        # 1. Hero Banner "La Chicca di Stasera" (cache 24h per non consumare Gemini)
        now = time.time()
        hero = HERO_CACHE["item"] if (HERO_CACHE["item"] and now - HERO_CACHE["ts"] < 86400) else None
        if not hero:
            # Prova prima dalla watchlist/match, altrimenti da TMDB top rated non visto
            if watchlist_rows:
                pick = random.choice(watchlist_rows)
                try:
                    d = tmdb_get(f"/{pick['media_type']}/{pick['tmdb_id']}")
                    hero = format_tmdb_item(d, forced_type=pick["media_type"], ai_reason="È già nella tua lista da vedere: stasera è il momento giusto!")
                except Exception:
                    hero = None
            if not hero:
                top = tmdb_get("/trending/movie/week").get("results", [])
                for raw in top:
                    key = f"movie_{raw['id']}"
                    if not is_excluded_for_viewer(watched_map.get(key), "both") and raw.get("backdrop_path"):
                        hero = format_tmdb_item(raw, forced_type="movie", ai_reason="La chicca più chiacchierata della settimana, ancora da scoprire.")
                        break
            if hero:
                HERO_CACHE["item"] = hero
                HERO_CACHE["ts"] = now

        # 2. Righe "Perché avete adorato [Titolo]" via TMDB (veloce e illimitato)
        because_rows = []
        sample_loved = random.sample(loved_rows, min(2, len(loved_rows))) if loved_rows else []
        for lr in sample_loved:
            try:
                recs = tmdb_get(f"/{lr['media_type']}/{lr['tmdb_id']}/recommendations").get("results", [])
                items = []
                for raw in recs:
                    it = format_tmdb_item(raw, forced_type=lr["media_type"])
                    k = f"{it['media_type']}_{it['tmdb_id']}"
                    if not is_excluded_for_viewer(watched_map.get(k), "both") and it["poster"]:
                        enrich_with_watched(it, watched_map)
                        items.append(it)
                    if len(items) >= 10:
                        break
                if items:
                    because_rows.append({"source_title": lr["title"], "items": items})
            except Exception:
                continue

        # 3. Formatta watchlist per Home
        wl_items = []
        for r in watchlist_rows:
            wl_items.append({
                "tmdb_id": r["tmdb_id"],
                "media_type": r["media_type"],
                "title": r["title"],
                "year": r.get("year") or "",
                "poster": r.get("poster_path") or "",
                "user_rating": r["rating"],
                "watched_by": r.get("watched_by") or "both",
                "is_match": r.get("is_match") or 0,
            })

        return jsonify({
            "hero": hero,
            "watchlist": wl_items,
            "because": because_rows,
            "platforms": get_saved_platforms()
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/trending")
def api_trending():
    try:
        mtype = request.args.get("type", "all")
        my_subs = request.args.get("my_subs", "0") == "1"
        watched_map, _ = get_watched_map()

        if my_subs:
            saved = get_saved_platforms()
            p_ids = [str(IT_PROVIDER_IDS[p]) for p in saved if p in IT_PROVIDER_IDS]
            target_type = "tv" if mtype == "tv" else "movie"
            params = {"watch_region": "IT", "sort_by": "popularity.desc"}
            if p_ids:
                params["with_watch_providers"] = "|".join(p_ids)
            data = tmdb_get(f"/discover/{target_type}", params)
            forced = target_type
        else:
            if mtype not in ("all", "movie", "tv"):
                mtype = "all"
            data = tmdb_get(f"/trending/{mtype}/week")
            forced = None if mtype == "all" else mtype

        items = []
        for raw in data.get("results", []):
            if raw.get("media_type") == "person":
                continue
            item = format_tmdb_item(raw, forced_type=forced)
            enrich_with_watched(item, watched_map)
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
            enrich_with_watched(item, watched_map)
            if item["poster"]:
                items.append(item)
        return jsonify({"items": items[:18]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- FILMOGRAFIA ATTORE / REGISTA CLICCABILE ---
@app.route("/api/person/<int:person_id>")
def api_person(person_id):
    try:
        data = tmdb_get(f"/person/{person_id}", {"append_to_response": "combined_credits"})
        watched_map, _ = get_watched_map()
        credits = data.get("combined_credits", {})
        raw_list = credits.get("cast", []) + [c for c in credits.get("crew", []) if c.get("job") == "Director"]
        seen = set()
        items = []
        for raw in sorted(raw_list, key=lambda x: float(x.get("popularity") or 0), reverse=True):
            mtype = raw.get("media_type")
            if mtype not in ("movie", "tv"):
                continue
            key = f"{mtype}_{raw['id']}"
            if key in seen or not raw.get("poster_path"):
                continue
            seen.add(key)
            item = format_tmdb_item(raw, forced_type=mtype)
            enrich_with_watched(item, watched_map)
            items.append(item)
            if len(items) >= 24:
                break
        return jsonify({"name": data.get("name", ""), "items": items})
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
            rt = details.get("runtime") or 0
            item["runtime_min"] = rt
            item["runtime"] = f"{rt} min" if rt else "N/D"
        else:
            seasons = details.get("number_of_seasons") or 0
            ep_rt = (details.get("episode_run_time") or [45])[0]
            item["runtime_min"] = seasons * 8 * ep_rt
            item["runtime"] = f"{seasons} stagion{'e' if seasons == 1 else 'i'}" if seasons else "Serie TV"

        # Cast & Regista cliccabili (con ID)
        cast = details.get("credits", {}).get("cast", [])[:6]
        item["cast"] = [{"id": c["id"], "name": c["name"]} for c in cast]
        crew = details.get("credits", {}).get("crew", [])
        directors = [{"id": c["id"], "name": c["name"]} for c in crew if c.get("job") == "Director"][:2]
        item["directors"] = directors

        videos = details.get("videos", {}).get("results", [])
        trailer = next((v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer"), None)
        if not trailer:
            en_vids = tmdb_get(f"/{media_type}/{tmdb_id}/videos", {"language": "en-US"}).get("results", [])
            trailer = next((v for v in en_vids if v.get("site") == "YouTube" and v.get("type") == "Trailer"), None)
        item["trailer_key"] = trailer["key"] if trailer else None

        it_providers = details.get("watch/providers", {}).get("results", {}).get("IT", {})
        flatrate = it_providers.get("flatrate", [])
        saved_plats = [p.lower() for p in get_saved_platforms()]
        item["providers"] = []
        for p in flatrate:
            pname = p["provider_name"]
            in_my_sub = any(sp.split()[0] in pname.lower() for sp in saved_plats)
            item["providers"].append({
                "name": pname,
                "logo": f"https://image.tmdb.org/t/p/w92{p['logo_path']}" if p.get("logo_path") else "",
                "mine": in_my_sub
            })

        watched_map, _ = get_watched_map()
        enrich_with_watched(item, watched_map)
        return jsonify(item)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- TASTO "STESSO DNA" ---
@app.route("/api/same-dna", methods=["POST"])
def api_same_dna():
    b = request.json or {}
    title = b.get("title", "")
    year = b.get("year", "")
    media_type = b.get("media_type", "movie")
    tmdb_id = b.get("tmdb_id")
    try:
        watched_map, rows = get_watched_map()
        taste_ctx = build_user_taste_context(rows, viewer="both", exclude_titles=[title])
        try:
            prompt = f"""
Consiglia esattamente 4 titoli con lo STESSO DNA (atmosfera, tensione, regia, ritmo) di "{title}" ({year}).
Non consigliare titoli banali né titoli nella lista nera.
{taste_ctx}
Rispondi SOLO con un array JSON valido di oggetti:
- "title": titolo preciso
- "year": anno (intero)
- "media_type": "{media_type}"
- "reason": 1 frase breve sul perché condivide lo stesso DNA.
"""
            ai_recs = ask_gemini_json(prompt)
            items = resolve_ai_recommendations(ai_recs, watched_map, viewer="both", exclude_titles=[title])[:3]
        except Exception:
            # Fallback TMDB se AI occupata
            recs = tmdb_get(f"/{media_type}/{tmdb_id}/recommendations").get("results", [])
            items = []
            for raw in recs:
                it = format_tmdb_item(raw, forced_type=media_type, ai_reason="Titolo affine per atmosfera e stile.")
                k = f"{it['media_type']}_{it['tmdb_id']}"
                if not is_excluded_for_viewer(watched_map.get(k), "both") and it["poster"]:
                    items.append(it)
                if len(items) >= 3:
                    break
        return jsonify({"items": items})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/sommelier", methods=["POST"])
def api_sommelier():
    body = request.json or {}
    media_type = body.get("media_type", "movie")
    mood = body.get("mood", "Sorprendimi")
    duration = body.get("duration", "Qualsiasi")
    platforms = body.get("platforms", [])
    viewer = body.get("viewer", "both")
    exclude_titles = body.get("exclude_titles", [])

    try:
        watched_map, rows = get_watched_map()
        taste_ctx = build_user_taste_context(rows, viewer=viewer, exclude_titles=exclude_titles)
        type_label = "film" if media_type == "movie" else "serie TV"
        plat_str = ", ".join(platforms) if platforms else "Qualsiasi piattaforma in Italia"
        viewer_label = {"both": "In coppia (entrambi)", "me": "Da solo (lui)", "her": "Da sola (lei)"}.get(viewer, "In coppia")

        prompt = f"""
Sei il Sommelier cinematografico d'essai di 'Nichia Cinematic!'.
Consiglia esattamente 7 {type_label} di alta qualità (punta a chicche memorabili e ben scritte).
Parametri della serata:
- Tipo: {type_label}
- Chi guarda: {viewer_label}
- Mood richiesto: {mood}
- Durata/Impegno: {duration}
- Piattaforme preferite in Italia: {plat_str}

{taste_ctx}

Rispondi SOLO con un array JSON valido di oggetti con queste chiavi esatte:
- "title": titolo preciso (per trovarlo su TMDB)
- "year": anno di uscita (numero intero)
- "media_type": "{media_type}"
- "reason": 1-2 frasi brevi, calde e incisive in italiano che spiegano perché è perfetto stasera (senza spoiler).
"""
        ai_recs = ask_gemini_json(prompt)
        items = resolve_ai_recommendations(ai_recs, watched_map, viewer=viewer, exclude_titles=exclude_titles)
        return jsonify({"items": items[:5]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vibe", methods=["POST"])
def api_vibe():
    body = request.json or {}
    vibe_text = (body.get("vibe") or "").strip()
    if not vibe_text:
        return jsonify({"error": "Scrivi almeno un'idea o un'atmosfera!"}), 400
    try:
        watched_map, rows = get_watched_map()
        taste_ctx = build_user_taste_context(rows, viewer="both")

        prompt = f"""
Sei il curatore cinematografico di 'Nichia Cinematic!'.
L'utente cerca film o serie TV con questo preciso vibe/richiesta:
"{vibe_text}"

{taste_ctx}

Suggerisci 8 titoli (film o serie TV) che centrino al 100% questa atmosfera. Non consigliare titoli nella lista nera.
Rispondi SOLO con un array JSON valido di oggetti con queste chiavi esatte:
- "title": titolo preciso
- "year": anno di uscita (intero)
- "media_type": "movie" oppure "tv"
- "reason": 1-2 frasi brevi in italiano sul perché rispecchia esattamente il vibe richiesto.
"""
        ai_recs = ask_gemini_json(prompt)
        items = resolve_ai_recommendations(ai_recs, watched_map, viewer="both")
        return jsonify({"items": items[:6]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- MODALITÀ COPPIA SU 2 TELEFONI + SALVATAGGIO AUTOMATICO MATCH ---
@app.route("/api/couple/create", methods=["POST"])
def api_couple_create():
    body = request.json or {}
    mood = body.get("mood", "Thriller e mistero avvincente")
    media_type = body.get("media_type", "movie")
    try:
        watched_map, rows = get_watched_map()
        taste_ctx = build_user_taste_context(rows, viewer="both")
        type_label = "film" if media_type == "movie" else "serie TV"

        deck = []
        used_fallback = False
        try:
            prompt = f"""
Genera una selezione di 14 {type_label} perfetti per una serata in coppia con mood: "{mood}".
Bilancia grandi titoli coinvolgenti e chicche meno scontate, tutti con ottimo gradimento.
{taste_ctx}

Rispondi SOLO con un array JSON valido di oggetti:
- "title": titolo preciso
- "year": anno (intero)
- "media_type": "{media_type}"
- "reason": una frase flash (max 15 parole) stile pitch da cinema.
"""
            ai_recs = ask_gemini_json(prompt)
            deck = resolve_ai_recommendations(ai_recs, watched_map, viewer="both")[:10]
        except Exception:
            used_fallback = True

        if not deck:
            deck = tmdb_fallback_deck(mood, media_type, watched_map)
            used_fallback = True

        if not deck:
            return jsonify({"error": "Non sono riuscito a creare il mazzo, riprova!"}), 500

        code = str(random.randint(1000, 9999))
        db_execute("""
            INSERT INTO couple_rooms (code, deck_json, p1_likes, p2_likes)
            VALUES (?, ?, '[]', '[]')
            ON CONFLICT(code) DO UPDATE SET
                deck_json = excluded.deck_json,
                p1_likes = '[]',
                p2_likes = '[]'
        """, (code, json.dumps(deck)))

        return jsonify({"code": code, "deck": deck, "fallback": used_fallback})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/couple/room/<code>", methods=["GET"])
def api_couple_room(code):
    code = code.strip()
    row = db_execute("SELECT * FROM couple_rooms WHERE code = ?", (code,), fetch="one")
    if not row:
        return jsonify({"error": "Stanza non trovata. Controlla il codice!"}), 404
    deck = json.loads(row["deck_json"])
    p1 = json.loads(row["p1_likes"] or "[]")
    p2 = json.loads(row["p2_likes"] or "[]")
    match_ids = set(p1) & set(p2)
    matches = [item for item in deck if item["tmdb_id"] in match_ids]
    return jsonify({
        "code": code,
        "deck": deck,
        "p1_count": len(p1),
        "p2_count": len(p2),
        "matches": matches
    })


@app.route("/api/couple/swipe", methods=["POST"])
def api_couple_swipe():
    b = request.json or {}
    code = str(b.get("code", "")).strip()
    player = int(b.get("player", 1))
    tmdb_id = int(b.get("tmdb_id", 0))
    liked = bool(b.get("liked", False))

    row = db_execute("SELECT * FROM couple_rooms WHERE code = ?", (code,), fetch="one")
    if not row:
        return jsonify({"error": "Stanza non trovata"}), 404

    p1 = json.loads(row["p1_likes"] or "[]")
    p2 = json.loads(row["p2_likes"] or "[]")

    if liked and tmdb_id:
        if player == 1 and tmdb_id not in p1:
            p1.append(tmdb_id)
            db_execute("UPDATE couple_rooms SET p1_likes = ? WHERE code = ?", (json.dumps(p1), code))
        elif player == 2 and tmdb_id not in p2:
            p2.append(tmdb_id)
            db_execute("UPDATE couple_rooms SET p2_likes = ? WHERE code = ?", (json.dumps(p2), code))

    deck = json.loads(row["deck_json"])
    match_ids = set(p1) & set(p2)
    matches = [item for item in deck if item["tmdb_id"] in match_ids]

    # Salva automaticamente ogni nuovo Match nella Libreria (Watchlist + flag is_match=1)
    for m in matches:
        if m["tmdb_id"] == tmdb_id:
            db_execute("""
                INSERT INTO watched (tmdb_id, media_type, title, poster_path, year, rating, watched_by, is_match)
                VALUES (?, ?, ?, ?, ?, 'watchlist', 'both', 1)
                ON CONFLICT(tmdb_id, media_type) DO UPDATE SET
                    is_match = 1
            """, (m["tmdb_id"], m["media_type"], m["title"], m.get("poster", ""), str(m.get("year", ""))))

    return jsonify({"matches": matches})


# --- CALIBRAZIONE INFINITA + GENERE ---
@app.route("/api/calibration")
def api_calibration():
    try:
        watched_map, _ = get_watched_map()
        page = int(request.args.get("page", 1))
        genre = request.args.get("genre", "").strip()
        params = {"page": page, "sort_by": "vote_count.desc"}
        if genre:
            params["with_genres"] = genre
        movies = tmdb_get("/discover/movie", params).get("results", [])
        combined = []
        for m in movies:
            item = format_tmdb_item(m, forced_type="movie")
            if f"movie_{item['tmdb_id']}" not in watched_map and item["poster"]:
                combined.append(item)
        return jsonify({"items": combined, "page": page})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- IMPORTAZIONE MASSIVA VIA TESTO ---
@app.route("/api/library/import", methods=["POST"])
def api_library_import():
    b = request.json or {}
    raw_text = (b.get("text") or "").strip()
    rating = b.get("rating", "ok")
    watched_by = b.get("watched_by", "both")
    if not raw_text:
        return jsonify({"error": "Incolla almeno un titolo!"}), 400

    # Spezza per righe o virgole
    lines = []
    for part in raw_text.replace(";", "\n").replace(",", "\n").splitlines():
        t = part.strip(" -•*\t")
        if len(t) >= 2:
            lines.append(t)

    imported = []
    not_found = []
    for title in lines[:40]:
        try:
            data = tmdb_get("/search/multi", {"query": title})
            cands = [c for c in data.get("results", []) if c.get("media_type") in ("movie", "tv")]
            if not cands:
                not_found.append(title)
                continue
            best = cands[0]
            item = format_tmdb_item(best)
            db_execute("""
                INSERT INTO watched (tmdb_id, media_type, title, poster_path, year, rating, watched_by)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tmdb_id, media_type) DO UPDATE SET
                    rating = excluded.rating,
                    watched_by = excluded.watched_by
            """, (item["tmdb_id"], item["media_type"], item["title"], item["poster"], item["year"], rating, watched_by))
            imported.append(item["title"])
        except Exception:
            not_found.append(title)

    return jsonify({"imported": imported, "not_found": not_found})


# --- LIBRERIA, NOTE, VOTO 1-10, STATISTICHE & RESET ---
@app.route("/api/library", methods=["GET"])
def api_library_get():
    _, rows = get_watched_map()
    return jsonify({"items": rows})


@app.route("/api/library", methods=["POST"])
def api_library_save():
    b = request.json or {}
    tmdb_id = b.get("tmdb_id")
    media_type = b.get("media_type")
    title = b.get("title")
    poster = b.get("poster", "")
    year = str(b.get("year", ""))
    rating = b.get("rating")
    watched_by = b.get("watched_by", "both")
    note = (b.get("note") or "").strip()
    score = int(b.get("score") or 0)
    genres_text = b.get("genres_text", "")
    runtime_min = int(b.get("runtime_min") or 0)

    if not tmdb_id or not media_type:
        return jsonify({"error": "Dati mancanti"}), 400

    if rating == "remove":
        db_execute("DELETE FROM watched WHERE tmdb_id = ? AND media_type = ?", (tmdb_id, media_type))
        return jsonify({"status": "removed"})

    db_execute("""
        INSERT INTO watched (tmdb_id, media_type, title, poster_path, year, rating, watched_by, note, score, genres_text, runtime_min)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tmdb_id, media_type) DO UPDATE SET
            rating = excluded.rating,
            watched_by = excluded.watched_by,
            title = excluded.title,
            poster_path = excluded.poster_path,
            note = excluded.note,
            score = excluded.score,
            genres_text = CASE WHEN excluded.genres_text != '' THEN excluded.genres_text ELSE watched.genres_text END,
            runtime_min = CASE WHEN excluded.runtime_min > 0 THEN excluded.runtime_min ELSE watched.runtime_min END
    """, (tmdb_id, media_type, title, poster, year, rating, watched_by, note, score, genres_text, runtime_min))
    return jsonify({"status": "saved", "rating": rating, "watched_by": watched_by})


@app.route("/api/library/reset", methods=["POST"])
def api_library_reset():
    db_execute("DELETE FROM watched")
    return jsonify({"status": "reset"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
