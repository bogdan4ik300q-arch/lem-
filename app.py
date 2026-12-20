import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import Flask, g, jsonify, render_template, request

app = Flask(__name__)
DB = os.environ.get("DATABASE_PATH", "leads.db")
OVERPASS_URL = os.environ.get("OVERPASS_URL", "https://overpass.private.coffee/api/interpreter")
FILTERS = {
    "all": '["name"]',
    "restaurants": '["amenity"~"restaurant|cafe|fast_food"]',
    "shops": '["shop"]',
    "beauty": '["shop"~"hairdresser|beauty"]',
    "education": '["amenity"~"language_school|music_school|driving_school"]',
    "services": '["office"]',
    "hotels": '["tourism"~"hotel|guest_house|hostel"]',
}
STATUSES = ["Новый", "Проверить", "Связался", "Ответили", "Не подходит"]


def connect_db():
    if DB != ":memory:":
        Path(DB).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(DB, timeout=15)


def db():
    if "db" not in g:
        g.db = connect_db()
        g.db.row_factory = sqlite3.Row
        g.db.execute(
            """CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                osm_type TEXT NOT NULL, osm_id TEXT NOT NULL, name TEXT NOT NULL,
                category TEXT, city TEXT, website TEXT, email TEXT, phone TEXT,
                address TEXT, score INTEGER, reason TEXT,
                status TEXT DEFAULT 'Новый', message TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(osm_type, osm_id)
            )"""
        )
        g.db.commit()
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def clean_url(value):
    value = (value or "").strip()
    if not value:
        return ""
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
        return ""
    return value


def make_draft(name, category, website):
    site_line = (
        f"Увидел ссылку на ваш сайт: {website}. "
        if website
        else "В карточке OpenStreetMap ссылка на сайт не указана. "
    )
    return (
        f"Здравствуйте! Обратил внимание на компанию «{name}». {site_line}"
        f"Я занимаюсь разработкой сайтов, Telegram-ботов и автоматизацией. "
        f"Могу предложить несколько идей для вашей сферы ({category or 'бизнес'}). "
        "Если это актуально, удобно ли обсудить? Если предложение неинтересно, больше писать не буду."
    )


def score_listing(tags):
    score = 20
    reasons = []
    if not (tags.get("website") or tags.get("contact:website")):
        score += 35
        reasons.append("В карточке карты не указан сайт")
    else:
        reasons.append("Указан сайт — стоит изучить вручную")
    if not (tags.get("email") or tags.get("contact:email")):
        score += 10
        reasons.append("Публичный email не указан в карточке")
    if not (tags.get("phone") or tags.get("contact:phone")):
        score += 5
        reasons.append("Телефон не указан в карточке")
    return min(score, 75), "; ".join(reasons)


@app.get("/")
def home():
    return render_template("index.html")


@app.post("/api/search")
def search():
    data = request.get_json(silent=True) or {}
    city = str(data.get("city") or "").strip()
    category = str(data.get("category") or "all")
    if len(city) < 2 or len(city) > 80:
        return jsonify(error="Укажи корректное название города (от 2 до 80 символов)."), 400

    selector = FILTERS.get(category, FILTERS["all"])
    # Match both the local OSM name and its English name where available.
    city_aliases = {
        "voronezh": ["Voronezh", "Воронеж"],
        "воронеж": ["Воронеж", "Voronezh"],
    }
    names = city_aliases.get(city.casefold(), [city])
    city_patterns = "|".join(re.escape(name) for name in names)
    city_patterns = city_patterns.replace('"', r'\"')
    query = (
        '[out:json][timeout:25]; '
        f'(area["name"~"^({city_patterns})$",i]["boundary"="administrative"];'
        f'area["name:en"~"^({city_patterns})$",i]["boundary"="administrative"];'
        ')->.a; '
        f'(node{selector}(area.a);way{selector}(area.a);relation{selector}(area.a);); '
        "out center tags 80;"
    )
    # Try the configured endpoint first, then public global fallbacks.
    endpoints = list(dict.fromkeys([
        OVERPASS_URL,
        "https://overpass.private.coffee/api/interpreter",
        "https://maps.vk.com/osm/tools/overpass/api/interpreter",
    ]))
    elements = None
    last_error = "неизвестная ошибка"
    for endpoint in endpoints:
        try:
            response = requests.post(
                endpoint,
                data={"data": query},
                headers={"User-Agent": "LeadHunter/1.2 (public business research tool)"},
                timeout=(12, 60),
            )
            response.raise_for_status()
            payload = response.json()
            elements = payload.get("elements", [])
            break
        except (requests.RequestException, ValueError) as exc:
            last_error = f"{endpoint}: {type(exc).__name__}"
            continue

    if elements is None:
        app.logger.warning("All Overpass endpoints failed: %s", last_error)
        return jsonify(
            error="Сервисы OpenStreetMap сейчас не ответили. Подожди немного и попробуй снова."
        ), 502

    connection = db()
    saved = 0
    for element in elements:
        tags = element.get("tags", {})
        name = (tags.get("name") or "").strip()
        if not name or element.get("type") not in ("node", "way", "relation"):
            continue
        website = clean_url(tags.get("website") or tags.get("contact:website"))
        email = (tags.get("email") or tags.get("contact:email") or "").strip()
        phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        address = ", ".join(filter(None, [
            tags.get("addr:street"), tags.get("addr:housenumber"),
            tags.get("addr:city") or city,
        ]))
        business_category = (
            tags.get("amenity") or tags.get("shop") or tags.get("office")
            or tags.get("tourism") or category
        )
        score, reason = score_listing(tags)
        connection.execute(
            """INSERT INTO leads (
                osm_type, osm_id, name, category, city, website, email, phone,
                address, score, reason, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(osm_type, osm_id) DO UPDATE SET
                name=excluded.name, category=excluded.category, city=excluded.city,
                website=excluded.website, email=excluded.email, phone=excluded.phone,
                address=excluded.address, score=excluded.score, reason=excluded.reason,
                message=excluded.message""",
            (element["type"], str(element["id"]), name, str(business_category), city,
             website, email, phone, address, score, reason,
             make_draft(name, str(business_category), website)),
        )
        saved += 1
    connection.commit()
    rows = connection.execute(
        "SELECT * FROM leads WHERE city=? ORDER BY score DESC, name LIMIT 100", (city,)
    ).fetchall()
    return jsonify(
        found=saved,
        leads=[dict(row) for row in rows],
        note="Компании из OpenStreetMap. Приоритет — подсказка для ручной проверки, а не подтверждение интереса к покупке.",
    )


@app.get("/api/leads")
def all_leads():
    rows = db().execute(
        "SELECT * FROM leads ORDER BY created_at DESC, id DESC LIMIT 300"
    ).fetchall()
    return jsonify(leads=[dict(row) for row in rows])


@app.patch("/api/leads/<int:lead_id>")
def update_lead(lead_id):
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in STATUSES:
        return jsonify(error="Недопустимый статус"), 400
    connection = db()
    cursor = connection.execute("UPDATE leads SET status=? WHERE id=?", (status, lead_id))
    connection.commit()
    if not cursor.rowcount:
        return jsonify(error="Запись не найдена"), 404
    return jsonify(ok=True)


@app.get("/health")
def health():
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
