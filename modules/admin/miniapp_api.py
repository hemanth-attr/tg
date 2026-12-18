import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, time as dt_time, timezone
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import request, jsonify, Response
from telegram import (
    Bot,
    Update,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    WebAppInfo,
    MenuButtonWebApp,
    ReplyParameters,
    ReactionTypeEmoji,
    ReactionTypeCustomEmoji,
)
from telegram.constants import ParseMode, ChatAction
from telegram.ext import ContextTypes
from telegram.error import TelegramError, BadRequest, RetryAfter

try:
    from telegram.constants import ReactionEmoji
    ALL_STANDARD_REACTIONS = [e.value for e in ReactionEmoji]
except ImportError:
    ALL_STANDARD_REACTIONS = [
        "👍", "👎", "❤️", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱",
        "🤬", "😢", "🎉", "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡",
        "🥱", "🥴", "😍", "🐳", "❤️‍🔥", "🌚", "🌭", "💯", "🤣", "⚡",
        "🍌", "🏆", "💔", "🤨", "😐", "🍓", "🍾", "💋", "🖕", "😈",
        "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈", "😇", "😨",
        "🤝", "✍️", "🤗", "🫡", "🎅", "🎄", "☃️", "💅", "🤪", "🗿",
        "🆒", "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂️",
        "🤷", "🤷‍♀️", "😡",
    ]

import database as db
from config import TOKEN, ADMIN_USER_IDS, WEBHOOK_URL, CHANNEL_DATA, JOIN_IMAGE, FILE_PATH
from modules.admin.audit import log_action, get_audit_logs
from modules.admin.ai_assistant import _calculate_trust_score
from modules.content.file_delivery import send_private_widget, _build_download_widget_html

logger = logging.getLogger(__name__)

# ==============================================================================
# EASY CUSTOMIZATION: PREFERRED REACTION EMOJIS & SETTINGS SCHEMA
# ==============================================================================
PREFERRED_EMOJIS = ["🔥", "👍", "❤️", "😂", "👏", "🎉", "🤔", "💯"]


def _prioritize_emojis(emojis: list[str]) -> list[str]:
    pref = [e for e in PREFERRED_EMOJIS if e in emojis]
    rest = [e for e in emojis if e not in PREFERRED_EMOJIS]
    return pref + rest


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", (name or "").strip().lower().replace(" ", "_"))[:32]


SETTINGS_SCHEMA = [
    {
        "section": "Moderation & Anti-Spam",
        "fields": [
            {"key": "private_warnings", "label": "Private Warnings (User + Admins Only)", "desc": "Show warnings privately instead of publicly in the group", "type": "bool"},
            {"key": "strict_mode", "label": "Strict New-User Mode", "desc": "Stricter checks on a user's first messages", "type": "bool"},
            {"key": "ml_mode", "label": "ML Spam Filter", "desc": "Use machine learning spam classifier", "type": "bool"},
            {"key": "raid_protection", "label": "Raid Protection", "desc": "Auto-lockdown during mass joins", "type": "bool"},
            {"key": "media_flood_protection", "label": "Media Flood Protection", "desc": "Block rapid media/sticker spam", "type": "bool"},
            {"key": "username_required", "label": "Require @Username", "desc": "Warn users without a public username", "type": "bool"},
            {"key": "human_verify_enabled", "label": "Human Verification (Math Captcha)", "desc": "Delete unverified users' messages until they solve a quick addition check", "type": "bool"},
            {"key": "human_verify_interval_days", "label": "Re-Verify Every (Days)", "desc": "1 = daily, 7 = weekly, etc.", "type": "int", "min": 1, "max": 365},
            {"key": "auto_reaction", "label": "Auto-Reactions", "desc": "React to admin & channel posts", "type": "bool"},
            {"key": "link_mode", "label": "Link Filtering", "type": "select", "options": ["normal", "strict", "allow"]},
            {"key": "spam_action", "label": "Default Spam Action", "type": "select", "options": ["warn", "delete_warn", "mute", "ban", "delete"]},
            {"key": "flood_threshold", "label": "Flood Msg Count", "type": "int", "min": 2, "max": 20},
            {"key": "flood_interval", "label": "Flood Window (sec)", "type": "int", "min": 2, "max": 60},
            {"key": "raid_threshold", "label": "Raid Join Count", "type": "int", "min": 3, "max": 100},
            {"key": "raid_window", "label": "Raid Window (sec)", "type": "int", "min": 10, "max": 300},
        ],
    },
    {
        "section": "Welcome & Leave",
        "fields": [
            {"key": "welcome_enabled", "label": "Welcome Messages", "type": "bool"},
            {"key": "welcome_message", "label": "Welcome Template", "desc": "Placeholders: {first}, {username}, {group}", "type": "textarea"},
            {"key": "welcome_auto_delete", "label": "Welcome Auto-Delete (sec)", "desc": "0 = never delete", "type": "int", "min": 0, "max": 3600},
            {"key": "leave_enabled", "label": "Leave Messages", "type": "bool"},
            {"key": "leave_message", "label": "Leave Template", "desc": "Placeholders: {first}, {username}, {group}", "type": "textarea"},
            {"key": "leave_auto_delete", "label": "Leave Auto-Delete (sec)", "desc": "0 = never delete", "type": "int", "min": 0, "max": 3600},
        ],
    },
    {
        "section": "Community (XP & Reputation)",
        "fields": [
            {"key": "xp_enabled", "label": "XP & Leveling System", "type": "bool"},
            {"key": "xp_notifications", "label": "Level-Up & Badge Alerts", "type": "bool"},
            {"key": "reputation_enabled", "label": "Reputation (+rep / thanks)", "type": "bool"},
            {"key": "xp_per_message", "label": "XP per Message", "type": "int", "min": 1, "max": 50},
            {"key": "xp_cooldown", "label": "XP Cooldown (sec)", "type": "int", "min": 5, "max": 600},
        ],
    },
]


def _get_miniapp_url() -> str | None:
    if not WEBHOOK_URL:
        return None
    return f"{WEBHOOK_URL.rstrip('/')}/miniapp"


def verify_admin_init_data(init_data: str) -> dict | None:
    """Validates Telegram WebApp initData HMAC-SHA256 signature and checks ADMIN_USER_IDS."""
    if not init_data:
        logger.warning("Mini App auth failed: empty initData")
        return None
    if not TOKEN or not ADMIN_USER_IDS:
        logger.warning("Mini App auth failed: TOKEN or ADMIN_IDS is empty")
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(parsed.get("auth_date", "0"))
        if abs(time.time() - auth_date) > 86400:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user = json.loads(parsed.get("user", "{}"))
        if int(user.get("id", 0)) not in ADMIN_USER_IDS:
            return None
        return user
    except Exception as e:
        logger.warning("Mini App auth rejected: %s", e)
        return None


async def setup_admin_menu_buttons(bot: Bot):
    """Sets a permanent 'Admin' WebApp menu button ONLY in private chats with ADMIN_USER_IDS."""
    miniapp_url = _get_miniapp_url()
    if not miniapp_url or not ADMIN_USER_IDS:
        return

    menu_btn = MenuButtonWebApp(text="Admin", web_app=WebAppInfo(url=miniapp_url))
    for admin_id in ADMIN_USER_IDS:
        try:
            await bot.set_chat_menu_button(chat_id=admin_id, menu_button=menu_btn)
            logger.info("Set private Admin menu button for admin %s.", admin_id)
        except TelegramError as e:
            logger.warning("Could not set menu button for admin %s: %s", admin_id, e)


async def inbox_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Opens the Admin Mini App from private chat (ADMIN_USER_IDS only)."""
    user = update.effective_user
    if not user or user.id not in ADMIN_USER_IDS:
        return

    miniapp_url = _get_miniapp_url()
    if not miniapp_url:
        await update.message.reply_text("❌ WEBHOOK_URL is not configured.")
        return

    try:
        await context.bot.set_chat_menu_button(
            chat_id=user.id,
            menu_button=MenuButtonWebApp(text="Admin", web_app=WebAppInfo(url=miniapp_url)),
        )
    except TelegramError:
        pass

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚡ Open Admin Control Center", web_app=WebAppInfo(url=miniapp_url))]
    ])
    await update.message.reply_text(
        "Tap below (or use the permanent **Admin** button next to your text bar):",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


_tz_name = os.getenv("BOT_TIMEZONE", "Asia/Kolkata")
try:
    _BOT_TZ = ZoneInfo(_tz_name)
except ZoneInfoNotFoundError:
    _BOT_TZ = timezone(timedelta(hours=5, minutes=30)) if _tz_name == "Asia/Kolkata" else timezone.utc


async def _execute_scheduled_post(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data
    if isinstance(data, dict):
        msg_text = data.get("text", "")
        ann_id = data.get("id")
        ann_type = data.get("type")
    else:
        msg_text = str(data)
        ann_id = None
        ann_type = None
    try:
        await context.bot.send_message(chat_id=job.chat_id, text=msg_text)
    except Exception as e:
        logger.error("Scheduled announcement failed for %s: %s", job.chat_id, e)
    if ann_type == "once" and ann_id is not None:
        try:
            await db.remove_announcement(ann_id)
        except Exception as e:
            logger.warning("Failed to remove one-time announcement %s: %s", ann_id, e)


def _parse_inline_buttons(raw: str) -> InlineKeyboardMarkup | None:
    if not raw or not raw.strip():
        return None
    rows = []
    for line in raw.strip().splitlines():
        if "|" not in line:
            continue
        label, url = [p.strip() for p in line.split("|", 1)]
        if label and url.startswith(("http://", "https://", "tg://")):
            rows.append([InlineKeyboardButton(label, url=url)])
    return InlineKeyboardMarkup(rows) if rows else None


async def _announce_template_to_channels(bot: Bot, tpl: dict) -> tuple[int, int]:
    """Announces a template release with a deep-link download button to all active DB channels."""
    channels = await db.get_required_channels(active_only=True)
    if not channels:
        return 0, 0
    ver = tpl.get("version") or "1.0"
    changelog = tpl.get("changelog") or ""
    note = (
        f"🆕 <b>New Release Available!</b>\n\n"
        f"📦 <b>{html.escape(tpl['name'].upper())}</b> v{html.escape(ver)}\n"
    )
    if changelog:
        note += f"\n✨ <b>What's new:</b>\n{html.escape(changelog)}\n"

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📥 Download Now", url=f"https://t.me/{bot.username}?start=getfile_{tpl['name']}")]
    ])
    sent = 0
    for ch in channels:
        try:
            await bot.send_message(chat_id=ch["chat_id"], text=note, reply_markup=kb, parse_mode=ParseMode.HTML)
            sent += 1
        except TelegramError as e:
            logger.warning("Channel announce failed for %s: %s", ch["chat_id"], e)
    return sent, len(channels)


async def _send_test_delivery_to_admin(bot: Bot, admin_id: int, name: str):
    """Sends a test delivery (card + file/URL) directly to the admin's DM without incrementing stats."""
    tpl = await db.get_template(name)
    if not tpl:
        raise ValueError(f"Template '{name}' not found")

    ver = tpl.get("version") or "1.0"
    changelog = tpl.get("changelog") or tpl.get("description") or "Verified release."
    dl_count = tpl.get("download_count") or 0

    widget_html = _build_download_widget_html(tpl["name"], ver, dl_count, changelog)
    fallback_card = (
        f"🧪 <b>[TEST DELIVERY]</b>\n"
        f"📦 <b>{html.escape(tpl['name'].upper())}</b> (v{html.escape(ver)})\n"
        f"📝 {html.escape(changelog)}\n"
        f"📥 Downloads: <code>{dl_count:,}</code>"
    )
    await send_private_widget(bot, admin_id, widget_html, fallback_card, height=210)

    ftype = tpl.get("file_type") or "document"
    fid = tpl.get("file_id")
    furl = tpl.get("file_url")
    caption = f"🧪 [TEST] {tpl['name']} (v{ver})"

    if ftype == "url" or (not fid and furl):
        try:
            await bot.send_chat_action(chat_id=admin_id, action=ChatAction.UPLOAD_DOCUMENT)
            await bot.send_document(chat_id=admin_id, document=furl, caption=caption)
        except TelegramError:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Download File", url=furl)]])
            await bot.send_message(
                chat_id=admin_id,
                text=f"🧪 <b>[TEST] {html.escape(tpl['name'].upper())}</b> (v{html.escape(ver)})\nTap below to download:",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
    elif ftype == "photo":
        await bot.send_photo(chat_id=admin_id, photo=fid, caption=caption)
    elif ftype == "video":
        await bot.send_video(chat_id=admin_id, video=fid, caption=caption)
    elif ftype == "audio":
        await bot.send_audio(chat_id=admin_id, audio=fid, caption=caption)
    else:
        await bot.send_document(chat_id=admin_id, document=fid, caption=caption)


async def _send_test_gate_to_admin(bot: Bot, admin_id: int, name: str):
    """Sends a live Join Gate preview to the admin's DM."""
    channels = await db.get_required_channels(active_only=True)
    buttons = [
        [InlineKeyboardButton(f"📢 Join {ch['title'] or f'Channel {i+1}'}", url=ch["invite_url"])]
        for i, ch in enumerate(channels)
    ]
    buttons.append([InlineKeyboardButton("✅ Done / Verify", callback_data=f"verify_{name}")])
    markup = InlineKeyboardMarkup(buttons)

    custom_caption = await db.get_bot_setting("join_caption")
    caption = "🧪 <b>[TEST PREVIEW — JOIN GATE]</b>\n\n" + (
        custom_caption
        or f"💡 Join all required channels below to unlock <b>{html.escape(name.upper())}</b>, then press <b>✅ Done / Verify</b>."
    )
    try:
        if JOIN_IMAGE:
            await bot.send_photo(chat_id=admin_id, photo=JOIN_IMAGE, caption=caption, reply_markup=markup, parse_mode=ParseMode.HTML)
            return
    except TelegramError:
        pass
    await bot.send_message(chat_id=admin_id, text=caption, reply_markup=markup, parse_mode=ParseMode.HTML)


def register_miniapp_routes(flask_app, ptb_app, main_loop: asyncio.AbstractEventLoop):
    """Attaches the Mini App page and all authenticated JSON API endpoints to Flask."""
    reactions_cache: dict[int, tuple[float, dict]] = {}

    def run_async(coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, main_loop).result(timeout=timeout)

    def require_admin():
        return verify_admin_init_data(request.headers.get("X-Telegram-Init-Data", ""))

    @flask_app.route("/miniapp", methods=["GET"])
    def serve_miniapp():
        return Response(MINIAPP_HTML, mimetype="text/html")

    # ================= GROUPS & REACTIONS =================

    @flask_app.route("/api/groups", methods=["GET"])
    def api_groups():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403

        async def _load():
            rows = await db.get_recent_groups()
            req_channels = await db.get_required_channels(active_only=False)
            groups = [
                {
                    "chat_id": r["chat_id"],
                    "chat_title": r["chat_title"] or str(r["chat_id"]),
                    "msg_count": r["msg_count"],
                }
                for r in rows if int(r["chat_id"]) < 0
            ]
            private_chats = [
                {
                    "chat_id": r["chat_id"],
                    "chat_title": r["chat_title"] or f"DM: {r['chat_id']}",
                    "msg_count": r["msg_count"],
                }
                for r in rows if int(r["chat_id"]) > 0
            ]
            if req_channels:
                channels = [
                    {"chat_id": c["chat_id"], "chat_title": f"Channel: {c['title'] or c['chat_id']}"}
                    for c in req_channels
                ]
            else:
                channels = [
                    {"chat_id": cid, "chat_title": f"Channel: @{url.rstrip('/').split('/')[-1]}"}
                    for cid, url in CHANNEL_DATA.items()
                ]
            return {"groups": groups, "private_chats": private_chats, "channels": channels}

        return jsonify(run_async(_load()))

    @flask_app.route("/api/reactions", methods=["GET"])
    def api_reactions():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        try:
            chat_id = int(request.args.get("chat_id", ""))
        except ValueError:
            return jsonify({"error": "Invalid chat_id"}), 400

        force = request.args.get("refresh") == "1"
        cached = reactions_cache.get(chat_id)
        if not force and cached and (time.time() - cached[0] < 300):
            return jsonify(cached[1])

        async def _fetch():
            chat_info = await ptb_app.bot.get_chat(chat_id)
            avail = getattr(chat_info, "available_reactions", None)

            if not avail:
                return {
                    "mode": "all",
                    "emojis": _prioritize_emojis(ALL_STANDARD_REACTIONS),
                    "raw_count": 0,
                }

            emojis = [r.emoji for r in avail if isinstance(r, ReactionTypeEmoji)]
            if not emojis:
                return {
                    "mode": "fallback_all",
                    "emojis": _prioritize_emojis(ALL_STANDARD_REACTIONS),
                    "raw_count": len(avail),
                }

            return {
                "mode": "restricted",
                "emojis": _prioritize_emojis(emojis),
                "raw_count": len(avail),
            }

        try:
            payload = run_async(_fetch())
            reactions_cache[chat_id] = (time.time(), payload)
            return jsonify(payload)
        except TelegramError as e:
            logger.warning("get_chat failed for %s: %s; returning default reactions", chat_id, e)
            return jsonify({
                "mode": "fallback_all",
                "emojis": _prioritize_emojis(ALL_STANDARD_REACTIONS),
                "raw_count": 0,
            })

    # ================= INBOX MESSAGES =================

    @flask_app.route("/api/messages", methods=["GET"])
    def api_messages():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        try:
            chat_id = int(request.args.get("chat_id", ""))
        except ValueError:
            return jsonify({"error": "Invalid chat_id"}), 400

        rows = run_async(db.get_recent_group_messages(chat_id, limit=80))
        messages = [
            {
                "msg_id": r["msg_id"],
                "user_id": r["user_id"],
                "sender_name": r["sender_name"] or "User",
                "username": r["username"] or "",
                "text": r["text"] or "",
                "media_type": r["media_type"] or "",
                "reply_to_msg_id": r["reply_to_msg_id"],
                "reply_to_preview": r["reply_to_preview"] or "",
                "is_bot": bool(r["is_bot"]),
                "time": r["created_at"].strftime("%H:%M") if r["created_at"] else "",
            }
            for r in rows
        ]
        return jsonify({"messages": messages})

    @flask_app.route("/api/reply", methods=["POST"])
    def api_reply():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403

        is_multipart = (request.content_type or "").startswith("multipart/form-data")
        if is_multipart:
            data = request.form
            media_file = request.files.get("media")
        else:
            data = request.get_json(silent=True) or {}
            media_file = None

        chat_id = data.get("chat_id")
        chat_title = data.get("chat_title", "")
        text = (data.get("text") or "").strip()
        reply_to_msg_id = data.get("reply_to_msg_id") or None
        reply_to_preview = data.get("reply_to_preview") or None
        use_html = str(data.get("use_html", "true")).lower() in ("1", "true", "yes")
        buttons_raw = data.get("buttons", "")
        reply_markup = _parse_inline_buttons(buttons_raw)
        private_user_id = data.get("private_user_id") or None
        private_user_name = (data.get("private_user_name") or "").strip()

        if not chat_id or (not text and not media_file):
            return jsonify({"error": "Provide a message or attach a file"}), 400

        file_bytes = media_file.read() if media_file else None
        filename = media_file.filename if media_file else None
        mimetype = (media_file.mimetype or "") if media_file else ""

        async def _send():
            cid = int(chat_id)
            parse_mode = "HTML" if use_html else None

            if private_user_id:
                target_uid = int(private_user_id)
                dm_kwargs = {"chat_id": target_uid}
                if reply_markup:
                    dm_kwargs["reply_markup"] = reply_markup
                try:
                    if file_bytes:
                        inp = InputFile(io.BytesIO(file_bytes), filename=filename or "file")
                        if text:
                            dm_kwargs["caption"] = text
                            if parse_mode:
                                dm_kwargs["parse_mode"] = parse_mode
                        if mimetype.startswith("image/"):
                            sent = await ptb_app.bot.send_photo(photo=inp, **dm_kwargs)
                        elif mimetype.startswith("video/"):
                            sent = await ptb_app.bot.send_video(video=inp, **dm_kwargs)
                        elif mimetype.startswith("audio/"):
                            sent = await ptb_app.bot.send_audio(audio=inp, **dm_kwargs)
                        else:
                            sent = await ptb_app.bot.send_document(document=inp, **dm_kwargs)
                    else:
                        dm_kwargs["text"] = text
                        if parse_mode:
                            dm_kwargs["parse_mode"] = parse_mode
                        sent = await ptb_app.bot.send_message(**dm_kwargs)
                    return sent.message_id
                except TelegramError:
                    # Fallback: send an ephemeral message inside the group visible only to target_uid (Bot API 10.2+)
                    eph_kw = {
                        "chat_id": cid,
                        "api_kwargs": {"ephemeral_message_parameters": {"receiver_user_id": target_uid}},
                    }
                    if reply_markup:
                        eph_kw["reply_markup"] = reply_markup
                    if reply_to_msg_id:
                        eph_kw["reply_parameters"] = ReplyParameters(
                            message_id=int(reply_to_msg_id), allow_sending_without_reply=True
                        )
                    if file_bytes:
                        inp = InputFile(io.BytesIO(file_bytes), filename=filename or "file")
                        if text:
                            eph_kw["caption"] = text
                            if parse_mode:
                                eph_kw["parse_mode"] = parse_mode
                        if mimetype.startswith("image/"):
                            sent = await ptb_app.bot.send_photo(photo=inp, **eph_kw)
                        elif mimetype.startswith("video/"):
                            sent = await ptb_app.bot.send_video(video=inp, **eph_kw)
                        elif mimetype.startswith("audio/"):
                            sent = await ptb_app.bot.send_audio(audio=inp, **eph_kw)
                        else:
                            sent = await ptb_app.bot.send_document(document=inp, **eph_kw)
                    else:
                        eph_kw["text"] = text
                        if parse_mode:
                            eph_kw["parse_mode"] = parse_mode
                        sent = await ptb_app.bot.send_message(**eph_kw)
                    return sent.message_id

            kwargs = {"chat_id": cid}
            if reply_markup:
                kwargs["reply_markup"] = reply_markup
            if reply_to_msg_id:
                kwargs["reply_parameters"] = ReplyParameters(
                    message_id=int(reply_to_msg_id), allow_sending_without_reply=True
                )
            parse_mode = "HTML" if use_html else None

            if file_bytes:
                async def _send_media(pm):
                    inp = InputFile(io.BytesIO(file_bytes), filename=filename or "file")
                    send_kw = dict(kwargs)
                    if text:
                        send_kw["caption"] = text
                        if pm:
                            send_kw["parse_mode"] = pm
                    if mimetype.startswith("image/"):
                        return await ptb_app.bot.send_photo(photo=inp, **send_kw), "photo"
                    if mimetype.startswith("video/"):
                        return await ptb_app.bot.send_video(video=inp, **send_kw), "video"
                    if mimetype.startswith("audio/"):
                        return await ptb_app.bot.send_audio(audio=inp, **send_kw), "audio"
                    return await ptb_app.bot.send_document(document=inp, **send_kw), f"file: {filename or 'document'}"

                try:
                    sent, m_type = await _send_media(parse_mode)
                except BadRequest as e:
                    if parse_mode and "can't parse entities" in str(e).lower():
                        sent, m_type = await _send_media(None)
                    else:
                        raise
            else:
                kwargs["text"] = text
                if parse_mode:
                    kwargs["parse_mode"] = parse_mode
                try:
                    sent = await ptb_app.bot.send_message(**kwargs)
                except BadRequest as e:
                    if parse_mode and "can't parse entities" in str(e).lower():
                        kwargs.pop("parse_mode", None)
                        sent = await ptb_app.bot.send_message(**kwargs)
                    else:
                        raise
                m_type = None

            await db.save_group_message(
                chat_id=cid,
                chat_title=chat_title or str(cid),
                msg_id=sent.message_id,
                user_id=ptb_app.bot.id,
                sender_name="Bot (You)",
                username=ptb_app.bot.username,
                text=text,
                media_type=m_type,
                reply_to_msg_id=int(reply_to_msg_id) if reply_to_msg_id else None,
                reply_to_preview=reply_to_preview,
                is_bot=True,
            )
            return sent.message_id

        try:
            return jsonify({"ok": True, "msg_id": run_async(_send(), timeout=30)})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/edit", methods=["POST"])
    def api_edit():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id, msg_id = data.get("chat_id"), data.get("msg_id")
        new_text = (data.get("text") or "").strip()
        use_html = str(data.get("use_html", "true")).lower() in ("1", "true", "yes")
        if not chat_id or not msg_id or not new_text:
            return jsonify({"error": "Missing parameters"}), 400

        async def _edit():
            kwargs = {"chat_id": int(chat_id), "message_id": int(msg_id), "text": new_text}
            if use_html:
                kwargs["parse_mode"] = "HTML"
            try:
                await ptb_app.bot.edit_message_text(**kwargs)
            except BadRequest as e:
                if use_html and "can't parse entities" in str(e).lower():
                    kwargs.pop("parse_mode", None)
                    await ptb_app.bot.edit_message_text(**kwargs)
                else:
                    raise
            await db.update_logged_message_text(int(chat_id), int(msg_id), new_text)

        try:
            run_async(_edit())
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/react", methods=["POST"])
    def api_react():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id, msg_id = data.get("chat_id"), data.get("msg_id")
        emoji = data.get("emoji")
        custom_emoji_id = data.get("custom_emoji_id")
        if not chat_id or not msg_id:
            return jsonify({"error": "Missing parameters"}), 400

        if custom_emoji_id:
            payload = [ReactionTypeCustomEmoji(custom_emoji_id=str(custom_emoji_id))]
        elif emoji:
            payload = [ReactionTypeEmoji(emoji=str(emoji))]
        else:
            payload = []

        try:
            run_async(ptb_app.bot.set_message_reaction(chat_id=int(chat_id), message_id=int(msg_id), reaction=payload))
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/pin", methods=["POST"])
    def api_pin():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id, msg_id = data.get("chat_id"), data.get("msg_id")
        if not chat_id or not msg_id:
            return jsonify({"error": "Missing parameters"}), 400
        try:
            run_async(ptb_app.bot.pin_chat_message(chat_id=int(chat_id), message_id=int(msg_id)))
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/delete", methods=["POST"])
    def api_delete():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id, msg_id = data.get("chat_id"), data.get("msg_id")
        if not chat_id or not msg_id:
            return jsonify({"error": "Missing parameters"}), 400

        async def _del():
            await ptb_app.bot.delete_message(chat_id=int(chat_id), message_id=int(msg_id))
            await db.delete_logged_message(int(chat_id), int(msg_id))

        try:
            run_async(_del())
            return jsonify({"ok": True})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    # ================= USER MODERATION & AI PROFILE =================

    @flask_app.route("/api/user_info", methods=["GET"])
    def api_user_info():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        try:
            chat_id = int(request.args.get("chat_id", ""))
            user_id = int(request.args.get("user_id", ""))
        except ValueError:
            return jsonify({"error": "Invalid parameters"}), 400

        async def _info():
            data = await db.get_user_analysis_data(chat_id, user_id)
            score = _calculate_trust_score(data) if data else 50
            return {
                "user_id": user_id,
                "trust_score": score,
                "level": data.get("level", 1),
                "xp": data.get("xp", 0),
                "total_messages": data.get("total_messages", 0),
                "messages_24h": data.get("messages_24h", 0),
                "rep_points": data.get("rep_points", 0),
                "warn_count": data.get("warn_count", 0),
                "total_warnings_ever": data.get("total_warnings_ever", 0),
                "is_trusted": bool(data.get("is_trusted", False)),
                "recent_warnings": [
                    {
                        "reason": w.get("reason") or "No reason",
                        "action": w.get("action_taken") or "warn",
                        "date": w["created_at"].strftime("%d %b %H:%M") if w.get("created_at") else "",
                    }
                    for w in data.get("recent_warnings", [])
                ],
            }

        try:
            return jsonify(run_async(_info()))
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @flask_app.route("/api/moderate", methods=["POST"])
    def api_moderate():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        user_id = data.get("user_id")
        action = data.get("action")
        reason = (data.get("reason") or "Admin action via Mini App").strip()
        if not chat_id or not user_id or not action:
            return jsonify({"error": "Missing parameters"}), 400

        actor_id = int(admin["id"])
        cid, uid = int(chat_id), int(user_id)

        async def _mod():
            if action == "warn":
                count, _ = await db.add_warning_async(cid, uid)
                await db.add_warning_history_async(cid, uid, warned_by=actor_id, reason=reason, action_taken="warn")
                await log_action(cid, actor_id, uid, "warn", reason=reason, metadata={"warn_count": count})
                if count >= 3:
                    until = datetime.now(timezone.utc) + timedelta(hours=24)
                    await ptb_app.bot.restrict_chat_member(cid, uid, ChatPermissions(can_send_messages=False), until_date=until)
                    return f"Warned ({count}/3) & muted 24h"
                return f"Warned ({count}/3)"
            elif action == "mute":
                until = datetime.now(timezone.utc) + timedelta(hours=24)
                await ptb_app.bot.restrict_chat_member(cid, uid, ChatPermissions(can_send_messages=False), until_date=until)
                await log_action(cid, actor_id, uid, "mute", reason=reason, metadata={"duration": 24})
                return "Muted for 24h"
            elif action == "ban":
                await ptb_app.bot.ban_chat_member(cid, uid)
                await db.clear_warning_async(cid, uid)
                await log_action(cid, actor_id, uid, "ban", reason=reason)
                return "User banned"
            elif action == "trust":
                await db.add_trusted_user(cid, uid, actor_id)
                await log_action(cid, actor_id, uid, "trust_user")
                return "Marked as Trusted"
            elif action == "untrust":
                await db.remove_trusted_user(cid, uid)
                await log_action(cid, actor_id, uid, "untrust_user")
                return "Removed from Trusted"
            elif action == "clear_warns":
                await db.clear_warning_async(cid, uid)
                await log_action(cid, actor_id, uid, "clear_warnings")
                return "Warnings cleared"
            elif action == "set_rep":
                val = int(data.get("value", 0))
                await db.set_reputation(uid, val)
                await log_action(cid, actor_id, uid, "set_reputation", metadata={"points": val})
                return f"Reputation set to {val}"
            elif action == "set_mcount":
                val = int(data.get("value", 0))
                await db.set_message_count(cid, uid, val)
                await log_action(cid, actor_id, uid, "set_mcount", metadata={"count": val})
                return f"Message count set to {val}"
            raise ValueError("Unknown action")

        try:
            msg = run_async(_mod())
            return jsonify({"ok": True, "message": msg})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    # ================= GROUP SETTINGS & EMERGENCY LOCKDOWN =================

    @flask_app.route("/api/settings", methods=["GET", "POST"])
    def api_settings():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403

        if request.method == "GET":
            try:
                chat_id = int(request.args.get("chat_id", ""))
            except ValueError:
                return jsonify({"error": "Invalid chat_id"}), 400
            values = run_async(db.get_chat_settings(chat_id))
            return jsonify({"schema": SETTINGS_SCHEMA, "values": values})

        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        key = data.get("key")
        value = data.get("value")
        if not chat_id or not key:
            return jsonify({"error": "Missing chat_id or key"}), 400

        async def _save():
            await db.set_chat_setting(int(chat_id), key, value)
            await log_action(int(chat_id), int(admin["id"]), None, "config_change", metadata={"setting": key, "value": value})

        try:
            run_async(_save())
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/lockdown", methods=["GET", "POST"])
    def api_lockdown():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403

        if request.method == "GET":
            try:
                chat_id = int(request.args.get("chat_id", ""))
            except ValueError:
                return jsonify({"error": "Invalid chat_id"}), 400

            async def _get_state():
                state = await db.get_raid_state(chat_id)
                return bool(state["is_active"]) if state else False

            return jsonify({"locked": run_async(_get_state())})

        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        lock = bool(data.get("lock"))
        if not chat_id:
            return jsonify({"error": "Missing chat_id"}), 400

        async def _toggle():
            cid = int(chat_id)
            perms = ChatPermissions(can_send_messages=not lock) if lock else ChatPermissions(
                can_send_messages=True, can_send_audios=True, can_send_documents=True,
                can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                can_send_voice_notes=True, can_send_polls=True,
                can_send_other_messages=True, can_add_web_page_previews=True, can_invite_users=True,
            )
            await ptb_app.bot.set_chat_permissions(cid, perms)
            await db.set_raid_state(cid, lock)
            await log_action(cid, int(admin["id"]), None, "lockdown_on" if lock else "lockdown_off")
            await ptb_app.bot.send_message(
                cid,
                "🔒 <b>Group Locked</b> by Admin." if lock else "🔓 <b>Group Unlocked</b> by Admin.",
                parse_mode="HTML",
            )

        try:
            run_async(_toggle())
            return jsonify({"ok": True, "locked": lock})
        except TelegramError as e:
            return jsonify({"error": str(e)}), 400

    # ================= FILE MANAGER & DYNAMIC FORCE-SUB CHANNELS =================

    @flask_app.route("/api/templates", methods=["GET", "POST"])
    def api_templates():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403

        if request.method == "GET":
            async def _list():
                rows = await db.get_all_templates(active_only=False)
                default_file = await db.get_default_file_name()
                force_sub = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"
                bot_user = ptb_app.bot.username or ""
                return {
                    "default_file": default_file,
                    "force_sub_enabled": force_sub,
                    "bot_username": bot_user,
                    "fallback_url": FILE_PATH,
                    "templates": [
                        {
                            "name": r["name"],
                            "version": r.get("version") or "1.0",
                            "changelog": r.get("changelog") or "",
                            "file_type": r.get("file_type") or "document",
                            "file_url": r.get("file_url") or "",
                            "is_active": bool(r.get("is_active", True)),
                            "require_sub": bool(r.get("require_sub", True)),
                            "download_count": int(r.get("download_count") or 0),
                            "is_default": r["name"] == default_file,
                            "share_link": f"https://t.me/{bot_user}?start=getfile_{r['name']}" if bot_user else "",
                            "uploaded_at": (r.get("updated_at") or r.get("uploaded_at")).strftime("%d %b %Y")
                            if (r.get("updated_at") or r.get("uploaded_at")) else "",
                        }
                        for r in rows
                    ],
                }

            return jsonify(run_async(_list()))

        # POST: upload file OR direct URL
        is_multipart = (request.content_type or "").startswith("multipart/form-data")
        form = request.form if is_multipart else (request.get_json(silent=True) or {})
        up_file = request.files.get("file") if is_multipart else None

        name = _slugify(form.get("name") or "")
        version = (form.get("version") or "1.0").strip()
        changelog = (form.get("changelog") or "").strip() or None
        file_url = (form.get("file_url") or "").strip() or None
        require_sub = str(form.get("require_sub", "true")).lower() in ("1", "true", "yes")
        set_default = str(form.get("set_default", "false")).lower() in ("1", "true", "yes")
        announce = str(form.get("announce", "false")).lower() in ("1", "true", "yes")

        if not name:
            return jsonify({"error": "Valid file name is required (letters/numbers)"}), 400
        if not up_file and not file_url:
            return jsonify({"error": "Provide a file to upload OR a direct https:// URL"}), 400
        if file_url and not up_file and not file_url.startswith(("http://", "https://")):
            return jsonify({"error": "URL must start with http:// or https://"}), 400

        file_bytes = up_file.read() if up_file else None
        filename = (up_file.filename or f"{name}.bin") if up_file else None
        mimetype = (up_file.mimetype or "") if up_file else ""
        admin_id = int(admin["id"])

        async def _save_template():
            file_id = None
            file_type = "url"
            if file_bytes:
                inp = InputFile(io.BytesIO(file_bytes), filename=filename)
                cap = f"📦 Stored template: {name} v{version}"
                if mimetype.startswith("video/"):
                    sent = await ptb_app.bot.send_video(chat_id=admin_id, video=inp, caption=cap)
                    file_id, file_type = sent.video.file_id, "video"
                elif mimetype.startswith("audio/"):
                    sent = await ptb_app.bot.send_audio(chat_id=admin_id, audio=inp, caption=cap)
                    file_id, file_type = sent.audio.file_id, "audio"
                else:
                    # Send documents & archives uncompressed to preserve quality and filename
                    sent = await ptb_app.bot.send_document(chat_id=admin_id, document=inp, caption=cap)
                    file_id, file_type = sent.document.file_id, "document"

            await db.add_template(
                name=name,
                file_id=file_id,
                file_type=file_type,
                user_id=admin_id,
                version=version,
                changelog=changelog,
                file_url=file_url if not file_bytes else None,
                require_sub=require_sub,
            )

            if set_default:
                await db.set_default_file_name(name)

            ann_msg = ""
            if announce:
                tpl = await db.get_template(name)
                if tpl:
                    sent_cnt, total_cnt = await _announce_template_to_channels(ptb_app.bot, tpl)
                    ann_msg = f" • Announced ({sent_cnt}/{total_cnt})"
            return f"Saved '{name}' v{version}{ann_msg}"

        try:
            msg = run_async(_save_template(), timeout=45)
            return jsonify({"ok": True, "message": msg})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/templates/action", methods=["POST"])
    def api_template_action():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        name = _slugify(data.get("name") or "")
        action = (data.get("action") or "").strip().lower()
        if not name or not action:
            return jsonify({"error": "Missing name or action"}), 400

        admin_id = int(admin["id"])

        async def _act():
            if action == "set_default":
                tpl = await db.get_template(name)
                if not tpl:
                    raise ValueError("Template not found")
                await db.set_default_file_name(name)
                return f"⭐ '{name}' is now the default file"

            if action == "toggle_active":
                tpl = await db.get_template(name)
                if not tpl:
                    raise ValueError("Template not found")
                new_val = not bool(tpl.get("is_active", True))
                await db.update_template_field(name, "is_active", new_val)
                return f"{'✅ Enabled' if new_val else '⛔ Disabled'} '{name}'"

            if action == "toggle_sub":
                tpl = await db.get_template(name)
                if not tpl:
                    raise ValueError("Template not found")
                new_val = not bool(tpl.get("require_sub", True))
                await db.update_template_field(name, "require_sub", new_val)
                return f"Force-Sub {'🔒 ON' if new_val else '🔓 OFF'} for '{name}'"

            if action == "edit_meta":
                ver = (data.get("version") or "1.0").strip()
                notes = (data.get("changelog") or "").strip()
                await db.update_template_field(name, "version", ver)
                await db.update_template_field(name, "changelog", notes)
                return f"Updated '{name}' to v{ver}"

            if action == "test_deliver":
                await _send_test_delivery_to_admin(ptb_app.bot, admin_id, name)
                return f"🧪 Test file '{name}' sent to your DM"

            if action == "test_gate":
                await _send_test_gate_to_admin(ptb_app.bot, admin_id, name)
                return f"🚪 Join Gate preview sent to your DM"

            if action == "announce":
                tpl = await db.get_template(name)
                if not tpl:
                    raise ValueError("Template not found")
                sent, total = await _announce_template_to_channels(ptb_app.bot, tpl)
                if total == 0:
                    raise ValueError("No active channels configured to announce to")
                return f"📢 Announced to {sent}/{total} active channels"

            if action == "delete":
                await db.delete_template(name)
                return f"🗑 Deleted '{name}'"

            raise ValueError(f"Unknown action: {action}")

        try:
            msg = run_async(_act(), timeout=30)
            return jsonify({"ok": True, "message": msg})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/channels", methods=["GET", "POST"])
    def api_channels():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403

        if request.method == "GET":
            async def _get():
                rows = await db.get_required_channels(active_only=False)
                force_sub = (await db.get_bot_setting("force_sub_enabled", "true")) == "true"
                join_caption = await db.get_bot_setting("join_caption", "") or ""
                return {
                    "force_sub_enabled": force_sub,
                    "join_caption": join_caption,
                    "channels": [
                        {
                            "chat_id": r["chat_id"],
                            "title": r["title"] or str(r["chat_id"]),
                            "invite_url": r["invite_url"],
                            "is_active": bool(r["is_active"]),
                        }
                        for r in rows
                    ],
                }

            return jsonify(run_async(_get()))

        data = request.get_json(silent=True) or {}
        action = (data.get("action") or "").strip().lower()
        admin_id = int(admin["id"])

        async def _act():
            if action == "toggle_global":
                enabled = bool(data.get("enabled"))
                await db.set_bot_setting("force_sub_enabled", "true" if enabled else "false")
                return {"ok": True, "message": f"Global Force-Sub {'🔒 ON' if enabled else '🔓 OFF'}"}

            if action == "save_caption":
                cap = (data.get("caption") or "").strip()
                await db.set_bot_setting("join_caption", cap)
                return {"ok": True, "message": "Join Gate caption saved"}

            if action == "add":
                raw_target = (data.get("target") or "").strip()
                custom_url = (data.get("invite_url") or "").strip() or None
                if not raw_target:
                    raise ValueError("Enter @username, t.me link, or -100... chat ID")

                target: int | str = int(raw_target) if raw_target.lstrip("-").isdigit() else raw_target
                if isinstance(target, str) and "t.me/" in target:
                    handle = target.rstrip("/").split("/")[-1]
                    if not handle.startswith("+"):
                        target = f"@{handle}"

                try:
                    chat_obj = await ptb_app.bot.get_chat(target)
                    chat_id = chat_obj.id
                    title = chat_obj.title or chat_obj.username or str(chat_id)
                    invite_url = custom_url or (
                        f"https://t.me/{chat_obj.username}" if chat_obj.username else chat_obj.invite_link
                    )
                    if not invite_url:
                        raise ValueError(
                            f"Resolved '{title}' ({chat_id}), but it's private — please paste an Invite Link too."
                        )
                except TelegramError as e:
                    if isinstance(target, int) and custom_url:
                        chat_id = target
                        title = custom_url.rstrip("/").split("/")[-1]
                        invite_url = custom_url
                    else:
                        raise ValueError(f"Cannot access {raw_target}: {e}. Add the bot as Admin there first.")

                await db.add_required_channel(chat_id, title, invite_url, admin_id)
                return {"ok": True, "message": f"Added '{title}'"}

            if action == "edit":
                old_cid = int(data.get("old_chat_id"))
                raw_target = str(data.get("chat_id") or "").strip()
                custom_title = (data.get("title") or "").strip()
                invite_url = (data.get("invite_url") or "").strip()
                if not raw_target:
                    raise ValueError("Channel ID or @username is required")

                if raw_target.lstrip("-").isdigit():
                    new_cid = int(raw_target)
                    title = custom_title or str(new_cid)
                else:
                    target = raw_target
                    if "t.me/" in target:
                        handle = target.rstrip("/").split("/")[-1]
                        if not handle.startswith("+"):
                            target = f"@{handle}"
                    chat_obj = await ptb_app.bot.get_chat(target)
                    new_cid = chat_obj.id
                    title = custom_title or chat_obj.title or chat_obj.username or str(new_cid)
                    if not invite_url:
                        invite_url = (
                            f"https://t.me/{chat_obj.username}" if chat_obj.username else (chat_obj.invite_link or "")
                        )

                if not invite_url:
                    raise ValueError("Invite URL is required")

                await db.update_required_channel(old_cid, new_cid, title, invite_url)
                return {"ok": True, "message": f"Updated '{title}'"}

            if action == "toggle":
                cid = int(data.get("chat_id"))
                new_state = await db.toggle_required_channel(cid)
                return {"ok": True, "message": f"Channel {'enabled' if new_state else 'paused'}"}

            if action == "delete":
                cid = int(data.get("chat_id"))
                await db.remove_required_channel(cid)
                return {"ok": True, "message": "Channel removed"}

            if action == "check":
                rows = await db.get_required_channels(active_only=False)
                results = {}
                bot_id = ptb_app.bot.id
                for r in rows:
                    cid = r["chat_id"]
                    try:
                        m = await ptb_app.bot.get_chat_member(cid, bot_id)
                        results[str(cid)] = {
                            "ok": m.status in ("administrator", "creator"),
                            "status": m.status,
                        }
                    except TelegramError as e:
                        results[str(cid)] = {"ok": False, "status": str(e)}
                return {"ok": True, "results": results, "message": "Access check complete"}

            raise ValueError("Unknown channel action")

        try:
            return jsonify(run_async(_act(), timeout=25))
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    # ================= TOOLS: SCHEDULER, RSS, BROADCAST =================

    @flask_app.route("/api/announcements", methods=["GET", "POST", "DELETE"])
    def api_announcements():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403

        if request.method == "GET":
            rows = run_async(db.get_all_announcements())
            items = [
                {
                    "id": r["id"],
                    "chat_id": r["chat_id"],
                    "type": r["type"],
                    "time_val": r["time_val"],
                    "text": r["text"],
                }
                for r in rows
            ]
            return jsonify({"announcements": items})

        if request.method == "DELETE":
            ann_id = request.args.get("id")
            if not ann_id or not ann_id.isdigit():
                return jsonify({"error": "Invalid id"}), 400
            aid = int(ann_id)

            async def _rm():
                await db.remove_announcement(aid)
                for job in ptb_app.job_queue.get_jobs_by_name(f"ann_{aid}"):
                    job.schedule_removal()

            run_async(_rm())
            return jsonify({"ok": True})

        data = request.get_json(silent=True) or {}
        chat_id = data.get("chat_id")
        sub_cmd = (data.get("type") or "").lower()
        time_val = (data.get("time_val") or "").strip()
        text = (data.get("text") or "").strip()
        if not chat_id or sub_cmd not in ("daily", "every", "once") or not time_val or not text:
            return jsonify({"error": "Fill all fields (daily HH:MM, or every/once like 1h / 30m)"}), 400
        if sub_cmd == "daily":
            if not re.match(r"^\d{1,2}:\d{2}$", time_val):
                return jsonify({"error": "For 'daily', time must be HH:MM (24h format)"}), 400
            h, m = map(int, time_val.split(":"))
            if not (0 <= h <= 23 and 0 <= m <= 59):
                return jsonify({"error": "Hour must be 0-23 and minute must be 0-59"}), 400
        else:
            if not re.match(r"^\d+[mh]$", time_val, re.IGNORECASE) or int(time_val[:-1]) <= 0:
                return jsonify({"error": "For 'every'/'once', time must be >0 followed by 'm' or 'h' (e.g. 30m, 2h)"}), 400

        async def _add():
            cid = int(chat_id)
            ann_id = await db.add_announcement(cid, text, sub_cmd, time_val)
            job_payload = {"id": ann_id, "type": sub_cmd, "text": text}
            if sub_cmd == "daily":
                h, m = map(int, time_val.split(":"))
                ptb_app.job_queue.run_daily(
                    _execute_scheduled_post,
                    dt_time(hour=h, minute=m, tzinfo=_BOT_TZ),
                    chat_id=cid,
                    data=job_payload,
                    name=f"ann_{ann_id}",
                )
            else:
                unit = time_val[-1].lower()
                val = int(time_val[:-1])
                secs = val * 60 if unit == "m" else val * 3600
                if sub_cmd == "every":
                    ptb_app.job_queue.run_repeating(_execute_scheduled_post, interval=secs, first=10, chat_id=cid, data=job_payload, name=f"ann_{ann_id}")
                else:
                    ptb_app.job_queue.run_once(_execute_scheduled_post, when=secs, chat_id=cid, data=job_payload, name=f"ann_{ann_id}")
            return ann_id

        try:
            return jsonify({"ok": True, "id": run_async(_add())})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    @flask_app.route("/api/rss", methods=["GET", "POST", "DELETE"])
    def api_rss():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403

        if request.method == "GET":
            chat_id = request.args.get("chat_id")
            rows = run_async(db.get_rss_feeds())
            feeds = [
                {"id": r["id"], "feed_url": r["feed_url"], "target_chat_id": r["target_chat_id"]}
                for r in rows
                if not chat_id or str(r["target_chat_id"]) == str(chat_id)
            ]
            return jsonify({"feeds": feeds})

        data = request.get_json(silent=True) or {}
        url = (data.get("feed_url") or "").strip()
        chat_id = data.get("chat_id")
        if not url or not chat_id:
            return jsonify({"error": "Missing feed_url or chat_id"}), 400

        if request.method == "DELETE":
            run_async(db.remove_rss_feed(url, int(chat_id)))
            return jsonify({"ok": True})

        run_async(db.add_rss_feed(url, int(chat_id)))
        return jsonify({"ok": True})

    @flask_app.route("/api/broadcast", methods=["POST"])
    def api_broadcast():
        admin = require_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 403
        data = request.get_json(silent=True) or {}
        text = (data.get("text") or "").strip()
        buttons_raw = data.get("buttons", "")
        reply_markup = _parse_inline_buttons(buttons_raw)
        if not text:
            return jsonify({"error": "Message text is required"}), 400

        async def _send_all(users, admin_id):
            sent, failed = 0, 0
            for i, u in enumerate(users):
                try:
                    await ptb_app.bot.send_message(
                        u["user_id"], text, parse_mode="HTML", reply_markup=reply_markup
                    )
                    sent += 1
                except RetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                    try:
                        await ptb_app.bot.send_message(
                            u["user_id"], text, parse_mode="HTML", reply_markup=reply_markup
                        )
                        sent += 1
                    except Exception:
                        failed += 1
                except Exception:
                    failed += 1
                if (i + 1) % 25 == 0:
                    await asyncio.sleep(1.0)
            try:
                await ptb_app.bot.send_message(
                    admin_id,
                    f"📊 <b>Broadcast Complete</b>\n• Total: {len(users)}\n• Sent: {sent}\n• Failed: {failed}",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        try:
            users = run_async(db.get_all_bot_users())
            asyncio.run_coroutine_threadsafe(_send_all(users, admin["id"]), main_loop)
            return jsonify({"ok": True, "started": True, "total": len(users)})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # ================= STATS, AUDIT LOGS & DOWNLOADS =================

    @flask_app.route("/api/stats", methods=["GET"])
    def api_stats():
        if not require_admin():
            return jsonify({"error": "Unauthorized"}), 403
        try:
            chat_id = int(request.args.get("chat_id", ""))
            days = max(1, min(90, int(request.args.get("days", "7"))))
        except ValueError:
            return jsonify({"error": "Invalid parameters"}), 400

        async def _stats():
            analytics = await db.get_group_analytics_async(chat_id, days)
            logs = await get_audit_logs(chat_id, limit=15)
            dl_total = await db.get_total_downloads()
            tpl_rows = await db.get_all_templates(active_only=False)
            return {
                "analytics": analytics,
                "audit_logs": [
                    {
                        "time": r["timestamp"].strftime("%d %b %H:%M") if r.get("timestamp") else "",
                        "action": (r.get("action") or "").upper(),
                        "actor": r.get("actor_id") or "Auto",
                        "target": r.get("target_id") or "-",
                        "reason": r.get("reason") or "",
                    }
                    for r in logs
                ],
                "downloads": {
                    "total": dl_total,
                    "items": [
                        {
                            "name": r["name"],
                            "version": r.get("version") or "1.0",
                            "count": int(r.get("download_count") or 0),
                            "latest": bool(r.get("is_active", True)),
                        }
                        for r in tpl_rows[:15]
                    ],
                },
            }

        try:
            return jsonify(run_async(_stats()))
        except Exception as e:
            return jsonify({"error": str(e)}), 500


MINIAPP_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover" />
<title>Admin Control Center</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {
    --bg: var(--tg-theme-bg-color, #ffffff);
    --sec-bg: var(--tg-theme-secondary-bg-color, #f3f4f6);
    --card: var(--tg-theme-section-bg-color, #ffffff);
    --text: var(--tg-theme-text-color, #111827);
    --hint: var(--tg-theme-hint-color, #6b7280);
    --accent: var(--tg-theme-button-color, #2563eb);
    --accent-text: var(--tg-theme-button-text-color, #ffffff);
    --danger: var(--tg-theme-destructive-text-color, #dc2626);
    --ok: #16a34a;
    --border: color-mix(in srgb, var(--text) 10%, transparent);
    --accent-soft: color-mix(in srgb, var(--accent) 13%, transparent);
    --radius-lg: 16px;
    --radius-md: 12px;
    --radius-pill: 999px;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; }

  html, body {
    height: 100%;
    height: 100dvh;
    background: var(--sec-bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    overflow: hidden;
  }

  body { display: flex; flex-direction: column; }

  /* ===== Header ===== */
  header {
    display: flex; align-items: center; gap: 8px;
    padding: 10px 12px; background: var(--card); border-bottom: 1px solid var(--border);
    z-index: 10;
  }
  .select-wrap { position: relative; flex: 1; display: flex; align-items: center; }
  .status-dot { position: absolute; left: 12px; width: 8px; height: 8px; border-radius: 50%; background: #22c55e; pointer-events: none; }
  select.group-select {
    width: 100%; appearance: none; -webkit-appearance: none;
    padding: 9px 32px 9px 28px; border-radius: var(--radius-pill);
    border: 1px solid var(--border); background: var(--sec-bg); color: var(--text);
    font-size: 14px; font-weight: 600; outline: none; cursor: pointer;
  }
  .select-chevron { position: absolute; right: 11px; pointer-events: none; color: var(--hint); display: flex; }

  .icon-btn {
    width: 36px; height: 36px; border-radius: 50%; border: 1px solid var(--border);
    background: var(--sec-bg); color: var(--text); display: inline-flex;
    align-items: center; justify-content: center; cursor: pointer; flex-shrink: 0;
  }
  .icon-btn:active { transform: scale(0.93); }
  .icon-btn.spinning svg { animation: spin 0.7s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* ===== Toast ===== */
  #toast {
    position: fixed; top: 62px; left: 50%; transform: translate(-50%, -12px);
    background: var(--text); color: var(--bg); padding: 7px 14px; border-radius: var(--radius-pill);
    font-size: 13px; font-weight: 500; opacity: 0; pointer-events: none;
    transition: opacity 0.2s, transform 0.2s; z-index: 70; max-width: 90vw;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  #toast.show { opacity: 0.96; transform: translate(-50%, 0); }
  #toast.error { background: var(--danger); color: #fff; }

  /* ===== Tab Panels ===== */
  .tab-panel { display: none; flex: 1; flex-direction: column; overflow: hidden; min-height: 0; }
  .tab-panel.active { display: flex; }
  .scroll-panel { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 12px; }

  /* ===== Cards & Forms ===== */
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: var(--radius-lg); padding: 14px; display: flex; flex-direction: column; gap: 10px;
  }
  .card-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .card-title { font-size: 12.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--hint); }
  .field-row {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 8px 0; border-top: 1px solid var(--border);
  }
  .field-row:first-of-type { border-top: none; padding-top: 2px; }
  .field-row.col { flex-direction: column; align-items: stretch; gap: 6px; }
  .field-label { font-size: 14px; font-weight: 600; }
  .field-desc { font-size: 12px; color: var(--hint); margin-top: 2px; }

  /* Segmented Control */
  .seg-bar { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; background: var(--sec-bg); padding: 4px; border-radius: var(--radius-md); }
  .seg-btn {
    border: none; background: transparent; color: var(--hint); padding: 7px 10px;
    border-radius: 9px; font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .seg-btn.active { background: var(--card); color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.08); }

  /* Toggle Switch */
  .switch { position: relative; width: 44px; height: 26px; flex-shrink: 0; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider {
    position: absolute; inset: 0; background: var(--border); border-radius: var(--radius-pill);
    cursor: pointer; transition: background 0.2s;
  }
  .slider::before {
    content: ""; position: absolute; width: 20px; height: 20px; left: 3px; top: 3px;
    background: #fff; border-radius: 50%; transition: transform 0.2s; box-shadow: 0 1px 3px rgba(0,0,0,0.2);
  }
  .switch input:checked + .slider { background: var(--accent); }
  .switch input:checked + .slider::before { transform: translateX(18px); }

  input[type="text"], input[type="url"], input[type="number"], input[type="file"], select.ctrl, textarea.ctrl {
    padding: 8px 10px; border-radius: 10px; border: 1px solid var(--border);
    background: var(--sec-bg); color: var(--text); font-size: 14px; font-family: inherit; outline: none;
  }
  input[type="number"].ctrl { width: 84px; text-align: center; }
  textarea.ctrl { width: 100%; min-height: 64px; resize: vertical; }

  .btn {
    padding: 9px 14px; border-radius: var(--radius-pill); border: none;
    background: var(--accent); color: var(--accent-text); font-size: 13.5px; font-weight: 600;
    cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  }
  .btn:disabled { opacity: 0.45; }
  .btn.sec { background: var(--sec-bg); color: var(--text); border: 1px solid var(--border); }
  .btn.danger { background: color-mix(in srgb, var(--danger) 12%, transparent); color: var(--danger); }
  .btn.sm { padding: 6px 11px; font-size: 12px; }

  /* File Cards */
  .file-item {
    border: 1px solid var(--border); border-radius: var(--radius-md);
    padding: 11px; background: var(--sec-bg); display: flex; flex-direction: column; gap: 8px;
  }
  .file-item.is-def { border-color: var(--accent); background: var(--accent-soft); }
  .file-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
  .file-name { font-size: 14.5px; font-weight: 700; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .pill {
    font-size: 10.5px; font-weight: 700; padding: 2px 7px; border-radius: var(--radius-pill);
    background: var(--card); border: 1px solid var(--border); color: var(--hint);
  }
  .pill.accent { background: var(--accent); color: var(--accent-text); border-color: transparent; }
  .pill.ok { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 35%, transparent); }
  .pill.danger { color: var(--danger); border-color: color-mix(in srgb, var(--danger) 35%, transparent); }
  .file-notes { font-size: 12.5px; color: var(--hint); line-height: 1.4; }
  .file-actions { display: flex; gap: 5px; flex-wrap: wrap; }

  .chk-row { display: flex; gap: 12px; flex-wrap: wrap; font-size: 13px; }
  .chk-row label { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }

  /* ===== Inbox ===== */
  #messages {
    flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 9px;
  }
  .empty { margin: auto; text-align: center; color: var(--hint); font-size: 14px; line-height: 1.5; padding: 24px; max-width: 290px; }
  .empty strong { display: block; color: var(--text); margin-bottom: 4px; }

  .msg-row { display: flex; align-items: flex-end; gap: 8px; }
  .msg-row.bot { justify-content: flex-end; }
  .avatar {
    width: 28px; height: 28px; border-radius: 50%; display: flex; align-items: center;
    justify-content: center; font-size: 12px; font-weight: 700; color: #fff; flex-shrink: 0;
  }
  .msg {
    max-width: min(84%, 520px); padding: 9px 12px; border-radius: 16px 16px 16px 6px;
    background: var(--card); border: 1.5px solid var(--border); cursor: pointer;
  }
  .msg.bot { border-radius: 16px 16px 6px 16px; background: var(--accent); color: var(--accent-text); border-color: transparent; }
  .msg.selected { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
  .msg.bot.selected { border-color: var(--text); }

  .meta { display: flex; justify-content: space-between; gap: 10px; margin-bottom: 3px; font-size: 12px; }
  .sender { font-weight: 600; color: var(--accent); }
  .msg.bot .sender { color: var(--accent-text); }
  .time { color: var(--hint); font-size: 11px; }
  .msg.bot .time { color: rgba(255,255,255,0.78); }
  .reply-quote {
    font-size: 12px; padding: 4px 8px; margin-bottom: 5px; border-radius: 8px;
    border-left: 3px solid var(--accent); background: var(--accent-soft); color: var(--hint);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .msg.bot .reply-quote { border-left-color: #fff; background: rgba(255,255,255,0.16); color: #fff; }
  .badge { display: inline-block; font-size: 11px; padding: 2px 7px; border-radius: var(--radius-pill); background: var(--sec-bg); color: var(--hint); margin-bottom: 4px; }
  .body { font-size: 14px; line-height: 1.44; white-space: pre-wrap; word-break: break-word; }

  /* Action Bar */
  #actionBar {
    display: none; flex-direction: column; gap: 8px; padding: 10px 12px;
    background: var(--card); border-top: 1px solid var(--border);
  }
  #actionBar.show { display: flex; }
  .bar-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .reply-ind { flex: 1; min-width: 0; padding-left: 8px; border-left: 3px solid var(--accent); }
  .reply-lbl { font-size: 11px; font-weight: 700; text-transform: uppercase; color: var(--accent); }
  .reply-prev { font-size: 13px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }

  .emoji-row { display: flex; align-items: center; gap: 6px; }
  #emojiStrip { display: flex; align-items: center; gap: 4px; overflow-x: auto; flex: 1; scrollbar-width: none; }
  #emojiStrip::-webkit-scrollbar { display: none; }
  .emoji-btn {
    min-width: 34px; height: 34px; border-radius: 50%; border: none;
    background: var(--sec-bg); font-size: 18px; cursor: pointer; flex-shrink: 0;
  }
  .emoji-btn.clear-btn { font-size: 11.5px; font-weight: 600; color: var(--hint); padding: 0 10px; border-radius: var(--radius-pill); }
  #emojiDrawer {
    display: none; grid-template-columns: repeat(auto-fill, minmax(38px, 1fr)); gap: 6px;
    max-height: 150px; overflow-y: auto; padding: 8px; border-radius: 12px; background: var(--sec-bg);
  }
  #emojiDrawer.open { display: grid; }

  .quick-actions { display: flex; gap: 6px; flex-wrap: wrap; }
  .qa-btn {
    border: 1px solid var(--border); background: var(--card); color: var(--text);
    border-radius: var(--radius-pill); padding: 5px 10px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .qa-btn.accent { background: var(--accent); color: var(--accent-text); border-color: transparent; }
  .qa-btn.danger { color: var(--danger); border-color: color-mix(in srgb, var(--danger) 30%, transparent); }

  /* Composer */
  .composer {
    display: flex; align-items: flex-end; gap: 8px; padding: 8px 12px;
    background: var(--card); border-top: 1px solid var(--border);
  }
  #replyInput {
    flex: 1; resize: none; min-height: 38px; max-height: 110px; padding: 9px 13px;
    border-radius: 20px; border: 1px solid var(--border); background: var(--sec-bg);
    color: var(--text); font-size: 14px; font-family: inherit; outline: none;
  }

  /* ===== Stats Grid ===== */
  .stats-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
  .stat-box { background: var(--sec-bg); padding: 12px; border-radius: var(--radius-md); }
  .stat-val { font-size: 22px; font-weight: 700; }
  .stat-lbl { font-size: 12px; color: var(--hint); margin-top: 2px; }
  .list-item {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 8px 0; border-top: 1px solid var(--border); font-size: 13px;
  }
  .list-item:first-of-type { border-top: none; }

  /* ===== Modals ===== */
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,0.45); display: none;
    align-items: flex-end; justify-content: center; z-index: 50;
  }
  .modal-backdrop.open { display: flex; }
  .modal-sheet {
    width: 100%; max-width: 540px; max-height: 82dvh; overflow-y: auto;
    background: var(--card); border-radius: 20px 20px 0 0; padding: 16px;
    display: flex; flex-direction: column; gap: 12px;
  }

  /* ===== Bottom Navigation (5 Tabs) ===== */
  nav.bottom-nav {
    display: grid; grid-template-columns: repeat(5, 1fr);
    background: var(--card); border-top: 1px solid var(--border);
    padding: 6px 2px calc(6px + env(safe-area-inset-bottom, 0px));
    z-index: 25;
  }
  .nav-btn {
    border: none; background: transparent; color: var(--hint);
    display: flex; flex-direction: column; align-items: center; gap: 3px;
    font-size: 10.5px; font-weight: 600; padding: 4px 0; cursor: pointer;
  }
  .nav-btn.active { color: var(--accent); }

  .fmt-bar {
    display: flex; align-items: center; gap: 5px; padding: 6px 12px 0;
    background: var(--card); border-top: 1px solid var(--border); overflow-x: auto;
  }
  .fmt-btn {
    border: 1px solid var(--border); background: var(--sec-bg); color: var(--text);
    border-radius: 8px; padding: 4px 9px; font-size: 12px; font-weight: 700; cursor: pointer; flex-shrink: 0;
  }
  #mediaPreview {
    display: none; align-items: center; justify-content: space-between; gap: 8px;
    padding: 6px 12px; background: var(--accent-soft); font-size: 12.5px;
  }
  #mediaPreview.show { display: flex; }
  #mediaThumb { width: 32px; height: 32px; object-fit: cover; border-radius: 6px; display: none; }
</style>
</head>
<body>
  <header>
    <div class="select-wrap">
      <span class="status-dot"></span>
      <select id="groupSelect" class="group-select"><option value="">Loading groups...</option></select>
      <span class="select-chevron">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="m6 9 6 6 6-6"/></svg>
      </span>
    </div>
    <button class="icon-btn" id="refreshBtn" title="Refresh">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>
    </button>
  </header>

  <div id="toast"></div>

  <!-- TAB 1: INBOX -->
  <section id="tab-inbox" class="tab-panel active">
    <div style="padding:8px 12px 0;background:var(--sec-bg);">
      <input id="inboxSearch" type="text" class="ctrl" style="width:100%;border-radius:999px;padding:7px 14px;" placeholder="🔍 Filter messages by sender or text..." oninput="filterInbox()" />
    </div>

    <main id="messages"><div class="empty"><strong>Loading inbox...</strong></div></main>

    <div id="actionBar">
      <div class="bar-top">
        <div class="reply-ind">
          <div class="reply-lbl" id="actionModeLabel">Selected</div>
          <div class="reply-prev" id="replyPreview"></div>
        </div>
        <button class="icon-btn" style="width:30px;height:30px;" onclick="clearSelection()">✕</button>
      </div>
      <div class="emoji-row">
        <div id="emojiStrip"></div>
        <input id="customEmojiInput" type="text" placeholder="Emoji" style="width:54px;padding:6px;font-size:15px;text-align:center;" onkeydown="if(event.key==='Enter'){event.preventDefault();quickReact(this.value.trim());this.value='';}" />
        <button class="icon-btn" id="moreEmojisBtn" style="width:34px;height:34px;display:none;" onclick="toggleEmojiDrawer()">😊</button>
      </div>
      <div id="emojiDrawer"></div>
      <div class="quick-actions">
        <button class="qa-btn" id="editBtn" style="display:none" onclick="startEditMode()">✏️ Edit</button>
        <button class="qa-btn" onclick="quickPin()">📌 Pin</button>
        <button class="qa-btn danger" onclick="quickDelete()">🗑 Delete</button>
        <button class="qa-btn" id="privTargetBtn" style="display:none" onclick="togglePrivateTarget()">🔒 Private: OFF</button>
        <button class="qa-btn" id="userInfoBtn" style="display:none" onclick="openUserModal()">🧠 User / Mod</button>
      </div>
    </div>

    <div id="mediaPreview">
      <div style="display:flex;align-items:center;gap:8px;min-width:0;">
        <img id="mediaThumb" alt="" />
        <span id="mediaName" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></span>
      </div>
      <button class="qa-btn" onclick="clearMedia()">✕</button>
    </div>

    <div id="htmlPreview" style="display:none;padding:8px 12px;background:var(--sec-bg);border-top:1px solid var(--border);font-size:13.5px;white-space:pre-wrap;"></div>
    <div id="btnBox" style="display:none;padding:6px 12px;background:var(--card);border-top:1px solid var(--border);">
      <textarea id="replyButtons" class="ctrl" style="min-height:46px;font-size:12.5px;" placeholder="Inline URL buttons (one per line):&#10;Download | https://example.com"></textarea>
    </div>

    <div class="fmt-bar">
      <button class="fmt-btn" onclick="wrapTag('<b>','</b>')">B</button>
      <button class="fmt-btn" onclick="wrapTag('<i>','</i>')"><i>I</i></button>
      <button class="fmt-btn" onclick="wrapTag('<u>','</u>')"><u>U</u></button>
      <button class="fmt-btn" onclick="wrapTag('<code>','</code>')">&lt;/&gt;</button>
      <button class="fmt-btn" onclick="wrapTag('<tg-spoiler>','</tg-spoiler>')">Spoiler</button>
      <button class="fmt-btn" onclick="insertLink()">🔗 Link</button>
      <button class="fmt-btn" onclick="togglePreview()">👁 Preview</button>
      <button class="fmt-btn" onclick="$('btnBox').style.display=$('btnBox').style.display==='none'?'block':'none'">🔘 Buttons</button>
    </div>

    <div class="composer" style="border-top:none;">
      <input type="file" id="mediaInput" style="display:none" accept="image/*,video/*,audio/*,.pdf,.zip,.txt,.doc,.docx" onchange="onMediaPicked(this)" />
      <button class="icon-btn" title="Attach image or file" onclick="$('mediaInput').click()">📎</button>
      <textarea id="replyInput" rows="1" placeholder="Message or caption (HTML supported)..."></textarea>
      <button id="sendBtn" class="btn">Send</button>
    </div>
  </section>

  <!-- TAB 2: FILES & CHANNELS -->
  <section id="tab-files" class="tab-panel">
    <div class="scroll-panel" id="filesScroll">

      <!-- Upload / Update File Card -->
      <div class="card" id="uploadCard">
        <div class="card-head">
          <div class="card-title" id="uploadCardTitle">Upload / Update File</div>
          <button class="qa-btn" id="resetUploadBtn" style="display:none;" onclick="resetUploadForm()">✕ Reset</button>
        </div>

        <div class="seg-bar">
          <button class="seg-btn active" id="modeFileBtn" onclick="setUploadMode('file')">📎 Upload File</button>
          <button class="seg-btn" id="modeUrlBtn" onclick="setUploadMode('url')">🔗 Direct URL</button>
        </div>

        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <input id="tplName" type="text" class="ctrl" placeholder="File slug (e.g. plusui)" style="flex:1;min-width:130px;" />
          <input id="tplVer" type="text" class="ctrl" placeholder="v3.8.0" style="width:92px;" />
        </div>

        <div id="tplFileWrap">
          <input id="tplFile" type="file" class="ctrl" style="width:100%;" />
        </div>
        <div id="tplUrlWrap" style="display:none;">
          <input id="tplUrl" type="url" class="ctrl" style="width:100%;" placeholder="https://github.com/.../file.zip" />
        </div>

        <textarea id="tplLog" class="ctrl" style="min-height:50px;" placeholder="Changelog / release notes (optional)..."></textarea>

        <div class="chk-row">
          <label><input id="tplDefault" type="checkbox" /> ⭐ Set Default</label>
          <label><input id="tplReqSub" type="checkbox" checked /> 🔒 Force-Sub</label>
          <label><input id="tplAnnounce" type="checkbox" /> 📢 Announce</label>
        </div>

        <button id="tplBtn" class="btn" onclick="uploadTemplate()">📦 Save File</button>
      </div>

      <!-- Managed Files List -->
      <div class="card">
        <div class="card-head">
          <div class="card-title" id="filesCountTitle">Uploaded Files</div>
          <span class="pill" id="defaultBadge">Default: —</span>
        </div>
        <div id="tplList" style="display:flex;flex-direction:column;gap:8px;">
          <div class="field-desc">Loading files...</div>
        </div>
      </div>

      <!-- Required Channels & Force-Sub Card -->
      <div class="card">
        <div class="card-head">
          <div class="card-title">Force-Sub Channels & Groups</div>
          <button class="qa-btn" id="checkChBtn" onclick="checkChannelsAccess()">🩺 Check Access</button>
        </div>

        <div class="field-row" style="border-top:none;padding-top:0;">
          <div>
            <div class="field-label">Global Force-Sub</div>
            <div class="field-desc">Turn OFF to let everyone download freely (great for testing)</div>
          </div>
          <label class="switch">
            <input type="checkbox" id="globalForceSubToggle" onchange="toggleGlobalForceSub(this.checked)" />
            <span class="slider"></span>
          </label>
        </div>

        <div style="display:flex;flex-direction:column;gap:6px;">
          <input id="chTarget" type="text" class="ctrl" placeholder="@channel, t.me/link, or -1001234567890" />
          <div style="display:flex;gap:6px;">
            <input id="chInviteUrl" type="url" class="ctrl" style="flex:1;" placeholder="Invite URL (only needed for private channels)" />
            <button id="chAddBtn" class="btn sm" onclick="addChannel()">+ Add</button>
          </div>
        </div>

        <div id="channelsList">
          <div class="field-desc">Loading channels...</div>
        </div>

        <div class="field-row col" style="margin-top:4px;">
          <div class="field-label">Custom Join Gate Caption (Optional)</div>
          <textarea id="joinCaptionInput" class="ctrl" style="min-height:52px;" placeholder="Leave blank for default caption (HTML supported)..."></textarea>
          <button class="btn sec sm" style="align-self:flex-end;" onclick="saveJoinCaption()">💾 Save Caption</button>
        </div>
      </div>

    </div>
  </section>

  <!-- TAB 3: SETTINGS -->
  <section id="tab-settings" class="tab-panel">
    <div id="settingsContainer" class="scroll-panel">
      <div class="empty"><strong>Select a group</strong>Group settings will load here.</div>
    </div>
  </section>

  <!-- TAB 4: TOOLS -->
  <section id="tab-tools" class="tab-panel">
    <div class="scroll-panel">
      <div class="card">
        <div class="card-title">Scheduled Announcements</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <select id="annTarget" class="ctrl" style="flex:1;min-width:140px;"></select>
          <select id="annType" class="ctrl">
            <option value="daily">Daily (HH:MM)</option>
            <option value="every">Every (1h/30m)</option>
            <option value="once">Once (1h/30m)</option>
          </select>
          <input id="annTime" type="text" class="ctrl" placeholder="14:00 or 1h" style="width:110px;" />
        </div>
        <textarea id="annText" class="ctrl" placeholder="Announcement message..."></textarea>
        <button class="btn" onclick="addAnnouncement()">+ Schedule Post</button>
        <div id="annList"></div>
      </div>

      <div class="card">
        <div class="card-title">RSS Feeds (Selected Group)</div>
        <div style="display:flex;gap:6px;">
          <input id="rssUrl" type="text" class="ctrl" style="flex:1;" placeholder="https://example.com/feed.xml" />
          <button class="btn" onclick="addRss()">Add</button>
        </div>
        <div id="rssList"></div>
      </div>

      <div class="card">
        <div class="card-title">Broadcast to Private Bot Users</div>
        <textarea id="broadcastText" class="ctrl" placeholder="Message to send to all users who started the bot (HTML supported)..."></textarea>
        <textarea id="broadcastButtons" class="ctrl" style="min-height:46px;font-size:12.5px;" placeholder="Optional inline buttons (one per line):&#10;Visit Channel | https://t.me/example"></textarea>
        <button id="broadcastBtn" class="btn" onclick="sendBroadcast()">🚀 Send Broadcast</button>
      </div>
    </div>
  </section>

  <!-- TAB 5: STATS -->
  <section id="tab-stats" class="tab-panel">
    <div class="scroll-panel">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <div class="card-title">Group Analytics</div>
          <select id="statsDays" class="ctrl" onchange="loadStats()">
            <option value="1">Last 24h</option>
            <option value="7" selected>Last 7 days</option>
            <option value="30">Last 30 days</option>
          </select>
        </div>
        <div id="analyticsGrid" class="stats-grid"></div>
      </div>

      <div class="card">
        <div class="card-title">Moderation Audit Log</div>
        <div id="auditList"></div>
      </div>

      <div class="card">
        <div class="card-title">Template Downloads</div>
        <div id="downloadsList"></div>
      </div>
    </div>
  </section>

  <!-- USER MODERATION MODAL -->
  <div id="userModal" class="modal-backdrop" onclick="if(event.target===this) closeUserModal()">
    <div class="modal-sheet">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong id="modalUserTitle">User Profile</strong>
        <button class="icon-btn" style="width:30px;height:30px;" onclick="closeUserModal()">✕</button>
      </div>
      <div id="modalUserBody" style="font-size:13.5px;line-height:1.5;">Loading...</div>
      <div class="quick-actions" id="modalModActions">
        <button class="qa-btn" onclick="modUser('warn')">⚠️ Warn</button>
        <button class="qa-btn" onclick="modUser('mute')">🔇 Mute 24h</button>
        <button class="qa-btn danger" onclick="modUser('ban')">🔨 Ban</button>
        <button class="qa-btn" onclick="modUser('trust')">✅ Trust</button>
        <button class="qa-btn" onclick="modUser('untrust')">❌ Untrust</button>
        <button class="qa-btn" onclick="modUser('clear_warns')">🧹 Clear Warns</button>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;padding-top:6px;border-top:1px solid var(--border);">
        <input id="setRepVal" type="number" class="ctrl" placeholder="Rep" style="width:90px;" />
        <button class="qa-btn" onclick="modUserValue('set_rep', $('setRepVal').value)">Set Rep</button>
        <input id="setMsgVal" type="number" class="ctrl" placeholder="Msgs" style="width:90px;" />
        <button class="qa-btn" onclick="modUserValue('set_mcount', $('setMsgVal').value)">Set Msgs</button>
      </div>
    </div>
  </div>

  <!-- EDIT FILE METADATA MODAL -->
  <div id="editFileModal" class="modal-backdrop" onclick="if(event.target===this) closeEditFileModal()">
    <div class="modal-sheet">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong id="editFileTitle">Edit File</strong>
        <button class="icon-btn" style="width:30px;height:30px;" onclick="closeEditFileModal()">✕</button>
      </div>
      <input id="editFileVer" type="text" class="ctrl" placeholder="Version (e.g. 3.8.1)" />
      <textarea id="editFileLog" class="ctrl" placeholder="Changelog / release notes..."></textarea>
      <button class="btn" onclick="saveEditFileMeta()">💾 Save Changes</button>
    </div>
  </div>

  <!-- EDIT CHANNEL MODAL -->
  <div id="editChannelModal" class="modal-backdrop" onclick="if(event.target===this) closeEditChannelModal()">
    <div class="modal-sheet">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>Edit Required Channel</strong>
        <button class="icon-btn" style="width:30px;height:30px;" onclick="closeEditChannelModal()">✕</button>
      </div>
      <input id="editChannelId" type="text" class="ctrl" placeholder="Chat ID (-100...) or @username" />
      <input id="editChannelTitle" type="text" class="ctrl" placeholder="Channel Title" />
      <input id="editChannelUrl" type="url" class="ctrl" placeholder="Invite URL (https://t.me/...)" />
      <button class="btn" onclick="saveEditChannel()">💾 Save Channel</button>
    </div>
  </div>

  <!-- BOTTOM NAV -->
  <nav class="bottom-nav">
    <button class="nav-btn active" data-tab="inbox" onclick="switchTab('inbox')">💬<span>Inbox</span></button>
    <button class="nav-btn" data-tab="files" onclick="switchTab('files')">📦<span>Files</span></button>
    <button class="nav-btn" data-tab="settings" onclick="switchTab('settings')">⚙️<span>Settings</span></button>
    <button class="nav-btn" data-tab="tools" onclick="switchTab('tools')">🛠<span>Tools</span></button>
    <button class="nav-btn" data-tab="stats" onclick="switchTab('stats')">📊<span>Stats</span></button>
  </nav>

<script>
  const tg = window.Telegram.WebApp;
  tg.ready();
  tg.expand();

  const headers = {
    "Content-Type": "application/json",
    "X-Telegram-Init-Data": tg.initData || ""
  };

  let groups = [], channels = [];
  let activeChatId = null, activeChatTitle = "";
  let activeTab = "inbox";
  let selectedMsg = null, editMode = false;
  let lastRenderedSig = "", allowedReactions = { mode: "all", emojis: [] };
  let toastTimer = null;
  let uploadMode = "file";
  let templatesCache = [];
  let channelHealthMap = {};
  let editingFileName = "";

  const COLORS = ["#2563eb","#7c3aed","#0891b2","#059669","#d97706","#dc2626","#db2777","#4f46e5"];
  const $ = id => document.getElementById(id);

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
  }
  function showToast(msg, isErr = false) {
    clearTimeout(toastTimer);
    const t = $("toast");
    t.textContent = msg;
    t.className = isErr ? "show error" : "show";
    toastTimer = setTimeout(() => { t.className = ""; }, 2600);
  }
  function avatarColor(seed) {
    let h = 0;
    for (const ch of String(seed || "U")) h = (h * 31 + ch.charCodeAt(0)) | 0;
    return COLORS[Math.abs(h) % COLORS.length];
  }

  function switchTab(tab) {
    activeTab = tab;
    document.querySelectorAll(".tab-panel").forEach(p => p.classList.remove("active"));
    document.querySelectorAll(".nav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
    $(`tab-${tab}`).classList.add("active");
    if (tab === "files") loadFilesAndChannels();
    if (tab === "settings") loadSettings();
    if (tab === "tools") loadTools();
    if (tab === "stats") loadStats();
  }

  // ===== GROUPS & REACTIONS =====
  async function loadGroups() {
    const res = await fetch("/api/groups", { headers });
    if (!res.ok) {
      $("groupSelect").innerHTML = `<option value="">Restricted (${res.status})</option>`;
      $("messages").innerHTML = `<div class="empty"><strong>Access Restricted</strong>Open inside Telegram as an authorized admin.</div>`;
      return;
    }
    const data = await res.json();
    groups = data.groups || [];
    const privateChats = data.private_chats || [];
    channels = data.channels || [];

    const targets = [...groups, ...channels];
    $("annTarget").innerHTML = targets.map(t => `<option value="${t.chat_id}">${esc(t.chat_title)}</option>`).join("");

    const allInboxChats = [...groups, ...privateChats];
    if (!allInboxChats.length) {
      $("groupSelect").innerHTML = '<option value="">No chats logged yet</option>';
      $("messages").innerHTML = '<div class="empty"><strong>No messages yet</strong>Send a message in a group or DM the bot, then tap refresh.</div>';
      return;
    }

    let optHtml = "";
    if (groups.length) {
      optHtml += `<optgroup label="Groups">${groups.map(g => `<option value="${g.chat_id}">${esc(g.chat_title)} (${g.msg_count})</option>`).join("")}</optgroup>`;
    }
    if (privateChats.length) {
      optHtml += `<optgroup label="Private Chats (DMs)">${privateChats.map(d => `<option value="${d.chat_id}">💬 ${esc(d.chat_title)} (${d.msg_count})</option>`).join("")}</optgroup>`;
    }
    $("groupSelect").innerHTML = optHtml;

    const existing = allInboxChats.find(x => Number(x.chat_id) === Number(activeChatId));
    const chosen = existing || allInboxChats[0];
    $("groupSelect").value = String(chosen.chat_id);
    activeChatId = chosen.chat_id;
    activeChatTitle = chosen.chat_title;
    await Promise.all([loadMessages(true), loadAllowedReactions()]);
  }

  async function loadAllowedReactions(force = false) {
    if (!activeChatId) return;
    const res = await fetch(`/api/reactions?chat_id=${activeChatId}${force ? "&refresh=1" : ""}`, { headers });
    if (!res.ok) return;
    allowedReactions = await res.json();
    $("emojiDrawer").classList.remove("open");

    const list = (allowedReactions.emojis && allowedReactions.emojis.length)
      ? allowedReactions.emojis
      : ["👍","❤️","🔥","😂","😮","😢","🙏","👏","🎉","🤔","💯","⚡"];

    const note = allowedReactions.raw_count === 0 && allowedReactions.mode !== "all"
      ? '<span style="font-size:11px;color:var(--hint);margin-right:4px;white-space:nowrap;">Default set:</span>'
      : "";

    $("emojiStrip").innerHTML =
      note +
      `<button class="emoji-btn clear-btn" onclick="quickReact('')">Clear</button>` +
      list.slice(0, 12).map(e => `<button class="emoji-btn" onclick="quickReact('${esc(e)}')">${esc(e)}</button>`).join("");

    if (list.length > 12) {
      $("moreEmojisBtn").style.display = "inline-flex";
      $("emojiDrawer").innerHTML = list.map(e => `<button class="emoji-btn" onclick="quickReact('${esc(e)}')">${esc(e)}</button>`).join("");
    } else {
      $("moreEmojisBtn").style.display = "none";
    }
  }
  function toggleEmojiDrawer() { $("emojiDrawer").classList.toggle("open"); }

  // ===== FILES & CHANNELS TAB =====
  function setUploadMode(mode) {
    uploadMode = mode;
    $("modeFileBtn").classList.toggle("active", mode === "file");
    $("modeUrlBtn").classList.toggle("active", mode === "url");
    $("tplFileWrap").style.display = mode === "file" ? "block" : "none";
    $("tplUrlWrap").style.display = mode === "url" ? "block" : "none";
  }

  function resetUploadForm() {
    $("uploadCardTitle").textContent = "Upload / Update File";
    $("resetUploadBtn").style.display = "none";
    $("tplName").value = "";
    $("tplVer").value = "";
    $("tplLog").value = "";
    $("tplFile").value = "";
    $("tplUrl").value = "";
    $("tplDefault").checked = false;
    $("tplReqSub").checked = true;
    $("tplAnnounce").checked = false;
    $("tplBtn").textContent = "📦 Save File";
  }

  function startReplaceFile(name) {
    const t = templatesCache.find(x => x.name === name);
    if (!t) return;
    $("uploadCardTitle").textContent = `Replace: ${t.name}`;
    $("resetUploadBtn").style.display = "inline-block";
    $("tplName").value = t.name;
    $("tplVer").value = t.version || "1.0";
    $("tplLog").value = t.changelog || "";
    $("tplUrl").value = t.file_url || "";
    $("tplDefault").checked = !!t.is_default;
    $("tplReqSub").checked = !!t.require_sub;
    $("tplBtn").textContent = `🔄 Update ${t.name}`;
    setUploadMode(t.file_type === "url" ? "url" : "file");
    $("filesScroll").scrollTo({ top: 0, behavior: "smooth" });
    showToast(`Editing ${t.name} — pick new file or URL`);
  }

  async function loadFilesAndChannels() {
    await Promise.all([loadTemplates(), loadChannels()]);
  }

  async function loadTemplates() {
    const res = await fetch("/api/templates", { headers });
    if (!res.ok) return;
    const data = await res.json();
    templatesCache = data.templates || [];
    $("filesCountTitle").textContent = `Uploaded Files (${templatesCache.length})`;
    $("defaultBadge").textContent = `⭐ ${data.default_file || "default"}`;

    if (!templatesCache.length) {
      $("tplList").innerHTML = `<div class="field-desc">No files in DB yet (fallback URL active). Upload your first file above.</div>`;
      return;
    }

    $("tplList").innerHTML = templatesCache.map(t => `
      <div class="file-item ${t.is_default ? "is-def" : ""}">
        <div class="file-top">
          <div>
            <div class="file-name">
              <span>${t.is_default ? "⭐ " : "📦 "}${esc(t.name)}</span>
              <span class="pill accent">v${esc(t.version)}</span>
              <span class="pill">${esc(t.file_type)}</span>
              <span class="pill ${t.is_active ? "ok" : "danger"}">${t.is_active ? "Active" : "Off"}</span>
              <span class="pill">${t.require_sub ? "🔒 Sub" : "🔓 Free"}</span>
            </div>
            <div class="field-desc" style="margin-top:4px;">📥 ${t.download_count.toLocaleString()} downloads • Updated ${esc(t.uploaded_at || "—")}</div>
          </div>
        </div>
        ${t.changelog ? `<div class="file-notes">${esc(t.changelog)}</div>` : ""}
        <div class="file-actions">
          <button class="qa-btn accent" onclick="fileAction('${esc(t.name)}','test_deliver')">🧪 Test</button>
          <button class="qa-btn" onclick="fileAction('${esc(t.name)}','test_gate')">🚪 Gate</button>
          ${t.is_default ? "" : `<button class="qa-btn" onclick="fileAction('${esc(t.name)}','set_default')">⭐ Default</button>`}
          <button class="qa-btn" onclick="copyShareLink('${esc(t.share_link)}')">📋 Link</button>
          <button class="qa-btn" onclick="startReplaceFile('${esc(t.name)}')">🔄 Replace</button>
          <button class="qa-btn" onclick="openEditFileModal('${esc(t.name)}')">✏️ Edit</button>
          <button class="qa-btn" onclick="fileAction('${esc(t.name)}','toggle_sub')">${t.require_sub ? "🔓 No Sub" : "🔒 Req Sub"}</button>
          <button class="qa-btn" onclick="fileAction('${esc(t.name)}','toggle_active')">${t.is_active ? "⏸ Disable" : "▶️ Enable"}</button>
          <button class="qa-btn" onclick="fileAction('${esc(t.name)}','announce')">📢 Announce</button>
          <button class="qa-btn danger" onclick="confirmDeleteFile('${esc(t.name)}')">🗑</button>
        </div>
      </div>
    `).join("");
  }

  async function uploadTemplate() {
    const name = $("tplName").value.trim();
    if (!name) return showToast("Enter a file name", true);
    const file = $("tplFile").files[0];
    const url = $("tplUrl").value.trim();
    if (uploadMode === "file" && !file) return showToast("Choose a file to upload", true);
    if (uploadMode === "url" && !url) return showToast("Paste a direct https:// URL", true);

    $("tplBtn").disabled = true;
    try {
      const fd = new FormData();
      fd.append("name", name);
      fd.append("version", $("tplVer").value.trim() || "1.0");
      fd.append("changelog", $("tplLog").value.trim());
      fd.append("set_default", $("tplDefault").checked ? "true" : "false");
      fd.append("require_sub", $("tplReqSub").checked ? "true" : "false");
      fd.append("announce", $("tplAnnounce").checked ? "true" : "false");
      if (uploadMode === "file") fd.append("file", file);
      else fd.append("file_url", url);

      const res = await fetch("/api/templates", {
        method: "POST",
        headers: { "X-Telegram-Init-Data": tg.initData || "" },
        body: fd
      });
      const out = await res.json();
      if (!res.ok) return showToast(out.error || "Upload failed", true);
      resetUploadForm();
      showToast(out.message || "File saved");
      loadTemplates();
    } finally {
      $("tplBtn").disabled = false;
    }
  }

  async function fileAction(name, action, extra = {}) {
    const res = await fetch("/api/templates/action", {
      method: "POST",
      headers,
      body: JSON.stringify({ name, action, ...extra })
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Action failed", true);
    showToast(out.message || "Done");
    if (!["test_deliver", "test_gate", "announce"].includes(action)) {
      loadTemplates();
    }
  }

  function confirmDeleteFile(name) {
    const run = () => fileAction(name, "delete");
    if (tg.showConfirm) tg.showConfirm(`Delete file '${name}'?`, ok => ok && run());
    else if (confirm(`Delete file '${name}'?`)) run();
  }

  function copyShareLink(link) {
    if (!link) return showToast("No share link available", true);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(link).then(() => showToast("Share link copied!"));
    } else {
      prompt("Copy link:", link);
    }
  }

  function openEditFileModal(name) {
    const t = templatesCache.find(x => x.name === name);
    if (!t) return;
    editingFileName = name;
    $("editFileTitle").textContent = `Edit ${t.name}`;
    $("editFileVer").value = t.version || "1.0";
    $("editFileLog").value = t.changelog || "";
    $("editFileModal").classList.add("open");
  }
  function closeEditFileModal() { $("editFileModal").classList.remove("open"); }
  async function saveEditFileMeta() {
    if (!editingFileName) return;
    await fileAction(editingFileName, "edit_meta", {
      version: $("editFileVer").value.trim() || "1.0",
      changelog: $("editFileLog").value.trim()
    });
    closeEditFileModal();
  }

  let channelsCache = [];
  let editingChannelId = null;

  async function loadChannels() {
    const res = await fetch("/api/channels", { headers });
    if (!res.ok) return;
    const data = await res.json();
    $("globalForceSubToggle").checked = !!data.force_sub_enabled;
    $("joinCaptionInput").value = data.join_caption || "";
    const list = data.channels || [];
    channelsCache = list;

    if (!list.length) {
      $("channelsList").innerHTML = `<div class="field-desc">No required channels — downloads are open to everyone.</div>`;
      return;
    }

    $("channelsList").innerHTML = list.map(c => {
      const h = channelHealthMap[String(c.chat_id)];
      const hBadge = h
        ? `<span class="pill ${h.ok ? "ok" : "danger"}">${h.ok ? "✅ Admin" : "⚠️ " + esc(h.status).slice(0, 24)}</span>`
        : "";
      return `
        <div class="list-item">
          <div style="min-width:0;flex:1;">
            <div style="font-weight:600;display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
              <span>${esc(c.title)}</span>${hBadge}
            </div>
            <div class="field-desc" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
              <code>${c.chat_id}</code> • ${esc(c.invite_url)}
            </div>
          </div>
          <div style="display:flex;align-items:center;gap:6px;">
            <label class="switch">
              <input type="checkbox" ${c.is_active ? "checked" : ""} onchange="channelAction('toggle', {chat_id:${c.chat_id}})" />
              <span class="slider"></span>
            </label>
            <button class="qa-btn" onclick="openEditChannelModal(${c.chat_id})">✏️</button>
            <button class="qa-btn danger" onclick="channelAction('delete', {chat_id:${c.chat_id}})">🗑</button>
          </div>
        </div>`;
    }).join("");
  }

  function openEditChannelModal(chatId) {
    const c = channelsCache.find(x => Number(x.chat_id) === Number(chatId));
    if (!c) return;
    editingChannelId = c.chat_id;
    $("editChannelId").value = String(c.chat_id);
    $("editChannelTitle").value = c.title || "";
    $("editChannelUrl").value = c.invite_url || "";
    $("editChannelModal").classList.add("open");
  }
  function closeEditChannelModal() { $("editChannelModal").classList.remove("open"); }
  async function saveEditChannel() {
    if (editingChannelId === null) return;
    const chat_id = $("editChannelId").value.trim();
    const title = $("editChannelTitle").value.trim();
    const invite_url = $("editChannelUrl").value.trim();
    if (!chat_id) return showToast("Channel ID or @username is required", true);
    if (!invite_url) return showToast("Invite URL is required", true);
    await channelAction("edit", {
      old_chat_id: editingChannelId,
      chat_id,
      title,
      invite_url
    });
    closeEditChannelModal();
  }

  async function channelAction(action, payload = {}) {
    const res = await fetch("/api/channels", {
      method: "POST",
      headers,
      body: JSON.stringify({ action, ...payload })
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Channel action failed", true);
    showToast(out.message || "Updated");
    if (action === "check" && out.results) {
      channelHealthMap = out.results;
    }
    loadChannels();
    if (["add", "delete"].includes(action)) loadGroups();
  }

  function toggleGlobalForceSub(enabled) { channelAction("toggle_global", { enabled }); }
  function saveJoinCaption() { channelAction("save_caption", { caption: $("joinCaptionInput").value }); }
  async function addChannel() {
    const target = $("chTarget").value.trim();
    const invite_url = $("chInviteUrl").value.trim();
    if (!target) return showToast("Enter @username or chat ID", true);
    $("chAddBtn").disabled = true;
    try {
      await channelAction("add", { target, invite_url });
      $("chTarget").value = "";
      $("chInviteUrl").value = "";
    } finally { $("chAddBtn").disabled = false; }
  }
  async function checkChannelsAccess() {
    $("checkChBtn").disabled = true;
    try { await channelAction("check"); }
    finally { $("checkChBtn").disabled = false; }
  }

  // ===== INBOX =====
  function filterInbox() {
    const q = $("inboxSearch").value.trim().toLowerCase();
    document.querySelectorAll(".msg-row").forEach(row => {
      row.style.display = (!q || row.textContent.toLowerCase().includes(q)) ? "flex" : "none";
    });
  }

  function sanitizeTelegramHtml(raw) {
    const allowed = new Set(["B", "STRONG", "I", "EM", "U", "INS", "S", "STRIKE", "DEL", "CODE", "PRE", "A", "TG-SPOILER", "BLOCKQUOTE"]);
    const doc = new DOMParser().parseFromString(raw || "", "text/html");
    function cleanNode(node) {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
      if (node.nodeType !== Node.ELEMENT_NODE) return document.createTextNode("");
      const tag = node.tagName.toUpperCase();
      if (!allowed.has(tag)) {
        const frag = document.createDocumentFragment();
        node.childNodes.forEach(c => frag.appendChild(cleanNode(c)));
        return frag;
      }
      const el = document.createElement(tag.toLowerCase());
      if (tag === "A") {
        const href = (node.getAttribute("href") || "").trim();
        if (/^(https?:|tg:)/i.test(href)) {
          el.setAttribute("href", href);
          el.setAttribute("rel", "noopener noreferrer");
          el.setAttribute("target", "_blank");
        }
      }
      node.childNodes.forEach(c => el.appendChild(cleanNode(c)));
      return el;
    }
    const out = document.createElement("div");
    doc.body.childNodes.forEach(c => out.appendChild(cleanNode(c)));
    return out.innerHTML;
  }

  function togglePreview() {
    const box = $("htmlPreview");
    if (box.style.display === "none") {
      const val = $("replyInput").value;
      box.innerHTML = val ? sanitizeTelegramHtml(val) : "<i>Nothing to preview</i>";
      box.style.display = "block";
    } else {
      box.style.display = "none";
    }
  }

  async function loadMessages(forceScroll = false) {
    if (!activeChatId) return;
    const el = $("messages");
    const stick = forceScroll || (el.scrollHeight - el.scrollTop - el.clientHeight < 90);
    const res = await fetch(`/api/messages?chat_id=${activeChatId}`, { headers });
    if (!res.ok) return;
    const list = (await res.json()).messages || [];
    const sig = JSON.stringify(list.map(m => [m.msg_id, m.text])) + ":" + (selectedMsg?.msg_id || "");
    if (!forceScroll && sig === lastRenderedSig) return;
    lastRenderedSig = sig;

    if (!list.length) {
      el.innerHTML = '<div class="empty"><strong>No messages yet</strong></div>';
      return;
    }
    el.innerHTML = list.map(m => {
      const sel = selectedMsg?.msg_id === m.msg_id ? " selected" : "";
      const bot = m.is_bot ? " bot" : "";
      const av = m.is_bot ? "" : `<div class="avatar" style="background:${avatarColor(m.user_id || m.sender_name)}">${esc((m.sender_name || "U")[0].toUpperCase())}</div>`;
      const q = m.reply_to_preview ? `<div class="reply-quote">↪ ${esc(m.reply_to_preview)}</div>` : "";
      const med = m.media_type ? `<div class="badge">${esc(m.media_type)}</div>` : "";
      return `
        <div class="msg-row${bot}">
          ${av}
          <div class="msg${bot}${sel}" data-id="${m.msg_id}" data-uid="${m.user_id || ""}" data-sender="${esc(m.sender_name)}" data-text="${esc(m.text)}" data-bot="${m.is_bot ? "1" : "0"}">
            <div class="meta"><span class="sender">${esc(m.sender_name)}</span><span class="time">${esc(m.time)}</span></div>
            ${q}${med}
            <div class="body">${esc(m.text)}</div>
          </div>
        </div>`;
    }).join("");

    document.querySelectorAll(".msg").forEach(node => {
      node.onclick = () => {
        const id = Number(node.dataset.id);
        if (selectedMsg?.msg_id === id) return clearSelection();
        selectedMsg = {
          msg_id: id,
          user_id: node.dataset.uid ? Number(node.dataset.uid) : null,
          sender: node.dataset.sender,
          text: node.dataset.text,
          preview: `${node.dataset.sender}: ${node.dataset.text || "[Media]"}`.slice(0, 75),
          is_bot: node.dataset.bot === "1"
        };
        editMode = false;
        $("actionModeLabel").textContent = "Replying to";
        $("replyPreview").textContent = selectedMsg.preview;
        $("sendBtn").textContent = "Reply";
        $("editBtn").style.display = selectedMsg.is_bot ? "inline-block" : "none";
        const isGroupChat = Number(activeChatId) < 0;
        const canPriv = (isGroupChat && !selectedMsg.is_bot && selectedMsg.user_id);
        $("userInfoBtn").style.display = canPriv ? "inline-block" : "none";
        $("privTargetBtn").style.display = canPriv ? "inline-block" : "none";
        privateTargetMode = false;
        $("privTargetBtn").textContent = "🔒 Private: OFF";
        $("privTargetBtn").classList.remove("ok");
        document.querySelectorAll(".msg").forEach(x => x.classList.remove("selected"));
        node.classList.add("selected");
        $("actionBar").classList.add("show");
      };
    });

    if ($("inboxSearch").value.trim()) filterInbox();
    if (stick) el.scrollTop = el.scrollHeight;
  }

  function startEditMode() {
    if (!selectedMsg?.is_bot) return;
    editMode = true;
    $("actionModeLabel").textContent = `Editing #${selectedMsg.msg_id}`;
    $("replyInput").value = selectedMsg.text || "";
    $("sendBtn").textContent = "Save";
    $("replyInput").focus();
  }
  let privateTargetMode = false;
  function togglePrivateTarget() {
    if (!selectedMsg?.user_id) return;
    privateTargetMode = !privateTargetMode;
    $("privTargetBtn").textContent = privateTargetMode ? "🔒 Private: ON" : "🔒 Private: OFF";
    $("sendBtn").textContent = privateTargetMode ? "Send Private" : "Reply";
  }

  function clearSelection() {
    selectedMsg = null; editMode = false; privateTargetMode = false;
    $("privTargetBtn").style.display = "none";
    $("privTargetBtn").textContent = "🔒 Private: OFF";
    $("sendBtn").textContent = "Send";
    $("actionBar").classList.remove("show");
    $("emojiDrawer").classList.remove("open");
    document.querySelectorAll(".msg").forEach(x => x.classList.remove("selected"));
  }

  let pendingFile = null;

  function wrapTag(open, close) {
    const el = $("replyInput");
    const s = el.selectionStart, e = el.selectionEnd;
    const sel = el.value.slice(s, e) || "text";
    el.value = el.value.slice(0, s) + open + sel + close + el.value.slice(e);
    el.focus();
    el.setSelectionRange(s + open.length, s + open.length + sel.length);
  }

  function insertLink() {
    const url = prompt("Enter URL (https://...):");
    if (!url) return;
    wrapTag(`<a href="${url.trim()}">`, "</a>");
  }

  function onMediaPicked(input) {
    const file = input.files && input.files[0];
    if (!file) return;
    pendingFile = file;
    $("mediaName").textContent = `${file.name} (${(file.size / 1024).toFixed(0)} KB)`;
    const thumb = $("mediaThumb");
    if (file.type.startsWith("image/")) {
      thumb.src = URL.createObjectURL(file);
      thumb.style.display = "block";
    } else {
      thumb.style.display = "none";
    }
    $("mediaPreview").classList.add("show");
  }

  function clearMedia() {
    pendingFile = null;
    $("mediaInput").value = "";
    $("mediaThumb").style.display = "none";
    $("mediaPreview").classList.remove("show");
  }

  async function submitAction() {
    const text = $("replyInput").value.trim();
    if ((!text && !pendingFile) || !activeChatId) return;
    $("sendBtn").disabled = true;
    try {
      let res;
      if (editMode && selectedMsg) {
        res = await fetch("/api/edit", {
          method: "POST",
          headers,
          body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id, text, use_html: true })
        });
      } else {
        const fd = new FormData();
        fd.append("chat_id", activeChatId);
        fd.append("chat_title", activeChatTitle);
        fd.append("text", text);
        fd.append("use_html", "true");
        if (selectedMsg?.msg_id) fd.append("reply_to_msg_id", selectedMsg.msg_id);
        if (selectedMsg?.preview) fd.append("reply_to_preview", selectedMsg.preview);
        if (privateTargetMode && selectedMsg?.user_id) {
          fd.append("private_user_id", selectedMsg.user_id);
          fd.append("private_user_name", selectedMsg.sender || "");
        }
        if (pendingFile) fd.append("media", pendingFile);
        const btns = $("replyButtons").value.trim();
        if (btns) fd.append("buttons", btns);

        res = await fetch("/api/reply", {
          method: "POST",
          headers: { "X-Telegram-Init-Data": tg.initData || "" },
          body: fd
        });
      }
      const out = await res.json();
      if (!res.ok) return showToast(out.error || "Failed", true);
      $("replyInput").value = "";
      $("replyButtons").value = "";
      $("btnBox").style.display = "none";
      $("htmlPreview").style.display = "none";
      clearMedia();
      clearSelection();
      lastRenderedSig = "";
      showToast(editMode ? "Updated" : "Sent");
      await loadMessages(true);
    } finally {
      $("sendBtn").disabled = false;
    }
  }

  async function quickReact(emoji) {
    if (!selectedMsg) return;
    const res = await fetch("/api/react", { method: "POST", headers, body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id, emoji }) });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Error", true);
    showToast(emoji ? `Reacted ${emoji}` : "Reaction cleared");
    clearSelection();
  }
  async function quickPin() {
    if (!selectedMsg) return;
    const res = await fetch("/api/pin", { method: "POST", headers, body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id }) });
    if (res.ok) { showToast("Pinned"); clearSelection(); } else showToast((await res.json()).error, true);
  }
  function quickDelete() {
    if (!selectedMsg) return;
    const run = async () => {
      const res = await fetch("/api/delete", { method: "POST", headers, body: JSON.stringify({ chat_id: activeChatId, msg_id: selectedMsg.msg_id }) });
      if (res.ok) { showToast("Deleted"); clearSelection(); lastRenderedSig = ""; loadMessages(false); }
      else showToast((await res.json()).error, true);
    };
    if (tg.showConfirm) tg.showConfirm("Delete this message?", ok => ok && run());
    else if (confirm("Delete this message?")) run();
  }

  // ===== USER MOD MODAL =====
  async function openUserModal() {
    if (!selectedMsg?.user_id) return;
    $("modalUserTitle").textContent = `${selectedMsg.sender} (${selectedMsg.user_id})`;
    $("modalUserBody").textContent = "Loading profile...";
    $("userModal").classList.add("open");
    const res = await fetch(`/api/user_info?chat_id=${activeChatId}&user_id=${selectedMsg.user_id}`, { headers });
    if (!res.ok) { $("modalUserBody").textContent = "Failed to load user data."; return; }
    const u = await res.json();
    $("setRepVal").value = u.rep_points ?? 0;
    $("setMsgVal").value = u.total_messages ?? 0;
    $("modalUserBody").innerHTML = `
      <div><b>AI Trust Score:</b> ${u.trust_score}% &nbsp;|&nbsp; <b>Trusted:</b> ${u.is_trusted ? "✅ Yes" : "No"}</div>
      <div><b>Level:</b> ${u.level} (${u.xp} XP) &nbsp;|&nbsp; <b>Rep:</b> ⭐ ${u.rep_points}</div>
      <div><b>Messages:</b> ${u.total_messages} (${u.messages_24h} in 24h)</div>
      <div><b>Warnings:</b> ${u.warn_count}/3 active (${u.total_warnings_ever} total)</div>
    `;
  }
  function closeUserModal() { $("userModal").classList.remove("open"); }
  async function modUser(action) {
    if (!selectedMsg?.user_id) return;
    const res = await fetch("/api/moderate", {
      method: "POST", headers,
      body: JSON.stringify({ chat_id: activeChatId, user_id: selectedMsg.user_id, action })
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Action failed", true);
    showToast(out.message || "Done");
    openUserModal();
  }
  async function modUserValue(action, val) {
    if (!selectedMsg?.user_id || val === "") return;
    const res = await fetch("/api/moderate", {
      method: "POST", headers,
      body: JSON.stringify({ chat_id: activeChatId, user_id: selectedMsg.user_id, action, value: Number(val) })
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Failed", true);
    showToast(out.message || "Updated");
    openUserModal();
  }

  // ===== SETTINGS =====
  async function loadSettings() {
    if (!activeChatId) return;
    const box = $("settingsContainer");
    box.innerHTML = '<div class="empty">Loading settings...</div>';
    const [res, lockRes] = await Promise.all([
      fetch(`/api/settings?chat_id=${activeChatId}`, { headers }),
      fetch(`/api/lockdown?chat_id=${activeChatId}`, { headers })
    ]);
    if (!res.ok) { box.innerHTML = '<div class="empty">Failed to load settings.</div>'; return; }
    const { schema, values } = await res.json();
    const isLocked = lockRes.ok ? (await lockRes.json()).locked : false;

    const panicCard = `
      <div class="card">
        <div class="card-title">Emergency Raid Control</div>
        <div class="field-row">
          <div>
            <div class="field-label">${isLocked ? "🔒 Group is Locked" : "🔓 Group is Open"}</div>
            <div class="field-desc">Instantly mute or unmute all non-admins</div>
          </div>
          <button class="btn ${isLocked ? "sec" : "danger"}" onclick="toggleLockdown(${!isLocked})">
            ${isLocked ? "Unlock Group" : "Lock Group"}
          </button>
        </div>
      </div>`;

    box.innerHTML = panicCard + schema.map(sec => `
      <div class="card">
        <div class="card-title">${esc(sec.section)}</div>
        ${sec.fields.map(f => {
          const val = values[f.key];
          if (f.type === "bool") {
            return `<div class="field-row">
              <div><div class="field-label">${esc(f.label)}</div>${f.desc ? `<div class="field-desc">${esc(f.desc)}</div>` : ""}</div>
              <label class="switch"><input type="checkbox" ${val ? "checked" : ""} onchange="saveSetting('${f.key}', this.checked)"><span class="slider"></span></label>
            </div>`;
          }
          if (f.type === "select") {
            return `<div class="field-row">
              <div class="field-label">${esc(f.label)}</div>
              <select class="ctrl" onchange="saveSetting('${f.key}', this.value)">
                ${f.options.map(o => `<option value="${esc(o)}" ${val === o ? "selected" : ""}>${esc(o)}</option>`).join("")}
              </select>
            </div>`;
          }
          if (f.type === "int") {
            return `<div class="field-row">
              <div><div class="field-label">${esc(f.label)}</div>${f.desc ? `<div class="field-desc">${esc(f.desc)}</div>` : ""}</div>
              <input type="number" class="ctrl" min="${f.min ?? 0}" max="${f.max ?? 9999}" value="${val ?? 0}" onchange="saveSetting('${f.key}', Number(this.value))">
            </div>`;
          }
          return `<div class="field-row col">
            <div><div class="field-label">${esc(f.label)}</div>${f.desc ? `<div class="field-desc">${esc(f.desc)}</div>` : ""}</div>
            <textarea class="ctrl" onblur="saveSetting('${f.key}', this.value.trim() || null)">${esc(val || "")}</textarea>
          </div>`;
        }).join("")}
      </div>
    `).join("");
  }

  async function toggleLockdown(lock) {
    const res = await fetch("/api/lockdown", {
      method: "POST", headers,
      body: JSON.stringify({ chat_id: activeChatId, lock })
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Failed", true);
    showToast(lock ? "Group locked" : "Group unlocked");
    loadSettings();
  }

  async function saveSetting(key, value) {
    const res = await fetch("/api/settings", {
      method: "POST", headers,
      body: JSON.stringify({ chat_id: activeChatId, key, value })
    });
    if (res.ok) showToast(`Saved ${key.replace(/_/g, " ")}`);
    else showToast((await res.json()).error || "Save failed", true);
  }

  // ===== TOOLS =====
  async function loadTools() {
    const [annRes, rssRes] = await Promise.all([
      fetch("/api/announcements", { headers }),
      fetch(`/api/rss?chat_id=${activeChatId || ""}`, { headers })
    ]);
    if (annRes.ok) {
      const items = (await annRes.json()).announcements || [];
      $("annList").innerHTML = items.length ? items.map(a => `
        <div class="list-item">
          <div><b>#${a.id}</b> [${esc(a.type)} ${esc(a.time_val)}]<div style="color:var(--hint);font-size:12px;">${esc(a.text).slice(0, 60)}</div></div>
          <button class="qa-btn danger" onclick="delAnnouncement(${a.id})">Del</button>
        </div>`).join("") : '<div class="field-desc">No active schedules.</div>';
    }
    if (rssRes.ok) {
      const feeds = (await rssRes.json()).feeds || [];
      $("rssList").innerHTML = feeds.length ? feeds.map(f => `
        <div class="list-item">
          <div style="overflow:hidden;text-overflow:ellipsis;">${esc(f.feed_url)}</div>
          <button class="qa-btn danger" onclick="delRss('${esc(f.feed_url)}')">Del</button>
        </div>`).join("") : '<div class="field-desc">No RSS feeds in this group.</div>';
    }
  }

  async function addAnnouncement() {
    const res = await fetch("/api/announcements", {
      method: "POST", headers,
      body: JSON.stringify({ chat_id: $("annTarget").value, type: $("annType").value, time_val: $("annTime").value, text: $("annText").value })
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error, true);
    $("annText").value = "";
    showToast("Scheduled");
    loadTools();
  }
  async function delAnnouncement(id) {
    await fetch(`/api/announcements?id=${id}`, { method: "DELETE", headers });
    showToast("Removed");
    loadTools();
  }
  async function addRss() {
    const url = $("rssUrl").value.trim();
    if (!url || !activeChatId) return;
    await fetch("/api/rss", { method: "POST", headers, body: JSON.stringify({ chat_id: activeChatId, feed_url: url }) });
    $("rssUrl").value = "";
    showToast("Feed added");
    loadTools();
  }
  async function delRss(url) {
    await fetch("/api/rss", { method: "DELETE", headers, body: JSON.stringify({ chat_id: activeChatId, feed_url: url }) });
    showToast("Feed removed");
    loadTools();
  }
  async function sendBroadcast() {
    const text = $("broadcastText").value.trim();
    const buttons = $("broadcastButtons").value.trim();
    if (!text) return;
    $("broadcastBtn").disabled = true;
    try {
      const res = await fetch("/api/broadcast", {
        method: "POST",
        headers,
        body: JSON.stringify({ text, buttons })
      });
      const out = await res.json();
      if (!res.ok) return showToast(out.error, true);
      $("broadcastText").value = "";
      $("broadcastButtons").value = "";
      if (out.started) {
        showToast(`Broadcast started for ${out.total} users. Report will arrive in your DM.`);
      } else {
        showToast(`Sent: ${out.sent}/${out.total} (Failed: ${out.failed})`);
      }
    } finally { $("broadcastBtn").disabled = false; }
  }

  // ===== STATS =====
  async function loadStats() {
    if (!activeChatId) return;
    const days = $("statsDays").value;
    const res = await fetch(`/api/stats?chat_id=${activeChatId}&days=${days}`, { headers });
    if (!res.ok) return;
    const { analytics, audit_logs, downloads } = await res.json();

    $("analyticsGrid").innerHTML = [
      ["Messages", analytics.messages ?? 0],
      ["Joins / Leaves", `${analytics.joins ?? 0} / ${analytics.leaves ?? 0}`],
      ["Spam Blocked", analytics.spam_blocks ?? 0],
      ["Warnings", analytics.warnings ?? 0]
    ].map(([l, v]) => `<div class="stat-box"><div class="stat-val">${esc(v)}</div><div class="stat-lbl">${esc(l)}</div></div>`).join("");

    $("auditList").innerHTML = audit_logs.length ? audit_logs.map(l => `
      <div class="list-item">
        <div><b>${esc(l.action)}</b> on <code>${esc(l.target)}</code><div class="field-desc">${esc(l.reason || "No reason")}</div></div>
        <span class="time">${esc(l.time)}</span>
      </div>`).join("") : '<div class="field-desc">No audit logs yet.</div>';

    $("downloadsList").innerHTML = `<div class="field-desc" style="margin-bottom:6px;">Total downloads: <b>${downloads.total}</b></div>` +
      (downloads.items.length ? downloads.items.map(d => `
        <div class="list-item">
          <div><b>${esc(d.name)}</b> v${esc(d.version)} ${d.latest ? "✅" : "⏸"}</div>
          <span>${d.count}</span>
        </div>`).join("") : '<div class="field-desc">No tracked downloads yet.</div>');
  }

  // ===== EVENTS =====
  $("groupSelect").onchange = () => {
    activeChatId = Number($("groupSelect").value);
    activeChatTitle = groups.find(g => g.chat_id === activeChatId)?.chat_title || "";
    clearSelection();
    lastRenderedSig = "";
    loadMessages(true);
    loadAllowedReactions();
    if (activeTab === "settings") loadSettings();
    if (activeTab === "tools") loadTools();
    if (activeTab === "stats") loadStats();
  };

  $("refreshBtn").onclick = async () => {
    $("refreshBtn").classList.add("spinning");
    lastRenderedSig = "";
    if (activeTab === "inbox") await Promise.all([loadMessages(true), loadAllowedReactions(true)]);
    if (activeTab === "files") await loadFilesAndChannels();
    if (activeTab === "settings") await loadSettings();
    if (activeTab === "tools") await loadTools();
    if (activeTab === "stats") await loadStats();
    setTimeout(() => $("refreshBtn").classList.remove("spinning"), 350);
  };

  $("sendBtn").onclick = submitAction;
  loadGroups();
  setInterval(() => {
    if (!document.hidden && activeTab === "inbox" && activeChatId) loadMessages(false);
  }, 4000);
</script>
</body>
</html>
"""
