import html
import logging
from telegram import Update
from telegram.ext import ContextTypes
from telegram.constants import ParseMode
import database as db

logger = logging.getLogger(__name__)

async def check_and_award_achievements(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int):
    """
    Checks if a user qualifies for any achievements and awards them if so.
    Should be called after XP/Message/Rep updates.
    """
    settings = await db.get_chat_settings(chat_id)
    if not settings.get("xp_enabled", False):
        return

    # Get user stats
    profile_data = await db.get_user_profile_data(chat_id, user_id)
    total_msgs = profile_data['total_messages']
    rep_points = profile_data['rep_points']
    
    new_achievements = []

    # Check logic
    if total_msgs >= 1:
        if await db.award_achievement(chat_id, user_id, "first_msg"):
            new_achievements.append(("first_msg", "First Blood", 50))
            
    if total_msgs >= 100:
        if await db.award_achievement(chat_id, user_id, "msg_100"):
            new_achievements.append(("msg_100", "Chatterbox", 200))
            
    if total_msgs >= 1000:
        if await db.award_achievement(chat_id, user_id, "msg_1000"):
            new_achievements.append(("msg_1000", "Veteran", 1000))
            
    if rep_points >= 10:
        if await db.award_achievement(chat_id, user_id, "rep_10"):
            new_achievements.append(("rep_10", "Helpful Hero", 300))
            
    if rep_points >= 50:
        if await db.award_achievement(chat_id, user_id, "rep_50"):
            new_achievements.append(("rep_50", "Community Pillar", 1000))

    if new_achievements:
        try:
            member = await context.bot.get_chat_member(chat_id, user_id)
            user_name = member.user.first_name
        except Exception:
            user_name = "User"
            
        user_mention = f"<a href='tg://user?id={user_id}'>{html.escape(user_name)}</a>"
        
        for a_id, name, xp_reward in new_achievements:
            if settings.get("xp_notifications", True):
                msg = f"🏆 <b>Achievement Unlocked!</b>\n{user_mention} earned <b>{name}</b> (+{xp_reward} XP)!"
                try:
                    await context.bot.send_message(chat_id=chat_id, text=msg, parse_mode=ParseMode.HTML)
                except Exception as e:
                    logger.warning(f"Failed to send achievement notification: {e}")
                
            # Award XP for the achievement directly (bypass cooldowns)
            xp_data = await db.get_user_xp_data(chat_id, user_id)
            current_xp = xp_data['xp']
            current_level = xp_data['level']
            new_xp = current_xp + xp_reward
            
            from modules.community.xp_system import calculate_level
            new_level = calculate_level(new_xp)
            await db.update_user_xp(chat_id, user_id, new_xp, new_level, update_time=False)
            
            if new_level > current_level and settings.get("xp_notifications", True):
                lvl_msg = f"🎉 Congratulations {user_mention}! You've reached <b>Level {new_level}</b>!"
                try:
                    await context.bot.send_message(chat_id=chat_id, text=lvl_msg, parse_mode=ParseMode.HTML)
                except Exception:
                    pass
