import math
import html
import logging
from datetime import datetime, timezone
from telegram import Update
from telegram.ext import ContextTypes
import database as db

logger = logging.getLogger(__name__)

def calculate_level(xp: int) -> int:
    """Calculates the user's level based on XP."""
    if xp < 0: return 1
    # Level 1: 0 XP
    # Level 2: 25 XP
    # Level 3: 100 XP
    # Level 4: 225 XP
    return math.floor(0.2 * math.sqrt(xp)) + 1

async def process_message_xp(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, settings: dict):
    """Awards XP for sending a message, respecting cooldowns."""
    if not settings.get("xp_enabled", False):
        return

    xp_data = await db.get_user_xp_data(chat_id, user_id)
    current_xp = xp_data['xp']
    current_level = xp_data['level']
    last_xp_at = xp_data['last_xp_at']
    
    xp_cooldown = settings.get("xp_cooldown", 60)
    xp_per_message = settings.get("xp_per_message", 1)
    
    # Check cooldown
    if last_xp_at:
        # DB timezone is UTC
        now = datetime.now(timezone.utc)
        # Ensure last_xp_at is aware
        if not last_xp_at.tzinfo:
            last_xp_at = last_xp_at.replace(tzinfo=timezone.utc)
            
        time_since_last_xp = (now - last_xp_at).total_seconds()
        if time_since_last_xp < xp_cooldown:
            return  # Cooldown active
            
    # Award XP
    new_xp = current_xp + xp_per_message
    new_level = calculate_level(new_xp)
    
    await db.update_user_xp(chat_id, user_id, new_xp, new_level, update_time=True)
    
    # Check for Level Up
    if new_level > current_level:
        logger.info(f"User {user_id} in {chat_id} leveled up to {new_level}")
        
        # Fire Notification
        if settings.get("xp_notifications", True):
            user = update.effective_user
            user_mention = f"<a href='tg://user?id={user.id}'>{html.escape(user.first_name)}</a>"
            msg = f"🎉 Congratulations {user_mention}! You've reached <b>Level {new_level}</b>!"
            try:
                await context.bot.send_message(chat_id=chat_id, text=msg, parse_mode="HTML")
            except Exception as e:
                logger.warning(f"Failed to send level up notification: {e}")
