import asyncio
import html
import logging
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.constants import ParseMode, ChatType
import database as db

logger = logging.getLogger(__name__)

async def _fetch_member_name(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> str:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return html.escape(member.user.first_name)
    except Exception:
        return "Unknown"

async def generate_leaderboard_text(chat_id: int, context: ContextTypes.DEFAULT_TYPE, category: str, offset: int = 0) -> tuple[str, bool]:
    limit = 10
    lines = []
    
    if category == "rep":
        title = "🏆 <b>Top Reputation</b>"
        results = await db.get_top_reputation(chat_id=chat_id, limit=limit + 1, offset=offset)
        has_next = len(results) > limit
        results = results[:limit]
        names = await asyncio.gather(*[_fetch_member_name(context, chat_id, r['user_id']) for r in results])
        for i, (row, name) in enumerate(zip(results, names)):
            lines.append(f"{offset + i + 1}. {name} — {row['points']} Rep")
            
    elif category == "xp":
        title = "🌟 <b>Top XP / Levels</b>"
        results = await db.get_top_xp(chat_id, limit=limit + 1, offset=offset)
        has_next = len(results) > limit
        results = results[:limit]
        names = await asyncio.gather(*[_fetch_member_name(context, chat_id, r['user_id']) for r in results])
        for i, (row, name) in enumerate(zip(results, names)):
            lines.append(f"{offset + i + 1}. {name} — Lvl {row['level']} ({row['xp']} XP)")
            
    else:
        title = "💬 <b>Top Messages</b>"
        results = await db.get_top_messages(chat_id, limit=limit + 1, offset=offset)
        has_next = len(results) > limit
        results = results[:limit]
        names = await asyncio.gather(*[_fetch_member_name(context, chat_id, r['user_id']) for r in results])
        for i, (row, name) in enumerate(zip(results, names)):
            lines.append(f"{offset + i + 1}. {name} — {row['total_messages']} msgs")
            
    if not lines:
        lines.append("No data available yet.")
        
    return f"{title}\n\n" + "\n".join(lines), has_next

def get_leaderboard_keyboard(chat_id: int, category: str, offset: int, has_next: bool = False) -> InlineKeyboardMarkup:
    cat_row = [
        InlineKeyboardButton("🌟 XP" if category != "xp" else "✅ XP", callback_data=f"top:xp:{offset}:{chat_id}"),
        InlineKeyboardButton("🏆 Rep" if category != "rep" else "✅ Rep", callback_data=f"top:rep:{offset}:{chat_id}"),
        InlineKeyboardButton("💬 Msgs" if category != "msg" else "✅ Msgs", callback_data=f"top:msg:{offset}:{chat_id}")
    ]
    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"top:{category}:{max(0, offset-10)}:{chat_id}"))
    if has_next:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"top:{category}:{offset+10}:{chat_id}"))
    
    rows = [cat_row]
    if nav_row:
        rows.append(nav_row)
    return InlineKeyboardMarkup(rows)

async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await update.message.reply_text("This command must be used in a group.")
        return
        
    category = "xp" # default
    offset = 0
    text, has_next = await generate_leaderboard_text(chat.id, context, category, offset)
    keyboard = get_leaderboard_keyboard(chat.id, category, offset, has_next)
    
    await update.message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)

async def top_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    parts = query.data.split(':')
    if len(parts) < 4: return
    
    category = parts[1]
    offset = int(parts[2])
    chat_id = int(parts[3])
    
    text, has_next = await generate_leaderboard_text(chat_id, context, category, offset)
    keyboard = get_leaderboard_keyboard(chat_id, category, offset, has_next)
    
    try:
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except Exception:
        pass
