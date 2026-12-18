import os
import re
import asyncio
import logging
import html
import joblib
import time
import random
from datetime import datetime, timedelta, time as dt_time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import Flask, request
from unidecode import unidecode
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ChatPermissions, Bot, Message, MessageEntity, User, ChatMember,
    MessageOriginChannel, MessageOriginChat, MessageOriginHiddenUser, ReactionTypeEmoji, Chat
)
from telegram.constants import ParseMode, ChatType, MessageEntityType
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ChatMemberHandler, ContextTypes, filters, Application
)
from telegram.error import TelegramError, BadRequest
from urllib.parse import urlparse
from typing import cast, Any, Optional
from hypercorn.asyncio import serve
from hypercorn.config import Config
from asgiref.wsgi import WsgiToAsgi
import feedparser
# Import our database module
import database as db
from modules.admin.audit import log_action
from modules.admin.dashboard import panel_command, dashboard_callback
from modules.moderation.spam_detection import calculate_risk_score
from modules.moderation.link_protection import get_own_tg_whitelist
from modules.moderation.raid_protection import process_new_members
from modules.community.xp_system import process_message_xp, calculate_level
from modules.community.achievements import check_and_award_achievements
from modules.community.leaderboards import top_command, top_callback
from modules.community.welcome import process_welcome_leave
from modules.content.rss_automation import check_rss_feeds
from modules.content.file_delivery import (
    verify_callback,
    file_manager_callback,
    handle_private_file_upload,
    handle_file_manager_text,
    files_command,
    channels_command,
    addchannel_command,
    delchannel_command,
    getfile_command,
    testfile_command,
    setdefault_command,
    delfile_command,
    send_join_message,
    upload_command,
    dlstats_command,
    deliver_file,
    check_user_subscription,
)
from modules.content.broadcast import broadcast_command
from modules.admin.ai_assistant import ask_command
from modules.admin.miniapp_api import (
    inbox_command,
    register_miniapp_routes,
    setup_admin_menu_buttons,
)

# ================= Configuration =================
from config import *

# ================= Global Variables =================
ML_MODEL = None
TFIDF_VECTORIZER = None
MAIN_LOOP = None
user_behavior = {} # In-memory flood control cache
raid_limits = {} # Rate limiter for raid-related operations

MAX_CACHE_SIZE = 10000  # Memory safety bound for in-memory dicts
_tz_name = os.getenv("BOT_TIMEZONE", "Asia/Kolkata")
try:
    BOT_TZ = ZoneInfo(_tz_name)
except ZoneInfoNotFoundError:
    BOT_TZ = timezone(timedelta(hours=5, minutes=30)) if _tz_name == "Asia/Kolkata" else timezone.utc
_recent_member_events: dict[tuple[int, int, str], float] = {}


# ================= Logging =================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(funcName)s - %(message)s", 
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ================= Data Management =================
def _load_ml_model_sync(vectorizer_path, model_path):
    """Synchronous ML model loading helper."""
    vectorizer = joblib.load(vectorizer_path)
    model = joblib.load(model_path)
    return vectorizer, model

# ================= Advanced Behavioral Analysis/ Global Functions =================
def get_rank_string(msg_count: int) -> str:
    if msg_count < 10: return "Newbie 👶"
    if msg_count < 50: return "Member 👤"
    if msg_count < 100: return "Pro 💠"
    if msg_count < 500: return "Expert 🔥"
    if msg_count < 1000: return "Master 🧙‍♂️"
    return "Legend 👑"
def get_rep_title(points: int) -> str:
    """Returns a title based on Reputation Score."""
    if points < 5: return "Lite"
    if points < 25: return "Pro"
    if points < 50: return "Expert"
    if points < 100: return "Master"
    return "Legend"

# NOTE: check_rss_feeds is imported from modules.content.rss_automation
# (Removed duplicate inline definition that would shadow the import)
async def update_user_activity(chat_id: int, user_id: int, flood_interval: int = FLOOD_INTERVAL):
    """Updates in-memory flood cache and persistent DB new-user count."""
    flood_key = f"{chat_id}:{user_id}"
    now = time.time()
    
    # Memory safety: evict oldest entries if cache is too large
    if len(user_behavior) >= MAX_CACHE_SIZE and flood_key not in user_behavior:
        # Remove ~10% of oldest entries
        sorted_keys = sorted(
            user_behavior.keys(),
            key=lambda k: max(user_behavior[k].get("messages", [0])) if user_behavior[k].get("messages") else 0
        )
        for k in sorted_keys[:MAX_CACHE_SIZE // 10]:
            del user_behavior[k]
        logger.warning("Flood cache exceeded %d entries, evicted oldest %d", MAX_CACHE_SIZE, MAX_CACHE_SIZE // 10)
    
    # 1. In-memory flood control (scoped per chat_id:user_id)
    activity = user_behavior.setdefault(flood_key, {"messages": []})
    activity["messages"] = [t for t in activity["messages"] if now - t < flood_interval]
    activity["messages"].append(now)
    
    # 2. Persistent initial message count (call the DB)
    await db.increment_user_initial_count(chat_id, user_id, MAX_INITIAL_MESSAGES)

def is_flood_spam(chat_id: int, user_id: int, flood_threshold: int = FLOOD_MESSAGE_COUNT) -> bool:
    """Checks flood status based on current in-memory data."""
    flood_key = f"{chat_id}:{user_id}"
    activity = user_behavior.get(flood_key, {"messages": []})
    return len(activity["messages"]) >= flood_threshold

async def is_first_message_critical(chat_id: int, user_id: int, strict_mode_enabled: bool) -> bool:
    """Checks if a user is a new user under strict mode, using the database."""
    if not strict_mode_enabled:
        return False
    initial_count = await db.get_user_initial_count(chat_id, user_id)
    return initial_count < MAX_INITIAL_MESSAGES


# ================= Spam Detection Functions =================
# Moved to modules/moderation/spam_detection.py


# ================= Bot Helper Functions =================

async def get_admin_ids(chat: Chat, context: ContextTypes.DEFAULT_TYPE) -> list[int]:
    """
    Gets admin IDs from cache or refreshes cache if expired (1-hour TTL).
    """
    admin_ids = context.chat_data.get("admin_ids")
    cache_expiry = context.chat_data.get("admin_cache_expiry", 0)
    now = time.time()

    if not admin_ids or now > cache_expiry:
        try:
            logger.info(f"Refreshing admin cache for chat {chat.id}...")
            chat_admins = await chat.get_administrators()
            admin_ids = [admin.user.id for admin in chat_admins]
            
            context.chat_data["admin_ids"] = admin_ids
            context.chat_data["admin_cache_expiry"] = now + 3600  # Cache for 1 hour
        except TelegramError as e:
            logger.error(f"Failed to refresh admin cache for {chat.id}: {e}")
            admin_ids = admin_ids or [] # Use old list if update fails
            
    return admin_ids or []

async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Checks if the user sending the message is an admin, using a 1-hour cache.
    """
    if not update.effective_chat or not update.effective_user:
        return False
        
    if update.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("This command only works in groups.")
        return False

    chat_id = update.effective_chat.id
    user_id = update.effective_user.id

    admin_ids = await get_admin_ids(update.effective_chat, context)

    if user_id in admin_ids:
        return True
    
    await update.effective_message.reply_text("You must be an administrator to use this command.")
    return False

async def get_target_user_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[tuple[int, str]]:
    """Identifies the target user ID and their display name from a command."""
    message = update.effective_message
    if not message or not message.chat_id:
        return None
    user_id = None
    target_user: Optional[User] = None
    
    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user
        user_id = target_user.id
    elif context.args and context.args[0].isdigit():
        user_id = int(context.args[0])
    elif context.args and context.args[0].startswith('@'):
        if message.entities:
            for entity in message.entities:
                if entity.type == MessageEntityType.TEXT_MENTION:
                    if entity.user:
                        target_user = entity.user
                        user_id = target_user.id
                        break
        if not user_id:
            user_id = await db.get_user_id_by_username(message.chat_id, context.args[0])
    
    if user_id:
        try:
            if not target_user:
                target_member = await context.bot.get_chat_member(message.chat_id, user_id)
                target_user = target_member.user
            user_display = f"<a href='tg://user?id={user_id}'>{html.escape(target_user.first_name)}</a>"
            return user_id, user_display
        except TelegramError as e:
            logger.warning(f"Failed to get chat member {user_id}: {e}")
            await message.reply_text(f"Could not find or resolve target user ID <code>{user_id}</code>.", parse_mode=ParseMode.HTML)
            return None
            
    await message.reply_text(
        "Usage: Reply to a user, or use <code>/cmd [user_id]</code> or <code>/cmd [@username]</code>.",
        parse_mode=ParseMode.HTML,
    )
    return None

def _create_unmute_permissions() -> ChatPermissions:
    """Returns a ChatPermissions object that grants all standard user permissions."""
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True, can_send_documents=True,
        can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
        can_add_web_page_previews=True, can_change_info=False, can_invite_users=True,
        can_pin_messages=False
    )

# --- NEW: REPORT COMMAND ---
async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not msg.reply_to_message:
        await msg.reply_text("ℹ️ Reply to a message with <code>/report</code> to alert admins.", parse_mode=ParseMode.HTML)
        return

    reported_msg = msg.reply_to_message
    reported_user = reported_msg.from_user
    if not reported_user:
        await msg.reply_text("❌ Cannot report an anonymous channel post.")
        return

    status_msg = await msg.reply_text("📨 Alerting admins...")
    
    # Get admins
    admin_ids = await get_admin_ids(chat, context)
    chat_title = html.escape(chat.title or "Group")
    
    report_text = (
        f"🚨 <b>New Report in {chat_title}</b>\n"
        f"• <b>Reporter:</b> {user.mention_html()}\n"
        f"• <b>Target:</b> {reported_user.mention_html()} (ID: <code>{reported_user.id}</code>)\n"
        f"• <a href='{reported_msg.link}'>Go to Message</a>"
    )

    # Admin Buttons
    # Syntax: action:chat_id:user_id:msg_id
    data_base = f":{chat.id}:{reported_user.id}:{reported_msg.message_id}"
    keyboard = [
        [
            InlineKeyboardButton("🗑 Del", callback_data=f"rep_del{data_base}"),
            InlineKeyboardButton("🔇 Mute", callback_data=f"rep_mute{data_base}")
        ],
        [
            InlineKeyboardButton("🔨 Ban", callback_data=f"rep_ban{data_base}"),
            InlineKeyboardButton("🚫 Ignore", callback_data=f"rep_ignore{data_base}")
        ]
    ]
    markup = InlineKeyboardMarkup(keyboard)

    sent_count = 0
    for admin_id in admin_ids:
        try:
            await context.bot.send_message(chat_id=admin_id, text=report_text, parse_mode=ParseMode.HTML, reply_markup=markup)
            sent_count += 1
        except Exception as e:
            logger.warning("Failed to send report to admin %s: %s", admin_id, e)

    await status_msg.edit_text(f"✅ Reported to {sent_count} admins.")

# --- NEW: SCHEDULER (/ntf) ---
async def execute_announcement(context: ContextTypes.DEFAULT_TYPE):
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
        logger.error(f"Failed to send announcement: {e}")
    if ann_type == "once" and ann_id is not None:
        try:
            await db.remove_announcement(ann_id)
        except Exception as e:
            logger.warning("Failed to remove one-time announcement %s: %s", ann_id, e)

async def ntf_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # 1. Define variables immediately
    chat = update.effective_chat
    user = update.effective_user
    args = context.args

    # 2. SEPARATE LOGIC: Private vs Group
    # We check Private Chat FIRST to avoid triggering is_admin's error message
    if chat.type == ChatType.PRIVATE:
        # PRIVATE CHAT: Only allow System Admins
        if user.id not in SYSTEM_BOT_IDS:
            return  # Ignore random users
        # If valid System Admin, we proceed (we do NOT call is_admin)
    else:
        # GROUP CHAT: Check actual admin permissions
        if not await is_admin(update, context):
            return  # is_admin handles the "Not Admin" reply

    chat_id = chat.id

    # --- LIST / REMOVE ---
    if args and args[0].lower() == "list":
        rows = await db.get_all_announcements()
        # In private, show ALL. In group, show group's only.
        if chat.type == ChatType.PRIVATE:
            display_rows = rows
        else:
            display_rows = [r for r in rows if r['chat_id'] == chat_id]
            
        if not display_rows:
            await update.message.reply_text("No active announcements found.")
            return
        text = "📅 <b>Active Schedules:</b>\n"
        for r in display_rows:
            text += (
                f"ID <code>{r['id']}</code> | Chat <code>{r['chat_id']}</code> | "
                f"{html.escape(str(r['type']))} {html.escape(str(r['time_val']))} | "
                f"{html.escape(r['text'][:15])}...\n"
            )
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)
        return

    if args and args[0].lower() == "remove":
        try:
            ann_id = int(args[1])
            await db.remove_announcement(ann_id)
            for job in context.job_queue.get_jobs_by_name(f"ann_{ann_id}"):
                job.schedule_removal()
            await update.message.reply_text(f"✅ Announcement {ann_id} removed.")
        except (ValueError, IndexError) as e:
            logger.warning("Failed to remove announcement: %s", e)
            await update.message.reply_text("Invalid ID. Usage: `/ntf remove <id>`", parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.error("Unexpected error removing announcement: %s", e)
            await update.message.reply_text("❌ An error occurred.")
        return

    # --- CREATE NEW SCHEDULE ---
    # Need at least 3 parts: /ntf <cmd> <time> <text>
    # logic: split by whitespace, max 3 splits -> [cmd, sub, time, text]
    parts = update.message.text.split(None, 3)

    if len(parts) < 4:
        await update.message.reply_text(
            "📢 **Scheduler Help**\n"
            "`/ntf daily 14:00 Text`\n"
            "`/ntf every 1h Text`\n"
            "`/ntf once 30m Text`",
            parse_mode=ParseMode.MARKDOWN
        )
        return

    sub_cmd = parts[1].lower() # e.g. "daily"
    time_val = parts[2]        # e.g. "14:00"
    msg_text = parts[3]        # The rest of the message (PRESERVES NEWLINES)

    is_valid, err_msg = _validate_schedule_args(sub_cmd, time_val)
    if not is_valid:
        await update.message.reply_text(f"❌ {err_msg}")
        return
    
    # A. If in Group -> Schedule Immediately for THIS group
    if chat.type != ChatType.PRIVATE:
        await schedule_announcement(chat.id, sub_cmd, time_val, msg_text, context, update.message)
        return

    # B. If in Private -> Show Selection Wizard
    context.user_data['ntf_draft'] = {
        'cmd': sub_cmd,
        'time': time_val,
        'text': msg_text
    }
    
    keyboard = []
    # 1. Add specific channels from DB
    req_channels = await db.get_required_channels(active_only=True)
    for ch in req_channels:
        ch_id = ch['chat_id']
        label = ch['title'] or ch['invite_url'].split("/")[-1]
        keyboard.append([InlineKeyboardButton(f"Channel: {label}", callback_data=f"ntf_sel_{ch_id}")])
        
    # 2. Add 'All' option
    keyboard.append([InlineKeyboardButton("📢 Send to All Channels", callback_data="ntf_sel_ALL_CHANNELS")])
    
    # 3. Add Cancel
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="ntf_sel_cancel")])
    
    await update.message.reply_text(
        f"📝 <b>Draft Announcement</b>\n"
        f"• Type: {html.escape(sub_cmd)}\n"
        f"• Time: {html.escape(time_val)}\n"
        f"• Text: {html.escape(msg_text)}\n\n"
        f"👇 <b>Where should I schedule this?</b>",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.HTML
    )

def _validate_schedule_args(sub_cmd: str, time_val: str) -> tuple[bool, str]:
    """Validates schedule type and time format before persisting to DB."""
    if sub_cmd not in ("daily", "every", "once"):
        return False, "Invalid schedule type. Use 'daily', 'every', or 'once'."
    if sub_cmd == "daily":
        if not re.match(r"^\d{1,2}:\d{2}$", time_val):
            return False, "For 'daily', time must be HH:MM (24h format, e.g. 14:00)."
        h, m = map(int, time_val.split(":"))
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return False, "Hour must be 0-23 and minute must be 0-59."
        return True, ""
    if not re.match(r"^\d+[mh]$", time_val, re.IGNORECASE):
        return False, "For 'every'/'once', time must be a number followed by 'm' or 'h' (e.g. 30m, 2h)."
    if int(time_val[:-1]) <= 0:
        return False, "Interval must be greater than 0."
    return True, ""

# --- HELPER TO EXECUTE SCHEDULE ---
async def schedule_announcement(target_chat_id, sub_cmd, time_val, msg_text, context, reply_msg=None):
    is_valid, err_msg = _validate_schedule_args(sub_cmd, time_val)
    if not is_valid:
        err_text = f"❌ {err_msg}"
        if reply_msg:
            await reply_msg.reply_text(err_text)
        return err_text
    try:
        ann_id = await db.add_announcement(target_chat_id, msg_text, sub_cmd, time_val)
        
        # Schedule logic
        job_payload = {"id": ann_id, "type": sub_cmd, "text": msg_text}
        if sub_cmd == "daily":
            h, m = map(int, time_val.split(':'))
            context.job_queue.run_daily(
                execute_announcement,
                dt_time(hour=h, minute=m, tzinfo=BOT_TZ),
                chat_id=target_chat_id,
                data=job_payload,
                name=f"ann_{ann_id}",
            )
        elif sub_cmd in ["every", "once"]:
            unit = time_val[-1].lower()
            val = int(time_val[:-1])
            secs = val * 60 if unit == 'm' else val * 3600
            if sub_cmd == "every":
                context.job_queue.run_repeating(execute_announcement, interval=secs, first=10, chat_id=target_chat_id, data=job_payload, name=f"ann_{ann_id}")
            else:
                context.job_queue.run_once(execute_announcement, when=secs, chat_id=target_chat_id, data=job_payload, name=f"ann_{ann_id}")
        
        result_text = f"✅ Scheduled for <code>{target_chat_id}</code> (ID: <code>{ann_id}</code>)"
        if reply_msg:
            await reply_msg.reply_text(result_text, parse_mode=ParseMode.HTML)
        return result_text
    except Exception as e:
        err_text = f"❌ Error: {e}"
        if reply_msg:
            await reply_msg.reply_text(err_text)
        return err_text
# ================= Admin Command Handlers =================
async def get_user_from_link(context: ContextTypes.DEFAULT_TYPE, link: str, caller_chat_id: int = None):
    """Helper to find the user ID from a message link.
    
    Args:
        caller_chat_id: The chat ID where the forward should be sent (usually the caller's private chat).
    """
    ids = _parse_link_identifiers(link)
    if not ids: return None, None, "Invalid Link Format"
    
    chat_id, message_id = ids
    
    if isinstance(chat_id, str):
        try:
            chat_obj = await context.bot.get_chat(chat_id)
            chat_id = chat_obj.id
        except Exception as e:
            logger.warning("Could not resolve chat username %s: %s", chat_id, e)
            return None, None, "Could not resolve Chat Username"

    if not caller_chat_id:
        return None, None, "Internal error: caller_chat_id not provided."

    try:
        # Forward to Private Chat
        dummy = await context.bot.forward_message(
            chat_id=caller_chat_id, 
            from_chat_id=chat_id, 
            message_id=message_id
        )
        
        target_user = None
        
        # Check 'forward_origin' ONLY. Do not touch deprecated 'forward_from'.
        origin = getattr(dummy, 'forward_origin', None)
        
        if origin:
            if origin.type == 'user':
                target_user = origin.sender_user
            elif origin.type == 'hidden_user':
                await dummy.delete()
                return None, None, "❌ User has Forward Privacy enabled (Hidden)."
            elif origin.type == 'channel':
                await dummy.delete()
                return None, None, "❌ This is a Channel post, not a User message."
        
        # Fallback for very old messages or weird edge cases
        if not target_user:
             target_user = dummy.from_user

        await dummy.delete() 
        
        if not target_user:
            return None, None, "Could not determine user."
            
        return chat_id, target_user, None
        
    except Exception as e:
        logger.error("Error accessing message from link %s: %s", link, e)
        return None, None, f"Error accessing message: {e}"
async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.effective_message
    response = f"🆔 **Chat ID:** `{chat.id}`"
    
    if msg.reply_to_message:
        reply = msg.reply_to_message
        if reply.from_user:
            response += f"\n👤 **Replied User ID:** `{reply.from_user.id}`"
        if reply.forward_origin and hasattr(reply.forward_origin, 'chat'):
             response += f"\n📢 **Channel ID:** `{reply.forward_origin.chat.id}`"
    
    await msg.reply_text(response, parse_mode=ParseMode.MARKDOWN)
async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # 1. Identify who sent the command (The "Actor")
    actor = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message 
    
    # 2. Check if the Actor is an Admin
    admin_ids = await get_admin_ids(chat, context)
    is_actor_admin = actor.id in admin_ids or actor.id in SYSTEM_BOT_IDS
    
    target_id = None

    # 3. Determine the Target
    if is_actor_admin and (msg.reply_to_message or context.args):
        target = await get_target_user_id(update, context)
        if target:
            target_id, _ = target 
        else:
            return
    else:
        # If no reply/args (or not admin), default to Self
        target_id = actor.id

    # 4. Get Target Display Name & Status
    try:
        member = await context.bot.get_chat_member(chat.id, target_id)
        status = member.status.title() 
        # --- FIX 1: Force "Restricted" to show as "Member" ---
        if status == "Restricted":
            status = "Member"
            
        user_display = f"<a href='tg://user?id={target_id}'>{html.escape(member.user.first_name)}</a>"
    except TelegramError as e:
        logger.warning("Failed to get chat member %s in %s: %s", target_id, chat.id, e)
        status = "Member"
        user_display = f"User <code>{target_id}</code>"

    # 5. Get DB Stats
    profile_data = await db.get_user_profile_data(chat.id, target_id)
    total_msgs = profile_data['total_messages']
    rep_points = profile_data['rep_points']
    warn_count = profile_data['warn_count']
    is_trusted = profile_data['is_trusted']
    first_seen = profile_data['first_seen']
    
    xp_data = await db.get_user_xp_data(chat.id, target_id)
    level = xp_data['level']
    xp = xp_data['xp']
    
    # Calculate days since joining (first seen)
    days_member = 0
    if first_seen:
        # Use first_seen.tzinfo to make datetime.now() aware if needed
        now_dt = datetime.now(first_seen.tzinfo) if first_seen.tzinfo else datetime.now()
        delta = now_dt - first_seen
        days_member = max(0, delta.days)
        
    trust_emoji = "✅ Trusted" if is_trusted else "➖ Standard"
    
    # --- Efficient rank calculation using SQL RANK() ---
    rank_pos, _ = await db.get_user_reputation_rank(target_id)
    rep_title = get_rep_title(rep_points)

    final_rank_string = f"{rank_pos} ({rep_title})"
    
    text = (
        f"👤 <b>User Info:</b> {user_display}\n"
        f"🆔 <b>ID:</b> <code>{target_id}</code>\n"
        f"🛡 <b>Status:</b> {status} ({trust_emoji})\n"
        f"📅 <b>Member Since:</b> {days_member} days\n"
        f"🌟 <b>Level {level}</b> ({xp} XP)\n"
        f"📊 <b>Messages:</b> {total_msgs}\n"
        f"🏆 <b>Rank:</b> {final_rank_string}\n"
        f"⭐ <b>Reputation:</b> {rep_points} points"
    )
    
    # Add admin-only info
    if is_actor_admin:
        text += f"\n\n⚠️ <b>Warnings:</b> {warn_count}/3"
        
    keyboard = []
    if is_actor_admin:
        keyboard.append([InlineKeyboardButton("📋 Mod History", callback_data=f"mod_hist:{chat.id}:{target_id}")])
        
    reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None
    
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)

async def analytics_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
        
    admin_ids = await get_admin_ids(chat, context)
    if update.effective_user.id not in admin_ids and update.effective_user.id not in SYSTEM_BOT_IDS:
        await update.message.reply_text("⛔ You must be an Admin to use this.")
        return

    days = 1
    if context.args and context.args[0].isdigit():
        days = int(context.args[0])

    data = await db.get_group_analytics_async(chat.id, days)
    top_msg = await db.get_top_messages(chat.id, limit=3)
    
    top_text = ""
    for idx, row in enumerate(top_msg):
        try:
            member = await context.bot.get_chat_member(chat.id, row['user_id'])
            name = html.escape(member.user.first_name)
        except Exception:
            name = f"User {row['user_id']}"
        top_text += f"{idx+1}. {name} - {row['total_messages']} msgs\n"
        
    text = (
        f"📊 <b>Group Analytics (Last {days} Days)</b>\n\n"
        f"👥 <b>Member Flow:</b>\n"
        f"• Joins: <code>{data['joins']}</code>\n"
        f"• Leaves: <code>{data['leaves']}</code>\n\n"
        f"🛡 <b>Moderation:</b>\n"
        f"• Spam Blocked: <code>{data['spam_blocks']}</code>\n"
        f"• Warnings Issued: <code>{data['warnings']}</code>\n\n"
        f"💬 <b>Activity:</b>\n"
        f"• Messages Sent: <code>{data['messages']}</code>\n\n"
        f"🏆 <b>Top Active Users (All-Time):</b>\n"
        f"{top_text if top_text else 'No data yet.'}"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def audit_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
        
    admin_ids = await get_admin_ids(chat, context)
    from config import SYSTEM_BOT_IDS
    if update.effective_user.id not in admin_ids and update.effective_user.id not in SYSTEM_BOT_IDS:
        await update.message.reply_text("⛔ You must be an Admin to use this.")
        return

    limit = 10
    if context.args and context.args[0].isdigit():
        limit = min(50, int(context.args[0]))
        
    from modules.admin.audit import get_audit_logs
    logs = await get_audit_logs(chat.id, limit)
    
    if not logs:
        await update.message.reply_text("No audit logs found for this group.")
        return
        
    text = f"📜 <b>Audit Logs (Last {len(logs)}):</b>\n\n"
    for row in logs:
        ts = row['timestamp'].strftime("%Y-%m-%d %H:%M")
        action = html.escape(row['action'].upper())
        target = row['target_id'] or "N/A"
        actor = row['actor_id'] or "Auto"
        reason = html.escape(row['reason'] or "None")
        text += f"• <code>{ts}</code> | <b>{action}</b> by <code>{actor}</code> on <code>{target}</code>. R: {reason}\n"
        
    if len(text) > 4000:
        text = text[:4000] + "\n... (truncated)"
        
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def achievements_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
        
    msg = update.effective_message
    if msg.reply_to_message or context.args:
        target = await get_target_user_id(update, context)
        if not target:
            return
        target_id, target_name = target
    else:
        target_id = update.effective_user.id
        target_name = f"<a href='tg://user?id={target_id}'>{html.escape(update.effective_user.first_name)}</a>"
    
    achievements = await db.get_user_achievements(chat.id, target_id)
    if not achievements:
        await update.message.reply_text(f"🏅 {target_name} has not unlocked any achievements yet.", parse_mode=ParseMode.HTML)
        return
        
    lines = [f"🏅 <b>{target_name}'s Achievements</b>\n"]
    for a in achievements:
        date_str = a['earned_at'].strftime("%d %b %Y")
        lines.append(f"{a['icon']} <b>{html.escape(a['name'])}</b> (+{a['xp_reward']} XP)\n<i>{html.escape(a['description'])}</i>\n<i>Earned: {date_str}</i>\n")
        
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

async def mcount_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    msg = update.effective_message

    # 1. PERMISSION CHECK: System Admin OR Group Admin
    if user.id not in SYSTEM_BOT_IDS:
        # If not a System Admin, they MUST be a Group Admin to proceed
        if not await is_admin(update, context):
            return

    target_chat_id = None
    target_user_id = None
    target_name = "User"
    new_count = 0

    # 2. PARSE ARGUMENTS (Hybrid: Reply or Link)
    
    # CASE A: Reply to a Message (Easiest for Groups)
    if msg.reply_to_message:
        try:
            new_count = int(context.args[0])
        except (IndexError, ValueError):
            await msg.reply_text("❌ Usage (Reply): `/mcount <number>`", parse_mode=ParseMode.MARKDOWN)
            return
            
        target_chat_id = chat.id
        target_user = msg.reply_to_message.from_user
        target_user_id = target_user.id
        target_name = target_user.first_name

    # CASE B: Use a Link, ID, or @username
    elif len(context.args) >= 2:
        target_arg = context.args[0]
        try:
            new_count = int(context.args[1])
        except ValueError:
            await msg.reply_text("❌ Count must be a number.")
            return

        if target_arg.isdigit() and chat.type != ChatType.PRIVATE:
            target_chat_id = chat.id
            target_user_id = int(target_arg)
            try:
                m = await context.bot.get_chat_member(target_chat_id, target_user_id)
                target_name = m.user.first_name
            except TelegramError:
                target_name = f"User {target_user_id}"
        elif target_arg.startswith("@") and chat.type != ChatType.PRIVATE:
            target_chat_id = chat.id
            target_user_id = await db.get_user_id_by_username(target_chat_id, target_arg)
            if not target_user_id:
                await msg.reply_text(f"❌ Could not find user {html.escape(target_arg)} in recent messages.", parse_mode=ParseMode.HTML)
                return
            try:
                m = await context.bot.get_chat_member(target_chat_id, target_user_id)
                target_name = m.user.first_name
            except TelegramError:
                target_name = target_arg
        else:
            cid, u_obj, error = await get_user_from_link(context, target_arg, caller_chat_id=msg.chat_id)
            if error:
                await msg.reply_text(f"❌ Failed: {error}")
                return
            target_chat_id = cid
            target_user_id = u_obj.id
            target_name = u_obj.first_name

    # Handle No Args / No Reply
    else:
        cmd = msg.text.split()[0] if msg.text else "/mcount"
        await msg.reply_text(
            f"⚠️ <b>How to use {html.escape(cmd)}:</b>\n\n"
            f"<b>Option 1:</b> Reply to a user's message with:\n"
            f"<code>{html.escape(cmd)} &lt;number&gt;</code>\n\n"
            f"<b>Option 2:</b> Provide their Username, ID, or Message Link:\n"
            f"<code>{html.escape(cmd)} @username &lt;number&gt;</code>\n"
            f"<code>{html.escape(cmd)} 123456789 &lt;number&gt;</code>\n"
            f"<code>{html.escape(cmd)} &lt;message_link&gt; &lt;number&gt;</code>",
            parse_mode=ParseMode.HTML
        )
        return

    # 3. UPDATE DATABASE
    # Note: Ensure set_message_count exists in your database.py
    await db.set_message_count(target_chat_id, target_user_id, new_count)
    
    await msg.reply_text(
        f"✅ <b>Rank Updated</b>\n"
        f"👤 User: <a href='tg://user?id={target_user_id}'>{html.escape(target_name)}</a>\n"
        f"📊 New Count: {new_count}",
        parse_mode=ParseMode.HTML
    )

async def rscore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message

    # 1. PERMISSION CHECK: System Admin OR Group Admin
    if user.id not in SYSTEM_BOT_IDS:
        if not await is_admin(update, context):
            return

    target_user_id = None
    target_name = "User"
    new_score = 0

    # 2. PARSE ARGUMENTS (Hybrid: Reply or Link)
    
    # CASE A: Reply
    if msg.reply_to_message:
        try:
            new_score = int(context.args[0])
        except (IndexError, ValueError):
            await msg.reply_text("❌ Usage (Reply): `/rscore <number>`", parse_mode=ParseMode.MARKDOWN)
            return
            
        target_user = msg.reply_to_message.from_user
        target_user_id = target_user.id
        target_name = target_user.first_name

    # CASE B: Link, ID, or @username
    elif len(context.args) >= 2:
        target_arg = context.args[0]
        try:
            new_score = int(context.args[1])
        except ValueError:
            await msg.reply_text("❌ Score must be a number.")
            return

        chat = update.effective_chat
        if target_arg.isdigit():
            target_user_id = int(target_arg)
            if chat and chat.type != ChatType.PRIVATE:
                try:
                    m = await context.bot.get_chat_member(chat.id, target_user_id)
                    target_name = m.user.first_name
                except TelegramError:
                    target_name = f"User {target_user_id}"
            else:
                target_name = f"User {target_user_id}"
        elif target_arg.startswith("@") and chat and chat.type != ChatType.PRIVATE:
            target_user_id = await db.get_user_id_by_username(chat.id, target_arg)
            if not target_user_id:
                await msg.reply_text(f"❌ Could not find user {html.escape(target_arg)} in recent messages.", parse_mode=ParseMode.HTML)
                return
            try:
                m = await context.bot.get_chat_member(chat.id, target_user_id)
                target_name = m.user.first_name
            except TelegramError:
                target_name = target_arg
        else:
            _, u_obj, error = await get_user_from_link(context, target_arg, caller_chat_id=msg.chat_id)
            if error:
                await msg.reply_text(f"❌ Failed: {error}")
                return
            target_user_id = u_obj.id
            target_name = u_obj.first_name

    # Handle Invalid Input
    else:
        cmd = msg.text.split()[0] if msg.text else "/rscore"
        await msg.reply_text(
            f"⚠️ <b>How to use {html.escape(cmd)}:</b>\n\n"
            f"<b>Option 1:</b> Reply to a user's message with <code>{html.escape(cmd)} &lt;number&gt;</code>.\n"
            f"<b>Option 2:</b> Provide their Username, ID, or Message Link:\n"
            f"<code>{html.escape(cmd)} @username &lt;number&gt;</code>\n"
            f"<code>{html.escape(cmd)} 123456789 &lt;number&gt;</code>\n"
            f"<code>{html.escape(cmd)} &lt;message_link&gt; &lt;number&gt;</code>",
            parse_mode=ParseMode.HTML
        )
        return

    # 3. UPDATE DATABASE
    # Note: Ensure set_reputation exists in your database.py
    await db.set_reputation(target_user_id, new_score)

    await msg.reply_text(
        f"✅ <b>Reputation Set</b>\n"
        f"👤 User: <a href='tg://user?id={target_user_id}'>{html.escape(target_name)}</a>\n"
        f"⭐ New Score: {new_score}",
        parse_mode=ParseMode.HTML
    )
async def toprep_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # 1. Get Top 10 Users by Reputation in THIS group
    chat = update.effective_chat
    rows = await db.get_top_reputation(chat_id=chat.id, limit=10)
    
    if not rows:
        await update.effective_message.reply_text("📉 No reputation data yet.")
        return

    text = "🏆 <b>Top Reputation Leaderboard</b>\n━━━━━━━━━━━━━━━━━━\n"

    # Get Name — fetch all in parallel instead of one-by-one
    async def _get_name(uid):
        try:
            m = await context.bot.get_chat_member(chat.id, uid)
            return html.escape(m.user.first_name)
        except Exception:
            return "Unknown"

    names = await asyncio.gather(*[_get_name(row['user_id']) for row in rows])

    # 2. Loop through users
    for index, (row, name) in enumerate(zip(rows, names), start=1):
        user_id = row['user_id']
        points = row['points']
        
        # Get Title based on Points (Legend, Master, etc.)
        title = get_rep_title(points)

        # specific icons for Top 3
        if index == 1:
            icon = "🥇"
        elif index == 2:
            icon = "🥈"
        elif index == 3:
            icon = "🥉"
        else:
            icon = "▫️"

        # 3. Format: 🥇 No. 1 (Legend) Name — 150 pts

        
        if index <= 5:
            user_display = f"<a href='tg://user?id={user_id}'>{name}</a>"
        else:
            user_display = name

        text += f"{icon} <b>No. {index} ({title})</b> {user_display} — <code>{points} pts</code>\n"

    text += "\n<i>Reply with '+rep' or 'Thanks' to thank others!</i>"
    
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)



async def add_feed_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context): return
    if not context.args:
        await update.message.reply_text("Usage: `/addfeed <url>`", parse_mode=ParseMode.MARKDOWN)
        return
    await db.add_rss_feed(context.args[0], update.effective_chat.id)
    logger.info("Admin %s added RSS feed %s to chat %s", update.effective_user.id, context.args[0], update.effective_chat.id)
    await update.message.reply_text("✅ Feed added to THIS chat.")

async def remove_feed_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context): return
    if not context.args:
        await update.message.reply_text("Usage: `/removefeed <url>`", parse_mode=ParseMode.MARKDOWN)
        return
    await db.remove_rss_feed(context.args[0], update.effective_chat.id)
    logger.info("Admin %s removed RSS feed %s from chat %s", update.effective_user.id, context.args[0], update.effective_chat.id)
    await update.message.reply_text("🗑 Feed removed.")
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays help information about the bot's commands."""
    help_text = (
        "🤖 **Bot Commands & Features**\n\n"
        "**👥 User Commands:**\n"
        "• `/start`: Initiate the file download process (in private chat).\n"
        "• `/help`: Show this help message.\n"
        "• `/info`: View your profile, stats, and trust score.\n"
        "• `/achievements`: View your earned achievements.\n"
        "• `/top`: View group leaderboards (XP, Rep, Messages).\n"
        "• `+rep` or `thanks`: Reply to a user to give reputation points.\n\n"
        "**🛡️ Admin Commands (Group Only):**\n"
        "• `/panel`: Open the interactive Bot Control Panel (Settings, Rules).\n"
        "• `/ask`: Get an AI Assistant trust report on a user (reply or provide ID).\n"
        "• `/warn [reason]`: Warn a user.\n"
        "• `/warnings`: View the warning history of the group.\n"
        "• `/mute` / `/unmute`: Temporarily mute or unmute a user.\n"
        "• `/ban` / `/unban`: Permanently ban or unban a user.\n"
        "• `/trust` / `/untrust`: Add or remove a trusted user (bypasses spam checks).\n"
        "• `/analytics [days]`: View group statistics (joins, messages, spam).\n"
        "• `/audit`: View the moderation audit log.\n"
        "• `/addfeed` / `/removefeed`: Manage RSS automation feeds.\n\n"
        "**📦 File Delivery & Management (Private Chat):**\n"
        "• `/getfile <name>`: Request a specific file download.\n"
        "• `/upload <name> [version] [changelog]`: Upload a new template/version.\n"
        "• `/dlstats`: View download statistics for all templates.\n"
    )
    await update.effective_message.reply_text(help_text, parse_mode=ParseMode.MARKDOWN)

async def mute_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat: return
    if not await is_admin(update, context): return
    target = await get_target_user_id(update, context)
    if not target: return
    target_id, target_display = target
    if target_id == context.bot.id:
        await update.effective_message.reply_text("I cannot mute myself!")
        return
    mute_duration = 24
    until_date = datetime.now(timezone.utc) + timedelta(hours=mute_duration)
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until_date
        )
        caption = (
            f"🔇 <b>Muted User</b>\n"
            f"• User: {target_display}\n"
            f"• Duration: {mute_duration} hours."
        )
        keyboard = [[InlineKeyboardButton("✅ Unmute", callback_data=f"unmute:{update.effective_chat.id}:{target_id}")]]
        await update.effective_message.reply_text(caption, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
        logger.info(f"Admin {update.effective_user.id} muted user {target_id}")
        await log_action(update.effective_chat.id, update.effective_user.id, target_id, "mute", metadata={"duration": mute_duration})
    except TelegramError as e:
        await update.effective_message.reply_text(f"Failed to mute user: {e}")

async def unmute_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat: return
    if not await is_admin(update, context): return
    target = await get_target_user_id(update, context)
    if not target: return
    target_id, target_display = target
    if target_id == context.bot.id: return
    try:
        await context.bot.restrict_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id,
            permissions=_create_unmute_permissions()
        )
        await db.clear_warning_async(update.effective_chat.id, target_id)
        caption = (
            f"🔊 <b>Unmuted User</b>\n"
            f"• User: {target_display}\n"
            f"• Action: Unmuted and Warnings Cleared."
        )
        await update.effective_message.reply_text(caption, parse_mode=ParseMode.HTML)
        logger.info(f"Admin {update.effective_user.id} unmuted user {target_id}.")
        await log_action(update.effective_chat.id, update.effective_user.id, target_id, "unmute")
    except TelegramError as e:
        await update.effective_message.reply_text(f"Failed to unmute user: {e}")
        
async def ban_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat: return
    if not await is_admin(update, context): return
    target = await get_target_user_id(update, context)
    if not target: return
    target_id, target_display = target
    if target_id == context.bot.id:
        await update.effective_message.reply_text("I cannot ban myself!")
        return
    try:
        await context.bot.ban_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id
        )
        await db.clear_warning_async(update.effective_chat.id, target_id)
        caption = (
            f"🔨 <b>Banned User</b>\n"
            f"• User: {target_display}\n"
            f"• Action: Permanently Banned."
        )
        keyboard = [[InlineKeyboardButton("↩️ Unban", callback_data=f"unban:{update.effective_chat.id}:{target_id}")]]
        await update.effective_message.reply_text(caption, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.HTML)
        logger.info(f"Admin {update.effective_user.id} banned user {target_id}.")
        await log_action(update.effective_chat.id, update.effective_user.id, target_id, "ban")
    except TelegramError as e:
        await update.effective_message.reply_text(f"Failed to ban user: {e}")

async def unban_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat: return
    if not await is_admin(update, context): return
    target = await get_target_user_id(update, context)
    if not target: return
    target_id, target_display = target
    if target_id == context.bot.id: return
    try:
        await context.bot.unban_chat_member(
            chat_id=update.effective_chat.id, user_id=target_id,
            only_if_banned=True
        )
        await db.clear_warning_async(update.effective_chat.id, target_id)
        caption = (
            f"🔓 <b>Unbanned User</b>\n"
            f"• User: {target_display}\n"
            f"• Action: Ban Lifted. User can rejoin."
        )
        await update.effective_message.reply_text(caption, parse_mode=ParseMode.HTML)
        logger.info(f"Admin {update.effective_user.id} unbanned user {target_id}.")
        await log_action(update.effective_chat.id, update.effective_user.id, target_id, "unban")
    except TelegramError as e:
        await update.effective_message.reply_text(f"Failed to unban user: {e}")

async def warn_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    
    # --- 1. Admin Permission Check ---
    if chat.type == ChatType.PRIVATE:
        if user.id not in SYSTEM_BOT_IDS:
            return 
    else:
        if not await is_admin(update, context):
            return 

    # --- 2. PRIVATE CHAT MODE (Remote Warn via Link) ---
    if chat.type == ChatType.PRIVATE:
        if not context.args:
            await update.message.reply_text("usage: `/warn <link> <reason>`", parse_mode=ParseMode.MARKDOWN)
            return
            
        target_arg = context.args[0]
        reason = " ".join(context.args[1:]) if len(context.args) > 1 else "Violation of rules."
        
        ids = _parse_link_identifiers(target_arg)
        if not ids:
             await update.message.reply_text("⚠️ Invalid link. Use `/warn <link> <reason>`", parse_mode=ParseMode.MARKDOWN)
             return

        target_chat_id, target_msg_id = ids
        
        # --- NEW FIX: Convert Username (@group) to ID (-100...) ---
        # The DB needs a number, but the link might give a string.
        if isinstance(target_chat_id, str):
            try:
                chat_obj = await context.bot.get_chat(target_chat_id)
                target_chat_id = chat_obj.id
            except Exception as e:
                await update.message.reply_text(f"❌ Could not find chat ID for {target_chat_id}: {e}")
                return
        # -----------------------------------------------------------

        # --- A. Fetch User ID (Forward Trick) ---
        target_user = None
        try:
            dummy_msg = await context.bot.forward_message(
                chat_id=update.effective_chat.id, 
                from_chat_id=target_chat_id, 
                message_id=target_msg_id
            )
            
            if hasattr(dummy_msg, 'forward_origin') and dummy_msg.forward_origin:
                 if dummy_msg.forward_origin.type == 'user':
                     target_user = dummy_msg.forward_origin.sender_user

            await dummy_msg.delete()
            
        except Exception as e:
            await update.message.reply_text(f"❌ Error fetching message details: {e}")
            return

        if not target_user:
            await update.message.reply_text("❌ Could not determine the user (Forward Privacy might be enabled).")
            return
            
        target_user_id = target_user.id
        target_display = f"<a href='tg://user?id={target_user_id}'>{html.escape(target_user.first_name)}</a>"

        # --- B. Admin Protection Check ---
        try:
            target_member = await context.bot.get_chat_member(target_chat_id, target_user_id)
            if target_member.status in ['administrator', 'creator']:
                await update.message.reply_text("⛔ **Error:** I cannot warn or mute other Admins.", parse_mode=ParseMode.MARKDOWN)
                return
        except TelegramError as e:
            logger.warning("Could not check admin status for target %s in %s: %s", target_user_id, target_chat_id, e)

        # --- C. Database & Formatting Logic ---
        try:
            warn_count, expiry_dt = await db.add_warning_async(target_chat_id, target_user_id)
            expiry_str = expiry_dt.strftime("%d/%m/%Y %H:%M")
            
            if warn_count <= 2:
                caption = (
                    f"⚠️ <b>Warning Issued</b>\n"
                    f"• User: {target_display}\n"
                    f"• Action: Warn ({warn_count}/3) ❕ until {expiry_str}.\n"
                    f"• Reason: {html.escape(reason)}"
                )
                keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_warn:{target_chat_id}:{target_user_id}")]]
            else:
                until_date = datetime.now(timezone.utc) + timedelta(days=1)
                await context.bot.restrict_chat_member(
                    chat_id=target_chat_id, user_id=target_user_id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until_date
                )
                caption = (
                    f"🔇 <b>User Muted</b>\n"
                    f"• User: {target_display}\n"
                    f"• Action: Muted ({warn_count}/3) 🔇 until {expiry_str}.\n"
                    f"• Reason: {html.escape(reason)}"
                )
                keyboard = [[InlineKeyboardButton("✅ Unmute", callback_data=f"unmute:{target_chat_id}:{target_user_id}")]]

            await context.bot.send_message(
                chat_id=target_chat_id, 
                text=caption, 
                reply_markup=InlineKeyboardMarkup(keyboard), 
                parse_mode=ParseMode.HTML
            )
            
            try:
                await context.bot.delete_message(chat_id=target_chat_id, message_id=target_msg_id)
            except TelegramError as e:
                logger.warning("Could not delete spam message %s in %s: %s", target_msg_id, target_chat_id, e)
            
            await update.message.reply_text("✅ **Success:** Warning sent and message deleted.", parse_mode=ParseMode.MARKDOWN)
            await log_action(target_chat_id, user.id, target_user_id, "warn", reason=reason, metadata={"warn_count": warn_count})
            await db.add_warning_history_async(target_chat_id, target_user_id, warned_by=user.id, reason=reason, action_taken="warn" if warn_count <= 2 else "mute")

        except Exception as e:
            await update.message.reply_text(f"❌ Database/Permission Error: {e}")
        return

    # --- 3. GROUP CHAT MODE (Standard) ---
    target = await get_target_user_id(update, context)
    if not target: return
    target_id, target_display = target
    
    reason = "Manually warned by Admin"
    if context.args:
        if (context.args[0].isdigit() or context.args[0].startswith('@')):
             reason_args = context.args[1:]
        else:
             reason_args = context.args
        if reason_args:
            reason = "Admin Warn: " + " ".join(reason_args)

    if target_id == context.bot.id:
        await update.message.reply_text("I cannot warn myself!")
        return

    try:
        target_member = await context.bot.get_chat_member(chat.id, target_id)
        if target_member.status in ('administrator', 'creator'):
            await update.message.reply_text("⛔ <b>Error:</b> I cannot warn or mute other Admins.", parse_mode=ParseMode.HTML)
            return
    except TelegramError as e:
        logger.warning("Could not check admin status for target %s in %s: %s", target_id, chat.id, e)

    try:
        warn_count, expiry_dt = await db.add_warning_async(chat.id, target_id)
        expiry_str = expiry_dt.strftime("%d/%m/%Y %H:%M")
        
        if warn_count <= 2:
            caption = (
                f"⚠️ <b>Warning Issued</b>\n"
                f"• User: {target_display}\n"
                f"• Action: Warn ({warn_count}/3) ❕ until {expiry_str}.\n"
                f"• Reason: {html.escape(reason)}"
            )
            keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_warn:{chat.id}:{target_id}")]]
        else:
            until_date = datetime.now(timezone.utc) + timedelta(days=1)
            await context.bot.restrict_chat_member(
                chat_id=chat.id, user_id=target_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until_date
            )
            caption = (
                f"🔇 <b>User Muted</b>\n"
                f"• User: {target_display}\n"
                f"• Action: Muted ({warn_count}/3) 🔇 until {expiry_str}.\n"
                f"• Reason: {html.escape(reason)}"
            )
            keyboard = [[InlineKeyboardButton("✅ Unmute", callback_data=f"unmute:{chat.id}:{target_id}")]]
            
        reply_markup = InlineKeyboardMarkup(keyboard)
        settings = await db.get_chat_settings(chat.id)
        await deliver_warning_notice(
            context, chat, target_id, caption, reply_markup, warn_count, reason, settings
        )
        await log_action(chat.id, user.id, target_id, "warn", reason=reason, metadata={"warn_count": warn_count})
        await db.add_warning_history_async(chat.id, target_id, warned_by=user.id, reason=reason, action_taken="warn" if warn_count <= 2 else "mute")
        
    except Exception as e:
        await update.message.reply_text(f"Failed to process warning: {e}")

async def warnings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
        
    if not await is_admin(update, context):
        return
        
    target = await get_target_user_id(update, context)
    if not target:
        return
    
    target_id, target_display = target
    
    history = await db.get_warning_history_async(chat.id, target_id)
    if not history:
        await update.message.reply_text(f"✅ {target_display} has no warning history.", parse_mode=ParseMode.HTML)
        return
        
    text = f"📋 <b>Warning History for</b> {target_display}:\n\n"
    for row in history:
        dt = row['created_at'].strftime("%Y-%m-%d %H:%M")
        reason = html.escape(row['reason']) if row['reason'] else "No reason provided"
        action = row['action_taken'].upper()
        text += f"• <code>{dt}</code> | <b>{action}</b> | {reason}\n"
        
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def set_strict_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat: return
    chat_id = update.effective_chat.id
    if not await is_admin(update, context): return
    settings = await db.get_chat_settings(chat_id)
    if not context.args:
        current_state = "ON" if settings.get("strict_mode", False) else "OFF"
        await update.effective_message.reply_text(
            f"Current Strict New User Mode is **{current_state}**.\n"
            f"Usage: `/set_strict_mode on` or `off`\n\n"
            f"*(Enforces stricter rules on a user's first {MAX_INITIAL_MESSAGES} messages.)*",
            parse_mode=ParseMode.MARKDOWN
        )
        return
    arg = context.args[0].lower()
    if arg in ["on", "true", "enable", "1"]:
        await db.set_chat_setting(chat_id, 'strict_mode', True)
        message = "✅ Strict New User Mode **Enabled**."
        await log_action(chat_id, update.effective_user.id, None, "config_change", metadata={"setting": "strict_mode", "value": True})
    elif arg in ["off", "false", "disable", "0"]:
        await db.set_chat_setting(chat_id, 'strict_mode', False)
        message = "❌ Strict New User Mode **Disabled**."
        await log_action(chat_id, update.effective_user.id, None, "config_change", metadata={"setting": "strict_mode", "value": False})
    else:
        message = "Invalid argument. Use `on` or `off`."
    await update.effective_message.reply_text(message, parse_mode=ParseMode.MARKDOWN)

async def set_ml_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat: return
    chat_id = update.effective_chat.id
    if not await is_admin(update, context): return
    settings = await db.get_chat_settings(chat_id)
    if not context.args:
        current_state = "ON" if settings.get("ml_mode", False) else "OFF"
        await update.effective_message.reply_text(
            f"Current ML Spam Check Mode is **{current_state}**.\n"
            f"Usage: `/set_ml_check on` or `off`.",
            parse_mode=ParseMode.MARKDOWN
        )
        return
    arg = context.args[0].lower()
    if arg in ["on", "true", "enable", "1"]:
        await db.set_chat_setting(chat_id, 'ml_mode', True)
        message = "✅ ML Spam Check Mode **Enabled**."
        await log_action(chat_id, update.effective_user.id, None, "config_change", metadata={"setting": "ml_mode", "value": True})
    elif arg in ["off", "false", "disable", "0"]:
        await db.set_chat_setting(chat_id, 'ml_mode', False)
        message = "❌ ML Spam Check Mode **Disabled**."
        await log_action(chat_id, update.effective_user.id, None, "config_change", metadata={"setting": "ml_mode", "value": False})
    else:
        message = "Invalid argument. Use `on` or `off`."
    await update.effective_message.reply_text(message, parse_mode=ParseMode.MARKDOWN)

async def set_reaction_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggles the auto-reaction feature for admins and channels."""
    if not update.effective_chat: return
    chat_id = update.effective_chat.id
    if not await is_admin(update, context): return
    settings = await db.get_chat_settings(chat_id)
    if not context.args:
        current_state = "ON" if settings.get("auto_reaction", False) else "OFF"
        await update.effective_message.reply_text(
            f"Current Auto-Reaction Mode is **{current_state}**.\n"
            f"Usage: `/set_reaction_mode on` or `off`\n\n"
            f"*(Reacts to admin messages and linked channel posts.)*",
            parse_mode=ParseMode.MARKDOWN
        )
        return
    arg = context.args[0].lower()
    if arg in ["on", "true", "enable", "1"]:
        await db.set_chat_setting(chat_id, 'auto_reaction', True)
        message = "✅ Auto-Reactions **Enabled**."
        await log_action(chat_id, update.effective_user.id, None, "config_change", metadata={"setting": "auto_reaction", "value": True})
    elif arg in ["off", "false", "disable", "0"]:
        await db.set_chat_setting(chat_id, 'auto_reaction', False)
        message = "❌ Auto-Reactions **Disabled**."
        await log_action(chat_id, update.effective_user.id, None, "config_change", metadata={"setting": "auto_reaction", "value": False})
    else:
        message = "Invalid argument. Use `on` or `off`."
    await update.effective_message.reply_text(message, parse_mode=ParseMode.MARKDOWN)

async def trust_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
    if not await is_admin(update, context): return
    target = await get_target_user_id(update, context)
    if not target: return
    tid, tname = target
    await db.add_trusted_user(chat.id, tid, update.effective_user.id)
    await log_action(chat.id, update.effective_user.id, tid, "trust_user")
    await update.message.reply_text(f"✅ {tname} is now a Trusted User. They will bypass spam filters.", parse_mode=ParseMode.HTML)

async def untrust_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
    if not await is_admin(update, context): return
    target = await get_target_user_id(update, context)
    if not target: return
    tid, tname = target
    await db.remove_trusted_user(chat.id, tid)
    await log_action(chat.id, update.effective_user.id, tid, "untrust_user")
    await update.message.reply_text(f"❌ {tname} is no longer a Trusted User.", parse_mode=ParseMode.HTML)



async def check_permissions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Checks if the bot has all the necessary permissions to function."""
    if not update.effective_chat or not context.bot:
        return
    if not await is_admin(update, context):
        return
        
    chat = update.effective_chat
    bot_id = context.bot.id
    
    try:
        bot_member = await chat.get_member(bot_id)
        
        # Check permissions
        can_delete = getattr(bot_member, 'can_delete_messages', False)
        can_restrict = getattr(bot_member, 'can_restrict_members', False)
        can_react = bot_member.status in (ChatMember.ADMINISTRATOR, ChatMember.OWNER)
        
        # Build the reply
        status_text = "🤖 **Bot Permissions Status**\n\n"
        status_text += f"{'✅' if can_delete else '❌'} **Can Delete Messages**: Required for anti-spam.\n"
        status_text += f"{'✅' if can_restrict else '❌'} **Can Restrict Members**: Required for mutes/bans.\n"
        status_text += f"{'✅' if can_react else '❌'} **Can Set Reactions**: Required for auto-reaction.\n\n"
        
        if can_delete and can_restrict and can_react:
            status_text += "All critical permissions are **active**! 👍"
        else:
            status_text += "⚠️ **Warning:** Bot is missing critical permissions. Please grant these rights."
            
        await update.effective_message.reply_text(status_text, parse_mode=ParseMode.MARKDOWN)
        
    except TelegramError as e:
        logger.error(f"Error checking permissions in {chat.id}: {e}")
        await update.effective_message.reply_text(f"Failed to check permissions: {e}")

# ================= Flask App & Bot Setup =================
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 45 * 1024 * 1024
application = ApplicationBuilder().token(TOKEN).concurrent_updates(True).build()
bot = application.bot 

# ================= File Download/Join Check Logic =================
# Moved to modules.content.file_delivery

# ================= Handlers =================

async def periodic_cleanup_job(context: ContextTypes.DEFAULT_TYPE):
    """JobQueue function to periodically clean expired warnings and flood cache."""
    global user_behavior
    
    # 1. Clean expired warnings and old unbounded logs (45-day retention)
    try:
        await db.clean_expired_warnings_async()
        await db.prune_old_logs(45)
    except Exception as e:
        logger.error("Failed to clean expired warnings/logs: %s", e)

    # 2. Clean in-memory flood cache
    now = time.time()
    one_hour_ago = now - 3600  # 1 hour
    cleaned_users = 0

    for user_id_str in list(user_behavior.keys()):
        activity = user_behavior.get(user_id_str)
        
        last_msg_time = 0
        if activity and activity.get("messages"):
            last_msg_time = max(activity["messages"])

        if not last_msg_time or last_msg_time < one_hour_ago:
            del user_behavior[user_id_str]
            cleaned_users += 1
            
    # Clean expired rate limits
    expired_raid = [k for k, t in raid_limits.items() if t < one_hour_ago]
    for k in expired_raid:
        del raid_limits[k]
        
    if cleaned_users > 0:
        logger.info(f"Cleaned {cleaned_users} inactive users from in-memory flood cache.")
    logger.info(f"Cleanup job finished.")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles deep links: ?start=getfile_<name> and ?start=support."""
    if not update.message:
        return

    if update.effective_chat.type != ChatType.PRIVATE:
        await update.message.reply_text("Welcome! Use /help to see my commands.")
        return

    await db.log_private_user(update.effective_user.id)
    payload = context.args[0] if context.args else ""

    # 1. Deep-Linked File Download: ?start=getfile_<template_name>
    if payload.startswith("getfile_"):
        template_name = payload.split("_", 1)[1].lower()
        is_sub, _ = await check_user_subscription(context, update.effective_user.id, template_name)
        if is_sub:
            await deliver_file(update, context, template_name)
        else:
            await send_join_message(update, context, template_name)
        return

    # 2. Deep-Linked Support Flow: ?start=support
    if payload == "support":
        context.user_data["awaiting_support"] = True
        await update.message.reply_text(
            "🎧 <b>Support Mode Active</b>\n\n"
            "Send your question or issue below (text or screenshot). "
            "Our admin team will reply directly here.\n\n"
            "<i>Send /cancel to exit support mode.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    # 3. Default Start -> deliver immediately if subscribed (or force-sub off), else show join gate
    default_name = await db.get_default_file_name()
    is_sub, _ = await check_user_subscription(context, update.effective_user.id, default_name)
    if is_sub:
        await deliver_file(update, context, default_name)
    else:
        await send_join_message(update, context, default_name)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query: return
    data = query.data
    # --- NTF SELECTION HANDLER ---
    if data.startswith("ntf_sel_"):
        await query.answer()
        if data == "ntf_sel_cancel":
            if 'ntf_draft' in context.user_data:
                del context.user_data['ntf_draft']
            await query.message.edit_text("❌ Scheduling cancelled.")
            return
            
        draft = context.user_data.get('ntf_draft')
        if not draft:
            await query.message.edit_text("⚠️ Session expired. Please run /ntf again.")
            return
            
        target_str = data.replace("ntf_sel_", "")
        
        # Determine targets
        target_ids = []
        if target_str == "ALL_CHANNELS":
            req_channels = await db.get_required_channels(active_only=True)
            target_ids = [ch['chat_id'] for ch in req_channels]
        else:
            # FIX: Convert the string ID (from the button data) back to an Integer
            try:
                target_ids = [int(target_str)]
            except ValueError:
                await query.message.edit_text("❌ Error: Invalid ID format.")
                return
            
        results = []
        for chat_id in target_ids:
            # Now passing an Integer (chat_id) to the database function
            res = await schedule_announcement(chat_id, draft['cmd'], draft['time'], draft['text'], context)
            results.append(res)
            
        final_text = "<b>Done!</b>\n" + "\n".join(results)
        await query.message.edit_text(final_text, parse_mode=ParseMode.HTML)
        
        # Clean up draft
        if 'ntf_draft' in context.user_data:
            del context.user_data['ntf_draft']
        return
    # --- REPORT ACTIONS ---
    if data.startswith("rep_"):
        parts = data.split(":")
        action = parts[0]
        c_id = int(parts[1])
        u_id = int(parts[2])
        m_id = int(parts[3])

        try:
            chat_obj = await context.bot.get_chat(c_id)
            admin_ids = await get_admin_ids(chat_obj, context)
            if query.from_user.id not in admin_ids and query.from_user.id not in SYSTEM_BOT_IDS:
                await query.answer("You are not an admin of this chat.", show_alert=True)
                return
        except Exception as e:
            logger.warning("Failed to verify admin status for report button: %s", e)
            await query.answer("Could not verify permissions.", show_alert=True)
            return

        await query.answer()
        try:
            if action == "rep_ignore":
                await query.message.delete()
            elif action == "rep_del":
                await context.bot.delete_message(c_id, m_id)
                await query.message.edit_text("✅ Deleted")
            elif action == "rep_mute":
                until = datetime.now(timezone.utc) + timedelta(hours=24)
                await context.bot.restrict_chat_member(c_id, u_id, ChatPermissions(can_send_messages=False), until_date=until)
                await query.message.edit_text("✅ Muted 24h")
            elif action == "rep_ban":
                await context.bot.ban_chat_member(c_id, u_id)
                await query.message.edit_text("✅ Banned")
        except Exception as e:
            logger.warning("Moderation action failed in callback: %s", e)
            await query.message.edit_text(f"❌ Error: {e}")
        return
    
    # ================= Done / Verified (File Gating) =================
    # Moved to modules.content.file_delivery verify_callback
            
    # ================= 2. Cancel Warn / Unmute / Unban (Admin Actions) =================
    elif data.startswith("cancel_warn:") or data.startswith("unmute:") or data.startswith("unban:"):
        action, chat_id_str, user_id_str = data.split(":")
        chat_id = int(chat_id_str)
        user_id = int(user_id_str)

        try:
            member_status = await bot.get_chat_member(chat_id, query.from_user.id) 
            if member_status.status not in (ChatMember.ADMINISTRATOR, ChatMember.OWNER) and query.from_user.id not in SYSTEM_BOT_IDS:
                await query.answer("You are not authorized.", show_alert=True)
                return
        except TelegramError:
            if query.from_user.id not in SYSTEM_BOT_IDS:
                await query.answer("Could not verify your admin status.", show_alert=True)
                return

        await query.answer()
        await db.clear_warning_async(chat_id, user_id)
            
        if action == "unmute":
            try:
                await context.bot.restrict_chat_member(
                    chat_id=chat_id, user_id=user_id,
                    permissions=_create_unmute_permissions()
                )
            except TelegramError as e: logger.error(f"Failed to unrestrict {user_id}: {e}")
        elif action == "unban":
             try:
                await context.bot.unban_chat_member(
                    chat_id=chat_id, user_id=user_id, only_if_banned=True
                )
             except TelegramError as e: logger.error(f"Failed to unban {user_id}: {e}")
                
        try:
            user_to_act = await context.bot.get_chat_member(chat_id, user_id)
            user_display = f"<a href='tg://user?id={user_id}'>{html.escape(user_to_act.user.first_name)}</a>"
        except TelegramError:
            user_display = f"User ID <code>{user_id}</code>"
            
        current_time = datetime.now().strftime("%d/%m/%Y %H:%M")
        new_text = ""
        if query.message:
            if action == "unmute":
                new_text = f"🔊 {user_display} has been unmuted and warnings cleared."
            elif action == "cancel_warn":
                new_text = f"❌ {user_display}'s warnings have been reset."
            elif action == "unban":
                new_text = f"🔓 {user_display} has been unbanned. User can rejoin."
            
            if new_text:
                try:
                    await query.message.edit_text(
                        text=f"{new_text}\n• Action by: Admin\n• Time: <code>{current_time}</code>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=None
                    )
                except TelegramError as e:
                    logger.warning(f"Failed to edit button message: {e}")

    # ================= 3. Mod History (Admin Action) =================
    elif data.startswith("mod_hist:"):
        _, c_id_str, u_id_str = data.split(":")
        c_id, u_id = int(c_id_str), int(u_id_str)
        
        try:
            member_status = await bot.get_chat_member(c_id, query.from_user.id) 
            if member_status.status not in (ChatMember.ADMINISTRATOR, ChatMember.OWNER) and query.from_user.id not in SYSTEM_BOT_IDS:
                await query.answer("You are not authorized.", show_alert=True)
                return
        except TelegramError:
            await query.answer("Could not verify your admin status.", show_alert=True)
            return

        await query.answer()
        history = await db.get_warning_history_async(c_id, u_id)
        if not history:
            await query.message.edit_text(f"✅ User has no warning history.", parse_mode=ParseMode.HTML)
            return
            
        text = f"📋 <b>Warning History:</b>\n\n"
        for row in history:
            dt = row['created_at'].strftime("%Y-%m-%d %H:%M")
            reason = html.escape(row['reason']) if row['reason'] else "No reason"
            action = row['action_taken'].upper()
            text += f"• <code>{dt}</code> | <b>{action}</b> | {reason}\n"
            
        await query.message.edit_text(text, parse_mode=ParseMode.HTML)

# --- HELPER FOR LINK PARSING (Reused in commands) ---
def _parse_link_identifiers(link: str) -> Optional[tuple[Any, int]]:
    """
    Parses a telegram message link to extract chat ID and message ID.
    Returns (chat_id, message_id) or None.
    """
    link_pattern = r"(?:https?://)?(?:www\.)?t\.me/(?:c/)?(\d+|[\w\d_]+)/(\d+)"
    match = re.search(link_pattern, link)
    if not match:
        return None

    chat_identifier = match.group(1)
    message_id = int(match.group(2))

    if chat_identifier.isdigit():
        return int(f"-100{chat_identifier}"), message_id
    else:
        return f"@{chat_identifier}", message_id


# --- REPLY TO COMMAND (NEW) ---
async def reply_to_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Replies to a specific message link with text."""
    # FIX: Check raw text length first to avoid errors
    if not update.message.text: 
        return

    # FIX: Split the raw message text into exactly 3 parts:
    # 0: /replyto
    # 1: link
    # 2: The rest of the message (preserves newlines/formatting)
    parts = update.message.text.split(None, 2)

    if len(parts) < 3:
        await update.message.reply_text("Usage: `/replyto <link> <text>`", parse_mode=ParseMode.MARKDOWN)
        return

    link = parts[1]
    text_to_send = parts[2] # This variable now keeps your line breaks!
    user = update.effective_user

    ids = _parse_link_identifiers(link)
    if not ids:
        await update.message.reply_text("❌ Invalid link format.")
        return
    final_chat_id, message_id = ids

    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            await update.message.reply_text("⛔ You must be an Admin of that chat to use this.")
            return
    except TelegramError:
        await update.message.reply_text("❌ I cannot access that chat.")
        return

    try:
        await context.bot.send_message(chat_id=final_chat_id, text=text_to_send, reply_to_message_id=message_id)
        await update.message.reply_text("✅ Reply sent successfully.")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Failed to reply: {e}")


# --- REACT COMMAND (NEW) ---
async def react_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reacts to a specific message link with an emoji."""
    if not context.args or len(context.args) < 2:
        await update.message.reply_text("Usage: `/react <link> <emoji>`", parse_mode=ParseMode.MARKDOWN)
        return
    link = context.args[0]
    emoji_to_set = context.args[1]
    user = update.effective_user

    ids = _parse_link_identifiers(link)
    if not ids:
        await update.message.reply_text("❌ Invalid link format.")
        return
    final_chat_id, message_id = ids

    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            await update.message.reply_text("⛔ You must be an Admin of that chat to use this.")
            return
    except TelegramError:
        await update.message.reply_text("❌ I cannot access that chat.")
        return

    try:
        await context.bot.set_message_reaction(chat_id=final_chat_id, message_id=message_id, reaction=[ReactionTypeEmoji(emoji=emoji_to_set)])
        await update.message.reply_text(f"✅ Reacted with {emoji_to_set}")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Failed: {e}")

# --- UNREACT COMMAND ---
async def unreact_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Removes reaction from a message."""
    if not context.args:
        await update.message.reply_text("Usage: `/unreact <message_link>`", parse_mode=ParseMode.MARKDOWN)
        return
    link = context.args[0]
    user = update.effective_user
    
    ids = _parse_link_identifiers(link)
    if not ids:
        await update.message.reply_text("❌ Invalid link format.")
        return
    final_chat_id, message_id = ids

    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            await update.message.reply_text("⛔ You must be an Admin to use this.")
            return 
    except TelegramError:
        await update.message.reply_text("❌ I cannot access that chat.")
        return

    try:
        await context.bot.set_message_reaction(chat_id=final_chat_id, message_id=message_id, reaction=[])
        await update.message.reply_text("✅ Reaction removed.")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Failed: {e}")


# --- EDIT MESSAGE COMMAND ---
async def edit_message_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Edits a message sent by the bot via its link.
    Usage: /edit <link> <new_text>
    """
    # FIX: Check raw text length first
    if not update.message.text: 
        return

    # FIX: Split the raw message text into exactly 3 parts
    parts = update.message.text.split(None, 2)

    if len(parts) < 3:
        await update.message.reply_text("Usage: `/edit <link> <new_text>`", parse_mode=ParseMode.MARKDOWN)
        return

    link = parts[1]
    new_text = parts[2] # This preserves newlines!
    user = update.effective_user

    ids = _parse_link_identifiers(link)
    if not ids:
        await update.message.reply_text("❌ Invalid link format.")
        return
    final_chat_id, message_id = ids

    # Security Check
    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            await update.message.reply_text("⛔ You must be an Admin to use this.")
            return
    except TelegramError:
        await update.message.reply_text("❌ I cannot access that chat.")
        return

    try:
        await context.bot.edit_message_text(chat_id=final_chat_id, message_id=message_id, text=new_text)
        await update.message.reply_text("✅ Message edited successfully.")
    except TelegramError as e:
        if "message to edit not found" in str(e).lower():
            await update.message.reply_text("❌ Failed. (I can only edit messages *I* sent).")
        else:
            await update.message.reply_text(f"❌ Failed to edit: {e}")

# --- DELETE MESSAGE COMMAND (RECOMMENDED NEW FEATURE) ---
async def delete_message_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Deletes a message via its link.
    Usage: /del <link>
    """
    if not context.args:
        await update.message.reply_text("Usage: `/del <link>`", parse_mode=ParseMode.MARKDOWN)
        return
    link = context.args[0]
    user = update.effective_user

    ids = _parse_link_identifiers(link)
    if not ids:
        await update.message.reply_text("❌ Invalid link format.")
        return
    final_chat_id, message_id = ids

    # Security Check
    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            await update.message.reply_text("⛔ You must be an Admin to use this.")
            return
    except TelegramError:
        await update.message.reply_text("❌ I cannot access that chat.")
        return

    try:
        await context.bot.delete_message(chat_id=final_chat_id, message_id=message_id)
        await update.message.reply_text("✅ Message deleted.")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Failed to delete: {e}")


# --- PIN MESSAGE COMMAND (RECOMMENDED NEW FEATURE) ---
async def pin_message_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Pins a message via its link.
    Usage: /pin <link>
    """
    if not context.args:
        await update.message.reply_text("Usage: `/pin <link>`", parse_mode=ParseMode.MARKDOWN)
        return
    link = context.args[0]
    user = update.effective_user

    ids = _parse_link_identifiers(link)
    if not ids:
        await update.message.reply_text("❌ Invalid link format.")
        return
    final_chat_id, message_id = ids

    # Security Check
    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            await update.message.reply_text("⛔ You must be an Admin to use this.")
            return
    except TelegramError:
        await update.message.reply_text("❌ I cannot access that chat.")
        return

    try:
        await context.bot.pin_chat_message(chat_id=final_chat_id, message_id=message_id)
        await update.message.reply_text("✅ Message pinned.")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Failed to pin: {e}")


async def reply_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_USER_IDS:
        return
    parts = update.message.text.split(None, 2)
    if len(parts) < 3 or not parts[1].isdigit():
        await update.message.reply_text("Usage: `/replyuser <user_id> <message>`", parse_mode=ParseMode.MARKDOWN)
        return
    target_uid, reply_text = int(parts[1]), parts[2]
    try:
        sent = await context.bot.send_message(
            target_uid,
            f"🎧 <b>Support Reply:</b>\n\n{html.escape(reply_text)}",
            parse_mode=ParseMode.HTML,
        )
        await db.save_group_message(
            chat_id=target_uid,
            chat_title=f"DM: {target_uid}",
            msg_id=sent.message_id,
            user_id=context.bot.id,
            sender_name="Bot (You)",
            username=context.bot.username,
            text=reply_text,
            is_bot=True,
        )
        await update.message.reply_text("✅ Reply delivered to user.")
    except TelegramError as e:
        await update.message.reply_text(f"❌ Could not message user: {e}")

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting_support", None)
    context.user_data.pop("fm_state", None)
    await update.message.reply_text("✅ Cancelled.")

# --- UPDATED PRIVATE REACTION HANDLER ---
async def handle_private_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handles private messages.
    1. Active support ticket -> forwards to ADMIN_USER_IDS.
    2. Only Link -> Random SAFE emoji.
    3. Link + Any Text -> Forces THAT text as emoji.
    """
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if text.startswith('/'):
        return
    # Let active /files or /channels wizard consume admin text/forwarded input first
    if await handle_file_manager_text(update, context):
        return

    user = update.effective_user

    # Log private user DM into inbox storage (chat_id = user.id)
    try:
        dm_title = f"DM: {user.full_name or user.username or user.id}"
        await db.save_group_message(
            chat_id=user.id,
            chat_title=dm_title,
            msg_id=update.message.message_id,
            user_id=user.id,
            sender_name=user.full_name or str(user.id),
            username=user.username,
            text=text,
            is_bot=False,
        )
    except Exception as e:
        logger.debug("Failed to log private DM: %s", e)

    # Forward active support ticket to admins
    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False
        ticket_text = (
            f"🎧 <b>New Support Ticket</b>\n"
            f"• <b>User:</b> {user.mention_html()} (<code>{user.id}</code>)\n"
            f"• <b>Message:</b>\n{html.escape(text)}\n\n"
            f"<i>Reply using:</i> <code>/replyuser {user.id} Your answer</code>"
        )
        for admin_id in ADMIN_USER_IDS:
            try:
                await context.bot.send_message(admin_id, ticket_text, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass
        await update.message.reply_text("✅ Your message has been sent to support. We'll reply soon!")
        return
    
    # Re-use parser logic (simplified for this handler since we need the match object too)
    link_pattern = r"(?:https?://)?(?:www\.)?t\.me/(?:c/)?(\d+|[\w\d_]+)/(\d+)"
    match = re.search(link_pattern, text)

    if not match:
        await db.log_private_user(user.id)
        lower_text = text.lower()
        file_keywords = ("file", "template", "download", "zip", "getfile", "plus ui", "leaf")
        if any(kw in lower_text for kw in file_keywords):
            await send_join_message(update, context, "default")
        elif not context.user_data.get("dm_ack_sent"):
            context.user_data["dm_ack_sent"] = True
            await update.message.reply_text(
                "💬 Message received! An admin will reply to you here.\n"
                "Use /getfile anytime if you're looking for downloads."
            )
        return

    # Extract Chat ID
    chat_identifier = match.group(1)
    message_id = int(match.group(2))
    
    final_chat_id = None
    if chat_identifier.isdigit():
        final_chat_id = int(f"-100{chat_identifier}")
    else:
        final_chat_id = f"@{chat_identifier}"

    # Security Check (Silent fail if not admin)
    try:
        member = await context.bot.get_chat_member(chat_id=final_chat_id, user_id=user.id)
        if member.status not in ["administrator", "creator", "owner"]:
            return 
    except TelegramError:
        return

    # Detect Reaction
    clean_text = text.replace(match.group(0), "").strip()
    selected_reaction = None
    
    if clean_text:
        selected_reaction = clean_text
    else:
        selected_reaction = random.choice(REACTION_LIST)

    # Apply the Reaction
    try:
        await context.bot.set_message_reaction(
            chat_id=final_chat_id,
            message_id=message_id,
            reaction=[ReactionTypeEmoji(emoji=selected_reaction)]
        )
        await update.message.reply_text(f"✅ Reacted with {selected_reaction}")
        
    except TelegramError as e:
        await update.message.reply_text(
            f"❌ <b>Failed.</b>\nTelegram rejected '{html.escape(selected_reaction)}'.\nMake sure it is a valid single emoji.",
            parse_mode=ParseMode.HTML,
        )

# --- MESSAGE HANDLER ---
async def _log_for_miniapp(msg: Message, chat: Chat):
    """Silently stores clean group messages (and edits) for the Admin Mini App inbox."""
    user = msg.from_user
    if not user or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    media_type = None
    if msg.photo:
        media_type = "photo"
    elif msg.video:
        media_type = "video"
    elif msg.document:
        media_type = f"file: {msg.document.file_name or 'document'}"
    elif msg.sticker:
        media_type = "sticker"
    elif msg.voice:
        media_type = "voice"
    elif msg.audio:
        media_type = "audio"

    reply_to_msg_id = None
    reply_to_preview = None
    if msg.reply_to_message:
        ref = msg.reply_to_message
        reply_to_msg_id = ref.message_id
        ref_name = ref.from_user.first_name if ref.from_user else "User"
        ref_body = (ref.text or ref.caption or "[Media]").replace("\n", " ")
        reply_to_preview = f"{ref_name}: {ref_body}"[:75]

    await db.save_group_message(
        chat_id=chat.id,
        chat_title=chat.title or str(chat.id),
        msg_id=msg.message_id,
        user_id=user.id,
        sender_name=user.first_name or "User",
        username=user.username,
        text=msg.text or msg.caption or "",
        media_type=media_type,
        reply_to_msg_id=reply_to_msg_id,
        reply_to_preview=reply_to_preview,
        is_bot=bool(user.is_bot),
    )
_pending_human_verifications: dict[tuple[int, int], dict] = {}


def _build_math_challenge() -> tuple[str, int, list[int]]:
    a = random.randint(1, 15)
    b = random.randint(1, 15)
    ans = a + b
    wrongs = set()
    while len(wrongs) < 2:
        delta = random.choice([-4, -3, -2, -1, 1, 2, 3, 4, 5])
        cand = ans + delta
        if cand >= 1 and cand != ans:
            wrongs.add(cand)
    options = [ans, *wrongs]
    random.shuffle(options)
    return f"{a} + {b}", ans, options


async def _edit_captcha_prompt(bot, query, chat_id: int, target_uid: int, is_ephemeral: bool, text: str, reply_markup: InlineKeyboardMarkup):
    if is_ephemeral and query.message:
        try:
            await bot.do_api_request(
                "editEphemeralMessageText",
                api_kwargs={
                    "chat_id": chat_id,
                    "ephemeral_message_id": query.message.message_id,
                    "receiver_user_id": target_uid,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup.to_dict(),
                },
            )
            return
        except TelegramError:
            pass
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass


async def _delete_captcha_prompt(bot, query, chat_id: int, target_uid: int, is_ephemeral: bool):
    if not query.message:
        return
    if is_ephemeral:
        try:
            await bot.do_api_request(
                "deleteEphemeralMessage",
                api_kwargs={
                    "chat_id": chat_id,
                    "ephemeral_message_id": query.message.message_id,
                    "receiver_user_id": target_uid,
                },
            )
            return
        except TelegramError as e:
            logger.warning("deleteEphemeralMessage failed (%s); falling back to standard delete.", e)
    try:
        await query.delete_message()
        return
    except TelegramError as e:
        logger.debug("Standard delete of captcha prompt failed (%s); clearing buttons.", e)
    await _edit_captcha_prompt(
        bot, query, chat_id, target_uid, is_ephemeral,
        text="✅ <b>Verified!</b> You can now send messages.",
        reply_markup=InlineKeyboardMarkup([]),
    )


async def handle_human_verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) != 4:
        await query.answer("Invalid verification data.", show_alert=True)
        return
    try:
        chat_id = int(parts[1])
        target_uid = int(parts[2])
        chosen = int(parts[3])
    except ValueError:
        await query.answer("Invalid verification data.", show_alert=True)
        return

    if query.from_user.id != target_uid:
        await query.answer("⛔ This verification is only for the mentioned user.", show_alert=True)
        return

    key = (chat_id, target_uid)
    pending = _pending_human_verifications.get(key)
    is_ephemeral = pending.get("is_ephemeral", False) if pending else False
    now_ts = time.time()

    if not pending or now_ts > pending.get("expires_at", 0):
        expr, ans, options = _build_math_challenge()
        _pending_human_verifications[key] = {
            "answer": ans,
            "msg_id": query.message.message_id if query.message else 0,
            "expires_at": now_ts + 300,
            "is_ephemeral": is_ephemeral,
        }
        user_mention = f"<a href='tg://user?id={target_uid}'>{html.escape(query.from_user.first_name)}</a>"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(str(opt), callback_data=f"hverify:{chat_id}:{target_uid}:{opt}") for opt in options]])
        await _edit_captcha_prompt(
            context.bot, query, chat_id, target_uid, is_ephemeral,
            text=(
                f"🛡 <b>Human Verification Refreshed</b>\n"
                f"{user_mention}, please solve this math check:\n\n"
                f"❓ What is <b>{expr} = ?</b>"
            ),
            reply_markup=kb,
        )
        await query.answer("⏳ Challenge refreshed, please answer the new question.")
        return

    if chosen == pending["answer"]:
        await db.mark_user_human_verified(chat_id, target_uid)
        _pending_human_verifications.pop(key, None)
        await db.log_audit_action(
            chat_id, target_uid, target_uid, "human_verified", reason="Passed math captcha"
        )
        await query.answer("✅ Verified! You can now send messages.", show_alert=True)
        await _delete_captcha_prompt(context.bot, query, chat_id, target_uid, is_ephemeral)
    else:
        expr, ans, options = _build_math_challenge()
        _pending_human_verifications[key] = {
            "answer": ans,
            "msg_id": query.message.message_id if query.message else 0,
            "expires_at": now_ts + 300,
            "is_ephemeral": is_ephemeral,
        }
        user_mention = f"<a href='tg://user?id={target_uid}'>{html.escape(query.from_user.first_name)}</a>"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(str(opt), callback_data=f"hverify:{chat_id}:{target_uid}:{opt}") for opt in options]])
        await _edit_captcha_prompt(
            context.bot, query, chat_id, target_uid, is_ephemeral,
            text=(
                f"❌ <b>Wrong answer, try again!</b>\n"
                f"{user_mention}, solve this quick math check:\n\n"
                f"❓ What is <b>{expr} = ?</b>"
            ),
            reply_markup=kb,
        )
        await query.answer("❌ Wrong answer! Try the new question.")


async def deliver_warning_notice(
    context: ContextTypes.DEFAULT_TYPE,
    chat: Chat,
    target_user_id: int,
    caption_html: str,
    admin_markup: InlineKeyboardMarkup | None,
    warn_count: int,
    reason: str,
    settings: dict,
):
    """
    If private_warnings is enabled for the group:
      - Sends an ephemeral warning INSIDE the group visible ONLY to the warned user
      - Sends an ephemeral copy with Cancel/Unmute buttons INSIDE the group visible ONLY to group admins
      - Sends nothing to private DMs and hides the warning from all other members
    Otherwise posts publicly in the group as before.
    """
    if not settings.get("private_warnings", False):
        await context.bot.send_message(
            chat_id=chat.id,
            text=caption_html,
            reply_markup=admin_markup,
            parse_mode=ParseMode.HTML,
        )
        return

    # 1. Send warning via DM to the warned user (fallback to group if DM blocked)
    chat_label = html.escape(chat.title or "the group")
    user_notice = (
        f"⚠️ <b>Warning ({warn_count}/3) in {chat_label}</b>\n"
        f"• <b>Reason:</b> {html.escape(reason)}\n"
        f"<i>This warning was sent privately so other members cannot see it.</i>"
    )
    try:
        await context.bot.send_message(
            chat_id=target_user_id,
            text=user_notice,
            parse_mode=ParseMode.HTML,
        )
    except TelegramError as e:
        logger.warning("Private DM warning to user %s failed (%s); falling back to ephemeral group notice.", target_user_id, e)
        try:
            await context.bot.send_message(
                chat_id=chat.id,
                text=caption_html,
                parse_mode=ParseMode.HTML,
                api_kwargs={"ephemeral_message_parameters": {"receiver_user_id": target_user_id}},
            )
        except TelegramError as eph_err:
            logger.warning("Ephemeral group warning for %s failed (%s); falling back to public group notice.", target_user_id, eph_err)
            try:
                await context.bot.send_message(
                    chat_id=chat.id,
                    text=caption_html,
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError as fallback_err:
                logger.warning("Fallback group warning for %s also failed: %s", target_user_id, fallback_err)

    # 2. Send warning + action buttons via DM to group admins
    admin_ids = set(await get_admin_ids(chat, context)) | set(ADMIN_USER_IDS)
    admin_ids.discard(context.bot.id)
    admin_ids.discard(target_user_id)

    admin_notice = f"🛡 <b>Private Group Warning ({chat_label})</b>\n{caption_html}"
    for admin_id in admin_ids:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=admin_notice,
                reply_markup=admin_markup,
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as e:
            logger.warning("Private DM admin warning to %s failed: %s", admin_id, e)
def _mark_member_event_seen(chat_id: int, user_id: int, kind: str) -> bool:
    """Returns True if this join/leave event was not recently processed (10s dedup window)."""
    now = time.time()
    key = (chat_id, user_id, kind)
    # Prune stale entries occasionally
    if len(_recent_member_events) > 2000:
        cutoff = now - 15
        for k in [k for k, ts in _recent_member_events.items() if ts < cutoff]:
            _recent_member_events.pop(k, None)
    last_ts = _recent_member_events.get(key, 0)
    if now - last_ts < 10:
        return False
    _recent_member_events[key] = now
    return True

async def chat_member_update_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles chat_member updates so join/leave, welcome/leave, and raid protection work in large supergroups."""
    cmu = update.chat_member
    if not cmu or not cmu.chat or cmu.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    old_m = cmu.old_chat_member
    new_m = cmu.new_chat_member
    target_user = new_m.user

    was_member = old_m.status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER) or (
        old_m.status == ChatMember.RESTRICTED and getattr(old_m, "is_member", False)
    )
    is_member = new_m.status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER) or (
        new_m.status == ChatMember.RESTRICTED and getattr(new_m, "is_member", False)
    )

    chat_id = cmu.chat.id
    if not was_member and is_member:
        if not _mark_member_event_seen(chat_id, target_user.id, "join"):
            return
        await db.log_member_event(chat_id, target_user.id, "join")
        await process_new_members(update, context, new_members=[target_user])
        if target_user.is_bot and target_user.id != context.bot.id:
            try:
                await context.bot.ban_chat_member(chat_id, target_user.id)
            except TelegramError:
                pass
        temp_settings = await db.get_chat_settings(chat_id)
        await process_welcome_leave(
            update, context, chat_id, cmu.chat.title or "Group", temp_settings, new_members=[target_user]
        )
    elif was_member and not is_member:
        if not _mark_member_event_seen(chat_id, target_user.id, "leave"):
            return
        await db.log_member_event(chat_id, target_user.id, "leave")
        temp_settings = await db.get_chat_settings(chat_id)
        await process_welcome_leave(
            update, context, chat_id, cmu.chat.title or "Group", temp_settings, left_member=target_user
        )

async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # --- FIX 1: Check for Message OR Edited Message ---
    # This allows the bot to check text even if the user edits it later.
    current_msg = update.message or update.edited_message
    if not current_msg:
        return
    
    # --- Status Updates (Join/Left) - Only check these on NEW messages ---
    if update.message and (update.message.new_chat_members or update.message.left_chat_member):
        fresh_joined = []
        if update.message.new_chat_members:
            for member in update.message.new_chat_members:
                if _mark_member_event_seen(current_msg.chat_id, member.id, "join"):
                    fresh_joined.append(member)
                    await db.log_member_event(current_msg.chat_id, member.id, "join")
                    if member.is_bot and member.id != context.bot.id:
                        try:
                            await context.bot.ban_chat_member(current_msg.chat_id, member.id)
                        except TelegramError: pass
            if fresh_joined:
                await process_new_members(update, context, new_members=fresh_joined)
        fresh_left = None
        if update.message.left_chat_member:
            left_u = update.message.left_chat_member
            if _mark_member_event_seen(current_msg.chat_id, left_u.id, "leave"):
                fresh_left = left_u
                await db.log_member_event(current_msg.chat_id, left_u.id, "leave")
            
        if fresh_joined or fresh_left:
            temp_settings = await db.get_chat_settings(current_msg.chat_id)
            await process_welcome_leave(
                update, context, current_msg.chat_id, current_msg.chat.title or "Group", temp_settings,
                new_members=fresh_joined, left_member=fresh_left,
            )
        
        try: 
            await current_msg.delete()
        except TelegramError: pass
        return 
        
    # --- FIX 2: Use 'current_msg' instead of 'update.message' ---
    user = current_msg.from_user
    chat = update.effective_chat
    
    text = current_msg.text or current_msg.caption or ""
    entities = current_msg.entities or current_msg.caption_entities

    if not user or not chat: return
    
    settings = await db.get_chat_settings(chat.id)

    # === Activity & Reputation (Skip for Edits) ===
    # We only increment stats for NEW messages, not every time they edit a typo.
    if update.message and chat.type in [ChatType.GROUP, ChatType.SUPERGROUP]:
        await db.increment_total_messages(chat.id, user.id)
        await process_message_xp(update, context, chat.id, user.id, settings)
        await check_and_award_achievements(update, context, chat.id, user.id)
        
        # Check for Reply + Keyword
        if settings.get("reputation_enabled", True) and current_msg.reply_to_message:
            txt = (text).lower()
            if ("+rep" in txt or "thanks" in txt or "thx" in txt):
                ref = current_msg.reply_to_message.from_user
                if ref and ref.id != user.id and not ref.is_bot:
                    limit_err = await db.check_reputation_limits(user.id, ref.id)
                    if limit_err:
                        try:
                            await current_msg.reply_text(limit_err)
                        except TelegramError: pass
                        return 
                    
                    await db.add_reputation(user.id, ref.id, chat.id, 1)
                    await check_and_award_achievements(update, context, chat.id, ref.id)

    async def _maybe_auto_react():
        if update.message and settings.get("auto_reaction"):
            try:
                emoji = random.choice(REACTION_LIST)
                await current_msg.set_reaction([ReactionTypeEmoji(emoji=emoji)])
            except TelegramError as e:
                logger.debug("Auto reaction skipped: %s", e)

    if user.id in SYSTEM_BOT_IDS:
        await _maybe_auto_react()
        await _log_for_miniapp(current_msg, chat)
        return
        
    admin_ids = await get_admin_ids(chat, context)

    # Check for Admins
    if user.id in admin_ids:
        await _maybe_auto_react()
        await _log_for_miniapp(current_msg, chat)
        return # Admins are ignored for spam checks

    # --- Periodic Human Verification (Math Captcha) ---
    if settings.get("human_verify_enabled", False):
        is_trusted_user = await db.is_user_trusted(chat.id, user.id)
        if not is_trusted_user:
            interval_days = int(settings.get("human_verify_interval_days", 1) or 1)
            is_verified = await db.is_user_human_verified(chat.id, user.id, interval_days)
            if not is_verified:
                await _log_for_miniapp(current_msg, chat)
                try:
                    await current_msg.delete()
                except TelegramError as e:
                    logger.debug("Failed to delete unverified message: %s", e)

                key = (chat.id, user.id)
                now_ts = time.time()
                pending = _pending_human_verifications.get(key)
                if not pending or now_ts > pending.get("reprompt_after", pending.get("expires_at", 0)):
                    expr, ans, options = _build_math_challenge()
                    user_mention = f"<a href='tg://user?id={user.id}'>{html.escape(user.first_name)}</a>"
                    kb = [[
                        InlineKeyboardButton(str(opt), callback_data=f"hverify:{chat.id}:{user.id}:{opt}")
                        for opt in options
                    ]]
                    prompt_text = (
                        f"🛡 <b>Human Verification Required</b>\n"
                        f"{user_mention}, please solve this quick math check to send messages:\n\n"
                        f"❓ What is <b>{expr} = ?</b>"
                    )
                    prompt_markup = InlineKeyboardMarkup(kb)
                    is_ephemeral = False
                    try:
                        try:
                            prompt_msg = await context.bot.send_message(
                                chat_id=chat.id,
                                text=prompt_text,
                                reply_markup=prompt_markup,
                                parse_mode=ParseMode.HTML,
                                api_kwargs={"ephemeral_message_parameters": {"receiver_user_id": user.id}},
                            )
                            is_ephemeral = True
                        except TelegramError:
                            prompt_msg = await context.bot.send_message(
                                chat_id=chat.id,
                                text=prompt_text,
                                reply_markup=prompt_markup,
                                parse_mode=ParseMode.HTML,
                            )
                        _pending_human_verifications[key] = {
                            "answer": ans,
                            "msg_id": prompt_msg.message_id,
                            "expires_at": now_ts + 300,
                            "reprompt_after": now_ts + 30,
                            "is_ephemeral": is_ephemeral,
                        }
                    except TelegramError as e:
                        logger.warning("Failed to send human verification prompt: %s", e)
                return

    # --- Regular User Spam Checks ---
    async def handle_spam(reason_text: str, spam_action: str = "delete_warn"):
        if spam_action == "allow": return
        if spam_action == "monitor":
            await log_action(chat.id, None, user.id, "spam_monitor", reason=reason_text)
            return

        await _log_for_miniapp(current_msg, chat)
        await db.log_member_event(chat.id, user.id, "spam_block")

        if spam_action != "warn_only":
            try: await current_msg.delete() # Delete the actual message (new or edited)
            except TelegramError as e: logger.error(f"Failed to delete message: {e}")

        if spam_action == "delete_only":
            await log_action(chat.id, None, user.id, "auto_delete", reason=reason_text, metadata={"spam_action": spam_action})
            return

        warn_count, expiry_dt = await db.add_warning_async(chat.id, user.id)
        await db.log_member_event(chat.id, user.id, "warning")
        expiry_str = expiry_dt.strftime("%d/%m/%Y %H:%M")
        
        user_mention = f"<a href='tg://user?id={user.id}'>{html.escape(user.first_name)}</a>"
        user_display = f"{user_mention} [<code>{user.id}</code>]"
        keyboard = None
        caption = ""

        if spam_action == "delete_mute" or warn_count > 2:
            caption = (
                f"{user_display} triggered critical spam filters or exceeded warnings.\n"
                f"Action: Muted 🔇 until {expiry_str}.\n"
                f"Reason: {reason_text}"
            )
            keyboard = [[InlineKeyboardButton("✅ Unmute", callback_data=f"unmute:{chat.id}:{user.id}")]]
            
            until_date = datetime.now(timezone.utc) + timedelta(days=1)
            try:
                await context.bot.restrict_chat_member(
                    chat_id=chat.id, user_id=user.id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until_date
                )
            except TelegramError as e: logger.error(f"Failed to mute user {user.id}: {e}")
            action_taken = "mute"
        else:
            caption = (
                f"{user_display} {reason_text}.\n"
                f"Action: Warn ({warn_count}/3) ❕ until {expiry_str}."
            )
            keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_warn:{chat.id}:{user.id}")]]
            action_taken = "warn"
            
        reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None
        try:
            await deliver_warning_notice(
                context, chat, user.id, caption, reply_markup, warn_count, reason_text, settings
            )
            await log_action(chat.id, None, user.id, f"auto_{action_taken}", reason=reason_text, metadata={"warn_count": warn_count, "spam_action": spam_action})
            await db.add_warning_history_async(chat.id, user.id, warned_by=None, reason=reason_text, action_taken=action_taken)
        except TelegramError as e: logger.error(f"Failed to send warning message: {e}")

    if update.message: # Only log activity and check flood for new messages
        flood_interval = settings.get("flood_interval", FLOOD_INTERVAL)
        flood_threshold = settings.get("flood_threshold", FLOOD_MESSAGE_COUNT)
        await update_user_activity(chat.id, user.id, flood_interval=flood_interval)
        await db.log_member_event(chat.id, user.id, "message")
        if is_flood_spam(chat.id, user.id, flood_threshold=flood_threshold):
            if text or settings.get("media_flood_protection", True):
                reason_lbl = "flooding" if text else "flooding (media)"
                await handle_spam(reason_lbl, spam_action="delete_warn")
                return

    if not text:
        await _log_for_miniapp(current_msg, chat)
        return

    is_critical_first = await is_first_message_critical(chat.id, user.id, settings.get("strict_mode", False))
    is_trusted = await db.is_user_trusted(chat.id, user.id)
    req_channels = await db.get_required_channels(active_only=True)
    own_targets, own_channel_ids = get_own_tg_whitelist(
        chat=chat,
        bot_username=context.bot.username,
        required_channels=req_channels,
    )
    
    score, factors, action = await calculate_risk_score(
        message=current_msg,
        text=text,
        entities=entities,
        user_id=user.id,
        chat_id=chat.id,
        settings=settings,
        is_critical_first_message=is_critical_first,
        is_trusted=is_trusted,
        ml_model=ML_MODEL,
        tfidf_vectorizer=TFIDF_VECTORIZER,
        own_targets=own_targets,
        own_channel_ids=own_channel_ids,
    )
    
    if action in ["monitor", "warn_only", "delete_only", "delete_warn", "delete_mute"]:
        reason = ", ".join(factors)
        await handle_spam(f"Risk Score {score} ({reason})", spam_action=action)
        if action in ["warn_only", "delete_only", "delete_warn", "delete_mute"]:
            return

    # Per-group username requirement (uses DB setting instead of global constant)
    if settings.get("username_required", False) and not user.username:
        await handle_spam("no username", spam_action="delete_warn")
        return

    await _log_for_miniapp(current_msg, chat)

# ================= Flask Routes =================

@app.route("/", methods=["GET"])
def home():
    return "Bot is alive ✅"

@app.route("/ping", methods=["GET"])
def ping():
    return "OK"

@app.route(WEBHOOK_PATH, methods=["POST"])
def telegram_webhook(): 
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        logger.warning("Received update with invalid secret token.")
        return "Unauthorized", 403

    if request.json:
        if not getattr(application, 'running', True):
            logger.warning("Application not running, skipping update.")
            return "Application not running", 503
        try:
            update = Update.de_json(cast(dict, request.json), application.bot)
            if MAIN_LOOP and MAIN_LOOP.is_running():
                MAIN_LOOP.call_soon_threadsafe(application.update_queue.put_nowait, update)
            else:
                application.update_queue.put_nowait(update)
        except Exception as e:
            logger.error(f"Error handling incoming update payload: {e}", exc_info=True)
    return "OK"

# ================= Run Bot Server =================

async def setup_bot_application():
    global ML_MODEL, TFIDF_VECTORIZER, MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()
    
    await db.setup_database()
    await db.seed_required_channels(CHANNEL_DATA)

    try:
        TFIDF_VECTORIZER, ML_MODEL = await asyncio.to_thread(_load_ml_model_sync, 'models/vectorizer.joblib', 'models/model.joblib')
        logger.info("ML model loaded successfully.")
    except FileNotFoundError:
        logger.warning("ML model files not found. Bot will operate in rule-based mode only.")
        ML_MODEL = None
        TFIDF_VECTORIZER = None
    except Exception as e:
        logger.warning(f"Failed to load ML model files: {e}")
        ML_MODEL = None
        TFIDF_VECTORIZER = None
        
    # ===== COMMAND HANDLERS =====
    # Core
    
    application.add_handler(CommandHandler("replyuser", reply_user_command, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("files", files_command))
    application.add_handler(CommandHandler("channels", channels_command))
    application.add_handler(CommandHandler("addchannel", addchannel_command))
    application.add_handler(CommandHandler("delchannel", delchannel_command))
    application.add_handler(CommandHandler("testfile", testfile_command))
    application.add_handler(CommandHandler("setdefault", setdefault_command))
    application.add_handler(CommandHandler("delfile", delfile_command))
    application.add_handler(CommandHandler("cancel", cancel_command, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("report", report_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("getfile", getfile_command))
    application.add_handler(CommandHandler("ntf", ntf_command))
    application.add_handler(CommandHandler("id", id_command))
    application.add_handler(CommandHandler("info", info_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("inbox", inbox_command, filters=filters.ChatType.PRIVATE))
    
    # Admin Tools
    application.add_handler(CommandHandler("rscore", rscore_command))
    application.add_handler(CommandHandler("mcount", mcount_command))
    application.add_handler(CommandHandler("toprep", toprep_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("broadcast", broadcast_command))
    
    # LOAD SAVED SCHEDULES
    rows = await db.get_all_announcements()
    for row in rows:
        try:
            ann_id, c_id, txt, typ, val = row['id'], row['chat_id'], row['text'], row['type'], row['time_val']
            job_payload = {"id": ann_id, "type": typ, "text": txt}
            if typ == "daily":
                h, m = map(int, val.split(':'))
                application.job_queue.run_daily(
                    execute_announcement,
                    dt_time(hour=h, minute=m, tzinfo=BOT_TZ),
                    chat_id=c_id,
                    data=job_payload,
                    name=f"ann_{ann_id}",
                )
            elif typ == "every":
                unit = val[-1].lower()
                v = int(val[:-1])
                secs = v * 60 if unit == 'm' else v * 3600
                application.job_queue.run_repeating(execute_announcement, interval=secs, chat_id=c_id, data=job_payload, name=f"ann_{ann_id}")
            elif typ == "once":
                unit = val[-1].lower()
                v = int(val[:-1])
                secs = v * 60 if unit == 'm' else v * 3600
                application.job_queue.run_once(execute_announcement, when=secs, chat_id=c_id, data=job_payload, name=f"ann_{ann_id}")
        except Exception as e:
            logger.warning("Failed to recreate scheduled announcement %s: %s", row.get('id'), e)
    
    # Group Moderation
    application.add_handler(CommandHandler("mute", mute_user, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("unmute", unmute_user_command, filters=filters.ChatType.GROUPS)) 
    application.add_handler(CommandHandler("ban", ban_user, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("unban", unban_user_command, filters=filters.ChatType.GROUPS)) 
    application.add_handler(CommandHandler("warn", warn_user_command))
    application.add_handler(CommandHandler("warnings", warnings_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("analytics", analytics_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("audit", audit_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("achievements", achievements_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("top", top_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("trust", trust_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("untrust", untrust_command, filters=filters.ChatType.GROUPS))
    
    # RSS Feeds
    application.add_handler(CommandHandler("addfeed", add_feed_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("removefeed", remove_feed_command, filters=filters.ChatType.GROUPS))
    
    # Config Commands
    application.add_handler(CommandHandler("set_strict_mode", set_strict_mode, filters=filters.ChatType.GROUPS)) 
    application.add_handler(CommandHandler("set_ml_check", set_ml_check, filters=filters.ChatType.GROUPS)) 
    application.add_handler(CommandHandler("set_reaction_mode", set_reaction_mode, filters=filters.ChatType.GROUPS)) 
    application.add_handler(CommandHandler("check_permissions", check_permissions, filters=filters.ChatType.GROUPS))
    
    # Link Commands (work in private and groups)
    application.add_handler(CommandHandler("unreact", unreact_command))
    application.add_handler(CommandHandler("replyto", reply_to_command))
    application.add_handler(CommandHandler("upload", upload_command))
    application.add_handler(CommandHandler("react", react_command))
    application.add_handler(CommandHandler("edit", edit_message_command))
    application.add_handler(CommandHandler("del", delete_message_command))
    application.add_handler(CommandHandler("pin", pin_message_command))
    
    # Admin Dashboard & AI Assistant
    application.add_handler(CommandHandler("panel", panel_command))
    application.add_handler(CommandHandler("ask", ask_command, filters=filters.ChatType.GROUPS))
    application.add_handler(CommandHandler("dlstats", dlstats_command))

    # ===== CALLBACK QUERY HANDLERS =====
    application.add_handler(CallbackQueryHandler(file_manager_callback, pattern=r"^fm:"))
    application.add_handler(CallbackQueryHandler(dashboard_callback, pattern="^(dash_|noop).*$"))
    application.add_handler(CallbackQueryHandler(top_callback, pattern=r"^top:"))
    application.add_handler(CallbackQueryHandler(verify_callback, pattern=r"^verify_"))
    application.add_handler(CallbackQueryHandler(handle_human_verify_callback, pattern=r"^hverify:"))
    application.add_handler(CallbackQueryHandler(button, pattern="^(ntf_sel_.*|cancel_warn:.*|unmute:.*|unban:.*|rep_.*|mod_hist:.*)$")) 
    
    # ===== MESSAGE HANDLERS =====
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & (filters.Document.ALL | filters.PHOTO | filters.VIDEO | filters.AUDIO),
        handle_private_file_upload,
    ))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT, handle_private_reaction))
    application.add_handler(ChatMemberHandler(chat_member_update_handler, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.ALL & ~filters.COMMAND), 
        message_handler
    ))
    
    # ===== SCHEDULED JOBS =====
    application.job_queue.run_repeating(periodic_cleanup_job, interval=3600, first=5)
    application.job_queue.run_repeating(check_rss_feeds, interval=900, first=10)  # Every 15 minutes
    logger.info("Scheduled periodic warning cleanup job and RSS job.")

    register_miniapp_routes(app, application, asyncio.get_running_loop())
    
    await application.initialize()
    await application.start()

async def setup_webhook():
    if not WEBHOOK_URL:
        logger.error("FATAL: WEBHOOK_URL environment variable is not set.")
        return False 
    full_url = f"{WEBHOOK_URL}{WEBHOOK_PATH}"
    logger.info(f"Setting webhook to {full_url} on port {PORT} with secret token.")
    try:
        await application.bot.set_webhook(
            url=full_url, 
            allowed_updates=Update.ALL_TYPES,
            secret_token=WEBHOOK_SECRET
        )
        logger.info("Webhook set successfully.")
        return True
    except TelegramError as e:
        logger.error(f"Failed to set webhook: {e}")
        return False

async def serve_app():
    config = Config()
    config.bind = [f"0.0.0.0:{PORT}"]
    asgi_app = WsgiToAsgi(app)
    await serve(asgi_app, config)
    
async def run_bot_server():
    """Main function to setup bot and start the web server."""
    await setup_bot_application()
    
    # 1. Define the server config
    config = Config()
    config.bind = [f"0.0.0.0:{PORT}"]
    asgi_app = WsgiToAsgi(app)

    # 2. Define a background task to set the webhook LATER
    async def set_webhook_delayed():
        await asyncio.sleep(3) # Wait 3 seconds for Hypercorn to start
        if WEBHOOK_URL:
            await setup_webhook()
            await setup_admin_menu_buttons(application.bot)
            
    # 3. Start the background task
    asyncio.create_task(set_webhook_delayed())

    try:
        # 4. Start the server (This blocks until the bot stops)
        await serve(asgi_app, config)
    finally:
        logger.info("Shutting down application...")
        await application.stop()
        logger.info("Closing database connection...")
        await db.close_db()
        logger.info("Application stopped. Bot server shut down gracefully.")

def main():
    if not TOKEN:
        return
    if not WEBHOOK_URL:
        logger.critical("WEBHOOK_URL is missing. Bot will not receive updates.")
        
    if WEBHOOK_SECRET == "a_very_strong_random_string_12345_replace_me":
        logger.warning("Using default WEBHOOK_SECRET. Please set a strong, random string in your environment variables.")

    try:
        if os.name == 'nt':
             asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(run_bot_server())
    except KeyboardInterrupt:
        logger.info("Bot shut down gracefully via interrupt.")
    except Exception as e:
        logger.error(f"Fatal error in main loop: {e}", exc_info=True)

if __name__ == '__main__':
    main()
