import asyncio
import hashlib
import io
import logging
import os
import re
import sqlite3
import uuid
from urllib.parse import quote, urlsplit

from PIL import Image, UnidentifiedImageError
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import Forbidden, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler, MessageHandler, filters

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)
DB_PATH = os.environ.get("DB_PATH", "videos.db")
MEDIA_DIR = os.path.abspath(os.environ.get("MEDIA_DIR", "media"))
TOKEN = os.environ.get("TELEGRAM_TOKEN")
if not TOKEN:
    raise RuntimeError("TELEGRAM_TOKEN environment variable is missing")
try:
    SUPER_ADMIN_ID = int(os.environ["SUPER_ADMIN_ID"])
except (KeyError, ValueError) as exc:
    raise RuntimeError("SUPER_ADMIN_ID must be a numeric Telegram user ID") from exc
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
if len(ADMIN_PASSWORD) < 6:
    raise RuntimeError("ADMIN_PASSWORD must contain at least 6 characters")
ADMIN_PASSWORD_HASH = hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()
MONETAG_PLAYER_URL = os.environ.get("MONETAG_PLAYER_URL", "").strip()
API_BASE_URL = os.environ.get("PUBLIC_API_URL", "").rstrip("/")
RESERVED = {"start", "admin", "login", "logout", "quickadd", "cancel", "stop", "skip"}
WAIT_CAT, WAIT_CMD, WAIT_TITLE, WAIT_URL, WAIT_PHOTO, WAIT_BULK, WAIT_EDIT_TITLE, WAIT_EDIT_URL, WAIT_EDIT_PHOTO, WAIT_CATEGORY, WAIT_WELCOME, WAIT_BROADCAST = range(12)
authenticated = set()
os.makedirs(MEDIA_DIR, exist_ok=True)


def db():
    return sqlite3.connect(DB_PATH, timeout=15)


def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT UNIQUE NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS videos (
            command TEXT PRIMARY KEY,title TEXT NOT NULL,url TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'General',views INTEGER NOT NULL DEFAULT 0)""")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
        if "category" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN category TEXT NOT NULL DEFAULT 'General'")
        if "photo_path" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN photo_path TEXT")
        conn.execute("CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS bot_users (user_id INTEGER PRIMARY KEY,active INTEGER NOT NULL DEFAULT 1,first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
        for category in ("General", "Tutorials", "Movies"):
            conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (category,))
        default_welcome = "🎬 Exposed — Browse our videos below."
        old_default_welcome = "🎬 Video Library — Browse our videos below."
        conn.execute("INSERT OR IGNORE INTO bot_settings(key,value) VALUES('welcome_message',?)", (default_welcome,))
        conn.execute("UPDATE bot_settings SET value=? WHERE key='welcome_message' AND value=?", (default_welcome, old_default_welcome))


def categories():
    with db() as conn:
        return [r[0] for r in conn.execute("SELECT name FROM categories ORDER BY id")]


def videos():
    with db() as conn:
        return conn.execute("SELECT command,title,url,category,views,photo_path FROM videos ORDER BY category,command").fetchall()


def video(command):
    with db() as conn:
        return conn.execute("SELECT command,title,url,category,views,photo_path FROM videos WHERE command=?", (command,)).fetchone()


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
        log.exception("Could not remove cover photo %s", filename)


def clean_command(command):
    value = command.lower().strip().lstrip("/")
    if not re.fullmatch(r"[a-z0-9_]{1,32}", value):
        raise ValueError("Use 1-32 lowercase English letters, numbers, or underscores")
    if not value or value in RESERVED:
        raise ValueError("Choose a non-empty command that is not reserved by the bot")
    return value


def save_video(command, title, url, category, photo_path=None):
    command = clean_command(command)
    title, url, category = title.strip(), url.strip(), category.strip()[:30] or "General"
    parsed = urlsplit(url)
    if not title or len(title) > 200:
        raise ValueError("Title must be 1-200 characters")
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Video URL must be a valid HTTPS URL")
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (category,))
        if photo_path:
            conn.execute("""INSERT INTO videos(command,title,url,category,photo_path) VALUES(?,?,?,?,?)
                ON CONFLICT(command) DO UPDATE SET title=excluded.title,url=excluded.url,category=excluded.category,photo_path=excluded.photo_path""", (command,title,url,category,photo_path))
        else:
            conn.execute("""INSERT INTO videos(command,title,url,category) VALUES(?,?,?,?)
                ON CONFLICT(command) DO UPDATE SET title=excluded.title,url=excluded.url,category=excluded.category""", (command,title,url,category))
    return command


def miniapp_url(command=None, title=None, url=None, category=None):
    if not MONETAG_PLAYER_URL:
        return None
    params = {"api": API_BASE_URL}
    if command:
        params.update(cmd=command, title=title or "", url=url or "", category=category or "General")
    return MONETAG_PLAYER_URL + ("&" if "?" in MONETAG_PLAYER_URL else "?") + "&".join(f"{k}={quote(v, safe='')}" for k,v in params.items() if v)


def is_admin(user):
    return bool(user and user.id == SUPER_ADMIN_ID)


def privileged(user):
    return is_admin(user) and user.id in authenticated


def category_keyboard():
    buttons, row = [], []
    for name in categories():
        with db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM videos WHERE category=?", (name,)).fetchone()[0]
        row.append(InlineKeyboardButton(f"📁 {name} ({count})", callback_data=f"cat_{name}"))
        if len(row) == 2:
            buttons.append(row); row=[]
    if row: buttons.append(row)
    app_url = miniapp_url()
    if app_url:
        buttons.insert(0, [InlineKeyboardButton("🎬 Open Exposed", web_app=WebAppInfo(url=app_url))])
    buttons.append([InlineKeyboardButton("📋 All videos", callback_data="cat_ALL")])
    return InlineKeyboardMarkup(buttons)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user:
        with db() as conn:
            conn.execute("INSERT INTO bot_users(user_id,active) VALUES(?,1) ON CONFLICT(user_id) DO UPDATE SET active=1,last_seen=CURRENT_TIMESTAMP", (user.id,))
    with db() as conn:
        row = conn.execute("SELECT value FROM bot_settings WHERE key='welcome_message'").fetchone()
    await update.message.reply_text(row[0] if row else "🎬 Exposed", reply_markup=category_keyboard())


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with db() as conn:
        conn.execute("UPDATE bot_users SET active=0 WHERE user_id=?", (update.effective_user.id,))
    await update.message.reply_text("Unsubscribed. Send /start to subscribe again.")


async def public_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "browse_cats":
        await q.edit_message_text("🎬 Browse Exposed videos:", reply_markup=category_keyboard()); return
    selected = q.data.removeprefix("cat_")
    if selected == "ALL":
        rows = videos(); heading = "📋 All videos\n\n"
        lines = [f"/{c} — {t} ({cat}) • {views} views" for c,t,_,cat,views,_ in rows]
    else:
        with db() as conn: rows = conn.execute("SELECT command,title,views FROM videos WHERE category=? ORDER BY command", (selected,)).fetchall()
        heading = f"📁 {selected}\n\n"; lines = [f"/{c} — {t} • {v} views" for c,t,v in rows]
    await q.edit_message_text(heading + ("\n".join(lines) or "No videos yet."), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Categories",callback_data="browse_cats")]]))


async def video_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text: return
    command = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    item = video(command)
    if not item:
        await update.message.reply_text("Video not found. Send /start to browse."); return
    command,title,url,category,views,photo = item
    with db() as conn: conn.execute("UPDATE videos SET views=views+1 WHERE command=?",(command,))
    app_url = miniapp_url(command,title,url,category)
    if not app_url:
        await update.message.reply_text("Mini App isn't configured. Set MONETAG_PLAYER_URL."); return
    keyboard = [[InlineKeyboardButton("▶️ Watch in Exposed",web_app=WebAppInfo(url=app_url))],[InlineKeyboardButton(f"📁 More in {category}",callback_data=f"cat_{category}")]]
    if privileged(update.effective_user): keyboard.append([InlineKeyboardButton("✏️ Edit",callback_data=f"edit_{command}")])
    await update.message.reply_text(f"🎬 {title}\n📁 {category} • {views+1} views",reply_markup=InlineKeyboardMarkup(keyboard))


async def login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.message.reply_text("Access denied."); return
    if not context.args:
        await update.message.reply_text("Usage: /login <password>"); return
    entered = hashlib.sha256(context.args[0].encode()).hexdigest()
    try: await update.message.delete()
    except TelegramError: pass
    if hmac_compare(entered, ADMIN_PASSWORD_HASH):
        authenticated.add(update.effective_user.id)
        await update.effective_chat.send_message("Admin session unlocked. Send /admin.")
    else: await update.effective_chat.send_message("Invalid admin password.")


def hmac_compare(a,b):
    import hmac
    return hmac.compare_digest(a,b)


async def logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    authenticated.discard(update.effective_user.id); await update.message.reply_text("Admin session locked.")


def admin_keyboard():
    buttons=[[InlineKeyboardButton("➕ Add video",callback_data="admin_add"),InlineKeyboardButton("📁 Categories",callback_data="admin_cats")],[InlineKeyboardButton("✏️ Welcome text",callback_data="admin_welcome"),InlineKeyboardButton("📣 Broadcast",callback_data="admin_broadcast")]]
    for command,title,_,cat,views,_ in videos():
        buttons.append([InlineKeyboardButton(f"✏️ /{command} {title[:18]}",callback_data=f"edit_{command}"),InlineKeyboardButton("🗑",callback_data=f"del_{command}")])
    buttons.append([InlineKeyboardButton("🔒 Logout",callback_data="admin_logout")])
    return InlineKeyboardMarkup(buttons)


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user): await update.message.reply_text("Access denied.")
    elif not privileged(update.effective_user): await update.message.reply_text("Admin locked. Use /login <password>.")
    else: await update.message.reply_text("Admin manager",reply_markup=admin_keyboard())


async def entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not privileged(q.from_user): await q.edit_message_text("Admin login required."); return ConversationHandler.END
    data=q.data
    if data=="admin_add":
        keys=[[InlineKeyboardButton(cat,callback_data=f"pick_{cat}")] for cat in categories()]
        keys.append([InlineKeyboardButton("Cancel",callback_data="wiz_cancel")])
        await q.edit_message_text("Choose a category:",reply_markup=InlineKeyboardMarkup(keys)); return WAIT_CAT
    if data.startswith("edit_"):
        cmd=data.removeprefix("edit_"); item=video(cmd)
        if not item: await q.edit_message_text("Video not found."); return ConversationHandler.END
        context.user_data.update(target_cmd=cmd,target_cat=item[3],old_title=item[1],old_url=item[2],old_photo=item[5],editing=True)
        await q.edit_message_text(f"Editing /{cmd}. Send new title or . to keep current."); return WAIT_EDIT_TITLE
    if data=="admin_welcome":
        await q.edit_message_text("Send the new welcome message. /cancel to stop."); return WAIT_WELCOME
    if data=="admin_broadcast":
        await q.edit_message_text("Send the update to broadcast; /cancel to stop."); return WAIT_BROADCAST
    if data=="admin_cats":
        await q.edit_message_text("Category list: " + ", ".join(categories())); return ConversationHandler.END
    return ConversationHandler.END


async def pick_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if q.data=="wiz_cancel": await q.edit_message_text("Cancelled."); return ConversationHandler.END
    context.user_data["target_cat"]=q.data.removeprefix("pick_")
    await q.edit_message_text("Send the video command name (without slash):"); return WAIT_CMD


async def receive_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try: command=clean_command(update.message.text)
    except ValueError as exc: await update.message.reply_text(f"{exc}. Try again:"); return WAIT_CMD
    context.user_data["target_cmd"]=command
    await update.message.reply_text("Send video title:"); return WAIT_TITLE


async def receive_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title=update.message.text.strip()
    if not title or len(title)>200: await update.message.reply_text("Title must be 1-200 characters:"); return WAIT_TITLE
    context.user_data["target_title"]=title
    await update.message.reply_text("Send HTTPS video URL:"); return WAIT_URL


async def receive_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url=update.message.text.strip()
    if urlsplit(url).scheme!="https" or not urlsplit(url).netloc: await update.message.reply_text("Send a valid HTTPS URL:"); return WAIT_URL
    context.user_data["target_url"]=url
    if context.user_data.get("editing"):
        await update.message.reply_text("Send a new cover photo, or /skip to keep the current image:"); return WAIT_EDIT_PHOTO
    await update.message.reply_text("Now upload the cover photo for this video (photo or image file). A photo is required before saving:"); return WAIT_PHOTO


async def process_photo(update: Update, context: ContextTypes.DEFAULT_TYPE, editing=False):
    message=update.message
    filename=None
    try:
        if message.photo:
            tg_file=await message.photo[-1].get_file()
        elif message.document and (message.document.mime_type or "").startswith("image/"):
            if message.document.file_size and message.document.file_size>5*1024*1024: raise ValueError("Photo must be 5 MB or smaller")
            tg_file=await message.document.get_file()
        else:
            raise ValueError("Please send an image as a photo or image document")
        buffer=io.BytesIO(); await tg_file.download_to_memory(buffer); raw=buffer.getvalue()
        if not raw or len(raw)>5*1024*1024: raise ValueError("Photo must be 5 MB or smaller")
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in {"JPEG","PNG","WEBP"}: raise ValueError("Use JPEG, PNG, or WebP")
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            image=image.convert("RGB"); image.thumbnail((1600,1600))
            filename=f"{uuid.uuid4().hex}.jpg"; image.save(os.path.join(MEDIA_DIR,filename),"JPEG",quality=88,optimize=True)
        previous=video(context.user_data["target_cmd"])
        command=save_video(context.user_data["target_cmd"],context.user_data["target_title"],context.user_data["target_url"],context.user_data["target_cat"],filename)
        if previous: remove_photo(previous[5])
        try: await sync_commands(context.application)
        except TelegramError:
            log.exception("Command sync failed after photo/video saved")
            await message.reply_text(f"✅ Saved /{command} with cover photo, but the bot command list could not be refreshed.")
            return ConversationHandler.END
        await message.reply_text(f"✅ Saved /{command} with cover photo.")
        return ConversationHandler.END
    except (ValueError,UnidentifiedImageError,OSError,sqlite3.Error) as exc:
        if filename:
            remove_photo(filename)
        await message.reply_text(f"Could not save photo: {exc}. Try again or /cancel.")
        return WAIT_EDIT_PHOTO if editing else WAIT_PHOTO


async def photo_required(update,context): return await process_photo(update,context,False)
async def photo_optional(update,context): return await process_photo(update,context,True)


async def skip_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("editing"):
        await update.message.reply_text("A cover photo is required. Upload one or /cancel."); return WAIT_PHOTO
    try:
        command=save_video(context.user_data["target_cmd"],context.user_data["target_title"],context.user_data["target_url"],context.user_data["target_cat"])
        try: await sync_commands(context.application)
        except TelegramError:
            log.exception("Command sync failed after video update")
            await update.message.reply_text(f"✅ Updated /{command}; kept its existing image, but the bot command list could not be refreshed.")
            return ConversationHandler.END
        await update.message.reply_text(f"✅ Updated /{command}; kept its existing image.")
        return ConversationHandler.END
    except (ValueError,sqlite3.Error) as exc:
        await update.message.reply_text(f"Could not save video: {exc}"); return WAIT_EDIT_PHOTO


async def sync_commands(app):
    cmds=[BotCommand("start","Browse Exposed videos"),BotCommand("admin","Admin panel")]
    for c,t,_,cat,_,_ in videos():
        if c not in RESERVED and len(cmds)<100: cmds.append(BotCommand(c,f"[{cat}] {t[:40]}"))
    await app.bot.set_my_commands(cmds)


async def generic_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("mode")=="welcome":
        text=update.message.text.strip()
        if text:
            with db() as conn: conn.execute("INSERT INTO bot_settings(key,value) VALUES('welcome_message',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(text,))
            await update.message.reply_text("Welcome message updated.")
        context.user_data.pop("mode",None); return ConversationHandler.END
    return ConversationHandler.END


async def receive_welcome(update,context):
    text=update.message.text.strip()
    with db() as conn: conn.execute("INSERT INTO bot_settings(key,value) VALUES('welcome_message',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(text,))
    await update.message.reply_text("Welcome message updated."); return ConversationHandler.END


async def receive_broadcast(update,context):
    text=update.message.text.strip()
    with db() as conn: recipients=[r[0] for r in conn.execute("SELECT user_id FROM bot_users WHERE active=1")]
    sent=failed=0
    for user_id in recipients:
        try: await context.bot.send_message(user_id,text); sent+=1; await asyncio.sleep(.04)
        except Forbidden:
            failed+=1
            with db() as conn: conn.execute("UPDATE bot_users SET active=0 WHERE user_id=?",(user_id,))
        except TelegramError: failed+=1
    await update.message.reply_text(f"Broadcast complete: {sent} sent, {failed} failed."); return ConversationHandler.END


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query; await q.answer()
    if not privileged(q.from_user): await q.edit_message_text("Admin login required."); return
    data=q.data
    if data=="admin_home": await q.edit_message_text("Admin manager",reply_markup=admin_keyboard())
    elif data=="admin_logout": authenticated.discard(q.from_user.id); await q.edit_message_text("Logged out.")
    elif data.startswith("del_"):
        command=data.removeprefix("del_")
        with db() as conn:
            row=conn.execute("SELECT photo_path FROM videos WHERE command=?",(command,)).fetchone()
            conn.execute("DELETE FROM videos WHERE command=?",(command,))
        if row: remove_photo(row[0])
        sync_failed=False
        try: await sync_commands(context.application)
        except TelegramError:
            sync_failed=True
            log.exception("Command sync failed after deleting video")
        message="Video deleted." + (" The bot command list could not be refreshed." if sync_failed else "")
        await q.edit_message_text(message,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back",callback_data="admin_home")]]))


async def cancel(update,context):
    context.user_data.clear(); await update.message.reply_text("Cancelled."); return ConversationHandler.END


def main():
    init_db()
    app=Application.builder().token(TOKEN).post_init(sync_commands).build()
    conv=ConversationHandler(
        entry_points=[CallbackQueryHandler(entry,pattern=r"^(admin_add|admin_welcome|admin_broadcast|edit_)")],
        states={
            WAIT_CAT:[CallbackQueryHandler(pick_category,pattern=r"^(pick_|wiz_cancel)")],
            WAIT_CMD:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_command)],
            WAIT_TITLE:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_title)],
            WAIT_URL:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_url)],
            WAIT_PHOTO:[MessageHandler(filters.PHOTO|filters.Document.IMAGE,photo_required)],
            WAIT_EDIT_TITLE:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_edit_title)],
            WAIT_EDIT_URL:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_url)],
            WAIT_EDIT_PHOTO:[MessageHandler(filters.PHOTO|filters.Document.IMAGE,photo_optional),CommandHandler("skip",skip_photo)],
            WAIT_WELCOME:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_welcome)],
            WAIT_BROADCAST:[MessageHandler(filters.TEXT & ~filters.COMMAND,receive_broadcast)],
        },
        fallbacks=[CommandHandler("cancel",cancel)],allow_reentry=True,
    )
    app.add_handler(CommandHandler("start",start)); app.add_handler(CommandHandler("stop",stop)); app.add_handler(CommandHandler("login",login)); app.add_handler(CommandHandler("logout",logout)); app.add_handler(CommandHandler("admin",admin))
    app.add_handler(conv); app.add_handler(CallbackQueryHandler(public_category,pattern=r"^(cat_|browse_cats)")); app.add_handler(CallbackQueryHandler(callbacks)); app.add_handler(MessageHandler(filters.COMMAND,video_command))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


async def receive_edit_title(update,context):
    text=update.message.text.strip(); context.user_data["target_title"]=context.user_data["old_title"] if text=="." else text
    if not context.user_data["target_title"]: await update.message.reply_text("Title cannot be empty:"); return WAIT_EDIT_TITLE
    await update.message.reply_text("Send new HTTPS video URL:"); return WAIT_EDIT_URL


if __name__=="__main__": main()
