import asyncio
import hashlib
import logging
import os
import sqlite3
from urllib.parse import quote, urlsplit

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

DB_PATH = os.environ.get("DB_PATH", "videos.db")
TOKEN = os.environ.get("TELEGRAM_TOKEN")
if not TOKEN:
    raise RuntimeError("TELEGRAM_TOKEN environment variable is missing")
try:
    SUPER_ADMIN_ID = int(os.environ["SUPER_ADMIN_ID"])
except KeyError as exc:
    raise RuntimeError("SUPER_ADMIN_ID environment variable is missing") from exc
except ValueError as exc:
    raise RuntimeError("SUPER_ADMIN_ID must be a numeric Telegram user ID") from exc
SUPER_ADMIN_USERNAME = os.environ.get("SUPER_ADMIN_USERNAME", "").lstrip("@").lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise RuntimeError("ADMIN_PASSWORD environment variable is missing")
if len(ADMIN_PASSWORD) < 6:
    raise RuntimeError("ADMIN_PASSWORD must contain at least 6 characters")
ADMIN_PASSWORD_HASH = hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()
MONETAG_PLAYER_URL = os.environ.get("MONETAG_PLAYER_URL", "").strip()
DEFAULT_WELCOME = "🎬 Video Library — Choose a category below or send a video command."
RESERVED_COMMANDS = {"start", "admin", "login", "logout", "quickadd", "cancel", "stop"}

(
    WAIT_NEW_CAT,
    WAIT_VID_CAT,
    WAIT_VID_CMD,
    WAIT_VID_TITLE,
    WAIT_VID_URL,
    WAIT_BULK_TEXT,
    WAIT_EDIT_TITLE,
    WAIT_EDIT_URL,
    WAIT_WELCOME_TEXT,
    WAIT_BROADCAST_TEXT,
    WAIT_BROADCAST_CONFIRM,
) = range(11)
authenticated_admins = set()


def db_connect():
    return sqlite3.connect(DB_PATH, timeout=15)


def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with db_connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS videos (
                command TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'General', views INTEGER NOT NULL DEFAULT 0)"""
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS bot_users (
                user_id INTEGER PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1,
                first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"""
        )
        columns = [row[1] for row in conn.execute("PRAGMA table_info(videos)")]
        if "category" not in columns:
            conn.execute("ALTER TABLE videos ADD COLUMN category TEXT NOT NULL DEFAULT 'General'")
        for category in ("General", "Tutorials", "Movies"):
            conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (category,))
        conn.execute(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('welcome_message', ?)",
            (DEFAULT_WELCOME,),
        )
        if conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO videos (command, title, url, category) VALUES (?, ?, ?, ?)",
                ("welcome", "Welcome Channel Intro", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "General"),
            )


def record_user(update: Update):
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat or chat.type != "private":
        return
    with db_connect() as conn:
        conn.execute(
            """INSERT INTO bot_users (user_id, active) VALUES (?, 1)
               ON CONFLICT(user_id) DO UPDATE SET active=1, last_seen=CURRENT_TIMESTAMP""",
            (user.id,),
        )


def get_welcome_message():
    with db_connect() as conn:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key='welcome_message'"
        ).fetchone()
    return row[0] if row else DEFAULT_WELCOME


def set_welcome_message(message: str):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO bot_settings (key, value) VALUES ('welcome_message', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (message,),
        )


def get_categories():
    with db_connect() as conn:
        return [row[0] for row in conn.execute("SELECT name FROM categories ORDER BY id")]


def add_category(name: str):
    name = name.strip()[:30]
    if not name:
        raise ValueError("Category cannot be empty")
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))
    return name


def delete_category(name: str):
    if name == "General":
        return
    with db_connect() as conn:
        conn.execute("UPDATE videos SET category='General' WHERE category=?", (name,))
        conn.execute("DELETE FROM categories WHERE name=?", (name,))


def get_all_videos():
    with db_connect() as conn:
        return conn.execute(
            "SELECT command, title, url, category, views FROM videos ORDER BY category, command"
        ).fetchall()


def get_videos_by_category(category: str):
    with db_connect() as conn:
        return conn.execute(
            "SELECT command, title, url, views FROM videos WHERE category=? ORDER BY command",
            (category,),
        ).fetchall()


def get_video(command: str):
    with db_connect() as conn:
        return conn.execute(
            "SELECT command, title, url, category, views FROM videos WHERE command=?",
            (command,),
        ).fetchone()


def upsert_video(command: str, title: str, url: str, category="General"):
    clean_command = "".join(
        char for char in command.lower().strip().lstrip("/")
        if char.isalnum() or char == "_"
    )[:32]
    title = title.strip()
    category = category.strip()[:30]
    parsed_url = urlsplit(url.strip())
    if not clean_command:
        raise ValueError("Command must contain letters or numbers")
    if clean_command in RESERVED_COMMANDS:
        raise ValueError(f"/{clean_command} is reserved by the bot; choose another command")
    if not title:
        raise ValueError("Video title cannot be empty")
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        raise ValueError("Video URL must be a valid HTTPS URL")
    if not category:
        category = "General"
    add_category(category)
    with db_connect() as conn:
        conn.execute(
            """INSERT INTO videos (command, title, url, category) VALUES (?, ?, ?, ?)
               ON CONFLICT(command) DO UPDATE SET title=excluded.title,
               url=excluded.url, category=excluded.category""",
            (clean_command, title, url.strip(), category),
        )
    return clean_command


def delete_video(command: str):
    with db_connect() as conn:
        return conn.execute(
            "DELETE FROM videos WHERE command=?", (command.lower().strip("/"),)
        ).rowcount > 0


def build_watch_url(video_url: str, title: str, command: str):
    if not MONETAG_PLAYER_URL:
        return video_url
    separator = "&" if "?" in MONETAG_PLAYER_URL else "?"
    return (
        f"{MONETAG_PLAYER_URL}{separator}url={quote(video_url, safe='')}"
        f"&title={quote(title, safe='')}&cmd={quote(command, safe='')}"
    )


async def sync_bot_commands(application: Application):
    commands = [
        BotCommand("start", "Browse video categories"),
        BotCommand("admin", "Admin control panel"),
    ]
    used = set(RESERVED_COMMANDS)
    for command, title, _, category, _ in get_all_videos():
        if command in used:
            continue
        commands.append(BotCommand(command, f"[{category}] {title[:40]}"))
        used.add(command)
        if len(commands) >= 100:
            break
    await application.bot.set_my_commands(commands)


def is_authorized_user(user):
    if not user or user.id != SUPER_ADMIN_ID:
        return False
    return not (SUPER_ADMIN_USERNAME and user.username) or user.username.lower() == SUPER_ADMIN_USERNAME


def is_privileged(user):
    return is_authorized_user(user) and user.id in authenticated_admins


def category_keyboard():
    buttons, row = [], []
    for category in get_categories():
        count = len(get_videos_by_category(category))
        row.append(InlineKeyboardButton(f"📁 {category} ({count})", callback_data=f"cat_{category}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("📋 Show All Videos", callback_data="cat_ALL")])
    return InlineKeyboardMarkup(buttons)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    record_user(update)
    await update.message.reply_text(get_welcome_message(), reply_markup=category_keyboard())


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user:
        with db_connect() as conn:
            conn.execute("UPDATE bot_users SET active=0 WHERE user_id=?", (user.id,))
    await update.message.reply_text("You are unsubscribed from bot updates. Send /start to subscribe again.")


async def public_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "browse_cats":
        await query.edit_message_text(get_welcome_message(), reply_markup=category_keyboard())
        return
    selected = query.data.removeprefix("cat_")
    if selected == "ALL":
        videos = get_all_videos()
        lines = [f"• /{cmd} — {title} ({category}) • {views} views" for cmd, title, _, category, views in videos]
        header = "📋 All Published Videos\n\n"
    else:
        videos = get_videos_by_category(selected)
        lines = [f"• /{cmd} — {title} • {views} views" for cmd, title, _, views in videos]
        header = f"📁 Category: {selected}\n\n"
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Back to Categories", callback_data="browse_cats")]]
    )
    await query.edit_message_text(header + ("\n".join(lines) or "No videos in this category yet."), reply_markup=keyboard)


async def dynamic_video_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    raw_command = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    video = get_video(raw_command)
    if not video:
        await update.message.reply_text("❓ Unknown command. Send /start to browse categories.")
        return
    command, title, url, category, views = video
    with db_connect() as conn:
        conn.execute("UPDATE videos SET views=views+1 WHERE command=?", (command,))
    keyboard = [
        [InlineKeyboardButton("▶️ Watch Video", web_app=WebAppInfo(url=build_watch_url(url, title, command)))],
        [InlineKeyboardButton(f"📁 More in {category}", callback_data=f"cat_{category}")],
    ]
    if is_privileged(update.effective_user):
        keyboard.append([InlineKeyboardButton(f"✏️ Edit /{command}", callback_data=f"edit_{command}")])
    await update.message.reply_text(
        f"🎬 {title}\n📁 Category: {category}\nCommand: /{command} • Views: {views + 1}",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_authorized_user(user):
        await update.message.reply_text("⛔ Access denied.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /login <password>")
        return
    attempt_hash = hashlib.sha256(context.args[0].encode()).hexdigest()
    try:
        await update.message.delete()
    except TelegramError:
        logger.info("Could not delete admin login message")
    if attempt_hash == ADMIN_PASSWORD_HASH:
        authenticated_admins.add(user.id)
        await update.effective_chat.send_message("✅ Admin session unlocked. Send /admin to manage the bot.")
    else:
        await update.effective_chat.send_message("❌ Invalid admin password.")


async def logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    authenticated_admins.discard(update.effective_user.id)
    await update.message.reply_text("🔒 Admin session locked.")


def admin_keyboard():
    keyboard = [
        [InlineKeyboardButton("➕ Add Video", callback_data="admin_add"), InlineKeyboardButton("⚡ Bulk Add", callback_data="admin_bulk")],
        [InlineKeyboardButton("📁 Manage Categories", callback_data="admin_cats")],
        [InlineKeyboardButton("✏️ Edit Welcome Message", callback_data="admin_welcome")],
        [InlineKeyboardButton("📣 Send User Update", callback_data="admin_broadcast")],
    ]
    for command, _, _, category, views in get_all_videos():
        keyboard.append([
            InlineKeyboardButton(f"✏️ /{command} [{category}] ({views} views)", callback_data=f"edit_{command}"),
            InlineKeyboardButton("🗑", callback_data=f"del_{command}"),
        ])
    keyboard.append([InlineKeyboardButton("🔒 Logout", callback_data="admin_logout")])
    return InlineKeyboardMarkup(keyboard)


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_authorized_user(user):
        await update.message.reply_text("⛔ Unauthorized.")
    elif user.id not in authenticated_admins:
        await update.message.reply_text("🔐 Admin panel is locked. Use /login <password> first.")
    else:
        await update.message.reply_text("🛠 Admin Manager — choose an action:", reply_markup=admin_keyboard())


async def wizard_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_privileged(query.from_user):
        await query.edit_message_text("🔒 Admin session expired. Use /login <password>.")
        return ConversationHandler.END
    data = query.data
    if data == "admin_add":
        categories = get_categories()
        keyboard = [[InlineKeyboardButton(f"📁 {category}", callback_data=f"pickcat_{category}")] for category in categories]
        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="wizard_cancel")])
        await query.edit_message_text("Step 1/4: Choose a category for this video:", reply_markup=InlineKeyboardMarkup(keyboard))
        return WAIT_VID_CAT
    if data == "admin_bulk":
        await query.edit_message_text("Send one video per line in this format:\nCategory | command | title | https://video-url\nSend /cancel to stop.")
        return WAIT_BULK_TEXT
    if data == "cat_new":
        await query.edit_message_text("Send the new category name (up to 30 characters). Send /cancel to stop.")
        return WAIT_NEW_CAT
    if data == "admin_welcome":
        await query.edit_message_text(
            "Current welcome message:\n\n" + get_welcome_message() +
            "\n\nSend the replacement message (up to 4000 characters), or /cancel to leave unchanged."
        )
        return WAIT_WELCOME_TEXT
    if data == "admin_broadcast":
        await query.edit_message_text(
            "Send the update to broadcast to users who started the bot. Use /stop to unsubscribe.\nSend /cancel to stop."
        )
        return WAIT_BROADCAST_TEXT
    if data.startswith("edit_"):
        command = data.removeprefix("edit_")
        video = get_video(command)
        if not video:
            await query.edit_message_text("Video not found.")
            return ConversationHandler.END
        context.user_data.update(target_cmd=command, target_cat=video[3], old_title=video[1])
        await query.edit_message_text(f"Editing /{command}. Send the new title, or `.` to keep the current title.")
        return WAIT_EDIT_TITLE
    return ConversationHandler.END


async def pick_video_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "wizard_cancel":
        await query.edit_message_text("Cancelled.")
        return ConversationHandler.END
    category = query.data.removeprefix("pickcat_")
    context.user_data["target_cat"] = category
    await query.edit_message_text(f"Category: {category}\nStep 2/4: Send a command name (letters, numbers, underscores).")
    return WAIT_VID_CMD


async def receive_vid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    command = "".join(char for char in update.message.text.strip().lstrip("/").lower() if char.isalnum() or char == "_")[:32]
    if not command or command in RESERVED_COMMANDS:
        await update.message.reply_text("Invalid or reserved command. Choose another command name:")
        return WAIT_VID_CMD
    context.user_data["target_cmd"] = command
    await update.message.reply_text(f"Step 3/4: Send a title for /{command}:")
    return WAIT_VID_TITLE


async def receive_vid_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title = update.message.text.strip()
    if not title:
        await update.message.reply_text("Title cannot be empty. Send a title:")
        return WAIT_VID_TITLE
    context.user_data["target_title"] = title
    await update.message.reply_text("Step 4/4: Send the video URL (must start with https://):")
    return WAIT_VID_URL


async def save_video_from_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, success_label: str):
    try:
        command = upsert_video(
            context.user_data["target_cmd"],
            context.user_data["target_title"],
            url,
            context.user_data["target_cat"],
        )
    except (ValueError, sqlite3.Error) as exc:
        logger.exception("Could not save video")
        await update.message.reply_text(f"Could not save the video: {exc}\nTry again or send /cancel.")
        return False
    try:
        await sync_bot_commands(context.application)
    except TelegramError:
        logger.exception("Video saved, but Telegram command menu sync failed")
        await update.message.reply_text(f"{success_label} /{command}, but command-menu sync failed. The video is saved; retry later.")
        return True
    await update.message.reply_text(f"{success_label} /{command} successfully.")
    return True


async def receive_vid_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    if urlsplit(url).scheme != "https" or not urlsplit(url).netloc:
        await update.message.reply_text("URL must be a valid HTTPS URL. Try again:")
        return WAIT_VID_URL
    if await save_video_from_wizard(update, context, url, "Saved video"):
        return ConversationHandler.END
    return WAIT_VID_URL


async def receive_bulk_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    saved, errors = 0, []
    for index, line in enumerate(update.message.text.strip().splitlines(), start=1):
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4:
            errors.append(f"Line {index}: expected Category | command | title | https://URL")
            continue
        category, command, title, url = parts
        try:
            upsert_video(command, title, url, category)
            saved += 1
        except (ValueError, sqlite3.Error) as exc:
            errors.append(f"Line {index}: {exc}")
    if saved:
        try:
            await sync_bot_commands(context.application)
        except TelegramError:
            logger.exception("Bulk videos saved but command menu sync failed")
            errors.append("Saved videos, but Telegram command-menu sync failed.")
    summary = f"Bulk add complete: {saved} video(s) saved."
    if errors:
        summary += "\n\nIssues:\n" + "\n".join(errors[:8])
    await update.message.reply_text(summary)
    return ConversationHandler.END


async def receive_new_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        category = add_category(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return WAIT_NEW_CAT
    await update.message.reply_text(f"Category '{category}' created.")
    return ConversationHandler.END


async def receive_edit_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    context.user_data["target_title"] = context.user_data["old_title"] if text == "." else text
    if not context.user_data["target_title"]:
        await update.message.reply_text("Title cannot be empty. Try again:")
        return WAIT_EDIT_TITLE
    await update.message.reply_text("Send the replacement HTTPS video URL:")
    return WAIT_EDIT_URL


async def receive_edit_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = update.message.text.strip()
    if urlsplit(url).scheme != "https" or not urlsplit(url).netloc:
        await update.message.reply_text("URL must be a valid HTTPS URL. Try again:")
        return WAIT_EDIT_URL
    if await save_video_from_wizard(update, context, url, "Updated video"):
        return ConversationHandler.END
    return WAIT_EDIT_URL


async def receive_welcome_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message.text.strip()
    if not message or len(message) > 4000:
        await update.message.reply_text("Welcome message must be between 1 and 4000 characters. Try again:")
        return WAIT_WELCOME_TEXT
    set_welcome_message(message)
    await update.message.reply_text("✅ Welcome message updated. It will be shown on /start.")
    return ConversationHandler.END


async def receive_broadcast_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message.text.strip()
    if not message or len(message) > 4000:
        await update.message.reply_text("Update must be between 1 and 4000 characters. Try again:")
        return WAIT_BROADCAST_TEXT
    context.user_data["broadcast_draft"] = message
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Send update", callback_data="broadcast_confirm")],
        [InlineKeyboardButton("❌ Cancel", callback_data="broadcast_cancel")],
    ])
    await update.message.reply_text(
        f"Preview (plain text):\n\n{message}\n\nSend this to all subscribed users?",
        reply_markup=keyboard,
    )
    return WAIT_BROADCAST_CONFIRM


async def confirm_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_privileged(query.from_user):
        await query.edit_message_text("Admin session expired. Broadcast cancelled.")
        return ConversationHandler.END
    if query.data == "broadcast_cancel":
        context.user_data.pop("broadcast_draft", None)
        await query.edit_message_text("Broadcast cancelled.")
        return ConversationHandler.END
    message = context.user_data.pop("broadcast_draft", "")
    if not message:
        await query.edit_message_text("No update was prepared. Broadcast cancelled.")
        return ConversationHandler.END
    await query.edit_message_text("Sending update…")
    with db_connect() as conn:
        recipients = [row[0] for row in conn.execute("SELECT user_id FROM bot_users WHERE active=1")]
    sent = failed = 0
    for user_id in recipients:
        try:
            await context.bot.send_message(chat_id=user_id, text=message)
            sent += 1
            await asyncio.sleep(0.04)
        except Forbidden:
            failed += 1
            with db_connect() as conn:
                conn.execute("UPDATE bot_users SET active=0 WHERE user_id=?", (user_id,))
        except TelegramError:
            failed += 1
            logger.exception("Broadcast failed for user %s", user_id)
    await query.edit_message_text(f"Broadcast complete. Sent: {sent}. Failed/unreachable: {failed}.")
    return ConversationHandler.END


async def admin_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_privileged(query.from_user):
        await query.edit_message_text("🔒 Admin session locked. Run /login <password>.")
        return
    data = query.data
    if data == "admin_home":
        await query.edit_message_text("Admin Manager — choose an action:", reply_markup=admin_keyboard())
    elif data == "admin_cats":
        keyboard = [[InlineKeyboardButton("➕ Create New Category", callback_data="cat_new")]]
        keyboard.extend(
            [[InlineKeyboardButton(f"🗑 Delete '{category}'", callback_data=f"delcat_{category}")]
             for category in get_categories() if category != "General"]
        )
        keyboard.append([InlineKeyboardButton("⬅️ Back", callback_data="admin_home")])
        await query.edit_message_text("Manage categories (deleted-category videos move to General):", reply_markup=InlineKeyboardMarkup(keyboard))
    elif data.startswith("delcat_"):
        category = data.removeprefix("delcat_")
        delete_category(category)
        await sync_bot_commands(context.application)
        await query.edit_message_text(f"Deleted category '{category}'. Videos moved to General.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="admin_cats")]]))
    elif data.startswith("del_"):
        command = data.removeprefix("del_")
        deleted = delete_video(command)
        await sync_bot_commands(context.application)
        await query.edit_message_text("Video deleted." if deleted else "Video not found.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="admin_home")]]))
    elif data == "admin_logout":
        authenticated_admins.discard(query.from_user.id)
        await query.edit_message_text("🔒 Admin session locked.")


async def post_init(application: Application):
    await sync_bot_commands(application)


def main():
    init_db()
    application = Application.builder().token(TOKEN).post_init(post_init).build()
    conversation = ConversationHandler(
        entry_points=[CallbackQueryHandler(
            wizard_entry,
            pattern=r"^(admin_add|admin_bulk|admin_welcome|admin_broadcast|cat_new|edit_)"
        )],
        states={
            WAIT_VID_CAT: [CallbackQueryHandler(pick_video_category, pattern=r"^(pickcat_|wizard_cancel)")],
            WAIT_VID_CMD: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_vid_cmd)],
            WAIT_VID_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_vid_title)],
            WAIT_VID_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_vid_url)],
            WAIT_BULK_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_bulk_text)],
            WAIT_NEW_CAT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_new_category)],
            WAIT_EDIT_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_title)],
            WAIT_EDIT_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_url)],
            WAIT_WELCOME_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_welcome_text)],
            WAIT_BROADCAST_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_broadcast_text)],
            WAIT_BROADCAST_CONFIRM: [CallbackQueryHandler(confirm_broadcast, pattern=r"^broadcast_(confirm|cancel)$")],
        },
        fallbacks=[CommandHandler("cancel", cancel_wizard)],
        allow_reentry=True,
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("stop", stop))
    application.add_handler(CommandHandler("login", login))
    application.add_handler(CommandHandler("logout", logout))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("quickadd", quick_add_command))
    application.add_handler(conversation)
    application.add_handler(CallbackQueryHandler(public_category_callback, pattern=r"^(cat_|browse_cats)"))
    application.add_handler(CallbackQueryHandler(admin_callbacks))
    application.add_handler(MessageHandler(filters.COMMAND, dynamic_video_command))
    logger.info("Video admin bot is running")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


async def quick_add_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_privileged(update.effective_user):
        await update.message.reply_text("Admin login required. Use /login <password>.")
        return
    parts = [part.strip() for part in update.message.text.partition(" ")[2].split("|")]
    if len(parts) != 4:
        await update.message.reply_text("Usage: /quickadd Category | command | Title | https://video-url")
        return
    category, command, title, url = parts
    try:
        saved_command = upsert_video(command, title, url, category)
        await sync_bot_commands(context.application)
    except (ValueError, sqlite3.Error, TelegramError) as exc:
        logger.exception("Quick add failed")
        await update.message.reply_text(f"Could not add video: {exc}")
        return
    await update.message.reply_text(f"✅ Added /{saved_command} to {category} ({title}).")


async def cancel_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("broadcast_draft", None)
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


if __name__ == "__main__":
    main()
