import time
import logging
from datetime import datetime, timedelta, timezone
from telegram import Update, ChatPermissions
from telegram.ext import ContextTypes
import database as db

logger = logging.getLogger(__name__)

# In-memory join tracking for fast raid detection
# Format: { chat_id: [timestamp1, timestamp2, ...] }
join_history: dict[int, list[float]] = {}

LOCKDOWN_DURATION_MINUTES = 30

async def get_raid_state(chat_id: int):
    pool = await db.get_pool()
    if pool:
        async with pool.acquire() as conn:
            return await conn.fetchrow("SELECT is_active, expires_at FROM raid_state WHERE chat_id = $1", chat_id)
    return None

async def process_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE, new_members: list | None = None):
    """
    Called when new members join. Detects raids and enforces lockdown.
    """
    message = update.effective_message
    members = new_members if new_members is not None else (message.new_chat_members if message else None)
    if not members:
        return
        
    chat = update.effective_chat
    if not chat:
        return
        
    settings = await db.get_chat_settings(chat.id)
    if not settings.get("raid_protection", False):
        return
        
    now = time.time()
    chat_id = chat.id
    
    lockdown_active = context.chat_data.get("lockdown_active", None)
    lockdown_expires = context.chat_data.get("lockdown_expires", 0)
    
    if lockdown_active is None:
        db_state = await get_raid_state(chat_id)
        if db_state and db_state["is_active"]:
            exp_ts = db_state["expires_at"].timestamp()
            if exp_ts > now:
                lockdown_active = True
                lockdown_expires = exp_ts
                context.chat_data["lockdown_active"] = True
                context.chat_data["lockdown_expires"] = exp_ts
            else:
                await _clear_raid_state(chat_id)
                lockdown_active = False
                context.chat_data["lockdown_active"] = False
        else:
            lockdown_active = False
            context.chat_data["lockdown_active"] = False
            
    if lockdown_active and now < lockdown_expires:
        for member in members:
            if member.id == context.bot.id: continue
            # Also exclude admins from being muted
            try:
                member_status = await context.bot.get_chat_member(chat_id, member.id)
                if member_status.status in ['administrator', 'creator']: continue
            except Exception: pass
            
            try:
                await context.bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=member.id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=datetime.now(timezone.utc) + timedelta(minutes=LOCKDOWN_DURATION_MINUTES),
                )
            except Exception as e:
                logger.warning(f"Could not restrict user {member.id} during raid: {e}")
        return
    elif lockdown_active and now >= lockdown_expires:
        context.chat_data["lockdown_active"] = False
        await _clear_raid_state(chat_id)
        await context.bot.send_message(chat_id, "🟢 **Lockdown Ended.** Raid protection returned to normal.", parse_mode="Markdown")

    if chat_id not in join_history:
        join_history[chat_id] = []
        
    for _ in members:
        join_history[chat_id].append(now)
        
    raid_threshold = settings.get("raid_threshold", 10)
    raid_window = settings.get("raid_window", 60)
        
    join_history[chat_id] = [t for t in join_history[chat_id] if now - t <= raid_window]
    
    if len(join_history[chat_id]) >= raid_threshold:
        await _trigger_lockdown(chat, context, now, raid_threshold)

async def _trigger_lockdown(chat, context, now, threshold):
    chat_id = chat.id
    expires_at = now + (LOCKDOWN_DURATION_MINUTES * 60)
    
    context.chat_data["lockdown_active"] = True
    context.chat_data["lockdown_expires"] = expires_at
    join_history[chat_id] = []
    
    try:
        await context.bot.send_message(
            chat_id, 
            f"🚨 **RAID DETECTED** 🚨\n\n"
            f"Too many users joined recently. Group is now in lockdown for {LOCKDOWN_DURATION_MINUTES} minutes. "
            "New members will be automatically muted.",
            parse_mode="Markdown"
        )
        from datetime import datetime, timedelta, timezone
        expires_dt = datetime.now(timezone.utc) + timedelta(minutes=LOCKDOWN_DURATION_MINUTES)
        pool = await db.get_pool()
        if pool:
            async with pool.acquire() as conn:
                await conn.execute("""
                INSERT INTO raid_state (chat_id, is_active, activated_at, join_count, expires_at)
                VALUES ($1, TRUE, NOW(), $2, $3)
                ON CONFLICT (chat_id) DO UPDATE SET
                is_active = TRUE, activated_at = NOW(), join_count = $2, expires_at = $3
            """, chat_id, threshold, expires_dt)
                
    except Exception as e:
        logger.error(f"Failed to trigger lockdown in {chat_id}: {e}")

async def _clear_raid_state(chat_id: int):
    pool = await db.get_pool()
    if pool:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE raid_state SET is_active = FALSE WHERE chat_id = $1", chat_id)
