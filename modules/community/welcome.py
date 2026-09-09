import logging
import asyncio
from telegram import Update
from telegram.ext import ContextTypes
import database as db

logger = logging.getLogger(__name__)

async def process_welcome_leave(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, chat_title: str, settings: dict):
    msg = update.effective_message
    if not msg: return

    # Check for new members
    if msg.new_chat_members and settings.get("welcome_enabled", False):
        raw_text = settings.get("welcome_message")
        if not raw_text:
            raw_text = "👋 Welcome {first} to {group}!"
            
        auto_del = settings.get("welcome_auto_delete", 0)
        
        for member in msg.new_chat_members:
            # Skip bots
            if member.is_bot: continue
            
            text = raw_text.replace("{first}", member.first_name)\
                           .replace("{username}", f"@{member.username}" if member.username else member.first_name)\
                           .replace("{group}", chat_title)
                           
            try:
                sent_msg = await context.bot.send_message(chat_id=chat_id, text=text)
                
                if auto_del > 0:
                    async def delete_later(c_id, m_id, delay):
                        await asyncio.sleep(delay)
                        try:
                            await context.bot.delete_message(chat_id=c_id, message_id=m_id)
                        except Exception:
                            pass
                            
                    asyncio.create_task(delete_later(chat_id, sent_msg.message_id, auto_del))
            except Exception as e:
                logger.warning(f"Failed to send welcome: {e}")

    # Check for leaving members
    if msg.left_chat_member and settings.get("leave_enabled", False):
        member = msg.left_chat_member
        if member.is_bot: return
        
        raw_text = settings.get("leave_message")
        if not raw_text:
            raw_text = "🚪 {first} left {group}."
            
        text = raw_text.replace("{first}", member.first_name)\
                       .replace("{username}", f"@{member.username}" if member.username else member.first_name)\
                       .replace("{group}", chat_title)
                       
        try:
            await context.bot.send_message(chat_id=chat_id, text=text)
        except Exception as e:
            logger.warning(f"Failed to send leave message: {e}")
