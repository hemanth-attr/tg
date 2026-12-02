import html
import logging
import httpx
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.constants import ParseMode, ChatAction
from telegram.error import TelegramError
from config import CHANNEL_DATA, SYSTEM_BOT_IDS, TOKEN, FILE_PATH, JOIN_IMAGE, STICKER_ID
import database as db

logger = logging.getLogger(__name__)


async def send_private_widget(
    bot,
    chat_id: int,
    widget_html: str,
    fallback_text: str,
    caption: str = "",
    width: int = 0,
    height: int = 240,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    """
    Sends a Bot API 10.4 HTML Widget in a private chat (protected content by default).
    Falls back to a protected HTML message if Telegram rejects sendWidget or client is older.
    """
    payload = {
        "chat_id": chat_id,
        "html": widget_html,
        "width": width,
        "height": height,
        "allow_queries": False,
        "is_shared": False,
        "protect_content": True,
    }
    if caption:
        payload["caption"] = caption
        payload["parse_mode"] = "HTML"
    if reply_markup:
        payload["reply_markup"] = reply_markup.to_dict()

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{TOKEN}/sendWidget",
                json=payload,
            )
            data = resp.json()
            if data.get("ok"):
                return True
            logger.warning("sendWidget rejected (%s) — falling back to protected message.", data.get("description"))
    except Exception as e:
        logger.warning("sendWidget request failed (%s) — falling back.", e)

    await bot.send_message(
        chat_id=chat_id,
        text=fallback_text,
        parse_mode=ParseMode.HTML,
        protect_content=True,
        reply_markup=reply_markup,
    )
    return False


def _build_download_widget_html(title: str, version: str, downloads: int, changelog: str) -> str:
    safe_title = html.escape(title.upper())
    safe_ver = html.escape(version or "Latest")
    safe_log = html.escape((changelog or "Ready for download.")[:180])
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}}
body{{padding:14px;background:#0f172a;color:#f8fafc}}
.card{{border-radius:14px;padding:14px;background:linear-gradient(135deg,#1e293b,#0f172a);border:1px solid rgba(255,255,255,.12)}}
.top{{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}}
.tag{{font-size:11px;font-weight:700;padding:3px 8px;border-radius:999px;background:#2563eb;color:#fff}}
.title{{font-size:16px;font-weight:700}}
.meta{{font-size:12px;color:#94a3b8;margin-bottom:10px}}
.log{{font-size:12.5px;line-height:1.45;color:#cbd5e1;padding:8px 10px;border-radius:8px;background:rgba(255,255,255,.05)}}
.foot{{margin-top:10px;font-size:11px;color:#64748b}}
</style></head><body>
<div class="card">
  <div class="top"><span class="title">📦 {safe_title}</span><span class="tag">v{safe_ver}</span></div>
  <div class="meta">Verified Download • {downloads:,} total downloads</div>
  <div class="log">{safe_log}</div>
  <div class="foot">Protected card • File attached below</div>
</div></body></html>"""


async def _deliver_default_file(bot, chat_id: int, first_name: str):
    """Fallback delivery matching the old bot.py behavior (sticker + greeting + FILE_PATH)."""
    try:
        await bot.send_sticker(chat_id=chat_id, sticker=STICKER_ID)
    except Exception:
        pass

    await bot.send_message(
        chat_id=chat_id,
        text=f"👋 Hello {html.escape(first_name)}!\n✨ Your theme is now ready...",
        parse_mode=ParseMode.HTML,
    )

    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
        await bot.send_document(chat_id=chat_id, document=FILE_PATH)
    except TelegramError as e:
        logger.error("Default FILE_PATH send error: %s", e)
        await bot.send_message(
            chat_id=chat_id,
            text=f"📦 <b>Download Ready</b>\n<a href='{FILE_PATH}'>Click here to download</a>",
            parse_mode=ParseMode.HTML,
        )


async def check_user_subscription(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> tuple[bool, list[str]]:
    """Returns (is_subscribed, missing_channel_urls)."""
    missing = []
    for channel_id, url in CHANNEL_DATA.items():
        try:
            member = await context.bot.get_chat_member(chat_id=channel_id, user_id=user_id)
            if member.status in ("left", "kicked"):
                missing.append(url)
        except TelegramError as e:
            logger.error("Subscription check failed for channel %s (is bot admin there?): %s", channel_id, e)
            missing.append(url)
    return len(missing) == 0, missing


async def send_join_message(update: Update, context: ContextTypes.DEFAULT_TYPE, file_id: str = None):
    """Sends the JOIN_IMAGE join prompt (defaults to 'default' if no file name given)."""
    target_file = (file_id or "default").strip().lower()
    buttons = [
        [InlineKeyboardButton(f"📢 Join Channel {i + 1}", url=url)]
        for i, (_, url) in enumerate(CHANNEL_DATA.items())
    ]
    buttons.append([InlineKeyboardButton("✅ Done!!!", callback_data=f"verify_{target_file}")])
    markup = InlineKeyboardMarkup(buttons)

    caption = (
        "💡 Join All Channels & Groups To Download the Latest Plus UI Blogger Template!!!\n"
        "After joining, press ✅ Done!!!"
    )

    if update.callback_query and update.callback_query.message:
        try:
            await update.callback_query.message.edit_caption(caption=caption, reply_markup=markup)
        except TelegramError:
            await update.callback_query.message.reply_photo(photo=JOIN_IMAGE, caption=caption, reply_markup=markup)
    elif update.message:
        try:
            await update.message.reply_photo(photo=JOIN_IMAGE, caption=caption, reply_markup=markup)
        except TelegramError:
            await update.message.reply_text(caption, reply_markup=markup)


async def verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Verifies channel membership and delivers the requested or default file."""
    query = update.callback_query
    user = update.effective_user

    is_subscribed, missing = await check_user_subscription(context, user.id)
    if not is_subscribed:
        names = ", ".join(u.rstrip("/").split("/")[-1] for u in missing)
        await query.answer(f"⚠️ Please join all required channels first: {names}", show_alert=True)
        return

    await query.answer("✅ Verified!")
    if query.message:
        try:
            await query.message.delete()
        except TelegramError:
            pass

    parts = query.data.split("_", 1)
    file_name = parts[1] if len(parts) > 1 and parts[1] != "general" else "default"
    await deliver_file(update, context, file_name)


async def deliver_file(update: Update, context: ContextTypes.DEFAULT_TYPE, template_name: str = "default"):
    """
    Delivers the requested template from DB with a protected HTML Download Card.
    If no proper name is given or the name isn't found in DB, falls back to the
    'default' DB template or FILE_PATH + STICKER_ID.
    """
    chat_id = update.effective_chat.id
    first_name = update.effective_user.first_name if update.effective_user else "there"
    name = (template_name or "default").strip().lower()

    template = await db.get_template(name)

    if not template:
        if name != "default":
            name = "default"
            template = await db.get_template("default")
        if not template:
            await _deliver_default_file(context.bot, chat_id, first_name)
            return

    versions = await db.get_download_versions(name)
    latest = versions[0] if versions else None
    version = latest["version"] if latest else "1.0"
    changelog = latest["changelog"] if latest else "Verified release."
    dl_count = (latest["download_count"] if latest else 0) + 1

    # 1. Send Protected HTML Widget Card (Bot API 10.4) with fallback
    widget_html = _build_download_widget_html(name, version, dl_count, changelog)
    fallback_card = (
        f"📦 <b>{html.escape(name.upper())}</b> (v{html.escape(version)})\n"
        f"📝 {html.escape(changelog or '')}\n"
        f"📥 Total downloads: <code>{dl_count:,}</code>"
    )
    await send_private_widget(context.bot, chat_id, widget_html, fallback_card, height=210)

    # 2. Deliver the file itself
    try:
        ftype = template["file_type"]
        fid = template["file_id"]
        if ftype == "document":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
            await context.bot.send_document(chat_id=chat_id, document=fid, caption=f"🎉 {name} (v{version})")
        elif ftype == "photo":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
            await context.bot.send_photo(chat_id=chat_id, photo=fid, caption=f"🎉 {name} (v{version})")
        elif ftype == "video":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
            await context.bot.send_video(chat_id=chat_id, video=fid, caption=f"🎉 {name} (v{version})")

        await db.increment_download_count(name)
    except Exception as e:
        logger.error("Error delivering file %s: %s", name, e)
        await _deliver_default_file(context.bot, chat_id, first_name)


async def getfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /getfile [name] in private chat (or links to DM from groups)."""
    if update.effective_chat.type != "private":
        bot_user = context.bot.username
        name = context.args[0].lower() if context.args else "default"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📥 Download in Private Chat", url=f"https://t.me/{bot_user}?start=getfile_{name}")]
        ])
        await update.message.reply_text("Tap below to download in private chat:", reply_markup=kb)
        return

    template_name = context.args[0].lower() if context.args else "default"
    is_subscribed, _ = await check_user_subscription(context, update.effective_user.id)
    if is_subscribed:
        await deliver_file(update, context, template_name)
    else:
        await send_join_message(update, context, template_name)


async def upload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Upload a file as a template with optional version and changelog.
    Usage: /upload <name> [version] [changelog text]
    Reply to a file/photo/video.
    """
    user = update.effective_user
    chat = update.effective_chat
    if chat.type != "private":
        await update.message.reply_text("Please use this command in a private chat.")
        return

    if user.id not in SYSTEM_BOT_IDS:
        return

    if not update.message.reply_to_message or not (
        update.message.reply_to_message.document
        or update.message.reply_to_message.photo
        or update.message.reply_to_message.video
    ):
        await update.message.reply_text(
            "📦 **Upload Template**\n"
            "Reply to a file/photo/video with:\n"
            "`/upload <name>`\n"
            "`/upload <name> <version>`\n"
            "`/upload <name> <version> <changelog>`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    if not context.args:
        await update.message.reply_text("Please provide a name: `/upload <name>`", parse_mode=ParseMode.MARKDOWN)
        return

    name = context.args[0].lower()
    version = context.args[1] if len(context.args) > 1 else None
    changelog = " ".join(context.args[2:]) if len(context.args) > 2 else None

    msg = update.message.reply_to_message

    file_id = ""
    file_type = ""
    if msg.document:
        file_id = msg.document.file_id
        file_type = "document"
    elif msg.photo:
        file_id = msg.photo[-1].file_id
        file_type = "photo"
    elif msg.video:
        file_id = msg.video.file_id
        file_type = "video"

    await db.add_template(name, file_id, file_type, user.id, version=version, changelog=changelog)

    result = f"✅ Template `{name}` saved successfully!"
    if version:
        result += f"\n📦 Version: `{version}`"
    if changelog:
        result += f"\n📝 Changelog: {changelog}"

    await update.message.reply_text(result, parse_mode=ParseMode.MARKDOWN)

    if version:
        announce_text = (
            f"🆕 <b>New Version Available!</b>\n\n"
            f"📦 <b>{html.escape(name.upper())}</b> v{html.escape(version)}\n"
        )
        if changelog:
            announce_text += f"\n✨ <b>What's new:</b>\n{html.escape(changelog)}\n"

        announce_text += "\n<i>Use the bot to download the latest version.</i>"

        for channel_id in CHANNEL_DATA.keys():
            try:
                await context.bot.send_message(
                    chat_id=channel_id,
                    text=announce_text,
                    parse_mode=ParseMode.HTML,
                )
            except Exception as e:
                logger.warning("Failed to announce version to %s: %s", channel_id, e)


async def dlstats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows download statistics. Admin only."""
    user = update.effective_user

    if update.effective_chat.type != "private":
        try:
            admins = await context.bot.get_chat_administrators(update.effective_chat.id)
            admin_ids = {a.user.id for a in admins}
            if user.id not in admin_ids and user.id not in SYSTEM_BOT_IDS:
                await update.message.reply_text("⛔ Only admins can use this command.")
                return
        except Exception as e:
            logger.warning("Could not fetch admins for dlstats: %s", e)
            if user.id not in SYSTEM_BOT_IDS:
                return
    elif user.id not in SYSTEM_BOT_IDS:
        return

    total = await db.get_total_downloads()
    stats = await db.get_download_stats()
    templates = await db.get_all_templates()

    text = (
        f"📈 <b>Download Statistics</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📦 Total Downloads: <b>{total:,}</b>\n\n"
    )

    if stats:
        text += "<b>📊 Per Version:</b>\n"
        current_name = ""
        for row in stats:
            name = row["name"]
            if name != current_name:
                text += f"\n📦 <b>{html.escape(name.upper())}</b>\n"
                current_name = name

            latest = " 🆕" if row["is_latest"] else ""
            date_str = row["release_date"].strftime("%d %b %Y") if row["release_date"] else "?"
            text += f"  v{row['version']} — {row['download_count']:,} downloads ({date_str}){latest}\n"
    elif templates:
        text += "<b>📂 Available Templates:</b>\n"
        for t in templates:
            date_str = t["uploaded_at"].strftime("%d %b %Y") if t["uploaded_at"] else "?"
            text += f"• {html.escape(t['name'])} ({t['file_type']}) — {date_str}\n"
    else:
        text += "<i>No templates uploaded yet.</i>"

    await update.message.reply_text(text, parse_mode=ParseMode.HTML)
