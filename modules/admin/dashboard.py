import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ChatMember
from telegram.ext import ContextTypes
from telegram.constants import ParseMode

import database as db
from modules.admin.audit import log_action

logger = logging.getLogger(__name__)

async def check_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int) -> bool:
    # Need to check config for SYSTEM_BOT_IDS, but avoid circular imports if possible
    # We can fetch directly from context.bot if needed, or import from config
    from config import SYSTEM_BOT_IDS
    if user_id in SYSTEM_BOT_IDS:
        return True
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        if member.status in [ChatMember.ADMINISTRATOR, ChatMember.OWNER]:
            return True
    except Exception as e:
        logger.warning(f"Error checking admin status: {e}")
    return False

def get_main_menu_keyboard(chat_id: int):
    keyboard = [
        [InlineKeyboardButton("🛡️ Moderation", callback_data=f"dash_mod:{chat_id}"),
         InlineKeyboardButton("👥 Community", callback_data=f"dash_com:{chat_id}")],
        [InlineKeyboardButton("📦 Content", callback_data=f"dash_con:{chat_id}"),
         InlineKeyboardButton("⚙️ Settings", callback_data=f"dash_set:{chat_id}")],
        [InlineKeyboardButton("❌ Close", callback_data="dash_close")]
    ]
    return InlineKeyboardMarkup(keyboard)

async def panel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Shows the admin dashboard for the current group.
    """
    chat = update.effective_chat
    user = update.effective_user
    
    if chat.type == "private":
        await update.message.reply_text("This command must be used in a group.")
        return
        
    is_adm = await check_admin(update, context, user.id, chat.id)
    if not is_adm:
        await update.message.reply_text("⛔ You must be an Admin to use this.")
        return
        
    await update.message.reply_text(
        "🎛 **Admin Dashboard**\nSelect a category to configure:",
        reply_markup=get_main_menu_keyboard(chat.id),
        parse_mode=ParseMode.MARKDOWN
    )

async def dashboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    user = query.from_user
    
    if data == "dash_close":
        await query.message.delete()
        return
        
    parts = data.split(":")
    action = parts[0]
    chat_id = int(parts[1]) if len(parts) > 1 else None
    
    if not chat_id:
        await query.answer("Error: Missing chat ID", show_alert=True)
        return
        
    is_adm = await check_admin(update, context, user.id, chat_id)
    if not is_adm:
        await query.answer("You are not an admin of this chat.", show_alert=True)
        return
        
    settings = await db.get_chat_settings(chat_id)
    
    # ===== HELPER: Status Emojis =====
    def _on_off(key, default=False):
        val = settings.get(key, default)
        return "✅ ON" if val else "❌ OFF"
    
    # ===== RENDER: Moderation Panel =====
    async def render_mod():
        s_strict = _on_off("strict_mode")
        s_ml = _on_off("ml_mode")
        s_raid = _on_off("raid_protection")
        s_media = _on_off("media_flood_protection", True)
        s_uname = _on_off("username_required")
        s_hverify = _on_off("human_verify_enabled")
        hver_days = int(settings.get("human_verify_interval_days", 1) or 1)
        s_link = settings.get("link_mode", "normal").upper()
        _spam_labels = {
            "warn": "WARN",
            "delete_warn": "WARN + DELETE",
            "mute": "MUTE",
            "ban": "BAN",
            "delete": "DELETE",
        }
        raw_spam = settings.get("spam_action", "warn")
        s_spam = _spam_labels.get(raw_spam, raw_spam.upper())
        
        text = (
            "🛡️ **Moderation Settings**\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🔒 Strict Mode: {s_strict}\n"
            f"🤖 ML Detection: {s_ml}\n"
            f"🚨 Raid Protection: {s_raid}\n"
            f"📸 Media Flood: {s_media}\n"
            f"👤 Username Required: {s_uname}\n"
            f"🧮 Human Verify: {s_hverify} (every {hver_days}d)\n"
            f"🔗 Link Mode: {s_link}\n"
            f"⚡ Spam Action: {s_spam}\n"
        )
        
        keyboard = [
            [InlineKeyboardButton(f"🔒 Strict: {s_strict}", callback_data=f"dash_tog_strict:{chat_id}"),
             InlineKeyboardButton(f"🤖 ML: {s_ml}", callback_data=f"dash_tog_ml:{chat_id}")],
            [InlineKeyboardButton(f"🚨 Raid: {s_raid}", callback_data=f"dash_tog_raid:{chat_id}"),
             InlineKeyboardButton(f"📸 Media: {s_media}", callback_data=f"dash_tog_media:{chat_id}")],
            [InlineKeyboardButton(f"👤 Username: {s_uname}", callback_data=f"dash_tog_uname:{chat_id}"),
             InlineKeyboardButton(f"🔗 Link: {s_link}", callback_data=f"dash_cyc_link:{chat_id}")],
            [InlineKeyboardButton(f"🧮 Verify: {s_hverify}", callback_data=f"dash_tog_hverify:{chat_id}"),
             InlineKeyboardButton(f"📅 Re-verify: {hver_days}d", callback_data=f"dash_cyc_hverint:{chat_id}")],
            [InlineKeyboardButton(f"⚡ Spam: {s_spam}", callback_data=f"dash_cyc_spam:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

    # ===== RENDER: Community Panel =====
    async def render_com():
        s_welcome = _on_off("welcome_enabled")
        s_leave = _on_off("leave_enabled")
        s_xp = _on_off("xp_enabled")
        s_rep = _on_off("reputation_enabled")
        s_xp_notif = _on_off("xp_notifications")
        w_del = settings.get("welcome_auto_delete", 0)
        l_del = settings.get("leave_auto_delete", 0)
        
        w_del_text = f"{w_del}s" if w_del > 0 else "OFF"
        l_del_text = f"{l_del}s" if l_del > 0 else "OFF"
        
        text = (
            "👥 **Community Settings**\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👋 Welcome Msg: {s_welcome}\n"
            f"🕐 Welcome Delete: {w_del_text}\n"
            f"🚪 Leave Msg: {s_leave}\n"
            f"🕐 Leave Delete: {l_del_text}\n"
            f"🌟 XP System: {s_xp}\n"
            f"📢 XP Notifications: {s_xp_notif}\n"
            f"⭐ Reputation: {s_rep}\n"
        )
        
        keyboard = [
            [InlineKeyboardButton(f"👋 Welcome: {s_welcome}", callback_data=f"dash_tog_welc:{chat_id}"),
             InlineKeyboardButton(f"🚪 Leave: {s_leave}", callback_data=f"dash_tog_leave:{chat_id}")],
            [InlineKeyboardButton(f"🌟 XP: {s_xp}", callback_data=f"dash_tog_xp:{chat_id}"),
             InlineKeyboardButton(f"⭐ Rep: {s_rep}", callback_data=f"dash_tog_rep:{chat_id}")],
            [InlineKeyboardButton(f"📢 XP Notif: {s_xp_notif}", callback_data=f"dash_tog_xpnotif:{chat_id}")],
            [InlineKeyboardButton(f"🕐 Welc Del: {w_del_text}", callback_data=f"dash_cyc_wdel:{chat_id}"),
             InlineKeyboardButton(f"🕐 Leave Del: {l_del_text}", callback_data=f"dash_cyc_ldel:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

    # ===== RENDER: Content Panel =====
    async def render_con():
        s_auto = _on_off("auto_reaction")
        keyboard = [
            [InlineKeyboardButton(f"🔄 Auto-React: {s_auto}", callback_data=f"dash_tog_react:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        text = (
            "📦 **Content Settings**\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🔄 Auto-React: {s_auto}\n"
        )
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

    # ===== RENDER: Advanced Settings Panel =====
    async def render_set():
        flood_t = settings.get("flood_threshold", 3)
        flood_i = settings.get("flood_interval", 5)
        raid_t = settings.get("raid_threshold", 10)
        raid_w = settings.get("raid_window", 60)
        xp_per = settings.get("xp_per_message", 1)
        xp_cd = settings.get("xp_cooldown", 60)
        
        text = (
            "⚙️ **Advanced Settings**\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"💬 Flood: {flood_t} msgs / {flood_i}s\n"
            f"🚨 Raid: {raid_t} joins / {raid_w}s\n"
            f"🌟 XP: {xp_per}/msg, {xp_cd}s cooldown\n"
            "\n_Tap to adjust values:_"
        )
        
        keyboard = [
            [InlineKeyboardButton(f"💬 Flood Msgs: {flood_t}", callback_data=f"dash_num_flood_threshold:{chat_id}"),
             InlineKeyboardButton(f"⏱ Flood Int: {flood_i}s", callback_data=f"dash_num_flood_interval:{chat_id}")],
            [InlineKeyboardButton(f"🚨 Raid Joins: {raid_t}", callback_data=f"dash_num_raid_threshold:{chat_id}"),
             InlineKeyboardButton(f"⏱ Raid Win: {raid_w}s", callback_data=f"dash_num_raid_window:{chat_id}")],
            [InlineKeyboardButton(f"🌟 XP/Msg: {xp_per}", callback_data=f"dash_num_xp_per_message:{chat_id}"),
             InlineKeyboardButton(f"⏱ XP CD: {xp_cd}s", callback_data=f"dash_num_xp_cooldown:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

    # ===== RENDER: Numeric Adjustment Panel =====
    async def render_num(setting_key: str, label: str):
        current = settings.get(setting_key, 0)
        
        # Define step sizes and limits per setting
        config_map = {
            "flood_threshold": {"step": 1, "min": 2, "max": 20, "unit": "msgs"},
            "flood_interval": {"step": 5, "min": 3, "max": 60, "unit": "s"},
            "raid_threshold": {"step": 5, "min": 5, "max": 50, "unit": "joins"},
            "raid_window": {"step": 15, "min": 15, "max": 300, "unit": "s"},
            "xp_per_message": {"step": 1, "min": 1, "max": 10, "unit": "XP"},
            "xp_cooldown": {"step": 15, "min": 0, "max": 300, "unit": "s"},
        }
        cfg = config_map.get(setting_key, {"step": 1, "min": 0, "max": 100, "unit": ""})
        
        text = (
            f"🔧 **Adjust: {label}**\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"Current: **{current} {cfg['unit']}**\n"
            f"Range: {cfg['min']} – {cfg['max']}\n"
        )
        
        keyboard = [
            [
                InlineKeyboardButton(f"➖ {cfg['step']}", callback_data=f"dash_dec_{setting_key}:{chat_id}"),
                InlineKeyboardButton(f"{current} {cfg['unit']}", callback_data="noop"),
                InlineKeyboardButton(f"➕ {cfg['step']}", callback_data=f"dash_inc_{setting_key}:{chat_id}"),
            ],
            [InlineKeyboardButton("⬅️ Back to Settings", callback_data=f"dash_set:{chat_id}")]
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

    # ===== ROUTING =====
    
    if action == "dash_main":
        await query.edit_message_text(
            "🎛 **Admin Dashboard**\nSelect a category to configure:",
            reply_markup=get_main_menu_keyboard(chat_id),
            parse_mode=ParseMode.MARKDOWN
        )
        return
        
    elif action == "dash_mod":
        await render_mod()
        return
        
    elif action == "dash_com":
        await render_com()
        return
        
    elif action == "dash_con":
        await render_con()
        return
        
    elif action == "dash_set":
        await render_set()
        return
    
    elif action == "noop":
        await query.answer()
        return

    # ===== TOGGLE HANDLERS =====
    elif action.startswith("dash_tog_"):
        prop = action.replace("dash_tog_", "")
        setting_map = {
            "strict": "strict_mode",
            "ml": "ml_mode",
            "raid": "raid_protection",
            "media": "media_flood_protection",
            "uname": "username_required",
            "hverify": "human_verify_enabled",
            "welc": "welcome_enabled",
            "leave": "leave_enabled",
            "xp": "xp_enabled",
            "rep": "reputation_enabled",
            "xpnotif": "xp_notifications",
            "react": "auto_reaction"
        }
        
        db_key = setting_map.get(prop)
        if db_key:
            current_val = settings.get(db_key, False)
            new_val = not current_val
            await db.set_chat_setting(chat_id, db_key, new_val)
            await log_action(chat_id, user.id, None, "config_change", metadata={"setting": db_key, "value": new_val})
            
            # Re-fetch settings
            settings[db_key] = new_val
            status = "✅ ON" if new_val else "❌ OFF"
            await query.answer(f"{db_key}: {status}")
            
            # Re-render the correct panel
            if prop in ["strict", "ml", "raid", "media", "uname", "hverify"]:
                await render_mod()
            elif prop in ["welc", "leave", "xp", "rep", "xpnotif"]:
                await render_com()
            elif prop in ["react"]:
                await render_con()
        return
        
    # ===== CYCLE HANDLERS =====
    elif action == "dash_cyc_hverint":
        current = int(settings.get("human_verify_interval_days", 1) or 1)
        options = [1, 3, 7, 14, 30]
        next_val = options[(options.index(current) + 1) % len(options)] if current in options else 1
        await db.set_chat_setting(chat_id, "human_verify_interval_days", next_val)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": "human_verify_interval_days", "value": next_val})
        await query.answer(f"Re-verify interval → {next_val} day(s)")
        settings["human_verify_interval_days"] = next_val
        await render_mod()
        return

    elif action == "dash_cyc_link":
        current = settings.get("link_mode", "normal")
        modes = ["off", "normal", "strict"]
        next_mode = modes[(modes.index(current) + 1) % len(modes)]
        
        await db.set_chat_setting(chat_id, "link_mode", next_mode)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": "link_mode", "value": next_mode})
        await query.answer(f"Link mode → {next_mode.upper()}")
        
        settings["link_mode"] = next_mode
        await render_mod()
        return

    elif action == "dash_cyc_spam":
        current = settings.get("spam_action", "warn")
        modes = ["warn", "delete_warn", "mute", "ban", "delete"]
        _spam_labels = {
            "warn": "WARN",
            "delete_warn": "WARN + DELETE",
            "mute": "MUTE",
            "ban": "BAN",
            "delete": "DELETE",
        }
        next_mode = modes[(modes.index(current) + 1) % len(modes)] if current in modes else "warn"
        
        await db.set_chat_setting(chat_id, "spam_action", next_mode)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": "spam_action", "value": next_mode})
        await query.answer(f"Spam action → {_spam_labels.get(next_mode, next_mode.upper())}")
        
        settings["spam_action"] = next_mode
        await render_mod()
        return
    
    elif action == "dash_cyc_wdel":
        current = settings.get("welcome_auto_delete", 0)
        options = [0, 30, 60, 300]  # off, 30s, 1min, 5min
        next_val = options[(options.index(current) + 1) % len(options)] if current in options else 0
        
        await db.set_chat_setting(chat_id, "welcome_auto_delete", next_val)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": "welcome_auto_delete", "value": next_val})
        label = f"{next_val}s" if next_val > 0 else "OFF"
        await query.answer(f"Welcome auto-delete → {label}")
        
        settings["welcome_auto_delete"] = next_val
        await render_com()
        return
    
    elif action == "dash_cyc_ldel":
        current = settings.get("leave_auto_delete", 0)
        options = [0, 30, 60, 300]
        next_val = options[(options.index(current) + 1) % len(options)] if current in options else 0
        
        await db.set_chat_setting(chat_id, "leave_auto_delete", next_val)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": "leave_auto_delete", "value": next_val})
        label = f"{next_val}s" if next_val > 0 else "OFF"
        await query.answer(f"Leave auto-delete → {label}")
        
        settings["leave_auto_delete"] = next_val
        await render_com()
        return

    # ===== NUMERIC CONFIG ENTRY =====
    elif action.startswith("dash_num_"):
        setting_key = action.replace("dash_num_", "")
        labels = {
            "flood_threshold": "💬 Flood Message Limit",
            "flood_interval": "⏱ Flood Interval",
            "raid_threshold": "🚨 Raid Join Limit",
            "raid_window": "⏱ Raid Window",
            "xp_per_message": "🌟 XP per Message",
            "xp_cooldown": "⏱ XP Cooldown",
        }
        await render_num(setting_key, labels.get(setting_key, setting_key))
        return
    
    # ===== INCREMENT / DECREMENT =====
    elif action.startswith("dash_inc_") or action.startswith("dash_dec_"):
        is_inc = action.startswith("dash_inc_")
        setting_key = action.replace("dash_inc_", "").replace("dash_dec_", "")
        
        config_map = {
            "flood_threshold": {"step": 1, "min": 2, "max": 20},
            "flood_interval": {"step": 5, "min": 3, "max": 60},
            "raid_threshold": {"step": 5, "min": 5, "max": 50},
            "raid_window": {"step": 15, "min": 15, "max": 300},
            "xp_per_message": {"step": 1, "min": 1, "max": 10},
            "xp_cooldown": {"step": 15, "min": 0, "max": 300},
        }
        cfg = config_map.get(setting_key)
        if not cfg:
            await query.answer("Unknown setting", show_alert=True)
            return
            
        current = settings.get(setting_key, 0)
        if is_inc:
            new_val = min(current + cfg["step"], cfg["max"])
        else:
            new_val = max(current - cfg["step"], cfg["min"])
        
        if new_val == current:
            await query.answer(f"Already at {'max' if is_inc else 'min'} ({current})")
            return
            
        await db.set_chat_setting(chat_id, setting_key, new_val)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": setting_key, "value": new_val})
        settings[setting_key] = new_val
        await query.answer(f"{setting_key}: {current} → {new_val}")
        
        # Re-render the numeric panel
        labels = {
            "flood_threshold": "💬 Flood Message Limit",
            "flood_interval": "⏱ Flood Interval",
            "raid_threshold": "🚨 Raid Join Limit",
            "raid_window": "⏱ Raid Window",
            "xp_per_message": "🌟 XP per Message",
            "xp_cooldown": "⏱ XP Cooldown",
        }
        await render_num(setting_key, labels.get(setting_key, setting_key))
        return
