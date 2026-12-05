import logging
import asyncio
from telegram import Update
from telegram.ext import ContextTypes
import database as db

logger = logging.getLogger(__name__)

async def _delete_later(bot, c_id: int, m_id: int, delay: int):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=c_id, message_id=m_id)
    except Exception:
        pass

async def process_welcome_leave(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    chat_title: str,
    settings: dict,
    new_members: list | None = None,
    left_member=None,
):
    msg = update.effective_message
    joined = new_members if new_members is not None else (msg.new_chat_members if msg else None)
    left = left_member if left_member is not None else (msg.left_chat_member if msg else None)

    # Check for new members
    if joined and settings.get("welcome_enabled", False):
        raw_text = settings.get("welcome_message")
        if not raw_text:
            raw_text = "👋 Welcome {first} to {group}!"
            
        auto_del = settings.get("welcome_auto_delete", 0)
        
        for member in joined:
            # Skip bots
            if member.is_bot: continue
            
            text = raw_text.replace("{first}", member.first_name)\
                           .replace("{username}", f"@{member.username}" if member.username else member.first_name)\
                           .replace("{group}", chat_title)
                           
            try:
                sent_msg = await context.bot.send_message(chat_id=chat_id, text=text)
                
                if auto_del > 0:
                    asyncio.create_task(_delete_later(context.bot, chat_id, sent_msg.message_id, auto_del))
            except Exception as e:
                logger.warning(f"Failed to send welcome: {e}")

    # Check for leaving members
    if left and settings.get("leave_enabled", False):
        member = left
        if member.is_bot: return
        
        raw_text = settings.get("leave_message")
        if not raw_text:
            raw_text = "🚪 {first} left {group}."
            
        leave_auto_del = settings.get("leave_auto_delete", 0)
        text = raw_text.replace("{first}", member.first_name)\
                       .replace("{username}", f"@{member.username}" if member.username else member.first_name)\
                       .replace("{group}", chat_title)
                       
        try:
            sent_msg = await context.bot.send_message(chat_id=chat_id, text=text)
            if leave_auto_del > 0:
                asyncio.create_task(_delete_later(context.bot, chat_id, sent_msg.message_id, leave_auto_del))
        except Exception as e:
            logger.warning(f"Failed to send leave message: {e}")
