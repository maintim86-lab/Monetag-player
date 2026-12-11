import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

from flask import Flask, jsonify, request, send_from_directory
from PIL import Image, UnidentifiedImageError

DB_PATH = os.environ.get("DB_PATH", "videos.db")
MEDIA_DIR = os.path.abspath(os.environ.get("MEDIA_DIR", "media"))
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "").rstrip("/")
BOT_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
try:
    SUPER_ADMIN_ID = int(os.environ.get("SUPER_ADMIN_ID", "0"))
except ValueError:
    SUPER_ADMIN_ID = 0
CORS_ORIGINS = {
    item.strip().rstrip("/") for item in os.environ.get("CORS_ORIGINS", "*").split(",") if item.strip()
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_SIDE = 1600
SESSION_SECONDS = 8 * 60 * 60
app = Flask(__name__)
os.makedirs(MEDIA_DIR, exist_ok=True)


def connect_db():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    return db


def ensure_schema():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with connect_db() as db:
        db.execute("CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS videos (
            command TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'General', views INTEGER NOT NULL DEFAULT 0)""")
        cols = {row[1] for row in db.execute("PRAGMA table_info(videos)")}
        if "category" not in cols:
            db.execute("ALTER TABLE videos ADD COLUMN category TEXT NOT NULL DEFAULT 'General'")
        if "photo_path" not in cols:
            db.execute("ALTER TABLE videos ADD COLUMN photo_path TEXT")
        for name in ("General", "Tutorials", "Movies"):
            db.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (name,))


ensure_schema()


@app.after_request
def cors(response):
    origin = request.headers.get("Origin", "").rstrip("/")
    if "*" in CORS_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = "*"
    elif origin in CORS_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/health")
def health():
    return jsonify(ok=True)


@app.get("/api/categories")
def categories():
    with connect_db() as db:
        rows = db.execute("""SELECT c.name, COUNT(v.command) AS video_count
            FROM categories c LEFT JOIN videos v ON v.category=c.name
            GROUP BY c.name ORDER BY c.id""").fetchall()
    return jsonify(categories=[dict(row) for row in rows])


@app.get("/api/videos")
def videos():
    category = request.args.get("category", "").strip()
    search = request.args.get("q", "").strip()[:100]
    try:
        limit = max(1, min(int(request.args.get("limit", "200")), 200))
        offset = max(0, int(request.args.get("offset", "0")))
    except ValueError:
        return jsonify(error="limit and offset must be integers"), 400
    clauses, values = [], []
    if category and category.lower() != "all":
        clauses.append("category=?")
        values.append(category)
    if search:
        clauses.append("(title LIKE ? OR command LIKE ? OR category LIKE ?)")
        pattern = f"%{search}%"
        values.extend((pattern, pattern, pattern))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect_db() as db:
        total = db.execute(f"SELECT COUNT(*) FROM videos {where}", values).fetchone()[0]
        rows = db.execute(f"SELECT command,title,url,category,views,photo_path FROM videos {where} ORDER BY views DESC,command LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
    items = []
    for row in rows:
        item = {key: row[key] for key in ("command", "title", "url", "category", "views")}
        item["photo_url"] = f"{PUBLIC_API_URL}/media/{row['photo_path']}" if row["photo_path"] and PUBLIC_API_URL else None
        items.append(item)
    return jsonify(videos=items, total=total, limit=limit, offset=offset)


def verify_telegram_init_data(init_data):
    if not BOT_TOKEN or not SUPER_ADMIN_ID or not init_data:
        return None
    try:
        from urllib.parse import parse_qsl
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        supplied_hash = values.pop("hash", "")
        auth_date = int(values.get("auth_date", "0"))
        if not supplied_hash or abs(time.time() - auth_date) > 86400:
            return None
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, supplied_hash):
            return None
        user = json.loads(values.get("user", "{}"))
        if int(user.get("id", 0)) != SUPER_ADMIN_ID:
            return None
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def session_signature(payload):
    key = hashlib.sha256((BOT_TOKEN + ADMIN_PASSWORD).encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def issue_session(user_id):
    payload = f"{user_id}.{int(time.time()) + SESSION_SECONDS}.{secrets.token_urlsafe(16)}"
    return f"{payload}.{session_signature(payload)}"


def admin_required(handler):
    from functools import wraps
    @wraps(handler)
    def wrapped(*args, **kwargs):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        try:
            user_id, expiry, nonce, signature = token.split(".", 3)
            payload = f"{user_id}.{expiry}.{nonce}"
            valid = (int(user_id) == SUPER_ADMIN_ID and int(expiry) >= int(time.time())
                     and int(expiry) <= int(time.time()) + SESSION_SECONDS + 60
                     and hmac.compare_digest(session_signature(payload), signature))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            return jsonify(error="Admin login required"), 401
        return handler(*args, **kwargs)
    return wrapped


@app.post("/api/admin/login")
def admin_login():
    data = request.get_json(silent=True) or {}
    user = verify_telegram_init_data(data.get("init_data", ""))
    password = str(data.get("password", ""))
    if not user or not ADMIN_PASSWORD or not hmac.compare_digest(password, ADMIN_PASSWORD):
        return jsonify(error="Admin authentication failed"), 401
    return jsonify(token=issue_session(user["id"]), expires_in=SESSION_SECONDS)


def save_photo(file_storage):
    if not file_storage or not file_storage.filename:
        raise ValueError("A cover photo is required")
    raw = file_storage.stream.read(MAX_IMAGE_BYTES + 1)
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Image must be non-empty and no larger than 5 MB")
    filename = None
    try:
        import io
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Upload a JPEG, PNG, or WebP image")
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            image = image.convert("RGB")
            image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            filename = f"{uuid.uuid4().hex}.jpg"
            image.save(os.path.join(MEDIA_DIR, filename), "JPEG", quality=88, optimize=True)
            return filename
    except (UnidentifiedImageError, OSError) as exc:
        if filename:
            remove_photo(filename)
        raise ValueError("The uploaded file is not a valid image") from exc


def remove_photo(photo_path):
    if not photo_path:
        return
    filename = os.path.basename(photo_path)
    if filename in {"", ".", ".."}:
        return
    try:
        os.remove(os.path.join(MEDIA_DIR, filename))
    except FileNotFoundError:
        pass
    except OSError:
        app.logger.exception("Could not remove cover photo %s", filename)


def validate_video(command, title, url, category):
    command = command.lower().strip().lstrip("/")
    title, category = title.strip(), category.strip()[:30] or "General"
    parsed = urlsplit(url.strip())
    reserved = {"start", "admin", "login", "logout", "quickadd", "cancel", "stop", "skip"}
    if not re.fullmatch(r"[a-z0-9_]{1,32}", command):
        raise ValueError("Use 1-32 lowercase English letters, numbers, or underscores")
    if command in reserved:
        raise ValueError("Command is empty or reserved")
    if not title or len(title) > 200:
        raise ValueError("Title must be 1-200 characters")
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Video URL must be a valid HTTPS URL")
    return command, title, url.strip(), category


@app.post("/api/admin/videos")
@admin_required
def create_video():
    photo = None
    try:
        command, title, url, category = validate_video(*(request.form.get(key, "") for key in ("command", "title", "url", "category")))
        photo = save_photo(request.files.get("photo"))
        try:
            with connect_db() as db:
                db.execute("INSERT INTO categories(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (category,))
                db.execute("INSERT INTO videos(command,title,url,category,photo_path) VALUES (?,?,?,?,?)", (command,title,url,category,photo))
        except sqlite3.IntegrityError:
            remove_photo(photo)
            return jsonify(error="That video command already exists"), 409
        except sqlite3.Error:
            remove_photo(photo)
            raise
        return jsonify(ok=True, command=command), 201
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.put("/api/admin/videos/<command>")
@admin_required
def update_video(command):
    photo = None
    old_photo = None
    try:
        actual_command, title, url, category = validate_video(command, request.form.get("title", ""), request.form.get("url", ""), request.form.get("category", ""))
        if actual_command != command:
            return jsonify(error="Command cannot be changed here"), 400
        with connect_db() as db:
            exists = db.execute("SELECT photo_path FROM videos WHERE command=?", (command,)).fetchone()
            if not exists:
                return jsonify(error="Video not found"), 404
            old_photo = exists["photo_path"]
            if request.files.get("photo") and request.files["photo"].filename:
                photo = save_photo(request.files["photo"])
            db.execute("INSERT INTO categories(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (category,))
            if photo:
                db.execute("UPDATE videos SET title=?,url=?,category=?,photo_path=? WHERE command=?", (title,url,category,photo,command))
            else:
                db.execute("UPDATE videos SET title=?,url=?,category=? WHERE command=?", (title,url,category,command))
    except sqlite3.Error:
        if photo:
            remove_photo(photo)
        raise
    except ValueError as exc:
        if photo:
            remove_photo(photo)
        return jsonify(error=str(exc)), 400
    if photo and old_photo != photo:
        remove_photo(old_photo)
    return jsonify(ok=True, command=command)


@app.delete("/api/admin/videos/<command>")
@admin_required
def delete_video(command):
    with connect_db() as db:
        row = db.execute("SELECT photo_path FROM videos WHERE command=?", (command,)).fetchone()
        if not row:
            return jsonify(error="Video not found"), 404
        db.execute("DELETE FROM videos WHERE command=?", (command,))
    remove_photo(row["photo_path"])
    return jsonify(ok=True)


@app.get("/media/<path:filename>")
def media(filename):
    if filename != os.path.basename(filename) or filename in {".", ".."}:
        return jsonify(error="not found"), 404
    return send_from_directory(MEDIA_DIR, filename, max_age=3600)


@app.route("/api/<path:path>", methods=["OPTIONS"])
def options(path):
    return ("", 204)


if __name__ == "__main__":
    app.run(host=os.environ.get("API_HOST", "0.0.0.0"), port=int(os.environ.get("API_PORT", "8080")))
