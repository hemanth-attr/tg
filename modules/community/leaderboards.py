import logging
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.constants import ParseMode, ChatType
import database as db

logger = logging.getLogger(__name__)

async def generate_leaderboard_text(chat_id: int, context: ContextTypes.DEFAULT_TYPE, category: str, offset: int = 0) -> str:
    limit = 10
    lines = []
    
    if category == "rep":
        title = "🏆 **Top Reputation**"
        results = await db.get_top_reputation(limit=limit, offset=offset)
        for i, row in enumerate(results):
            user_id = row['user_id']
            points = row['points']
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
                name = member.user.first_name
            except Exception:
                name = "Unknown"
            lines.append(f"{offset + i + 1}. {name} — {points} Rep")
            
    elif category == "xp":
        title = "🌟 **Top XP / Levels**"
        results = await db.get_top_xp(chat_id, limit=limit, offset=offset)
        for i, row in enumerate(results):
            user_id = row['user_id']
            xp = row['xp']
            level = row['level']
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
                name = member.user.first_name
            except Exception:
                name = "Unknown"
            lines.append(f"{offset + i + 1}. {name} — Lvl {level} ({xp} XP)")
            
    elif category == "msg":
        title = "💬 **Top Messages**"
        results = await db.get_top_messages(chat_id, limit=limit, offset=offset)
        for i, row in enumerate(results):
            user_id = row['user_id']
            msgs = row['total_messages']
            try:
                member = await context.bot.get_chat_member(chat_id, user_id)
                name = member.user.first_name
            except Exception:
                name = "Unknown"
            lines.append(f"{offset + i + 1}. {name} — {msgs} msgs")
            
    if not lines:
        lines.append("No data available yet.")
        
    return f"{title}\n\n" + "\n".join(lines)

def get_leaderboard_keyboard(chat_id: int, category: str, offset: int) -> InlineKeyboardMarkup:
    cat_row = [
        InlineKeyboardButton("🌟 XP" if category != "xp" else "✅ XP", callback_data=f"top:xp:{offset}:{chat_id}"),
        InlineKeyboardButton("🏆 Rep" if category != "rep" else "✅ Rep", callback_data=f"top:rep:{offset}:{chat_id}"),
        InlineKeyboardButton("💬 Msgs" if category != "msg" else "✅ Msgs", callback_data=f"top:msg:{offset}:{chat_id}")
    ]
    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"top:{category}:{offset-10}:{chat_id}"))
    nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"top:{category}:{offset+10}:{chat_id}"))
    
    return InlineKeyboardMarkup([cat_row, nav_row])

async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
        
    category = "xp" # default
    offset = 0
    text = await generate_leaderboard_text(chat.id, context, category, offset)
    keyboard = get_leaderboard_keyboard(chat.id, category, offset)
    
    await update.message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)

async def top_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    parts = query.data.split(':')
    if len(parts) < 4: return
    
    category = parts[1]
    offset = int(parts[2])
    chat_id = int(parts[3])
    
    text = await generate_leaderboard_text(chat_id, context, category, offset)
    keyboard = get_leaderboard_keyboard(chat_id, category, offset)
    
    try:
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    except Exception:
        pass
