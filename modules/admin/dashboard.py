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

async def _simulate_click(query, data_str):
    """Helper to re-render menus cleanly."""
    query.data = data_str
    # We call our own handler function again with the modified query
    # A bit hacky but works without redefining 'update'
    class FakeUpdate:
        def __init__(self, q, u):
            self.callback_query = q
            self.effective_user = u
    
    # We'll just call the logic block directly by extracting it
    pass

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
    
    async def render_mod():
        s_strict = "✅ ON" if settings.get("strict_mode") else "❌ OFF"
        s_ml = "✅ ON" if settings.get("ml_mode") else "❌ OFF"
        s_raid = "✅ ON" if settings.get("raid_protection") else "❌ OFF"
        s_link = settings.get("link_mode", "normal").upper()
        
        keyboard = [
            [InlineKeyboardButton(f"Strict Mode: {s_strict}", callback_data=f"dash_tog_strict:{chat_id}")],
            [InlineKeyboardButton(f"ML Check: {s_ml}", callback_data=f"dash_tog_ml:{chat_id}")],
            [InlineKeyboardButton(f"Raid Protect: {s_raid}", callback_data=f"dash_tog_raid:{chat_id}")],
            [InlineKeyboardButton(f"Link Mode: {s_link}", callback_data=f"dash_cyc_link:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(
            "🛡️ **Moderation Settings**\nConfigure anti-spam and protection:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN
        )

    async def render_com():
        s_welcome = "✅ ON" if settings.get("welcome_enabled") else "❌ OFF"
        s_xp = "✅ ON" if settings.get("xp_enabled") else "❌ OFF"
        s_rep = "✅ ON" if settings.get("reputation_enabled") else "❌ OFF"
        
        keyboard = [
            [InlineKeyboardButton(f"Welcome Msg: {s_welcome}", callback_data=f"dash_tog_welc:{chat_id}")],
            [InlineKeyboardButton(f"XP System: {s_xp}", callback_data=f"dash_tog_xp:{chat_id}")],
            [InlineKeyboardButton(f"Reputation: {s_rep}", callback_data=f"dash_tog_rep:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(
            "👥 **Community Settings**\nConfigure engagement features:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN
        )

    async def render_con():
        s_auto = "✅ ON" if settings.get("auto_reaction") else "❌ OFF"
        keyboard = [
            [InlineKeyboardButton(f"Auto-React: {s_auto}", callback_data=f"dash_tog_react:{chat_id}")],
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(
            "📦 **Content Settings**\nConfigure content delivery:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN
        )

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
        keyboard = [
            [InlineKeyboardButton("⬅️ Back", callback_data=f"dash_main:{chat_id}")]
        ]
        await query.edit_message_text(
            "⚙️ **Advanced Settings**\n(Coming soon)",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.MARKDOWN
        )
        return
        
    # Handling Toggles
    elif action.startswith("dash_tog_"):
        prop = action.split("_")[2]
        setting_map = {
            "strict": "strict_mode",
            "ml": "ml_mode",
            "raid": "raid_protection",
            "welc": "welcome_enabled",
            "xp": "xp_enabled",
            "rep": "reputation_enabled",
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
            
            if prop in ["strict", "ml", "raid"]:
                await render_mod()
            elif prop in ["welc", "xp", "rep"]:
                await render_com()
            elif prop in ["react"]:
                await render_con()
        return
        
    # Handling Cycle (Link mode)
    elif action == "dash_cyc_link":
        current = settings.get("link_mode", "normal")
        modes = ["off", "normal", "strict"]
        next_mode = modes[(modes.index(current) + 1) % len(modes)]
        
        await db.set_chat_setting(chat_id, "link_mode", next_mode)
        await log_action(chat_id, user.id, None, "config_change", metadata={"setting": "link_mode", "value": next_mode})
        
        settings["link_mode"] = next_mode
        await render_mod()
        return
