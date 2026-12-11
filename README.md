# Telegram Video Library

The Telegram bot manages the catalogue in SQLite. The Telegram Mini App is served as a static page (GitHub Pages works); the Flask API serves the same catalogue and uploaded cover images. Bot and API must use the same persistent `DB_PATH` and `MEDIA_DIR`.

## Environment

Set these on Railway for both the bot and API services:

- `TELEGRAM_TOKEN`, `SUPER_ADMIN_ID`, `ADMIN_PASSWORD` (minimum six characters; use a strong unique password)
- `DB_PATH=/app/data/videos.db` and `MEDIA_DIR=/app/data/media` (or paths under your mounted persistent volume)
- `MONETAG_PLAYER_URL=https://maintim86-lab.github.io/Monetag-player/monetag_player.html`
- `PUBLIC_API_URL=https://your-api-service-domain` (public HTTPS URL, no trailing slash)
- `CORS_ORIGINS=https://maintim86-lab.github.io`

Install packages with `pip install -r requirements.txt`. On Railway, run `python video_admin_bot.py` for the bot and `gunicorn --bind 0.0.0.0:${PORT:-8080} api_server:app` for the API as separate services sharing the same persistent volume. For local API development, run `python api_server.py`. Do not rely on Railway's ephemeral filesystem for the database or uploaded images. The API must be exposed over HTTPS. Configure the Mini App URL and public API URL before use; the bot appends `api=...` to Mini App links.

## Data and image uploads

The API automatically adds the nullable `photo_path` column to an existing `videos` table, preserving old rows and their view counts. Existing videos remain available and show a placeholder until you add a cover.

In Telegram, `/login <password>` then `/admin` → Add video. Send category, command, title, HTTPS URL, then upload an image; a new bot-created video is only saved after its cover is uploaded. To update a video cover through the bot's edit flow, send an image, or use `/skip` to keep its current cover. Supported images are JPEG, PNG, and WebP, up to 5 MB; they are normalized to JPEG in the shared media directory. The hidden Mini App admin can also create/edit/delete videos; it requires Telegram's signed admin identity and the admin password, and new videos require a cover upload.

The public read-only endpoints are `GET /api/health`, `/api/categories`, and `/api/videos` (supports `category`, `q`, `limit`, `offset`). Admin endpoints use an expiring token: `POST /api/admin/login`, `POST /api/admin/videos`, `PUT /api/admin/videos/<command>`, and `DELETE /api/admin/videos/<command>`. Telegram `initData` is verified server-side; never trust browser-provided Telegram user IDs. The admin interface is hidden by a five-tap gesture on the app logo, but authorization is enforced by the API, not by hiding the interface.

The Mini App requests one Monetag ad when it starts, then requests another after each three video play attempts in that app session. If the startup request is blocked, it retries on the first video-play gesture; external playback requests a due ad before opening the link. Video playback no longer requires tapping an ad button. Playback is embedded in the Mini App with fullscreen enabled for direct MP4, WebM, Ogg, YouTube, Vimeo, and other frameable HTTPS video pages; use “Open externally” for sites that block embedding.

The Mini App uses the supplied black-and-orange Exposed banner from `assets/exposed-banner.jpg` at the top of the page.
