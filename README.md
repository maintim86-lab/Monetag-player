# Monetag Player / Telegram Video Library

A Telegram bot manages the SQLite video catalogue. `monetag_player.html` is a static Telegram Mini App frontend (for example, on GitHub Pages), and `api_server.py` exposes the same SQLite catalogue and uploaded thumbnails over HTTPS.

## Run the bot and API

Run both processes on the same host, or configure them to share the same SQLite database and media directory. The API is read-only for catalogue data; admin writes stay in Telegram.

Install dependencies:

```bash
pip install -r requirements.txt
```

Configure environment variables for both processes:

- `TELEGRAM_TOKEN`
- `SUPER_ADMIN_ID`
- `ADMIN_PASSWORD` (minimum six characters; use a strong unique password)
- `DB_PATH` (same persistent database path for the bot and API; default `videos.db`)
- `MEDIA_DIR` (same persistent media directory for the bot and API; default `media`)
- `MONETAG_PLAYER_URL` (public HTTPS URL of the deployed Mini App, e.g. GitHub Pages)
- `PUBLIC_API_URL` (public HTTPS base URL for the API, e.g. `https://api.example.com`; no trailing slash)
- `CORS_ORIGINS` (comma-separated allowed frontend origins, e.g. `https://maintim86-lab.github.io`; `*` is the development default)

Start separate processes:

```bash
python video_admin_bot.py
python api_server.py
```

Expose `api_server.py` through a production WSGI server and HTTPS reverse proxy before publishing it. GitHub Pages is static hosting; it cannot run this API or access the bot's SQLite file. The API host must share persistent storage with the bot, and `PUBLIC_API_URL` must be reachable by browsers.

## Telegram setup

Deploy `monetag_player.html` to GitHub Pages, set its HTTPS URL as `MONETAG_PLAYER_URL`, and set the API's HTTPS address as `PUBLIC_API_URL`. Restart both processes. The bot's `/start` menu and video buttons open the Mini App with the API URL parameter.

To add a video, use `/login <password>`, then `/admin` → **Add Video**. Complete category, command, title and HTTPS URL, then upload a photo when prompted. New videos cannot be saved until the photo is received. Existing videos without photos show a placeholder until edited with a thumbnail.

The API endpoints are `GET /api/health`, `GET /api/categories`, and `GET /api/videos` (supports `category`, `q`, `limit`, and `offset`). Thumbnails are served from `/media/<generated-filename>`.
