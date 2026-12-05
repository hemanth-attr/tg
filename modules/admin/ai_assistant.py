import html
import logging
from datetime import datetime, timezone
from telegram import Update
from telegram.ext import ContextTypes
from telegram.constants import ParseMode
import database as db

logger = logging.getLogger(__name__)

def _calculate_trust_score(data: dict) -> int:
    """Calculates a 0-100 trust score based on user behavior data."""
    score = 50  # Start neutral
    
    # Positive signals
    total_msgs = data.get('total_messages', 0)
    if total_msgs >= 1000: score += 20
    elif total_msgs >= 100: score += 15
    elif total_msgs >= 10: score += 5
    
    rep = data.get('rep_points', 0)
    if rep >= 50: score += 15
    elif rep >= 10: score += 10
    elif rep >= 1: score += 5
    
    level = data.get('level', 1)
    if level >= 10: score += 10
    elif level >= 5: score += 5
    
    if data.get('is_trusted'): score += 10
    
    # Account age
    first_seen = data.get('first_seen')
    if first_seen:
        now = datetime.now(first_seen.tzinfo) if first_seen.tzinfo else datetime.now(timezone.utc)
        days = (now - first_seen).days
        if days >= 30: score += 10
        elif days >= 7: score += 5
        elif days < 1: score -= 10
    else:
        score -= 15  # Never seen before
    
    # Negative signals
    active_warns = data.get('warn_count', 0)
    score -= active_warns * 15
    
    total_warns = data.get('total_warnings_ever', 0)
    if total_warns >= 5: score -= 20
    elif total_warns >= 3: score -= 10
    elif total_warns >= 1: score -= 5
    
    # Clamp
    return max(0, min(100, score))

def _trust_bar(score: int) -> str:
    """Creates a visual trust bar."""
    if score >= 80: emoji = "🟢"
    elif score >= 60: emoji = "🟡"
    elif score >= 40: emoji = "🟠"
    else: emoji = "🔴"
    
    filled = score // 10
    empty = 10 - filled
    bar = "█" * filled + "░" * empty
    return f"{emoji} {bar} {score}%"

def _get_recommendation(score: int, data: dict) -> str:
    """Generates an action recommendation."""
    active_warns = data.get('warn_count', 0)
    
    if score >= 80:
        return "✅ <b>Safe</b> — Low risk user, no action needed."
    elif score >= 60:
        return "👀 <b>Monitor</b> — Slightly elevated risk, keep watching."
    elif score >= 40:
        if active_warns >= 2:
            return "🔇 <b>Recommend Mute</b> — Multiple warnings + declining trust."
        return "⚠️ <b>Caution</b> — Review recent activity before acting."
    elif score >= 20:
        return "🔇 <b>Recommend Mute</b> — High risk behavior pattern detected."
    else:
        return "🚫 <b>Recommend Ban</b> — Very high risk, likely spammer or raider."


async def ask_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    AI Admin Assistant — analyzes a user and provides an intelligent report.
    Usage: Reply to a message with /ask, or /ask <user_id>
    """
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    
    if chat.type == "private":
        await msg.reply_text("This command must be used in a group.")
        return
    
    # Admin check
    from config import SYSTEM_BOT_IDS
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if member.status not in ['administrator', 'creator'] and user.id not in SYSTEM_BOT_IDS:
            await msg.reply_text("⛔ Only admins can use this command.")
            return
    except Exception:
        return
    
    # Find target user
    target_id = None
    target_name = "User"
    
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_user = msg.reply_to_message.from_user
        target_id = target_user.id
        target_name = target_user.first_name
    elif context.args and context.args[0].isdigit():
        target_id = int(context.args[0])
        try:
            m = await context.bot.get_chat_member(chat.id, target_id)
            target_name = m.user.first_name
        except Exception:
            target_name = f"User {target_id}"
    else:
        await msg.reply_text(
            "🧠 **AI Admin Assistant**\n"
            "Reply to a user's message with `/ask` or use `/ask <user_id>`",
            parse_mode=ParseMode.MARKDOWN
        )
        return
    
    # Gather data
    status_msg = await msg.reply_text("🧠 Analyzing user data...")
    data = await db.get_user_analysis_data(chat.id, target_id)
    
    if not data:
        await status_msg.edit_text("❌ Could not retrieve user data.")
        return
    
    # Calculate trust score
    trust_score = _calculate_trust_score(data)
    trust_bar = _trust_bar(trust_score)
    recommendation = _get_recommendation(trust_score, data)
    
    # Format days since joined
    days_member = "N/A"
    if data.get('first_seen'):
        fs = data['first_seen']
        now = datetime.now(fs.tzinfo) if fs.tzinfo else datetime.now(timezone.utc)
        days_member = f"{(now - fs).days} days"
    
    # Build analysis text
    user_mention = f"<a href='tg://user?id={target_id}'>{html.escape(target_name)}</a>"
    
    text = (
        f"🧠 <b>AI Analysis: {user_mention}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n\n"
        
        f"<b>🛡 Trust Score:</b>\n"
        f"<code>{trust_bar}</code>\n\n"
        
        f"<b>📊 Profile:</b>\n"
        f"• Level: {data.get('level', 1)} ({data.get('xp', 0)} XP)\n"
        f"• Messages: {data.get('total_messages', 0):,}\n"
        f"• Messages (24h): {data.get('messages_24h', 0):,}\n"
        f"• Reputation: ⭐ {data.get('rep_points', 0)}\n"
        f"• Member since: {days_member}\n"
        f"• Trusted: {'✅ Yes' if data.get('is_trusted') else '❌ No'}\n\n"
        
        f"<b>⚠️ Moderation:</b>\n"
        f"• Active warnings: {data.get('warn_count', 0)}/3\n"
        f"• Total warnings (all time): {data.get('total_warnings_ever', 0)}\n"
    )
    
    # Add recent warnings
    recent_warns = data.get('recent_warnings', [])
    if recent_warns:
        text += "\n<b>📋 Recent Warnings:</b>\n"
        for w in recent_warns[:3]:
            dt = w['created_at'].strftime("%d %b %H:%M") if w.get('created_at') else "?"
            reason = html.escape(w.get('reason') or 'No reason')[:50]
            action = (w.get('action_taken') or '?').upper()
            text += f"• <code>{dt}</code> | {action} | {reason}\n"
    
    # Add recent audit actions
    recent_acts = data.get('recent_actions', [])
    if recent_acts:
        text += "\n<b>📜 Recent Mod Actions:</b>\n"
        for a in recent_acts[:3]:
            dt = a['timestamp'].strftime("%d %b %H:%M") if a.get('timestamp') else "?"
            action = (a.get('action') or '?').upper()
            reason = html.escape(a.get('reason') or '-')[:40]
            text += f"• <code>{dt}</code> | {action} | {reason}\n"
    
    # Recommendation
    text += f"\n<b>💡 Recommendation:</b>\n{recommendation}"
    
    await status_msg.edit_text(text, parse_mode=ParseMode.HTML)
