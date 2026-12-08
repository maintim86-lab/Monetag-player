
import hashlib
import logging
import os
import sqlite3
from telegram import Update
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    WebAppInfo,
    InlineKeyboardMarkup,
)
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
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)


# --- CONFIGURATION ---
try:
    TOKEN = os.environ["TELEGRAM_TOKEN"]
except KeyError as exc:
    raise RuntimeError("TELEGRAM_TOKEN environment variable is missing") from exc

try:
    SUPER_ADMIN_ID = int(os.environ["SUPER_ADMIN_ID"])
except KeyError as exc:
    raise RuntimeError("SUPER_ADMIN_ID environment variable is missing") from exc
except ValueError as exc:
    raise RuntimeError("SUPER_ADMIN_ID must be a numeric Telegram user ID") from exc

SUPER_ADMIN_USERNAME = os.environ.get("SUPER_ADMIN_USERNAME", "").lstrip("@").lower()

try:
    admin_password = os.environ["ADMIN_PASSWORD"]
except KeyError as exc:
    raise RuntimeError("ADMIN_PASSWORD environment variable is missing") from exc

if len(admin_password) < 12:
    raise RuntimeError("ADMIN_PASSWORD must contain at least 12 characters")

ADMIN_PASSWORD_HASH = hashlib.sha256(admin_password.encode("utf-8")).hexdigest()
DB_PATH = os.environ.get("DB_PATH", "videos.db")
MONETAG_PLAYER_URL = os.environ.get("MONETAG_PLAYER_URL", "").strip()
ADMIN_PASSWORD_HASH = hashlib.sha256(admin_password.encode()).hexdigest()
MONETAG_PLAYER_URL = os.environ.get("MONETAG_PLAYER_URL", "").strip()
DB_PATH = os.environ.get("DB_PATH", "videos.db")

# Optional: set to your hosted monetag_player.html URL (e.g. https://your-site.github.io/monetag_player.html)
# When set, /<command> opens the monetized Mini App player with ?url=...&title=...&cmd=...
MONETAG_PLAYER_URL = os.environ.get("https://maintim86-lab.github.io/Monetag-player/monetag_player.html", "").strip()

# Conversation states for Admin Wizards
(
    WAIT_NEW_CAT,
    WAIT_VID_CAT,
    WAIT_VID_CMD,
    WAIT_VID_TITLE,
    WAIT_VID_URL,
    WAIT_BULK_TEXT,
    WAIT_EDIT_TITLE,
    WAIT_EDIT_URL,
) = range(8)

authenticated_admins = set()


# --- DATABASE LAYER ---
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS videos (
                command TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'General',
                views INTEGER DEFAULT 0
            )
            """
        )
        cols = [row[1] for row in conn.execute("PRAGMA table_info(videos)").fetchall()]
        if "category" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN category TEXT NOT NULL DEFAULT 'General'")

        for default_cat in ("General", "Tutorials", "Movies"):
            conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (default_cat,))

        if conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO videos (command, title, url, category) VALUES (?, ?, ?, ?)",
                ("welcome", "Welcome Channel Intro", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "General"),
            )


def get_categories():
    with sqlite3.connect(DB_PATH) as conn:
        return [row[0] for row in conn.execute("SELECT name FROM categories ORDER BY id ASC").fetchall()]


def add_category(name: str) -> None:
    clean_name = name.strip()[:30]
    if clean_name:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (clean_name,))


def delete_category(name: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM categories WHERE name = ?", (name,))
        conn.execute("UPDATE videos SET category = 'General' WHERE category = ?", (name,))


def get_all_videos():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT command, title, url, category, views FROM videos ORDER BY category, command"
        ).fetchall()


def get_videos_by_category(category: str):
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT command, title, url, views FROM videos WHERE category = ? ORDER BY command",
            (category,),
        ).fetchall()


def get_video(command: str):
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT command, title, url, category, views FROM videos WHERE command = ?",
            (command,),
        ).fetchone()


def upsert_video(command: str, title: str, url: str, category: str = "General") -> None:
    add_category(category)
    clean_cmd = "".join(c for c in command.lower().strip("/") if c.isalnum() or c == "_")[:32]
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO videos (command, title, url, category)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(command) DO UPDATE SET
                title=excluded.title,
                url=excluded.url,
                category=excluded.category
            """,
            (clean_cmd, title.strip(), url.strip(), category.strip()),
        )


def delete_video(command: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("DELETE FROM videos WHERE command = ?", (command.lower().strip("/"),))
        return cur.rowcount > 0


def build_watch_url(video_url: str, title: str, cmd: str) -> str:
    if not MONETAG_PLAYER_URL:
        return video_url
    sep = "&" if "?" in MONETAG_PLAYER_URL else "?"
    from urllib.parse import quote
    return f"{MONETAG_PLAYER_URL}{sep}url={quote(video_url, safe='')}&title={quote(title, safe='')}&cmd={quote(cmd, safe='')}"


# --- SYNC TELEGRAM COMMAND MENU ---
async def sync_bot_commands(app: Application) -> None:
    commands = [
        BotCommand("start", "Browse video categories"),
        BotCommand("admin", "Admin control panel"),
    ]
    for cmd, title, _, cat, _ in get_all_videos():
        clean_cmd = "".join(c for c in cmd.lower() if c.isalnum() or c == "_")[:32]
        if clean_cmd:
            commands.append(BotCommand(clean_cmd, f"[{cat}] {title[:40]}"))
    await app.bot.set_my_commands(commands[:100])


# --- AUTHORIZATION CHECK ---
def is_authorized_user(user) -> bool:
    if not user or user.id != SUPER_ADMIN_ID:
        return False
    if SUPER_ADMIN_USERNAME and user.username:
        return user.username.lower() == SUPER_ADMIN_USERNAME.lower()
    return True


def is_privileged(user) -> bool:
    return is_authorized_user(user) and user.id in authenticated_admins


# --- PUBLIC CATEGORY BROWSER ---
def build_category_browser() -> InlineKeyboardMarkup:
    cats = get_categories()
    buttons = []
    row = []
    for cat in cats:
        count = len(get_videos_by_category(cat))
        row.append(InlineKeyboardButton(f"📁 {cat} ({count})", callback_data=f"cat_{cat}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("📋 Show All Videos", callback_data="cat_ALL")])
    return InlineKeyboardMarkup(buttons)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎬 **Video Library — Choose a Category**
Tap a category folder below or type `/command` directly:",
        parse_mode="Markdown",
        reply_markup=build_category_browser(),
    )


async def public_category_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if query.data == "browse_cats":
        await query.edit_message_text(
            "🎬 **Video Library — Choose a Category**
Tap a category folder below:",
            parse_mode="Markdown",
            reply_markup=build_category_browser(),
        )
        return

    selected = query.data.replace("cat_", "", 1)
    if selected == "ALL":
        videos = get_all_videos()
        header = "📋 **All Published Videos**

"
        lines = [f"• /{cmd} — **{title}** _({cat})_ • {views}👁" for cmd, title, _, cat, views in videos]
    else:
        videos = get_videos_by_category(selected)
        header = f"📁 **Category: {selected}**

"
        lines = [f"• /{cmd} — **{title}** • {views}👁" for cmd, title, _, views in videos]

    body = "
".join(lines) if lines else "_No videos in this category yet._"
    back_kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Categories", callback_data="browse_cats")]])

    await query.edit_message_text(header + body, parse_mode="Markdown", reply_markup=back_kb)


async def dynamic_video_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    raw_cmd = update.message.text.split()[0].lstrip("/").split("@")[0].lower()
    video = get_video(raw_cmd)

    if not video:
        await update.message.reply_text("❓ Unknown command. Send /start to browse categories.")
        return

    cmd, title, url, cat, views = video
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE videos SET views = views + 1 WHERE command = ?", (cmd,))

    watch_url = build_watch_url(url, title, cmd)
    buttons = [
        [InlineKeyboardButton("▶️ Watch Video (In-App)", web_app=WebAppInfo(url=watch_url))],
        [InlineKeyboardButton("🌐 Open Link in Browser", url=url)],
        [InlineKeyboardButton(f"📁 More in {cat}", callback_data=f"cat_{cat}")],
    ]
    if is_privileged(update.effective_user):
        buttons.append([InlineKeyboardButton(f"✏️ Edit /{cmd}", callback_data=f"edit_{cmd}")])

    await update.message.reply_text(
        f"🎬 **{title}**
📁 Category: **{cat}**
Command: `/{cmd}` • Views: {views + 1}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# --- PRIVILEGED ADMIN AUTH & PANEL ---
async def login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized_user(user):
        await update.message.reply_text("⛔ Access denied. Unauthorized admin account.")
        return

    if not context.args:
        await update.message.reply_text("Usage: `/login <password>`", parse_mode="Markdown")
        return

    attempt_hash = hashlib.sha256(context.args[0].encode()).hexdigest()
    try:
        await update.message.delete()
    except Exception:
        pass

    if attempt_hash == ADMIN_PASSWORD_HASH:
        authenticated_admins.add(user.id)
        await update.effective_chat.send_message(
            f"✅ Welcome **@{SUPER_ADMIN_USERNAME}**! Admin session unlocked.
Send /admin to manage videos & categories.",
            parse_mode="Markdown",
        )
    else:
        await update.effective_chat.send_message("❌ Invalid admin password.")


async def logout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    authenticated_admins.discard(update.effective_user.id)
    await update.message.reply_text("🔒 Admin session locked.")


def build_admin_panel_markup() -> InlineKeyboardMarkup:
    videos = get_all_videos()
    keyboard = [
        [
            InlineKeyboardButton("➕ Add Video", callback_data="admin_add"),
            InlineKeyboardButton("⚡ Bulk Add Videos", callback_data="admin_bulk"),
        ],
        [
            InlineKeyboardButton("📁 Manage Categories", callback_data="admin_cats"),
        ],
    ]
    for cmd, title, _, cat, views in videos:
        keyboard.append(
            [
                InlineKeyboardButton(f"✏️ /{cmd} [{cat}] ({views}👁)", callback_data=f"edit_{cmd}"),
                InlineKeyboardButton("🗑", callback_data=f"del_{cmd}"),
            ]
        )
    keyboard.append([InlineKeyboardButton("🔒 Logout Admin", callback_data="admin_logout")])
    return InlineKeyboardMarkup(keyboard)


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized_user(user):
        await update.message.reply_text("⛔ Unauthorized.")
        return
    if user.id not in authenticated_admins:
        await update.message.reply_text(
            "🔐 Admin panel is locked. Unlock it first with:
`/login admin1234`",
            parse_mode="Markdown",
        )
        return

    await update.message.reply_text(
        f"🛠 **Privileged Admin Manager (@{SUPER_ADMIN_USERNAME})**
Add single videos, bulk-import multiple links at once, or manage categories:",
        parse_mode="Markdown",
        reply_markup=build_admin_panel_markup(),
    )


# --- FAST ONE-LINE /quickadd COMMAND ---
async def quick_add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Usage: /quickadd Category | command | Title | https://url"""
    if not is_privileged(update.effective_user):
        await update.message.reply_text("🔒 Admin login required (`/login <password>`).", parse_mode="Markdown")
        return

    raw_text = update.message.text.partition(" ")[2].strip()
    parts = [p.strip() for p in raw_text.split("|")]
    if len(parts) != 4 or not parts[3].startswith("https://"):
        await update.message.reply_text(
            "⚡ **Fast One-Line Add Usage:**
"
            "`/quickadd Category | command | Video Title | https://your-url.com`

"
            "Example:
`/quickadd Tutorials | ep1 | Python Setup | https://youtube.com/watch?v=xyz`",
            parse_mode="Markdown",
        )
        return

    cat, cmd, title, url = parts
    upsert_video(cmd, title, url, cat)
    await sync_bot_commands(context.application)
    await update.message.reply_text(
        f"✅ Added `/{cmd.lower().lstrip('/')}` to **{cat}** ({title})!",
        parse_mode="Markdown",
    )


# --- CONVERSATION WIZARDS (ADD, BULK ADD, EDIT, CATEGORIES) ---
async def wizard_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if not is_privileged(query.from_user):
        await query.edit_message_text("🔒 Admin session expired. Use `/login <password>`.")
        return ConversationHandler.END

    data = query.data

    if data == "admin_add":
        cats = get_categories()
        kb = [[InlineKeyboardButton(f"📁 {c}", callback_data=f"pickcat_{c}")] for c in cats]
        kb.append([InlineKeyboardButton("❌ Cancel", callback_data="wizard_cancel")])
        await query.edit_message_text(
            "1️⃣ **Step 1/4 — Choose a Category** for the new video:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return WAIT_VID_CAT

    if data == "admin_bulk":
        await query.edit_message_text(
            "⚡ **Bulk Add Videos**
"
            "Send multiple lines at once using this format:
"
            "`Category | command | Title | https://url`

"
            "Example:
"
            "`Movies | action1 | Action Trailer | https://youtu.be/abc`
"
            "`Tutorials | lesson1 | Intro Lesson | https://youtu.be/def`

"
            "(Send /cancel to abort)",
            parse_mode="Markdown",
        )
        return WAIT_BULK_TEXT

    if data == "cat_new":
        await query.edit_message_text(
            "📁 Send the **new Category name** (e.g., `Action Movies`, `Course 1`):
(Send /cancel to abort)",
            parse_mode="Markdown",
        )
        return WAIT_NEW_CAT

    if data.startswith("edit_"):
        cmd = data.replace("edit_", "", 1)
        vid = get_video(cmd)
        if not vid:
            await query.edit_message_text("⚠️ Video not found.")
            return ConversationHandler.END
        context.user_data["target_cmd"] = cmd
        context.user_data["target_cat"] = vid[3]
        await query.edit_message_text(
            f"✏️ Editing `/{cmd}` (Current: **{vid[1]}** in _{vid[3]}_).
"
            "Send the **new Title** (or send `.` to keep current title, /cancel to abort):",
            parse_mode="Markdown",
        )
        context.user_data["old_title"] = vid[1]
        return WAIT_EDIT_TITLE

    return ConversationHandler.END


async def pick_video_category(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data == "wizard_cancel":
        await query.edit_message_text("❌ Cancelled.")
        return ConversationHandler.END

    cat = query.data.replace("pickcat_", "", 1)
    context.user_data["target_cat"] = cat
    await query.edit_message_text(
        f"📁 Category: **{cat}**

2️⃣ **Step 2/4 — Send the `/command` name** (letters/numbers only, e.g. `ep1`):",
        parse_mode="Markdown",
    )
    return WAIT_VID_CMD


async def receive_vid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cmd = "".join(c for c in update.message.text.strip().lstrip("/").lower() if c.isalnum() or c == "_")
    if not cmd:
        await update.message.reply_text("⚠️ Invalid command name. Use letters/numbers only:")
        return WAIT_VID_CMD

    context.user_data["target_cmd"] = cmd
    await update.message.reply_text(
        f"3️⃣ **Step 3/4 — Send the Video Title** for `/{cmd}`:",
        parse_mode="Markdown",
    )
    return WAIT_VID_TITLE


async def receive_vid_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["target_title"] = update.message.text.strip()
    await update.message.reply_text(
        "4️⃣ **Step 4/4 — Send the `https://` Video URL**:",
        parse_mode="Markdown",
    )
    return WAIT_VID_URL


async def receive_vid_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    url = update.message.text.strip()
    if not url.startswith("https://"):
        await update.message.reply_text("⚠️ URL must start with `https://`. Try again:")
        return WAIT_VID_URL

    cmd = context.user_data["target_cmd"]
    title = context.user_data["target_title"]
    cat = context.user_data["target_cat"]
    upsert_video(cmd, title, url, cat)
    await sync_bot_commands(context.application)

    await update.message.reply_text(
        f"✅ Saved `/{cmd}` under **{cat}**!
Send /admin to add another or /start to view.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def receive_bulk_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    lines = update.message.text.strip().splitlines()
    added = 0
    errors = []

    for idx, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 4 or not parts[3].startswith("https://"):
            errors.append(f"Line {idx}: invalid format or missing https://")
            continue
        cat, cmd, title, url = parts
        upsert_video(cmd, title, url, cat)
        added += 1

    if added > 0:
        await sync_bot_commands(context.application)

    msg = f"✅ Bulk import complete: **{added}** video(s) saved."
    if errors:
        msg += "
⚠️ Skipped:
" + "
".join(errors[:5])
    await update.message.reply_text(msg, parse_mode="Markdown")
    return ConversationHandler.END


async def receive_new_category(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cat_name = update.message.text.strip()
    add_category(cat_name)
    await update.message.reply_text(
        f"✅ Category **{cat_name}** created! Use /admin to assign videos to it.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def receive_edit_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = update.message.text.strip()
    context.user_data["target_title"] = context.user_data["old_title"] if txt == "." else txt
    await update.message.reply_text(
        "Now send the **new `https://` Video URL**:",
        parse_mode="Markdown",
    )
    return WAIT_EDIT_URL


async def receive_edit_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    url = update.message.text.strip()
    if not url.startswith("https://"):
        await update.message.reply_text("⚠️ URL must start with `https://`. Try again:")
        return WAIT_EDIT_URL

    cmd = context.user_data["target_cmd"]
    title = context.user_data["target_title"]
    cat = context.user_data["target_cat"]
    upsert_video(cmd, title, url, cat)
    await sync_bot_commands(context.application)

    await update.message.reply_text(
        f"✅ Updated `/{cmd}` (**{title}**)!",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def cancel_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("❌ Cancelled.")
    return ConversationHandler.END


# --- NON-WIZARD ADMIN CALLBACKS (CATEGORIES & DELETE) ---
async def admin_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    if not is_privileged(query.from_user):
        await query.edit_message_text("🔒 Admin session locked. Run `/login <password>`.")
        return

    data = query.data

    if data == "admin_home":
        await query.edit_message_text(
            f"🛠 **Privileged Admin Manager (@{SUPER_ADMIN_USERNAME})**
Select an action below:",
            parse_mode="Markdown",
            reply_markup=build_admin_panel_markup(),
        )

    elif data == "admin_cats":
        cats = get_categories()
        kb = [[InlineKeyboardButton("➕ Create New Category", callback_data="cat_new")]]
        for c in cats:
            if c != "General":
                kb.append([InlineKeyboardButton(f"🗑 Delete '{c}'", callback_data=f"delcat_{c}")])
        kb.append([InlineKeyboardButton("⬅️ Back to Admin Panel", callback_data="admin_home")])
        await query.edit_message_text(
            "📁 **Category Manager**
Create new category folders or remove old ones (videos move to General):",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb),
        )

    elif data.startswith("delcat_"):
        cat_name = data.replace("delcat_", "", 1)
        delete_category(cat_name)
        await sync_bot_commands(context.application)
        await query.edit_message_text(
            f"🗑 Deleted category **{cat_name}** (videos moved to General).",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="admin_cats")]]),
        )

    elif data.startswith("del_"):
        cmd = data.replace("del_", "", 1)
        delete_video(cmd)
        await sync_bot_commands(context.application)
        await query.edit_message_text(
            f"🗑 Deleted `/{cmd}`.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Admin", callback_data="admin_home")]]),
        )

    elif data == "admin_logout":
        authenticated_admins.discard(query.from_user.id)
        await query.edit_message_text("🔒 Logged out of admin session.")


async def post_init(application: Application) -> None:
    await sync_bot_commands(application)


def main() -> None:
    init_db()
    application = Application.builder().token(TOKEN).post_init(post_init).build()

    conv_handler = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(wizard_entry, pattern=r"^(admin_add|admin_bulk|cat_new|edit_)")
        ],
        states={
            WAIT_VID_CAT: [CallbackQueryHandler(pick_video_category, pattern=r"^(pickcat_|wizard_cancel)")],
            WAIT_VID_CMD: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_vid_cmd)],
            WAIT_VID_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_vid_title)],
            WAIT_VID_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_vid_url)],
            WAIT_BULK_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_bulk_text)],
            WAIT_NEW_CAT: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_new_category)],
            WAIT_EDIT_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_title)],
            WAIT_EDIT_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_edit_url)],
        },
        fallbacks=[CommandHandler("cancel", cancel_wizard)],
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("login", login))
    application.add_handler(CommandHandler("logout", logout))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("quickadd", quick_add_command))
    application.add_handler(conv_handler)
    application.add_handler(CallbackQueryHandler(public_category_callback, pattern=r"^(cat_|browse_cats)"))
    application.add_handler(CallbackQueryHandler(admin_callbacks))
    application.add_handler(MessageHandler(filters.COMMAND, dynamic_video_command))

    print("Video Admin Bot with Monetag Mini App support is running...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
