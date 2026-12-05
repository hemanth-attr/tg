import logging
import asyncio
from telegram import Update
from telegram.ext import ContextTypes
from telegram.constants import ParseMode
from telegram.error import TelegramError, RetryAfter
import database as db
from config import SYSTEM_BOT_IDS

logger = logging.getLogger(__name__)

async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in SYSTEM_BOT_IDS: return
    if not context.args:
        await update.message.reply_text("Please provide a message to broadcast.")
        return

    users = await db.get_all_bot_users()
    status_msg = await update.message.reply_text(f"🚀 Starting broadcast to {len(users)} users...")
    
    total = len(users)
    success = 0
    failed = 0
    blocked = 0
    other = 0
    
    parts = (update.message.text or "").split(None, 1)
    message_text = parts[1] if len(parts) > 1 else " ".join(context.args)

    for i, u in enumerate(users):
        try:
            await context.bot.send_message(u['user_id'], message_text)
            success += 1
        except RetryAfter as e:
            logger.warning("Broadcast rate limited; sleeping for %ss", e.retry_after)
            await asyncio.sleep(e.retry_after)
            try:
                await context.bot.send_message(u['user_id'], message_text)
                success += 1
            except Exception as retry_err:
                failed += 1
                other += 1
                logger.warning("Broadcast retry failed for user %s: %s", u['user_id'], retry_err)
        except TelegramError as e:
            failed += 1
            if "Forbidden: bot was blocked by the user" in str(e):
                blocked += 1
            else:
                other += 1
                logger.warning("Broadcast failed for user %s: %s", u['user_id'], e)
        except Exception as e:
            failed += 1
            other += 1
            logger.error("Unexpected error during broadcast for user %s: %s", u['user_id'], e)
        
        if (i + 1) % 25 == 0:
            await asyncio.sleep(1.0)
            
    report = (
        f"📊 **Broadcast Complete**\n"
        f"────────────\n"
        f"Total:      {total}\n"
        f"Successful: {success}\n"
        f"Failed:       {failed}\n"
        f"Blocked:      {blocked}\n"
        f"Other:        {other}"
    )
    await status_msg.edit_text(report, parse_mode=ParseMode.MARKDOWN)
