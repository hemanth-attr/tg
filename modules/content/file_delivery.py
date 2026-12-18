import html
import re
import logging
import httpx
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.constants import ParseMode, ChatAction, ChatType
from telegram.error import TelegramError
from config import SYSTEM_BOT_IDS, ADMIN_USER_IDS, TOKEN, FILE_PATH, JOIN_IMAGE, STICKER_ID
import database as db

logger = logging.getLogger(__name__)

FILES_PER_PAGE = 6


# ================= HELPERS =================

def _slugify(name: str) -> str:
    """Normalizes a file name into a safe deep-link & callback slug (max 32 chars)."""
    slug = re.sub(r"[^a-z0-9_-]", "", name.strip().lower().replace(" ", "_"))
    return slug[:32]


def _is_admin_user(user_id: int) -> bool:
    return user_id in SYSTEM_BOT_IDS


async def _reject_non_admin(update: Update):
    user = update.effective_user
    msg = update.effective_message
    if not msg:
        return
    if not ADMIN_USER_IDS:
        await msg.reply_text(
            f"⛔ <b>Admin access not configured.</b>\n"
            f"Add your user ID to <code>ADMIN_IDS</code> in your environment variables:\n"
            f"<code>ADMIN_IDS={user.id}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await msg.reply_text("⛔ Only bot admins can use this command.")


def _extract_media(msg) -> tuple[str | None, str | None]:
    """Extracts (file_id, file_type) from a Telegram message."""
    if not msg:
        return None, None
    if msg.document:
        return msg.document.file_id, "document"
    if msg.photo:
        return msg.photo[-1].file_id, "photo"
    if msg.video:
        return msg.video.file_id, "video"
    if msg.audio:
        return msg.audio.file_id, "audio"
    return None, None


# ================= WIDGET & DELIVERY =================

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
    """Sends a protected HTML widget card, falling back cleanly to HTML message."""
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
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{TOKEN}/sendWidget",
                json=payload,
            )
            data = resp.json()
            if data.get("ok"):
                return True
            logger.debug("sendWidget skipped (%s) — using HTML card.", data.get("description"))
    except Exception as e:
        logger.debug("sendWidget request failed (%s) — using HTML card.", e)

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
    safe_ver = html.escape(version or "1.0")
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


async def _deliver_fallback_config_file(bot, chat_id: int, first_name: str):
    """Emergency fallback ONLY when no files exist in DB at all."""
    try:
        if STICKER_ID:
            await bot.send_sticker(chat_id=chat_id, sticker=STICKER_ID)
    except Exception:
        pass

    await bot.send_message(
        chat_id=chat_id,
        text=f"👋 Hello {html.escape(first_name)}!\n✨ Your file is ready...",
        parse_mode=ParseMode.HTML,
    )

    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
        await bot.send_document(chat_id=chat_id, document=FILE_PATH)
    except TelegramError as e:
        logger.error("Fallback FILE_PATH send error: %s", e)
        await bot.send_message(
            chat_id=chat_id,
            text=f"📦 <b>Download Ready</b>\n<a href='{html.escape(FILE_PATH)}'>Click here to download</a>",
            parse_mode=ParseMode.HTML,
        )


# ================= SUBSCRIPTION CHECK (DYNAMIC CHANNELS) =================

async def check_user_subscription(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    template_name: str | None = None,
) -> tuple[bool, list[dict]]:
    """
    Checks all active DB required_channels.
    Returns (is_subscribed, missing_channels_list).
    Respects global force_sub_enabled AND per-file require_sub.
    """
    global_enabled = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"
    if not global_enabled:
        return True, []

    if template_name:
        target = await _resolve_template_record(template_name)
        if target and not target.get("require_sub", True):
            return True, []

    channels = await db.get_required_channels(active_only=True)
    if not channels:
        return True, []

    missing = []
    for ch in channels:
        try:
            member = await context.bot.get_chat_member(chat_id=ch["chat_id"], user_id=user_id)
            if member.status in ("left", "kicked"):
                missing.append(dict(ch))
            elif member.status == "restricted" and not getattr(member, "is_member", True):
                missing.append(dict(ch))
        except TelegramError as e:
            logger.error("Sub check failed for channel %s (%s): %s", ch["chat_id"], ch["title"], e)
            missing.append(dict(ch))
    return len(missing) == 0, missing


async def _resolve_template_record(template_name: str | None) -> dict | None:
    """Resolves 'default' to the DB-configured default file name, or fetches the named template."""
    raw = (template_name or "").strip().lower()
    if not raw or raw in ("default", "general"):
        default_name = await db.get_default_file_name()
        tpl = await db.get_template(default_name)
        if tpl:
            return tpl
        return await db.get_template("default")
    return await db.get_template(raw)


async def send_join_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    file_id: str | None = None,
    is_test: bool = False,
):
    """Sends the dynamic Join Gate built from active DB channels."""
    default_name = await db.get_default_file_name()
    target_file = _slugify(file_id) if file_id and file_id not in ("default", "general") else default_name

    channels = await db.get_required_channels(active_only=True)
    buttons = []
    for i, ch in enumerate(channels, start=1):
        label = ch["title"] or f"Channel {i}"
        buttons.append([InlineKeyboardButton(f"📢 Join {label}", url=ch["invite_url"])])

    buttons.append([InlineKeyboardButton("✅ Done / Verify", callback_data=f"verify_{target_file}")])
    if is_test:
        buttons.append([InlineKeyboardButton("🔙 Back to File Manager", callback_data=f"fm:view:{target_file}")])
    markup = InlineKeyboardMarkup(buttons)

    custom_caption = await db.get_bot_setting("join_caption")
    caption = custom_caption or (
        "💡 <b>Join Required Channels & Groups</b>\n\n"
        f"Join all listed channels below to unlock <b>{html.escape(target_file.upper())}</b>, "
        "then press <b>✅ Done / Verify</b>."
    )
    if is_test:
        caption = "🧪 <b>[TEST PREVIEW — JOIN GATE]</b>\n\n" + caption

    chat_id = update.effective_chat.id
    if update.callback_query and update.callback_query.message and not is_test:
        try:
            await update.callback_query.message.edit_caption(
                caption=caption, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        except TelegramError:
            pass

    try:
        if JOIN_IMAGE:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=JOIN_IMAGE,
                caption=caption,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
            return
    except TelegramError:
        pass

    await context.bot.send_message(
        chat_id=chat_id,
        text=caption,
        reply_markup=markup,
        parse_mode=ParseMode.HTML,
    )


async def verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Verifies membership across all active DB channels and delivers the file."""
    query = update.callback_query
    user = update.effective_user

    parts = query.data.split("_", 1)
    file_name = parts[1] if len(parts) > 1 and parts[1] != "general" else "default"

    is_subscribed, missing = await check_user_subscription(context, user.id, file_name)
    if not is_subscribed:
        names = ", ".join(m.get("title") or m["invite_url"].rstrip("/").split("/")[-1] for m in missing)
        await query.answer(f"⚠️ Please join all required channels first: {names}", show_alert=True)
        return

    await query.answer("✅ Verified!")
    if query.message:
        try:
            await query.message.delete()
        except TelegramError:
            pass

    await deliver_file(update, context, file_name)


async def deliver_file(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    template_name: str = "default",
    is_test: bool = False,
):
    """Delivers a DB template (Telegram file_id or direct URL) with card and download tracking."""
    chat_id = update.effective_chat.id
    first_name = update.effective_user.first_name if update.effective_user else "there"
    requested = (template_name or "default").strip().lower()

    template = await _resolve_template_record(requested)

    # If user explicitly asked for a specific file that does not exist, tell them clearly
    if not template:
        if requested not in ("default", "general", ""):
            active_files = await db.get_all_templates(active_only=True)
            names = ", ".join(f"<code>{html.escape(f['name'])}</code>" for f in active_files[:10])
            hint = f"\n\n📂 Available files: {names}" if names else ""
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"❌ File <code>{html.escape(requested)}</code> was not found.{hint}",
                parse_mode=ParseMode.HTML,
            )
            return
        # Only use config.FILE_PATH if no default template exists in DB yet
        await _deliver_fallback_config_file(context.bot, chat_id, first_name)
        return

    if not template.get("is_active", True) and not is_test:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ <b>{html.escape(template['name'].upper())}</b> is currently disabled.",
            parse_mode=ParseMode.HTML,
        )
        return

    name = template["name"]
    version = template.get("version") or "1.0"
    changelog = template.get("changelog") or template.get("description") or "Verified release."
    dl_count = (template.get("download_count") or 0) + (0 if is_test else 1)

    prefix = "🧪 <b>[TEST DELIVERY]</b>\n" if is_test else ""
    widget_html = _build_download_widget_html(name, version, dl_count, changelog)
    fallback_card = (
        f"{prefix}📦 <b>{html.escape(name.upper())}</b> (v{html.escape(version)})\n"
        f"📝 {html.escape(changelog)}\n"
        f"📥 Downloads: <code>{dl_count:,}</code>"
    )
    await send_private_widget(context.bot, chat_id, widget_html, fallback_card, height=210)

    ftype = template.get("file_type") or "document"
    fid = template.get("file_id")
    furl = template.get("file_url")
    caption = f"🎉 {name} (v{version})"

    try:
        if ftype == "url" or (not fid and furl):
            try:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
                await context.bot.send_document(chat_id=chat_id, document=furl, caption=caption)
            except TelegramError:
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download File", url=furl)]])
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"📦 <b>{html.escape(name.upper())}</b> (v{html.escape(version)})\nTap below to download:",
                    reply_markup=kb,
                    parse_mode=ParseMode.HTML,
                )
        elif ftype == "document":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
            await context.bot.send_document(chat_id=chat_id, document=fid, caption=caption)
        elif ftype == "photo":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
            await context.bot.send_photo(chat_id=chat_id, photo=fid, caption=caption)
        elif ftype == "video":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
            await context.bot.send_video(chat_id=chat_id, video=fid, caption=caption)
        elif ftype == "audio":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VOICE)
            await context.bot.send_audio(chat_id=chat_id, audio=fid, caption=caption)

        if not is_test:
            await db.increment_download_count(name)
    except Exception as e:
        logger.error("Error delivering file %s: %s", name, e)
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"❌ Failed to deliver <code>{html.escape(name)}</code>: {html.escape(str(e))}",
            parse_mode=ParseMode.HTML,
        )


# ================= PUBLIC & ADMIN SLASH COMMANDS =================

async def getfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/getfile [name] — works in private chat or links to private chat from groups."""
    raw_name = _slugify(context.args[0]) if context.args else "default"

    if update.effective_chat.type != ChatType.PRIVATE:
        bot_user = context.bot.username
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📥 Download in Private Chat", url=f"https://t.me/{bot_user}?start=getfile_{raw_name}")]
        ])
        await update.message.reply_text("Tap below to download in private chat:", reply_markup=kb)
        return

    await db.log_private_user(update.effective_user.id)
    is_subscribed, _ = await check_user_subscription(context, update.effective_user.id, raw_name)
    if is_subscribed:
        await deliver_file(update, context, raw_name)
    else:
        await send_join_message(update, context, raw_name)


async def testfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/testfile [name] — Admin instant delivery test (bypasses channel check & stats)."""
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Use /testfile in private chat.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    name = _slugify(context.args[0]) if context.args else await db.get_default_file_name()
    await deliver_file(update, context, name, is_test=True)


async def setdefault_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /setdefault <existing_name>
    OR /setdefault url <https://...> [version]
    """
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Use /setdefault in private chat.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    if not context.args:
        current = await db.get_default_file_name()
        await update.message.reply_text(
            f"⭐ Current default file: <code>{html.escape(current)}</code>\n\n"
            f"Usage:\n"
            f"• <code>/setdefault &lt;file_name&gt;</code>\n"
            f"• <code>/setdefault url &lt;https://...&gt; [version]</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if context.args[0].lower() == "url" and len(context.args) >= 2:
        url = context.args[1].strip()
        ver = context.args[2] if len(context.args) > 2 else "1.0"
        await db.add_template(
            name="default",
            file_id=None,
            file_type="url",
            user_id=update.effective_user.id,
            version=ver,
            changelog="Manual URL default file",
            file_url=url,
        )
        await db.set_default_file_name("default")
        await update.message.reply_text(
            f"✅ Default file updated to URL (v{html.escape(ver)}):\n<code>{html.escape(url)}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    name = _slugify(context.args[0])
    tpl = await db.get_template(name)
    if not tpl:
        await update.message.reply_text(
            f"❌ File <code>{html.escape(name)}</code> does not exist. Use /files to view uploaded files.",
            parse_mode=ParseMode.HTML,
        )
        return

    await db.set_default_file_name(name)
    await update.message.reply_text(
        f"⭐ Default file is now <code>{html.escape(name)}</code> (v{html.escape(tpl.get('version') or '1.0')}).",
        parse_mode=ParseMode.HTML,
    )


async def delfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delfile <name> — Deletes a file from DB."""
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Use /delfile in private chat.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    if not context.args:
        await update.message.reply_text("Usage: <code>/delfile &lt;name&gt;</code>", parse_mode=ParseMode.HTML)
        return

    name = _slugify(context.args[0])
    tpl = await db.get_template(name)
    if not tpl:
        await update.message.reply_text(f"❌ File <code>{html.escape(name)}</code> not found.", parse_mode=ParseMode.HTML)
        return

    await db.delete_template(name)
    await update.message.reply_text(f"🗑 Deleted <code>{html.escape(name)}</code>.", parse_mode=ParseMode.HTML)


async def upload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Supports ALL 3 ways to upload/update a file:
    1. Reply to a file/photo/video: /upload <name> [version] [changelog]
    2. Send a file/photo/video with caption: /upload <name> [version] [changelog]
    3. Direct URL: /upload <name> <https://...> [version] [changelog]
    """
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if chat.type != ChatType.PRIVATE:
        await msg.reply_text("Please use /upload in a private chat.")
        return
    if not _is_admin_user(user.id):
        await _reject_non_admin(update)
        return

    raw_text = (msg.text or msg.caption or "").strip()
    parts = raw_text.split()
    args = parts[1:] if len(parts) > 1 else []

    # Check media on the message itself OR on the replied message
    file_id, file_type = _extract_media(msg)
    if not file_id and msg.reply_to_message:
        file_id, file_type = _extract_media(msg.reply_to_message)

    file_url = None
    if not args:
        await msg.reply_text(
            "📦 <b>How to Upload a File</b>\n\n"
            "<b>Method 1 (Caption):</b> Attach a file with caption:\n"
            "<code>/upload leafui 2.0 Dark mode fix</code>\n\n"
            "<b>Method 2 (Reply):</b> Reply to any file with:\n"
            "<code>/upload leafui 2.0 Dark mode fix</code>\n\n"
            "<b>Method 3 (Direct URL):</b>\n"
            "<code>/upload leafui https://example.com/file.zip 2.0</code>\n\n"
            "💡 Or use /files for the interactive Upload Wizard.",
            parse_mode=ParseMode.HTML,
        )
        return

    name = _slugify(args[0])
    if not name:
        await msg.reply_text("❌ File name must contain letters or numbers.")
        return

    rest = args[1:]
    if not file_id:
        # Check if second arg is a direct URL
        if rest and rest[0].startswith(("http://", "https://")):
            file_url = rest[0]
            file_type = "url"
            rest = rest[1:]
        else:
            await msg.reply_text(
                "❌ No file or URL detected.\n"
                "Attach a file with the caption, reply to a file, or pass an <code>https://</code> link.",
                parse_mode=ParseMode.HTML,
            )
            return

    version = rest[0] if len(rest) >= 1 else "1.0"
    changelog = " ".join(rest[1:]) if len(rest) >= 2 else None

    await db.add_template(
        name=name,
        file_id=file_id,
        file_type=file_type,
        user_id=user.id,
        version=version,
        changelog=changelog,
        file_url=file_url,
    )

    text, markup = await _build_file_detail_view(name, context.bot.username)
    await msg.reply_text(f"✅ <b>Saved!</b>\n\n{text}", reply_markup=markup, parse_mode=ParseMode.HTML)


# ================= INTERACTIVE FILE MANAGER (/files) =================

async def _build_files_list_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    files = await db.get_all_templates(active_only=False)
    default_name = await db.get_default_file_name()
    force_sub = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"
    active_chs = await db.get_required_channels(active_only=True)

    total = len(files)
    max_page = max(0, (total - 1) // FILES_PER_PAGE)
    page = max(0, min(page, max_page))
    slice_files = files[page * FILES_PER_PAGE : (page + 1) * FILES_PER_PAGE]

    text = (
        f"📂 <b>File Manager</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• Total files: <b>{total}</b>\n"
        f"• Default file: <code>{html.escape(default_name)}</code>\n"
        f"• Force-Sub: {'🔒 ON' if force_sub else '🔓 OFF'} ({len(active_chs)} active channels)\n\n"
    )
    if not files:
        text += "<i>No files uploaded yet. Tap ➕ Upload File below to add your first file.</i>"
    else:
        text += "Tap any file to inspect, test, replace, or set as default:"

    buttons = []
    for f in slice_files:
        star = "⭐ " if f["name"] == default_name else ""
        status = "" if f.get("is_active", True) else " [OFF]"
        ver = f.get("version") or "1.0"
        dls = f.get("download_count") or 0
        buttons.append([
            InlineKeyboardButton(
                f"{star}{f['name']} (v{ver}) • {dls} dl{status}",
                callback_data=f"fm:view:{f['name']}",
            )
        ])

    if total > FILES_PER_PAGE:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"fm:list:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{max_page + 1}", callback_data="fm:noop"))
        if page < max_page:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"fm:list:{page + 1}"))
        buttons.append(nav)

    buttons.append([
        InlineKeyboardButton("➕ Upload File", callback_data="fm:upload"),
        InlineKeyboardButton("📢 Channels", callback_data="fm:ch_list"),
    ])
    buttons.append([
        InlineKeyboardButton(
            "🔓 Disable Force-Sub" if force_sub else "🔒 Enable Force-Sub",
            callback_data="fm:toggle_global_sub",
        ),
        InlineKeyboardButton("📊 Stats", callback_data="fm:stats"),
    ])

    return text, InlineKeyboardMarkup(buttons)


async def _build_file_detail_view(name: str, bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    tpl = await db.get_template(name)
    if not tpl:
        return f"❌ File <code>{html.escape(name)}</code> not found.", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 Back to Files", callback_data="fm:list:0")]]
        )

    default_name = await db.get_default_file_name()
    is_default = tpl["name"] == default_name
    is_active = tpl.get("is_active", True)
    req_sub = tpl.get("require_sub", True)
    ver = tpl.get("version") or "1.0"
    changelog = tpl.get("changelog") or "—"
    dls = tpl.get("download_count") or 0
    ftype = tpl.get("file_type") or "document"
    share_link = f"https://t.me/{bot_username}?start=getfile_{tpl['name']}"

    text = (
        f"📦 <b>{html.escape(tpl['name'].upper())}</b> {'⭐ <i>(Default)</i>' if is_default else ''}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Version:</b> <code>v{html.escape(ver)}</code>\n"
        f"• <b>Type:</b> <code>{html.escape(ftype)}</code>\n"
        f"• <b>Status:</b> {'✅ Active' if is_active else '⛔ Disabled'}\n"
        f"• <b>Force-Sub:</b> {'🔒 Required' if req_sub else '🔓 Free (No Sub)'}\n"
        f"• <b>Downloads:</b> <code>{dls:,}</code>\n"
        f"• <b>Notes:</b> {html.escape(changelog[:160])}\n"
        f"• <b>Link:</b> <code>{share_link}</code>"
    )

    buttons = [
        [
            InlineKeyboardButton("🧪 Test Deliver", callback_data=f"fm:test:{name}"),
            InlineKeyboardButton("🚪 Test Join Gate", callback_data=f"fm:testgate:{name}"),
        ],
        [
            InlineKeyboardButton("🔄 Replace File", callback_data=f"fm:replace:{name}"),
            InlineKeyboardButton("✏️ Edit Ver/Notes", callback_data=f"fm:editver:{name}"),
        ],
        [
            InlineKeyboardButton(
                "⭐ Already Default" if is_default else "⭐ Set as Default",
                callback_data="fm:noop" if is_default else f"fm:setdefault:{name}",
            ),
            InlineKeyboardButton(
                "🔒 Sub: ON" if req_sub else "🔓 Sub: OFF",
                callback_data=f"fm:togglesub:{name}",
            ),
        ],
        [
            InlineKeyboardButton(
                "👁 Active" if is_active else "🚫 Disabled",
                callback_data=f"fm:toggleactive:{name}",
            ),
            InlineKeyboardButton("📢 Announce", callback_data=f"fm:announce:{name}"),
        ],
        [
            InlineKeyboardButton("🗑 Delete", callback_data=f"fm:delconfirm:{name}"),
            InlineKeyboardButton("🔙 Back", callback_data="fm:list:0"),
        ],
    ]
    return text, InlineKeyboardMarkup(buttons)


async def files_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/files — Opens the interactive File Manager in private chat."""
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Use /files in private chat with the bot.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    context.user_data.pop("fm_state", None)
    text, markup = await _build_files_list_view(0)
    await update.message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


# ================= CHANNEL / GROUP MANAGER (/channels) =================

async def _build_channels_view() -> tuple[str, InlineKeyboardMarkup]:
    channels = await db.get_required_channels(active_only=False)
    force_sub = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"

    text = (
        f"📢 <b>Required Channels & Groups</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• Global Force-Sub: {'🔒 <b>ENABLED</b>' if force_sub else '🔓 <b>DISABLED</b>'}\n"
        f"• Configured: <b>{len(channels)}</b>\n\n"
    )

    buttons = []
    if not channels:
        text += "<i>No channels configured — downloads are currently open to everyone.</i>"
    else:
        for ch in channels:
            icon = "✅" if ch["is_active"] else "⏸"
            title = html.escape(ch["title"] or str(ch["chat_id"]))
            text += f"{icon} <b>{title}</b> (<code>{ch['chat_id']}</code>)\n"
            buttons.append([
                InlineKeyboardButton(
                    f"{icon} {ch['title'] or ch['chat_id']}",
                    callback_data=f"fm:ch_toggle:{ch['chat_id']}",
                ),
                InlineKeyboardButton("🗑", callback_data=f"fm:ch_del:{ch['chat_id']}"),
            ])

    buttons.append([
        InlineKeyboardButton("➕ Add Channel/Group", callback_data="fm:ch_add"),
        InlineKeyboardButton("🩺 Check Bot Access", callback_data="fm:ch_check"),
    ])
    buttons.append([
        InlineKeyboardButton(
            "🔓 Turn Force-Sub OFF" if force_sub else "🔒 Turn Force-Sub ON",
            callback_data="fm:toggle_global_sub_ch",
        ),
        InlineKeyboardButton("📂 Files", callback_data="fm:list:0"),
    ])
    return text, InlineKeyboardMarkup(buttons)


async def channels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/channels — Opens the interactive Force-Sub Channel/Group Manager."""
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Use /channels in private chat.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    context.user_data.pop("fm_state", None)
    text, markup = await _build_channels_view()
    await update.message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def addchannel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/addchannel <chat_id_or_@username> [invite_url]"""
    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Use /addchannel in private chat.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    if not context.args:
        await update.message.reply_text(
            "Usage:\n"
            "• <code>/addchannel @mychannel</code>\n"
            "• <code>/addchannel -1001234567890 https://t.me/+InviteLink</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    raw_target = context.args[0].strip()
    custom_url = context.args[1].strip() if len(context.args) > 1 else None
    ok, result_msg = await _add_channel_helper(context, raw_target, custom_url, update.effective_user.id)
    await update.message.reply_text(result_msg, parse_mode=ParseMode.HTML)


async def delchannel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delchannel <chat_id>"""
    if update.effective_chat.type != ChatType.PRIVATE:
        return
    if not _is_admin_user(update.effective_user.id):
        await _reject_non_admin(update)
        return

    if not context.args:
        await update.message.reply_text("Usage: <code>/delchannel -1001234567890</code>", parse_mode=ParseMode.HTML)
        return
    try:
        cid = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Chat ID must be a number (e.g. <code>-1001234567890</code>).", parse_mode=ParseMode.HTML)
        return

    await db.remove_required_channel(cid)
    await update.message.reply_text(f"🗑 Removed channel <code>{cid}</code>.", parse_mode=ParseMode.HTML)


async def _add_channel_helper(
    context: ContextTypes.DEFAULT_TYPE,
    raw_target: str,
    custom_url: str | None,
    admin_id: int,
) -> tuple[bool, str]:
    target: int | str = int(raw_target) if raw_target.lstrip("-").isdigit() else raw_target
    if isinstance(target, str) and "t.me/" in target:
        handle = target.rstrip("/").split("/")[-1]
        if not handle.startswith("+"):
            target = f"@{handle}"

    try:
        chat_obj = await context.bot.get_chat(target)
        chat_id = chat_obj.id
        title = chat_obj.title or chat_obj.username or str(chat_id)
        invite_url = custom_url or (f"https://t.me/{chat_obj.username}" if chat_obj.username else chat_obj.invite_link)
        if not invite_url:
            return False, (
                f"⚠️ Resolved <b>{html.escape(title)}</b> (<code>{chat_id}</code>), "
                "but it's private — please include an invite link:\n"
                f"<code>/addchannel {chat_id} https://t.me/+YourInvite</code>"
            )
    except TelegramError as e:
        if isinstance(target, int) and custom_url:
            chat_id = target
            title = custom_url.rstrip("/").split("/")[-1]
            invite_url = custom_url
        else:
            return False, (
                f"❌ Could not access <code>{html.escape(str(raw_target))}</code>: {html.escape(str(e))}\n"
                "Make sure the bot is added as an <b>Administrator</b> in that channel/group."
            )

    await db.add_required_channel(chat_id, title, invite_url, admin_id)
    return True, (
        f"✅ Added <b>{html.escape(title)}</b>\n"
        f"• ID: <code>{chat_id}</code>\n"
        f"• URL: {html.escape(invite_url)}"
    )


# ================= CALLBACK HANDLER (fm:*) =================

async def file_manager_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = update.effective_user

    if not _is_admin_user(user.id):
        await query.answer("⛔ Admin only.", show_alert=True)
        return

    parts = query.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if action == "noop":
        await query.answer()
        return

    await query.answer()

    if action == "list":
        page = int(arg) if arg.isdigit() else 0
        context.user_data.pop("fm_state", None)
        text, markup = await _build_files_list_view(page)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "view":
        context.user_data.pop("fm_state", None)
        text, markup = await _build_file_detail_view(arg, context.bot.username)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "upload":
        context.user_data["fm_state"] = {"step": "await_upload_file"}
        await query.message.edit_text(
            "📤 <b>Upload New File</b>\n\n"
            "Send the <b>file / photo / video</b> now, OR paste a direct <code>https://</code> download URL.\n\n"
            "💡 <i>Optional:</i> Add a caption like <code>leafui 2.0 Fixed CSS</code> to save in one step.\n"
            "Send /cancel to abort.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="fm:list:0")]]),
            parse_mode=ParseMode.HTML,
        )

    elif action == "replace":
        context.user_data["fm_state"] = {"step": "await_replace_file", "name": arg}
        await query.message.edit_text(
            f"🔄 <b>Replace File: {html.escape(arg)}</b>\n\n"
            "Send the new <b>file / photo / video</b> or paste a new <code>https://</code> URL.\n"
            "<i>Optional caption:</i> <code>new_version changelog text</code>\n\n"
            "Send /cancel to abort.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"fm:view:{arg}")]]),
            parse_mode=ParseMode.HTML,
        )

    elif action == "editver":
        context.user_data["fm_state"] = {"step": "await_edit_ver", "name": arg}
        await query.message.edit_text(
            f"✏️ <b>Edit Version & Notes: {html.escape(arg)}</b>\n\n"
            "Send in this format:\n"
            "<code>2.1 | Added dark mode and speed fix</code>\n"
            "(or just send a version like <code>2.1</code>)\n\n"
            "Send /cancel to abort.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"fm:view:{arg}")]]),
            parse_mode=ParseMode.HTML,
        )

    elif action == "setdefault":
        await db.set_default_file_name(arg)
        text, markup = await _build_file_detail_view(arg, context.bot.username)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "togglesub":
        tpl = await db.get_template(arg)
        if tpl:
            await db.update_template_field(arg, "require_sub", not tpl.get("require_sub", True))
        text, markup = await _build_file_detail_view(arg, context.bot.username)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "toggleactive":
        tpl = await db.get_template(arg)
        if tpl:
            await db.update_template_field(arg, "is_active", not tpl.get("is_active", True))
        text, markup = await _build_file_detail_view(arg, context.bot.username)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "test":
        await deliver_file(update, context, arg, is_test=True)

    elif action == "testgate":
        await send_join_message(update, context, arg, is_test=True)

    elif action == "announce":
        tpl = await db.get_template(arg)
        channels = await db.get_required_channels(active_only=True)
        if not tpl or not channels:
            await query.message.reply_text("⚠️ Need an existing file and at least 1 active channel to announce.")
            return
        bot_user = context.bot.username
        ver = tpl.get("version") or "1.0"
        changelog = tpl.get("changelog") or ""
        announce_text = (
            f"🆕 <b>New Release Available!</b>\n\n"
            f"📦 <b>{html.escape(tpl['name'].upper())}</b> v{html.escape(ver)}\n"
        )
        if changelog:
            announce_text += f"\n✨ <b>What's new:</b>\n{html.escape(changelog)}\n"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📥 Download Now", url=f"https://t.me/{bot_user}?start=getfile_{tpl['name']}")]
        ])
        sent = 0
        for ch in channels:
            try:
                await context.bot.send_message(
                    chat_id=ch["chat_id"], text=announce_text, reply_markup=kb, parse_mode=ParseMode.HTML
                )
                sent += 1
            except TelegramError as e:
                logger.warning("Announce failed for %s: %s", ch["chat_id"], e)
        await query.message.reply_text(f"📢 Announced to {sent}/{len(channels)} active channels.")

    elif action == "delconfirm":
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Yes, Delete", callback_data=f"fm:del:{arg}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"fm:view:{arg}"),
            ]
        ])
        await query.message.edit_text(
            f"🗑 Permanently delete <code>{html.escape(arg)}</code>?",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )

    elif action == "del":
        await db.delete_template(arg)
        text, markup = await _build_files_list_view(0)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "toggle_global_sub":
        curr = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"
        await db.set_bot_setting("force_sub_enabled", "false" if curr else "true")
        text, markup = await _build_files_list_view(0)
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "toggle_global_sub_ch":
        curr = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"
        await db.set_bot_setting("force_sub_enabled", "false" if curr else "true")
        text, markup = await _build_channels_view()
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "ch_list":
        context.user_data.pop("fm_state", None)
        text, markup = await _build_channels_view()
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "ch_add":
        context.user_data["fm_state"] = {"step": "await_add_channel"}
        await query.message.edit_text(
            "➕ <b>Add Required Channel or Group</b>\n\n"
            "Send either:\n"
            "• <code>@channel_username</code>\n"
            "• <code>-1001234567890 https://t.me/+InviteLink</code>\n"
            "• Or <b>forward a post</b> from that channel here.\n\n"
            "<i>Make sure the bot is an admin in that channel/group!</i>",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="fm:ch_list")]]),
            parse_mode=ParseMode.HTML,
        )

    elif action == "ch_toggle":
        await db.toggle_required_channel(int(arg))
        text, markup = await _build_channels_view()
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "ch_del":
        await db.remove_required_channel(int(arg))
        text, markup = await _build_channels_view()
        await query.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)

    elif action == "ch_check":
        channels = await db.get_required_channels(active_only=False)
        lines = ["🩺 <b>Channel Bot-Access Check</b>\n"]
        bot_id = context.bot.id
        for ch in channels:
            title = html.escape(ch["title"] or str(ch["chat_id"]))
            try:
                member = await context.bot.get_chat_member(ch["chat_id"], bot_id)
                ok = member.status in ("administrator", "creator")
                lines.append(f"{'✅' if ok else '⚠️'} <b>{title}</b>: {member.status}")
            except TelegramError as e:
                lines.append(f"❌ <b>{title}</b>: {html.escape(str(e))}")
        if not channels:
            lines.append("<i>No channels configured.</i>")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Channels", callback_data="fm:ch_list")]])
        await query.message.edit_text("\n".join(lines), reply_markup=kb, parse_mode=ParseMode.HTML)

    elif action == "stats":
        text = await _build_dlstats_text()
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Files", callback_data="fm:list:0")]])
        await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


# ================= WIZARD & CAPTION INPUT HANDLERS =================

async def handle_private_file_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles private-chat media messages: support screenshots, /upload captions, and /files|/channels wizards."""
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    # Log private media DM into inbox storage (unless admin is in /upload or /files wizard)
    caption_raw = (msg.caption or "").strip()
    if not (_is_admin_user(user.id) and (caption_raw.lower().startswith("/upload") or context.user_data.get("fm_state"))):
        media_kind = "photo" if msg.photo else ("video" if msg.video else ("audio" if msg.audio else "document"))
        try:
            await db.save_group_message(
                chat_id=user.id,
                chat_title=f"DM: {user.full_name or user.username or user.id}",
                msg_id=msg.message_id,
                user_id=user.id,
                sender_name=user.full_name or str(user.id),
                username=user.username,
                text=caption_raw or f"[{media_kind}]",
                media_type=media_kind,
                is_bot=False,
            )
        except Exception:
            pass

    # 1. Support Mode media (available to all users)
    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False
        caption_html = html.escape(msg.caption or "(no caption)")
        ticket_text = (
            f"🎧 <b>New Support Ticket (Media)</b>\n"
            f"• <b>User:</b> {user.mention_html()} (<code>{user.id}</code>)\n"
            f"• <b>Caption:</b> {caption_html}\n\n"
            f"<i>Reply using:</i> <code>/replyuser {user.id} Your answer</code>"
        )
        for admin_id in ADMIN_USER_IDS:
            try:
                await msg.copy(chat_id=admin_id, caption=ticket_text, parse_mode=ParseMode.HTML)
            except TelegramError:
                try:
                    await msg.forward(chat_id=admin_id)
                    await context.bot.send_message(admin_id, ticket_text, parse_mode=ParseMode.HTML)
                except TelegramError:
                    pass
        await msg.reply_text("✅ Your screenshot/file has been sent to support. We'll reply soon!")
        return

    if not _is_admin_user(user.id):
        return

    caption = (msg.caption or "").strip()
    if caption.lower().startswith("/upload"):
        await upload_command(update, context)
        return

    state = context.user_data.get("fm_state")
    if not state:
        return

    step = state.get("step")
    if step == "await_add_channel":
        origin = getattr(msg, "forward_origin", None)
        if origin and getattr(origin, "type", "") == "channel" and getattr(origin, "chat", None):
            target = str(origin.chat.id)
            custom_url = f"https://t.me/{origin.chat.username}" if origin.chat.username else None
            ok, result = await _add_channel_helper(context, target, custom_url, user.id)
            if ok:
                context.user_data.pop("fm_state", None)
                ch_text, markup = await _build_channels_view()
                await msg.reply_text(f"{result}\n\n{ch_text}", reply_markup=markup, parse_mode=ParseMode.HTML)
            else:
                await msg.reply_text(result, parse_mode=ParseMode.HTML)
        return

    file_id, file_type = _extract_media(msg)
    if not file_id:
        return
    if step == "await_upload_file":
        if caption:
            parts = caption.split()
            name = _slugify(parts[0])
            version = parts[1] if len(parts) > 1 else "1.0"
            changelog = " ".join(parts[2:]) if len(parts) > 2 else None
            if name:
                context.user_data.pop("fm_state", None)
                await db.add_template(name, file_id, file_type, user.id, version=version, changelog=changelog)
                text, markup = await _build_file_detail_view(name, context.bot.username)
                await msg.reply_text(f"✅ <b>Uploaded!</b>\n\n{text}", reply_markup=markup, parse_mode=ParseMode.HTML)
                return

        context.user_data["fm_state"] = {
            "step": "await_upload_meta",
            "file_id": file_id,
            "file_type": file_type,
            "file_url": None,
        }
        await msg.reply_text(
            "✅ File received! Now send the <b>name</b> (and optional version + notes):\n"
            "Example: <code>leafui 2.0 Initial release</code>",
            parse_mode=ParseMode.HTML,
        )

    elif step == "await_replace_file":
        name = state["name"]
        tpl = await db.get_template(name)
        version = (tpl.get("version") if tpl else "1.0") or "1.0"
        changelog = tpl.get("changelog") if tpl else None
        if caption:
            parts = caption.split()
            version = parts[0]
            if len(parts) > 1:
                changelog = " ".join(parts[1:])

        context.user_data.pop("fm_state", None)
        await db.add_template(name, file_id, file_type, user.id, version=version, changelog=changelog)
        text, markup = await _build_file_detail_view(name, context.bot.username)
        await msg.reply_text(f"✅ <b>File replaced!</b>\n\n{text}", reply_markup=markup, parse_mode=ParseMode.HTML)


async def handle_file_manager_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Processes text/forwarded inputs when an admin is inside a /files or /channels wizard.
    Returns True if consumed, False otherwise.
    """
    state = context.user_data.get("fm_state")
    user = update.effective_user
    msg = update.effective_message
    if not state or not user or not _is_admin_user(user.id):
        return False

    step = state.get("step")
    text = (msg.text or "").strip()

    if step == "await_upload_file" and text.startswith(("http://", "https://")):
        parts = text.split()
        url = parts[0]
        context.user_data["fm_state"] = {
            "step": "await_upload_meta",
            "file_id": None,
            "file_type": "url",
            "file_url": url,
        }
        await msg.reply_text(
            "✅ URL received! Now send the <b>name</b> (and optional version + notes):\n"
            "Example: <code>leafui 2.0 GitHub release</code>",
            parse_mode=ParseMode.HTML,
        )
        return True

    if step == "await_upload_meta":
        parts = text.split()
        name = _slugify(parts[0]) if parts else ""
        if not name:
            await msg.reply_text("❌ Please send a valid name (letters/numbers).")
            return True
        version = parts[1] if len(parts) > 1 else "1.0"
        changelog = " ".join(parts[2:]) if len(parts) > 2 else None
        context.user_data.pop("fm_state", None)
        await db.add_template(
            name=name,
            file_id=state.get("file_id"),
            file_type=state.get("file_type", "document"),
            user_id=user.id,
            version=version,
            changelog=changelog,
            file_url=state.get("file_url"),
        )
        detail, markup = await _build_file_detail_view(name, context.bot.username)
        await msg.reply_text(f"✅ <b>Saved!</b>\n\n{detail}", reply_markup=markup, parse_mode=ParseMode.HTML)
        return True

    if step == "await_replace_file" and text.startswith(("http://", "https://")):
        name = state["name"]
        parts = text.split()
        url = parts[0]
        tpl = await db.get_template(name)
        version = parts[1] if len(parts) > 1 else (tpl.get("version") if tpl else "1.0")
        changelog = " ".join(parts[2:]) if len(parts) > 2 else (tpl.get("changelog") if tpl else None)
        context.user_data.pop("fm_state", None)
        await db.add_template(name, None, "url", user.id, version=version, changelog=changelog, file_url=url)
        detail, markup = await _build_file_detail_view(name, context.bot.username)
        await msg.reply_text(f"✅ <b>Replaced with URL!</b>\n\n{detail}", reply_markup=markup, parse_mode=ParseMode.HTML)
        return True

    if step == "await_edit_ver":
        name = state["name"]
        if "|" in text:
            ver, notes = [p.strip() for p in text.split("|", 1)]
            await db.update_template_field(name, "version", ver)
            await db.update_template_field(name, "changelog", notes)
        else:
            await db.update_template_field(name, "version", text)
        context.user_data.pop("fm_state", None)
        detail, markup = await _build_file_detail_view(name, context.bot.username)
        await msg.reply_text(f"✅ <b>Updated!</b>\n\n{detail}", reply_markup=markup, parse_mode=ParseMode.HTML)
        return True

    if step == "await_add_channel":
        # Support forwarded channel post
        origin = getattr(msg, "forward_origin", None)
        if origin and getattr(origin, "type", "") == "channel" and getattr(origin, "chat", None):
            target = str(origin.chat.id)
            custom_url = f"https://t.me/{origin.chat.username}" if origin.chat.username else None
        else:
            parts = text.split()
            if not parts:
                return True
            target = parts[0]
            custom_url = parts[1] if len(parts) > 1 else None

        ok, result = await _add_channel_helper(context, target, custom_url, user.id)
        if ok:
            context.user_data.pop("fm_state", None)
            ch_text, markup = await _build_channels_view()
            await msg.reply_text(f"{result}\n\n{ch_text}", reply_markup=markup, parse_mode=ParseMode.HTML)
        else:
            await msg.reply_text(result, parse_mode=ParseMode.HTML)
        return True

    return False


# ================= DOWNLOAD STATS =================

async def _build_dlstats_text() -> str:
    total = await db.get_total_downloads()
    templates = await db.get_all_templates(active_only=False)
    default_name = await db.get_default_file_name()

    text = (
        f"📈 <b>Download Statistics</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📦 Total Downloads: <b>{total:,}</b>\n\n"
    )
    if templates:
        for t in templates:
            star = "⭐ " if t["name"] == default_name else ""
            ver = t.get("version") or "1.0"
            dls = t.get("download_count") or 0
            status = "" if t.get("is_active", True) else " (OFF)"
            text += f"• {star}<b>{html.escape(t['name'])}</b> v{html.escape(ver)} — <code>{dls:,}</code> downloads{status}\n"
    else:
        text += "<i>No files uploaded yet.</i>"
    return text


async def dlstats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows download statistics. Admin only."""
    user = update.effective_user
    if update.effective_chat.type != ChatType.PRIVATE:
        try:
            admins = await context.bot.get_chat_administrators(update.effective_chat.id)
            if user.id not in {a.user.id for a in admins} and not _is_admin_user(user.id):
                await update.message.reply_text("⛔ Only admins can use this command.")
                return
        except Exception:
            if not _is_admin_user(user.id):
                return
    elif not _is_admin_user(user.id):
        await _reject_non_admin(update)
        return

    text = await _build_dlstats_text()
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)
