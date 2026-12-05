import os
import logging
import asyncpg
from datetime import datetime, timedelta, timezone
from asyncio import Lock

# Get the database URL from the environment variable
DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    logging.critical("FATAL: DATABASE_URL environment variable not set.")

# Global connection pool and lock
db_pool = None
_db_lock = Lock()
_pool_lock = Lock()

async def get_pool():
    """Initializes and returns the database connection pool."""
    global db_pool
    if db_pool is None:
        async with _pool_lock:
            if db_pool is None:
                try:
                    db_pool = await asyncpg.create_pool(
                        DATABASE_URL, 
                        command_timeout=10,
                        max_inactive_connection_lifetime=300
                    )
                    logging.info("Database connection pool created successfully.")
                except Exception as e:
                    logging.error(f"Failed to create database pool: {e}")
                    return None
    return db_pool

async def setup_database():
    """
    Runs on bot startup to create all necessary tables.
    """
    async with _db_lock:
        pool = await get_pool()
        if not pool:
            logging.error("Cannot set up database, pool is not available.")
            return

        async with pool.acquire() as conn:
            try:
                # 1. Chat Settings Table
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS chat_settings (
                        chat_id BIGINT PRIMARY KEY,
                        strict_mode BOOLEAN DEFAULT FALSE,
                        ml_mode BOOLEAN DEFAULT FALSE,
                        auto_reaction BOOLEAN DEFAULT FALSE
                    )
                """)
                
                # 2. Warnings Table
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS warnings (
                        chat_id BIGINT,
                        user_id BIGINT,
                        count INTEGER DEFAULT 0,
                        expiry TIMESTAMPTZ,
                        PRIMARY KEY (chat_id, user_id)
                    )
                """)
                
                # 3. User Activity Table (Tracks initial counts & total messages)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_activity (
                        chat_id BIGINT,
                        user_id BIGINT,
                        initial_count INTEGER DEFAULT 0,
                        total_messages INTEGER DEFAULT 0,
                        PRIMARY KEY (chat_id, user_id)
                    )
                """)
                
                # 4. Announcements Table
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS announcements (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT,
                        text TEXT,
                        type TEXT,
                        time_val TEXT,
                        last_run TIMESTAMPTZ DEFAULT NOW()
                    )
                """)

                # 5. RSS Feeds Table (NEW)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS rss_feeds (
                        id SERIAL PRIMARY KEY,
                        feed_url TEXT,
                        last_entry_id TEXT,
                        target_chat_id BIGINT,
                        UNIQUE (feed_url, target_chat_id)
                    )
                """)
                
                # 6. Reputation Table (NEW)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS reputation (
                        user_id BIGINT PRIMARY KEY,
                        points INTEGER DEFAULT 0
                    )
                """)

                # 7. Bot Users Table (NEW - For Broadcast)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS bot_users (
                        user_id BIGINT PRIMARY KEY,
                        first_seen TIMESTAMPTZ DEFAULT NOW()
                    )
                """)
                
                # 8. Audit Log (Phase 1)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS audit_log (
                        id BIGSERIAL PRIMARY KEY,
                        timestamp TIMESTAMPTZ DEFAULT NOW(),
                        chat_id BIGINT NOT NULL,
                        actor_id BIGINT,
                        target_id BIGINT,
                        action TEXT NOT NULL,
                        reason TEXT,
                        metadata JSONB DEFAULT '{}',
                        result TEXT
                    )
                """)

                # 9. Warning History (Phase 1)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS warning_history (
                        id BIGSERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        user_id BIGINT NOT NULL,
                        warned_by BIGINT,
                        reason TEXT,
                        action_taken TEXT,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        expires_at TIMESTAMPTZ
                    )
                """)

                # 10. Trusted Users (Phase 2)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS trusted_users (
                        chat_id BIGINT,
                        user_id BIGINT,
                        trusted_by BIGINT NOT NULL,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        PRIMARY KEY (chat_id, user_id)
                    )
                """)

                # 11. User XP (Phase 3)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_xp (
                        chat_id BIGINT,
                        user_id BIGINT,
                        xp INTEGER DEFAULT 0,
                        level INTEGER DEFAULT 1,
                        last_xp_at TIMESTAMPTZ,
                        PRIMARY KEY (chat_id, user_id)
                    )
                """)

                # 12. Achievements (Phase 3)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS achievements (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        description TEXT,
                        icon TEXT,
                        xp_reward INTEGER DEFAULT 0
                    )
                """)

                # 13. User Achievements (Phase 3)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS user_achievements (
                        user_id BIGINT,
                        achievement_id TEXT REFERENCES achievements(id),
                        chat_id BIGINT,
                        earned_at TIMESTAMPTZ DEFAULT NOW(),
                        PRIMARY KEY (user_id, achievement_id, chat_id)
                    )
                """)

                # 14. Downloads (Phase 6)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS downloads (
                        id SERIAL PRIMARY KEY,
                        name TEXT NOT NULL,
                        version TEXT NOT NULL,
                        file_id TEXT,
                        file_url TEXT,
                        description TEXT,
                        changelog TEXT,
                        release_date TIMESTAMPTZ DEFAULT NOW(),
                        download_count INTEGER DEFAULT 0,
                        is_latest BOOLEAN DEFAULT TRUE,
                        is_active BOOLEAN DEFAULT TRUE
                    )
                """)

                # 15. Raid State (Phase 2)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS raid_state (
                        chat_id BIGINT PRIMARY KEY,
                        is_active BOOLEAN DEFAULT FALSE,
                        activated_at TIMESTAMPTZ,
                        join_count INTEGER DEFAULT 0,
                        expires_at TIMESTAMPTZ
                    )
                """)

                # 16. Member Events (Phase 5)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS member_events (
                        id BIGSERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL,
                        user_id BIGINT NOT NULL,
                        event_type TEXT NOT NULL,
                        timestamp TIMESTAMPTZ DEFAULT NOW()
                    )
                """)

                # 17. Reputation History
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS reputation_history (
                        id BIGSERIAL PRIMARY KEY,
                        giver_id BIGINT NOT NULL,
                        receiver_id BIGINT NOT NULL,
                        chat_id BIGINT NOT NULL,
                        created_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """)

                # 18. Files / Templates (Phase 6)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS templates (
                        id BIGSERIAL PRIMARY KEY,
                        name TEXT UNIQUE NOT NULL,
                        file_id TEXT NOT NULL,
                        file_type TEXT NOT NULL,
                        uploaded_by BIGINT,
                        uploaded_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """)
                # 19. Silent Group Inbox Log (for Admin Mini App)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS group_messages (
                        chat_id BIGINT NOT NULL,
                        chat_title TEXT,
                        msg_id BIGINT NOT NULL,
                        user_id BIGINT,
                        sender_name TEXT,
                        username TEXT,
                        text TEXT,
                        media_type TEXT,
                        reply_to_msg_id BIGINT,
                        reply_to_preview TEXT,
                        is_bot BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        PRIMARY KEY (chat_id, msg_id)
                    )
                """)
                # 20. Dynamic Required Channels (Force-Sub — unlimited groups/channels)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS required_channels (
                        chat_id BIGINT PRIMARY KEY,
                        title TEXT,
                        invite_url TEXT NOT NULL,
                        is_active BOOLEAN DEFAULT TRUE,
                        added_by BIGINT,
                        added_at TIMESTAMPTZ DEFAULT NOW()
                    )
                """)

                # 21. Global Bot Key-Value Settings (default_file, force_sub_enabled, etc.)
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS bot_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    )
                """)

                logging.info("Database tables verified/created.")
                
                # --- SCHEMA MIGRATIONS (For existing databases) ---
                try:
                    await conn.execute("""
                        ALTER TABLE chat_settings 
                        ADD COLUMN IF NOT EXISTS auto_reaction BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS raid_protection BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS link_mode TEXT DEFAULT 'normal',
                        ADD COLUMN IF NOT EXISTS welcome_enabled BOOLEAN DEFAULT TRUE,
                        ADD COLUMN IF NOT EXISTS welcome_message TEXT,
                        ADD COLUMN IF NOT EXISTS welcome_auto_delete INTEGER DEFAULT 0,
                        ADD COLUMN IF NOT EXISTS leave_enabled BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS leave_message TEXT,
                        ADD COLUMN IF NOT EXISTS xp_enabled BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS reputation_enabled BOOLEAN DEFAULT TRUE,
                        ADD COLUMN IF NOT EXISTS xp_per_message INTEGER DEFAULT 1,
                        ADD COLUMN IF NOT EXISTS xp_cooldown INTEGER DEFAULT 60,
                        ADD COLUMN IF NOT EXISTS xp_notifications BOOLEAN DEFAULT TRUE,
                        ADD COLUMN IF NOT EXISTS flood_threshold INTEGER DEFAULT 3,
                        ADD COLUMN IF NOT EXISTS flood_interval INTEGER DEFAULT 5,
                        ADD COLUMN IF NOT EXISTS raid_threshold INTEGER DEFAULT 10,
                        ADD COLUMN IF NOT EXISTS raid_window INTEGER DEFAULT 60,
                        ADD COLUMN IF NOT EXISTS spam_action TEXT DEFAULT 'warn',
                        ADD COLUMN IF NOT EXISTS username_required BOOLEAN DEFAULT FALSE,
                        ADD COLUMN IF NOT EXISTS media_flood_protection BOOLEAN DEFAULT TRUE,
                        ADD COLUMN IF NOT EXISTS leave_auto_delete INTEGER DEFAULT 0,
                        ADD COLUMN IF NOT EXISTS private_warnings BOOLEAN DEFAULT FALSE
                    """)
                    logging.info("Verified 'chat_settings' extensions.")
                except Exception as e:
                    logging.info("Error extending chat_settings: %s", e)
                    
                await seed_default_achievements()
                
                try:
                    await conn.execute("""
                        ALTER TABLE user_activity 
                        ADD COLUMN IF NOT EXISTS total_messages INTEGER DEFAULT 0,
                        ADD COLUMN IF NOT EXISTS first_seen TIMESTAMPTZ DEFAULT NOW()
                    """)
                    logging.info("Verified 'user_activity' extensions.")
                except Exception as e:
                    logging.info("Error extending user_activity: %s", e)

                try:
                    await conn.execute("""
                        ALTER TABLE reputation 
                        ADD COLUMN IF NOT EXISTS last_given_at TIMESTAMPTZ,
                        ADD COLUMN IF NOT EXISTS daily_given INTEGER DEFAULT 0
                    """)
                    logging.info("Verified 'reputation' extensions.")
                except Exception as e:
                    logging.info("Error extending reputation: %s", e)

                try:
                    await conn.execute("""
                        ALTER TABLE rss_feeds 
                        ADD COLUMN IF NOT EXISTS template TEXT,
                        ADD COLUMN IF NOT EXISTS include_image BOOLEAN DEFAULT FALSE
                    """)
                    await conn.execute("""
                        ALTER TABLE rss_feeds
                        DROP CONSTRAINT IF EXISTS rss_feeds_feed_url_key
                    """)
                    await conn.execute("""
                        CREATE UNIQUE INDEX IF NOT EXISTS idx_rss_feeds_url_chat
                        ON rss_feeds (feed_url, target_chat_id)
                    """)
                    logging.info("Verified 'rss_feeds' extensions.")
                except Exception as e:
                    logging.info("Error extending rss_feeds: %s", e)
                    
                try:
                    await conn.execute("""
                        ALTER TABLE templates ALTER COLUMN file_id DROP NOT NULL;
                        ALTER TABLE templates
                        ADD COLUMN IF NOT EXISTS file_url TEXT,
                        ADD COLUMN IF NOT EXISTS version TEXT DEFAULT '1.0',
                        ADD COLUMN IF NOT EXISTS changelog TEXT,
                        ADD COLUMN IF NOT EXISTS description TEXT,
                        ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE,
                        ADD COLUMN IF NOT EXISTS require_sub BOOLEAN DEFAULT TRUE,
                        ADD COLUMN IF NOT EXISTS download_count INTEGER DEFAULT 0,
                        ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW()
                    """)
                    logging.info("Verified 'templates' extensions.")
                except Exception as e:
                    logging.info("Error extending templates: %s", e)
                
            except Exception as e:
                logging.error(f"Error setting up database tables: {e}")
            

# ================= CHAT SETTINGS =================

async def get_chat_settings(chat_id: int) -> dict:
    pool = await get_pool()
    default_settings = {
        "strict_mode": False, "ml_mode": False, "auto_reaction": False,
        "raid_protection": False, "link_mode": "normal", "welcome_enabled": True,
        "welcome_message": None, "welcome_auto_delete": 0,
        "leave_enabled": False, "leave_message": None, "leave_auto_delete": 0,
        "xp_enabled": False, "reputation_enabled": True, "xp_per_message": 1,
        "xp_cooldown": 60, "xp_notifications": True, "flood_threshold": 3,
        "flood_interval": 5, "raid_threshold": 10, "raid_window": 60, "spam_action": "warn",
        "username_required": False, "media_flood_protection": True,
        "private_warnings": False
    }
    if not pool:
        return default_settings

    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM chat_settings WHERE chat_id = $1", chat_id)

        if row:
            return dict(row)
        
        try:
            await conn.execute(
                """
                INSERT INTO chat_settings (chat_id)
                VALUES ($1)
                ON CONFLICT (chat_id) DO NOTHING
                """,
                chat_id
            )
        except Exception as e:
             logging.warning(f"Failed to insert default chat_settings for {chat_id}: {e}")
            
        return default_settings

async def set_chat_setting(chat_id: int, setting_name: str, value):
    pool = await get_pool()
    if not pool:
        return
    
    # Explicit whitelist mapping — prevents any SQL injection risk
    _VALID_SETTINGS = {
        'strict_mode', 'ml_mode', 'auto_reaction', 
        'raid_protection', 'link_mode', 'welcome_enabled', 
        'welcome_message', 'welcome_auto_delete', 'leave_enabled', 'leave_message',
        'leave_auto_delete',
        'xp_enabled', 'reputation_enabled', 'xp_per_message', 'xp_cooldown', 
        'xp_notifications', 'flood_threshold', 'flood_interval', 
        'raid_threshold', 'raid_window', 'spam_action',
        'username_required', 'media_flood_protection',
        'private_warnings'
    }
    if setting_name not in _VALID_SETTINGS:
        logging.error("Invalid setting name rejected: %s", setting_name)
        return

    # Safe: setting_name is validated against a fixed set above
    query = f"""
        INSERT INTO chat_settings (chat_id, {setting_name})
        VALUES ($1, $2)
        ON CONFLICT (chat_id) DO UPDATE
        SET {setting_name} = $2
    """
    async with pool.acquire() as conn:
        await conn.execute(query, chat_id, value)

# ================= WARNING SYSTEM =================

async def add_warning_async(chat_id: int, user_id: int) -> tuple[int, datetime]:
    pool = await get_pool()
    if not pool: raise Exception("No DB pool")
    
    new_expiry = datetime.now(timezone.utc) + timedelta(days=1)
    
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO warnings (chat_id, user_id, count, expiry)
            VALUES ($1, $2, 1, $3)
            ON CONFLICT (chat_id, user_id) DO UPDATE
            SET
                count = warnings.count + 1,
                expiry = $3
            RETURNING count, expiry
            """,
            chat_id, user_id, new_expiry
        )
        return row['count'], row['expiry']

async def add_warning_history_async(chat_id: int, user_id: int, warned_by: int = None, reason: str = None, action_taken: str = "warn"):
    pool = await get_pool()
    if not pool: return
    
    new_expiry = datetime.now(timezone.utc) + timedelta(days=1)
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO warning_history (chat_id, user_id, warned_by, reason, action_taken, expires_at)
            VALUES ($1, $2, $3, $4, $5, $6)
        """, chat_id, user_id, warned_by, reason, action_taken, new_expiry)

async def get_warning_history_async(chat_id: int, user_id: int, limit: int = 5):
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("""
            SELECT created_at, warned_by, reason, action_taken 
            FROM warning_history 
            WHERE chat_id = $1 AND user_id = $2 
            ORDER BY created_at DESC 
            LIMIT $3
        """, chat_id, user_id, limit)

async def clear_warning_async(chat_id: int, user_id: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM warnings WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)

async def clean_expired_warnings_async():
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        now = datetime.now(timezone.utc)
        await conn.execute("DELETE FROM warnings WHERE expiry < $1", now)

# ================= USER ACTIVITY & RANKS =================

async def get_user_initial_count(chat_id: int, user_id: int) -> int:
    pool = await get_pool()
    if not pool: return 0
    async with pool.acquire() as conn:
        count = await conn.fetchval(
            "SELECT initial_count FROM user_activity WHERE chat_id = $1 AND user_id = $2",
            chat_id, user_id
        )
        return count if count is not None else 0

async def increment_user_initial_count(chat_id: int, user_id: int, max_count: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO user_activity (chat_id, user_id, initial_count)
            VALUES ($1, $2, 1)
            ON CONFLICT (chat_id, user_id) DO UPDATE
            SET initial_count = LEAST(user_activity.initial_count + 1, $3)
            WHERE user_activity.initial_count < $3
            """,
            chat_id, user_id, max_count
        )

# NOTE: increment_total_messages is defined below in the ADMIN SETTERS section (line ~778)

# ================= ANALYTICS EVENTS (NEW) =================

async def log_member_event(chat_id: int, user_id: int, event_type: str):
    """Logs an event like 'join', 'leave', 'spam_block', 'warning'."""
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO member_events (chat_id, user_id, event_type)
            VALUES ($1, $2, $3)
        """, chat_id, user_id, event_type)

async def get_group_analytics_async(chat_id: int, days: int = 1) -> dict:
    """Returns analytics data for a specific group."""
    pool = await get_pool()
    if not pool: return {}
    async with pool.acquire() as conn:
        # Get counts for the specified time window
        record = await conn.fetchrow("""
            SELECT
                COUNT(*) FILTER (WHERE event_type = 'join') as joins,
                COUNT(*) FILTER (WHERE event_type = 'leave') as leaves,
                COUNT(*) FILTER (WHERE event_type = 'spam_block') as spam_blocks,
                COUNT(*) FILTER (WHERE event_type = 'warning') as warnings
            FROM member_events
            WHERE chat_id = $1 AND timestamp >= NOW() - ($2 * INTERVAL '1 day')
        """, chat_id, days)
        
        # Total messages sent today
        msg_today = await conn.fetchval("""
            SELECT COUNT(*) FROM member_events 
            WHERE chat_id = $1 AND event_type = 'message' AND timestamp >= NOW() - ($2 * INTERVAL '1 day')
        """, chat_id, days)
        
        return {
            "joins": record["joins"] if record else 0,
            "leaves": record["leaves"] if record else 0,
            "spam_blocks": record["spam_blocks"] if record else 0,
            "warnings": record["warnings"] if record else 0,
            "messages": msg_today or 0
        }

async def get_user_profile_data(chat_id: int, user_id: int):
    """Fetches profile data for the /info command."""
    pool = await get_pool()
    if not pool: 
        return {'total_messages': 0, 'first_seen': None, 'rep_points': 0, 'warn_count': 0, 'is_trusted': False}
    
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT total_messages, initial_count, first_seen 
            FROM user_activity WHERE chat_id = $1 AND user_id = $2
        """, chat_id, user_id)
        
        rep = await conn.fetchval("SELECT points FROM reputation WHERE user_id = $1", user_id)
        warn_count = await conn.fetchval("SELECT count FROM warnings WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)
        is_trusted = await conn.fetchval("SELECT 1 FROM trusted_users WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)
        
        return {
            'total_messages': row['total_messages'] if row else 0,
            'first_seen': row['first_seen'] if row else None,
            'rep_points': rep or 0,
            'warn_count': warn_count or 0,
            'is_trusted': bool(is_trusted)
        }

# ================= ANNOUNCEMENT SCHEDULER =================

async def add_announcement(chat_id: int, text: str, type_: str, time_val: str) -> int:
    pool = await get_pool()
    if not pool: return -1
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO announcements (chat_id, text, type, time_val) VALUES ($1, $2, $3, $4) RETURNING id",
            chat_id, text, type_, time_val
        )
        return row['id']

async def remove_announcement(ann_id: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM announcements WHERE id = $1", ann_id)

async def get_all_announcements():
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT * FROM announcements")

# ================= RSS FEEDS (NEW) =================

async def get_rss_feeds():
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT * FROM rss_feeds")

# Alias for module compatibility
get_all_rss_feeds = get_rss_feeds

async def add_rss_feed(url: str, chat_id: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO rss_feeds (feed_url, target_chat_id) VALUES ($1, $2) ON CONFLICT (feed_url, target_chat_id) DO NOTHING",
            url, chat_id
        )

async def remove_rss_feed(url: str, chat_id: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM rss_feeds WHERE feed_url = $1 AND target_chat_id = $2",
            url, chat_id
        )

async def update_rss_last_entry(feed_id: int, entry_id: str):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("UPDATE rss_feeds SET last_entry_id = $1 WHERE id = $2", entry_id, feed_id)

# ================= TRUSTED USERS =================

async def is_user_trusted(chat_id: int, user_id: int) -> bool:
    pool = await get_pool()
    if not pool: return False
    async with pool.acquire() as conn:
        val = await conn.fetchval("SELECT 1 FROM trusted_users WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)
        return bool(val)

async def add_trusted_user(chat_id: int, user_id: int, added_by: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO trusted_users (chat_id, user_id, trusted_by)
            VALUES ($1, $2, $3)
            ON CONFLICT DO NOTHING
        """, chat_id, user_id, added_by)

async def remove_trusted_user(chat_id: int, user_id: int):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            DELETE FROM trusted_users 
            WHERE chat_id = $1 AND user_id = $2
        """, chat_id, user_id)

# ================= XP SYSTEM (NEW) =================

async def get_user_xp_data(chat_id: int, user_id: int):
    pool = await get_pool()
    if not pool: return {'xp': 0, 'level': 1, 'last_xp_at': None}
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT xp, level, last_xp_at 
            FROM user_xp 
            WHERE chat_id = $1 AND user_id = $2
        """, chat_id, user_id)
        if row:
            return dict(row)
        return {'xp': 0, 'level': 1, 'last_xp_at': None}

async def update_user_xp(chat_id: int, user_id: int, new_xp: int, new_level: int, update_time: bool = True):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        if update_time:
            await conn.execute("""
                INSERT INTO user_xp (chat_id, user_id, xp, level, last_xp_at)
                VALUES ($1, $2, $3, $4, NOW())
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                xp = $3, level = $4, last_xp_at = NOW()
            """, chat_id, user_id, new_xp, new_level)
        else:
            await conn.execute("""
                INSERT INTO user_xp (chat_id, user_id, xp, level)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                xp = $3, level = $4
            """, chat_id, user_id, new_xp, new_level)

# ================= ACHIEVEMENTS SYSTEM (NEW) =================

async def seed_default_achievements():
    pool = await get_pool()
    if not pool: return
    defaults = [
        ("first_msg", "First Blood", "Sent your first message in the group.", "🩸", 50),
        ("msg_100", "Chatterbox", "Sent 100 messages.", "🗣️", 200),
        ("msg_1000", "Veteran", "Sent 1,000 messages.", "🎖️", 1000),
        ("rep_10", "Helpful Hero", "Earned 10 Reputation points.", "🦸", 300),
        ("rep_50", "Community Pillar", "Earned 50 Reputation points.", "🏛️", 1000)
    ]
    async with pool.acquire() as conn:
        for a_id, name, desc, icon, xp in defaults:
            await conn.execute("""
                INSERT INTO achievements (id, name, description, icon, xp_reward)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (id) DO NOTHING
            """, a_id, name, desc, icon, xp)

async def get_user_achievements(chat_id: int, user_id: int):
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("""
            SELECT a.id, a.name, a.description, a.icon, a.xp_reward, ua.earned_at
            FROM user_achievements ua
            JOIN achievements a ON ua.achievement_id = a.id
            WHERE ua.chat_id = $1 AND ua.user_id = $2
            ORDER BY ua.earned_at DESC
        """, chat_id, user_id)

async def award_achievement(chat_id: int, user_id: int, achievement_id: int) -> bool:
    """Returns True if newly awarded, False if they already had it."""
    pool = await get_pool()
    if not pool: return False
    async with pool.acquire() as conn:
        try:
            await conn.execute("""
                INSERT INTO user_achievements (chat_id, user_id, achievement_id)
                VALUES ($1, $2, $3)
            """, chat_id, user_id, achievement_id)
            return True
        except asyncpg.exceptions.UniqueViolationError:
            return False

# ================= REPUTATION SYSTEM (NEW) =================

async def check_reputation_limits(giver_id: int, receiver_id: int) -> str | None:
    """Returns an error message if limits are exceeded, else None."""
    pool = await get_pool()
    if not pool: return "Database unavailable."
    async with pool.acquire() as conn:
        cooldown_count = await conn.fetchval("""
            SELECT COUNT(*) FROM reputation_history 
            WHERE giver_id = $1 AND receiver_id = $2 
            AND created_at >= NOW() - INTERVAL '5 minutes'
        """, giver_id, receiver_id)
        if cooldown_count > 0:
            return "You must wait 5 minutes before giving reputation to this user again."
            
        daily_count = await conn.fetchval("""
            SELECT COUNT(*) FROM reputation_history 
            WHERE giver_id = $1 
            AND created_at >= NOW() - INTERVAL '1 day'
        """, giver_id)
        if daily_count >= 3:
            return "You have reached your daily limit of 3 reputation points."
            
    return None

async def add_reputation(giver_id: int, receiver_id: int, chat_id: int, points: int = 1):
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO reputation (user_id, points) VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET points = reputation.points + $2
        """, receiver_id, points)
        await conn.execute("""
            INSERT INTO reputation_history (giver_id, receiver_id, chat_id) 
            VALUES ($1, $2, $3)
        """, giver_id, receiver_id, chat_id)

async def get_top_reputation(chat_id: int | None = None, limit=10, offset=0):
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        if chat_id is not None:
            return await conn.fetch(
                """
                SELECT r.user_id, r.points
                FROM reputation r
                INNER JOIN user_activity ua ON ua.user_id = r.user_id AND ua.chat_id = $1
                ORDER BY r.points DESC
                LIMIT $2 OFFSET $3
                """,
                chat_id, limit, offset,
            )
        return await conn.fetch("SELECT user_id, points FROM reputation ORDER BY points DESC LIMIT $1 OFFSET $2", limit, offset)

async def get_top_xp(chat_id: int, limit=10, offset=0):
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT user_id, xp, level FROM user_xp WHERE chat_id = $1 ORDER BY xp DESC LIMIT $2 OFFSET $3", chat_id, limit, offset)

async def get_top_messages(chat_id: int, limit=10, offset=0):
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT user_id, total_messages FROM user_activity WHERE chat_id = $1 ORDER BY total_messages DESC LIMIT $2 OFFSET $3", chat_id, limit, offset)

# ================= BROADCAST / PRIVATE USERS (NEW) =================

async def log_private_user(user_id: int):
    """Logs a user who has started the bot in private."""
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO bot_users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", user_id)

async def get_all_bot_users():
    """Fetches all users for broadcast."""
    pool = await get_pool()
    if not pool: return []
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT user_id FROM bot_users")
# ================= ADMIN SETTERS (bottom) =================

async def increment_total_messages(chat_id: int, user_id: int):
    """Increments the total message count for a user (for Ranking)."""
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO user_activity (chat_id, user_id, total_messages) VALUES ($1, $2, 1)
            ON CONFLICT (chat_id, user_id) DO UPDATE SET total_messages = user_activity.total_messages + 1
        """, chat_id, user_id)

# ================= BOT SETTINGS & REQUIRED CHANNELS =================

async def get_bot_setting(key: str, default: str | None = None) -> str | None:
    pool = await get_pool()
    if not pool:
        return default
    async with pool.acquire() as conn:
        val = await conn.fetchval("SELECT value FROM bot_settings WHERE key = $1", key)
        return val if val is not None else default


async def set_bot_setting(key: str, value: str):
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES ($1, $2)
            ON CONFLICT (key) DO UPDATE SET value = $2
            """,
            key,
            str(value),
        )


async def get_default_file_name() -> str:
    return (await get_bot_setting("default_file", "default")) or "default"


async def set_default_file_name(name: str):
    await set_bot_setting("default_file", name.strip().lower())


async def seed_required_channels(channel_data: dict):
    """Seeds required_channels from config.CHANNEL_DATA once on first boot."""
    pool = await get_pool()
    if not pool:
        return
    seeded = await get_bot_setting("channels_seeded")
    if seeded == "true":
        return
    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM required_channels")
        if count == 0 and channel_data:
            for ch_id, url in channel_data.items():
                title = url.rstrip("/").split("/")[-1]
                await conn.execute(
                    """
                    INSERT INTO required_channels (chat_id, title, invite_url, is_active)
                    VALUES ($1, $2, $3, TRUE)
                    ON CONFLICT (chat_id) DO NOTHING
                    """,
                    int(ch_id),
                    title,
                    url,
                )
    await set_bot_setting("channels_seeded", "true")


async def get_required_channels(active_only: bool = False) -> list:
    pool = await get_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        if active_only:
            return await conn.fetch(
                "SELECT * FROM required_channels WHERE is_active = TRUE ORDER BY added_at ASC"
            )
        return await conn.fetch(
            "SELECT * FROM required_channels ORDER BY added_at ASC"
        )


async def add_required_channel(chat_id: int, title: str, invite_url: str, added_by: int):
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO required_channels (chat_id, title, invite_url, is_active, added_by)
            VALUES ($1, $2, $3, TRUE, $4)
            ON CONFLICT (chat_id) DO UPDATE
            SET title = $2, invite_url = $3, is_active = TRUE
            """,
            chat_id,
            title,
            invite_url,
            added_by,
        )


async def toggle_required_channel(chat_id: int) -> bool | None:
    pool = await get_pool()
    if not pool:
        return None
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """
            UPDATE required_channels
            SET is_active = NOT is_active
            WHERE chat_id = $1
            RETURNING is_active
            """,
            chat_id,
        )


async def remove_required_channel(chat_id: int):
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM required_channels WHERE chat_id = $1", chat_id)


# ================= TEMPLATES & FILE MANAGEMENT =================

async def add_template(
    name: str,
    file_id: str | None,
    file_type: str,
    user_id: int,
    version: str | None = None,
    changelog: str | None = None,
    file_url: str | None = None,
    description: str | None = None,
    require_sub: bool = True,
):
    pool = await get_pool()
    if not pool:
        return
    clean_name = name.strip().lower()
    ver = (version or "1.0").strip()

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO templates (
                name, file_id, file_type, file_url, version, changelog,
                description, is_active, require_sub, uploaded_by, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, TRUE, $8, $9, NOW())
            ON CONFLICT (name) DO UPDATE SET
                file_id = EXCLUDED.file_id,
                file_type = EXCLUDED.file_type,
                file_url = EXCLUDED.file_url,
                version = EXCLUDED.version,
                changelog = COALESCE(EXCLUDED.changelog, templates.changelog),
                description = COALESCE(EXCLUDED.description, templates.description),
                uploaded_by = EXCLUDED.uploaded_by,
                uploaded_at = NOW(),
                updated_at = NOW()
            """,
            clean_name,
            file_id,
            file_type,
            file_url,
            ver,
            changelog,
            description,
            require_sub,
            user_id,
        )

        # Always keep downloads version history in sync
        await conn.execute("UPDATE downloads SET is_latest = FALSE WHERE name = $1", clean_name)
        await conn.execute(
            """
            INSERT INTO downloads (name, version, file_id, file_url, description, changelog, is_latest, is_active)
            VALUES ($1, $2, $3, $4, $5, $6, TRUE, TRUE)
            """,
            clean_name,
            ver,
            file_id,
            file_url,
            description,
            changelog,
        )


async def get_template(name: str) -> dict | None:
    pool = await get_pool()
    if not pool:
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM templates WHERE name = $1", name.strip().lower())
        return dict(row) if row else None


async def get_all_templates(active_only: bool = False) -> list:
    pool = await get_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        if active_only:
            rows = await conn.fetch(
                "SELECT * FROM templates WHERE is_active = TRUE ORDER BY updated_at DESC NULLS LAST, uploaded_at DESC"
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM templates ORDER BY updated_at DESC NULLS LAST, uploaded_at DESC"
            )
        return [dict(r) for r in rows]


async def update_template_field(name: str, field: str, value):
    pool = await get_pool()
    if not pool:
        return
    allowed = {"is_active", "require_sub", "version", "changelog", "description"}
    if field not in allowed:
        logging.error("Rejected invalid template field: %s", field)
        return
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE templates SET {field} = $2, updated_at = NOW() WHERE name = $1",
            name.strip().lower(),
            value,
        )
        if field in ("version", "changelog"):
            await conn.execute(
                f"UPDATE downloads SET {field} = $2 WHERE name = $1 AND is_latest = TRUE",
                name.strip().lower(),
                value,
            )


async def delete_template(name: str):
    pool = await get_pool()
    if not pool:
        return
    clean_name = name.strip().lower()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM templates WHERE name = $1", clean_name)
        await conn.execute("UPDATE downloads SET is_active = FALSE WHERE name = $1", clean_name)
        current_default = await conn.fetchval("SELECT value FROM bot_settings WHERE key = 'default_file'")
        if current_default and current_default.strip().lower() == clean_name:
            newest = await conn.fetchval(
                "SELECT name FROM templates WHERE is_active = TRUE ORDER BY updated_at DESC NULLS LAST, name ASC LIMIT 1"
            )
            if newest:
                await conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES ('default_file', $1) ON CONFLICT (key) DO UPDATE SET value = $1",
                    newest,
                )
            else:
                await conn.execute("DELETE FROM bot_settings WHERE key = 'default_file'")


# ================= DOWNLOAD STATISTICS =================

async def increment_download_count(name: str):
    pool = await get_pool()
    if not pool:
        return
    clean_name = name.strip().lower()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE templates SET download_count = COALESCE(download_count, 0) + 1 WHERE name = $1",
            clean_name,
        )
        await conn.execute(
            "UPDATE downloads SET download_count = download_count + 1 WHERE name = $1 AND is_latest = TRUE",
            clean_name,
        )


async def get_download_stats() -> list:
    pool = await get_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT name, version, download_count, release_date, is_latest
            FROM downloads
            WHERE is_active = TRUE
            ORDER BY name, release_date DESC
            """
        )


async def get_download_versions(name: str) -> list:
    pool = await get_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT version, download_count, release_date, changelog, is_latest
            FROM downloads
            WHERE name = $1 AND is_active = TRUE
            ORDER BY release_date DESC
            """,
            name.strip().lower(),
        )


async def get_total_downloads() -> int:
    pool = await get_pool()
    if not pool:
        return 0
    async with pool.acquire() as conn:
        total = await conn.fetchval(
            "SELECT COALESCE(SUM(download_count), 0) FROM templates"
        )
        return total or 0
        
# ================= AI ASSISTANT DATA (NEW) =================

async def get_user_analysis_data(chat_id: int, user_id: int) -> dict:
    """Aggregates all data about a user for the AI assistant analysis."""
    pool = await get_pool()
    if not pool: return {}
    async with pool.acquire() as conn:
        # Profile data
        profile = await conn.fetchrow("""
            SELECT total_messages, initial_count, first_seen 
            FROM user_activity WHERE chat_id = $1 AND user_id = $2
        """, chat_id, user_id)
        
        # Reputation
        rep = await conn.fetchval("SELECT points FROM reputation WHERE user_id = $1", user_id)
        
        # Active warnings
        warn = await conn.fetchrow("SELECT count, expiry FROM warnings WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)
        
        # Warning history count
        warn_hist_count = await conn.fetchval("""
            SELECT COUNT(*) FROM warning_history WHERE chat_id = $1 AND user_id = $2
        """, chat_id, user_id)
        
        # Recent warnings
        recent_warnings = await conn.fetch("""
            SELECT reason, action_taken, created_at FROM warning_history 
            WHERE chat_id = $1 AND user_id = $2 ORDER BY created_at DESC LIMIT 5
        """, chat_id, user_id)
        
        # Trust status
        is_trusted = await conn.fetchval("SELECT 1 FROM trusted_users WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)
        
        # XP data
        xp_data = await conn.fetchrow("SELECT xp, level FROM user_xp WHERE chat_id = $1 AND user_id = $2", chat_id, user_id)
        
        # Recent audit log entries for this user
        recent_actions = await conn.fetch("""
            SELECT action, reason, result, timestamp FROM audit_log 
            WHERE chat_id = $1 AND target_id = $2 ORDER BY timestamp DESC LIMIT 5
        """, chat_id, user_id)
        
        # Message frequency (events in last 24h)
        msg_24h = await conn.fetchval("""
            SELECT COUNT(*) FROM member_events 
            WHERE chat_id = $1 AND user_id = $2 AND event_type = 'message' 
            AND timestamp >= NOW() - INTERVAL '1 day'
        """, chat_id, user_id)
        
        return {
            'total_messages': profile['total_messages'] if profile else 0,
            'first_seen': profile['first_seen'] if profile else None,
            'rep_points': rep or 0,
            'warn_count': warn['count'] if warn else 0,
            'warn_expiry': warn['expiry'] if warn else None,
            'total_warnings_ever': warn_hist_count or 0,
            'recent_warnings': [dict(r) for r in recent_warnings] if recent_warnings else [],
            'is_trusted': bool(is_trusted),
            'xp': xp_data['xp'] if xp_data else 0,
            'level': xp_data['level'] if xp_data else 1,
            'recent_actions': [dict(r) for r in recent_actions] if recent_actions else [],
            'messages_24h': msg_24h or 0
        }

async def set_message_count(chat_id: int, user_id: int, count: int):
    """Manually sets the message count for a user in a specific group."""
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO user_activity (chat_id, user_id, total_messages) VALUES ($1, $2, $3)
            ON CONFLICT (chat_id, user_id) DO UPDATE SET total_messages = $3
        """, chat_id, user_id, count)

async def set_reputation(user_id: int, points: int):
    """Manually sets the reputation points for a user."""
    pool = await get_pool()
    if not pool: return
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO reputation (user_id, points) VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET points = $2
        """, user_id, points)

async def get_user_reputation_rank(user_id: int) -> tuple[str, int]:
    """Gets a user's rank position and total points using SQL RANK().
    Returns (rank_position_str, points).
    """
    pool = await get_pool()
    if not pool: return "Unranked", 0
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT rank_pos, points FROM (
                SELECT user_id, points,
                    RANK() OVER (ORDER BY points DESC) as rank_pos
                FROM reputation
            ) ranked
            WHERE user_id = $1
        """, user_id)
        if row:
            return f"No. {row['rank_pos']}", row['points']
        return "Unranked", 0
# ================= MINI APP GROUP INBOX =================

async def save_group_message(
    chat_id: int,
    chat_title: str,
    msg_id: int,
    user_id: int | None,
    sender_name: str,
    username: str | None,
    text: str,
    media_type: str | None = None,
    reply_to_msg_id: int | None = None,
    reply_to_preview: str | None = None,
    is_bot: bool = False,
):
    """Silently saves a group message and trims history to the latest 100 messages per group."""
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO group_messages (
                chat_id, chat_title, msg_id, user_id, sender_name, username,
                text, media_type, reply_to_msg_id, reply_to_preview, is_bot
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (chat_id, msg_id) DO UPDATE
            SET text = EXCLUDED.text,
                chat_title = EXCLUDED.chat_title,
                media_type = COALESCE(EXCLUDED.media_type, group_messages.media_type)
            """,
            chat_id,
            chat_title,
            msg_id,
            user_id,
            sender_name,
            username,
            text,
            media_type,
            reply_to_msg_id,
            reply_to_preview,
            is_bot,
        )
        await conn.execute(
            """
            DELETE FROM group_messages
            WHERE chat_id = $1
              AND msg_id NOT IN (
                  SELECT msg_id FROM group_messages
                  WHERE chat_id = $1
                  ORDER BY msg_id DESC
                  LIMIT 100
              )
            """,
            chat_id,
        )


async def update_logged_message_text(chat_id: int, msg_id: int, new_text: str):
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE group_messages SET text = $3 WHERE chat_id = $1 AND msg_id = $2",
            chat_id,
            msg_id,
            new_text,
        )


async def get_recent_groups():
    pool = await get_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        return await conn.fetch(
            """
            SELECT chat_id,
                   MAX(chat_title) AS chat_title,
                   MAX(created_at) AS last_activity,
                   COUNT(*) AS msg_count
            FROM group_messages
            GROUP BY chat_id
            ORDER BY last_activity DESC
            """
        )


async def get_recent_group_messages(chat_id: int, limit: int = 80):
    pool = await get_pool()
    if not pool:
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT msg_id, user_id, sender_name, username, text, media_type,
                   reply_to_msg_id, reply_to_preview, is_bot, created_at
            FROM group_messages
            WHERE chat_id = $1
            ORDER BY msg_id DESC
            LIMIT $2
            """,
            chat_id,
            limit,
        )
        return list(reversed(rows))


async def delete_logged_message(chat_id: int, msg_id: int):
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM group_messages WHERE chat_id = $1 AND msg_id = $2",
            chat_id,
            msg_id,
        )


async def get_user_id_by_username(chat_id: int, username: str):
    """Resolves a @username to a user_id from recent group_messages."""
    pool = await get_pool()
    if not pool or not username:
        return None
    clean_username = username.lstrip("@")
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """
            SELECT user_id FROM group_messages
            WHERE chat_id = $1 AND LOWER(username) = LOWER($2)
            ORDER BY msg_id DESC LIMIT 1
            """,
            chat_id,
            clean_username,
        )


async def prune_old_member_events(days: int = 90):
    """Prunes member_events older than the specified number of days."""
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM member_events WHERE timestamp < NOW() - ($1 * INTERVAL '1 day')",
            days,
        )
