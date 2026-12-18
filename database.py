import os
import json
import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone

import libsql
from dotenv import load_dotenv

load_dotenv()

TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN")

if not TURSO_DATABASE_URL:
    logging.critical("FATAL: TURSO_DATABASE_URL environment variable not set.")
if not TURSO_AUTH_TOKEN:
    logging.critical("FATAL: TURSO_AUTH_TOKEN environment variable not set.")

# Global synchronous libsql connection guarded by a threading.Lock
_conn = None
_db_lock = threading.Lock()

# In-memory cache for chat_settings to minimize remote reads
_chat_settings_cache: dict[int, dict] = {}

_CHAT_SETTINGS_BOOL_FIELDS = (
    "strict_mode",
    "ml_mode",
    "auto_reaction",
    "raid_protection",
    "welcome_enabled",
    "leave_enabled",
    "xp_enabled",
    "reputation_enabled",
    "xp_notifications",
    "username_required",
    "media_flood_protection",
    "private_warnings",
    "human_verify_enabled",
)

_DEFAULT_CHAT_SETTINGS = {
    "strict_mode": False,
    "ml_mode": False,
    "auto_reaction": False,
    "raid_protection": False,
    "link_mode": "normal",
    "welcome_enabled": True,
    "welcome_message": None,
    "welcome_auto_delete": 0,
    "leave_enabled": False,
    "leave_message": None,
    "leave_auto_delete": 0,
    "xp_enabled": False,
    "reputation_enabled": True,
    "xp_per_message": 1,
    "xp_cooldown": 60,
    "xp_notifications": True,
    "flood_threshold": 3,
    "flood_interval": 5,
    "raid_threshold": 10,
    "raid_window": 60,
    "spam_action": "warn",
    "username_required": False,
    "media_flood_protection": True,
    "private_warnings": False,
    "human_verify_enabled": False,
    "human_verify_interval_days": 1,
}


# ================= INTERNAL SYNC HELPERS =================

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _parse_dt(val) -> datetime | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Handle Postgres-style "+00" short offset (e.g. 2026-09-08 11:32:44.186312+00)
        if len(s) >= 3 and s[-3] in ("+", "-") and s[-2:].isdigit():
            s = s + ":00"
        try:
            dt = datetime.fromisoformat(s)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
    return None


def _get_conn_sync():
    global _conn
    if _conn is not None:
        return _conn
    url = os.environ.get("TURSO_DATABASE_URL")
    token = os.environ.get("TURSO_AUTH_TOKEN")
    if not url or not token:
        logging.error("Turso credentials missing (TURSO_DATABASE_URL / TURSO_AUTH_TOKEN).")
        return None
    try:
        _conn = libsql.connect(database=url, auth_token=token)
        logging.info("Connected to Turso database successfully.")
        return _conn
    except Exception as e:
        logging.error(f"Failed to connect to Turso database: {e}")
        return None


def _locked_exec(fn, *args, **kwargs):
    with _db_lock:
        conn = _get_conn_sync()
        if conn is None:
            return None
        return fn(conn, *args, **kwargs)


async def _run_db(fn, *args, default=None, **kwargs):
    res = await asyncio.to_thread(_locked_exec, fn, *args, **kwargs)
    return default if res is None else res


def _row_to_dict(cursor, row) -> dict | None:
    if row is None:
        return None
    cols = [desc[0] for desc in cursor.description]
    return dict(zip(cols, row))


def _rows_to_dicts(cursor, rows) -> list[dict]:
    if not rows:
        return []
    cols = [desc[0] for desc in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


def _ensure_columns_sync(conn, table_name: str, columns: list[tuple[str, str]]):
    cur = conn.execute(f"PRAGMA table_info({table_name})")
    existing = {row[1] for row in cur.fetchall()}
    for col_name, col_def in columns:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
    conn.commit()


async def close_db():
    """Closes the Turso database connection cleanly."""
    def _close():
        global _conn
        with _db_lock:
            if _conn is not None:
                try:
                    _conn.close()
                except Exception as e:
                    logging.warning(f"Error closing Turso connection: {e}")
                finally:
                    _conn = None
    await asyncio.to_thread(_close)


# ================= SCHEMA SETUP =================

def _seed_default_achievements_sync(conn):
    defaults = [
        ("first_msg", "First Blood", "Sent your first message in the group.", "🩸", 50),
        ("msg_100", "Chatterbox", "Sent 100 messages.", "🗣️", 200),
        ("msg_1000", "Veteran", "Sent 1,000 messages.", "🎖️", 1000),
        ("rep_10", "Helpful Hero", "Earned 10 Reputation points.", "🦸", 300),
        ("rep_50", "Community Pillar", "Earned 50 Reputation points.", "🏛️", 1000),
    ]
    for a_id, name, desc, icon, xp in defaults:
        conn.execute(
            """
            INSERT INTO achievements (id, name, description, icon, xp_reward)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (id) DO NOTHING
            """,
            (a_id, name, desc, icon, xp),
        )
    conn.commit()


def _setup_database_sync(conn):
    try:
        # 1. Chat Settings Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER PRIMARY KEY,
                strict_mode INTEGER DEFAULT 0,
                ml_mode INTEGER DEFAULT 0,
                auto_reaction INTEGER DEFAULT 0
            )
        """)

        # 2. Warnings Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS warnings (
                chat_id INTEGER,
                user_id INTEGER,
                count INTEGER DEFAULT 0,
                expiry TEXT,
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        # 3. User Activity Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_activity (
                chat_id INTEGER,
                user_id INTEGER,
                initial_count INTEGER DEFAULT 0,
                total_messages INTEGER DEFAULT 0,
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        # 4. Announcements Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                text TEXT,
                type TEXT,
                time_val TEXT,
                last_run TEXT DEFAULT (datetime('now'))
            )
        """)

        # 5. RSS Feeds Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rss_feeds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                feed_url TEXT,
                last_entry_id TEXT,
                target_chat_id INTEGER,
                UNIQUE (feed_url, target_chat_id)
            )
        """)

        # 6. Reputation Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reputation (
                user_id INTEGER PRIMARY KEY,
                points INTEGER DEFAULT 0
            )
        """)

        # 7. Bot Users Table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_users (
                user_id INTEGER PRIMARY KEY,
                first_seen TEXT DEFAULT (datetime('now'))
            )
        """)

        # 8. Audit Log
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT DEFAULT (datetime('now')),
                chat_id INTEGER NOT NULL,
                actor_id INTEGER,
                target_id INTEGER,
                action TEXT NOT NULL,
                reason TEXT,
                metadata TEXT DEFAULT '{}',
                result TEXT
            )
        """)

        # 9. Warning History
        conn.execute("""
            CREATE TABLE IF NOT EXISTS warning_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                warned_by INTEGER,
                reason TEXT,
                action_taken TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                expires_at TEXT
            )
        """)

        # 10. Trusted Users
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trusted_users (
                chat_id INTEGER,
                user_id INTEGER,
                trusted_by INTEGER NOT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        # 11. User XP
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_xp (
                chat_id INTEGER,
                user_id INTEGER,
                xp INTEGER DEFAULT 0,
                level INTEGER DEFAULT 1,
                last_xp_at TEXT,
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        # 12. Achievements
        conn.execute("""
            CREATE TABLE IF NOT EXISTS achievements (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                icon TEXT,
                xp_reward INTEGER DEFAULT 0
            )
        """)

        # 13. User Achievements
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_achievements (
                user_id INTEGER,
                achievement_id TEXT REFERENCES achievements(id),
                chat_id INTEGER,
                earned_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, achievement_id, chat_id)
            )
        """)

        # 14. Downloads
        conn.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                version TEXT NOT NULL,
                file_id TEXT,
                file_url TEXT,
                description TEXT,
                changelog TEXT,
                release_date TEXT DEFAULT (datetime('now')),
                download_count INTEGER DEFAULT 0,
                is_latest INTEGER DEFAULT 1,
                is_active INTEGER DEFAULT 1
            )
        """)

        # 15. Raid State
        conn.execute("""
            CREATE TABLE IF NOT EXISTS raid_state (
                chat_id INTEGER PRIMARY KEY,
                is_active INTEGER DEFAULT 0,
                activated_at TEXT,
                join_count INTEGER DEFAULT 0,
                expires_at TEXT
            )
        """)

        # 16. Member Events
        conn.execute("""
            CREATE TABLE IF NOT EXISTS member_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                timestamp TEXT DEFAULT (datetime('now'))
            )
        """)

        # 17. Reputation History
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reputation_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                giver_id INTEGER NOT NULL,
                receiver_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)

        # 18. Templates
        conn.execute("""
            CREATE TABLE IF NOT EXISTS templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                file_id TEXT,
                file_type TEXT NOT NULL,
                uploaded_by INTEGER,
                uploaded_at TEXT DEFAULT (datetime('now'))
            )
        """)

        # 19. Silent Group Inbox Log
        conn.execute("""
            CREATE TABLE IF NOT EXISTS group_messages (
                chat_id INTEGER NOT NULL,
                chat_title TEXT,
                msg_id INTEGER NOT NULL,
                user_id INTEGER,
                sender_name TEXT,
                username TEXT,
                text TEXT,
                media_type TEXT,
                reply_to_msg_id INTEGER,
                reply_to_preview TEXT,
                is_bot INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (chat_id, msg_id)
            )
        """)

        # 20. Dynamic Required Channels
        conn.execute("""
            CREATE TABLE IF NOT EXISTS required_channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT,
                invite_url TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                added_by INTEGER,
                added_at TEXT DEFAULT (datetime('now'))
            )
        """)

        # 21. Global Bot Key-Value Settings
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        # 22. Human Verification (Periodic Math Captcha)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS verified_users (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                verified_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        conn.commit()
        logging.info("Database tables verified/created.")

        # --- SCHEMA MIGRATIONS (SQLite PRAGMA table_info) ---
        _ensure_columns_sync(conn, "chat_settings", [
            ("auto_reaction", "INTEGER DEFAULT 0"),
            ("raid_protection", "INTEGER DEFAULT 0"),
            ("link_mode", "TEXT DEFAULT 'normal'"),
            ("welcome_enabled", "INTEGER DEFAULT 1"),
            ("welcome_message", "TEXT"),
            ("welcome_auto_delete", "INTEGER DEFAULT 0"),
            ("leave_enabled", "INTEGER DEFAULT 0"),
            ("leave_message", "TEXT"),
            ("xp_enabled", "INTEGER DEFAULT 0"),
            ("reputation_enabled", "INTEGER DEFAULT 1"),
            ("xp_per_message", "INTEGER DEFAULT 1"),
            ("xp_cooldown", "INTEGER DEFAULT 60"),
            ("xp_notifications", "INTEGER DEFAULT 1"),
            ("flood_threshold", "INTEGER DEFAULT 3"),
            ("flood_interval", "INTEGER DEFAULT 5"),
            ("raid_threshold", "INTEGER DEFAULT 10"),
            ("raid_window", "INTEGER DEFAULT 60"),
            ("spam_action", "TEXT DEFAULT 'warn'"),
            ("username_required", "INTEGER DEFAULT 0"),
            ("media_flood_protection", "INTEGER DEFAULT 1"),
            ("leave_auto_delete", "INTEGER DEFAULT 0"),
            ("private_warnings", "INTEGER DEFAULT 0"),
            ("human_verify_enabled", "INTEGER DEFAULT 0"),
            ("human_verify_interval_days", "INTEGER DEFAULT 1"),
        ])

        _seed_default_achievements_sync(conn)

        _ensure_columns_sync(conn, "user_activity", [
            ("total_messages", "INTEGER DEFAULT 0"),
            ("first_seen", "TEXT"),
        ])

        _ensure_columns_sync(conn, "reputation", [
            ("last_given_at", "TEXT"),
            ("daily_given", "INTEGER DEFAULT 0"),
        ])

        _ensure_columns_sync(conn, "rss_feeds", [
            ("template", "TEXT"),
            ("include_image", "INTEGER DEFAULT 0"),
        ])
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_rss_feeds_url_chat ON rss_feeds (feed_url, target_chat_id)"
        )
        conn.commit()

        _ensure_columns_sync(conn, "templates", [
            ("file_url", "TEXT"),
            ("version", "TEXT DEFAULT '1.0'"),
            ("changelog", "TEXT"),
            ("description", "TEXT"),
            ("is_active", "INTEGER DEFAULT 1"),
            ("require_sub", "INTEGER DEFAULT 1"),
            ("download_count", "INTEGER DEFAULT 0"),
            ("updated_at", "TEXT"),
        ])
        logging.info("Database schema migrations verified.")
    except Exception as e:
        logging.error(f"Error setting up database tables: {e}")


async def setup_database():
    """Runs on bot startup to create all necessary tables."""
    await _run_db(_setup_database_sync)


# ================= CHAT SETTINGS =================

def _normalize_chat_settings(row_dict: dict) -> dict:
    merged = _DEFAULT_CHAT_SETTINGS.copy()
    for k, v in row_dict.items():
        if k == "chat_id":
            merged[k] = v
        elif k in _CHAT_SETTINGS_BOOL_FIELDS:
            merged[k] = bool(v) if v is not None else merged.get(k, False)
        elif v is not None or k in merged:
            merged[k] = v
    return merged


async def get_chat_settings(chat_id: int) -> dict:
    cached = _chat_settings_cache.get(chat_id)
    if cached is not None:
        return cached.copy()

    def _op(conn):
        cur = conn.execute("SELECT * FROM chat_settings WHERE chat_id = ?", (chat_id,))
        row = _row_to_dict(cur, cur.fetchone())
        if row:
            normalized = _normalize_chat_settings(row)
            _chat_settings_cache[chat_id] = normalized
            return normalized.copy()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO chat_settings (chat_id) VALUES (?)",
                (chat_id,),
            )
            conn.commit()
        except Exception as e:
            logging.warning(f"Failed to insert default chat_settings for {chat_id}: {e}")
        default_copy = _DEFAULT_CHAT_SETTINGS.copy()
        _chat_settings_cache[chat_id] = default_copy
        return default_copy.copy()

    return await _run_db(_op, default=_DEFAULT_CHAT_SETTINGS.copy())


async def set_chat_setting(chat_id: int, setting_name: str, value):
    _VALID_SETTINGS = {
        "strict_mode", "ml_mode", "auto_reaction",
        "raid_protection", "link_mode", "welcome_enabled",
        "welcome_message", "welcome_auto_delete", "leave_enabled", "leave_message",
        "leave_auto_delete",
        "xp_enabled", "reputation_enabled", "xp_per_message", "xp_cooldown",
        "xp_notifications", "flood_threshold", "flood_interval",
        "raid_threshold", "raid_window", "spam_action",
        "username_required", "media_flood_protection",
        "private_warnings", "human_verify_enabled", "human_verify_interval_days",
    }
    if setting_name not in _VALID_SETTINGS:
        logging.error("Invalid setting name rejected: %s", setting_name)
        return

    db_val = (1 if value else 0) if isinstance(value, bool) else value

    def _op(conn):
        query = f"""
            INSERT INTO chat_settings (chat_id, {setting_name})
            VALUES (?, ?)
            ON CONFLICT (chat_id) DO UPDATE
            SET {setting_name} = excluded.{setting_name}
        """
        conn.execute(query, (chat_id, db_val))
        conn.commit()
        _chat_settings_cache.pop(chat_id, None)

    await _run_db(_op)


# ================= WARNING SYSTEM =================

async def add_warning_async(chat_id: int, user_id: int) -> tuple[int, datetime]:
    new_expiry = datetime.now(timezone.utc) + timedelta(days=1)
    new_expiry_iso = new_expiry.isoformat()

    def _op(conn):
        cur = conn.execute(
            """
            INSERT INTO warnings (chat_id, user_id, count, expiry)
            VALUES (?, ?, 1, ?)
            ON CONFLICT (chat_id, user_id) DO UPDATE
            SET count = warnings.count + 1,
                expiry = excluded.expiry
            RETURNING count, expiry
            """,
            (chat_id, user_id, new_expiry_iso),
        )
        row = _row_to_dict(cur, cur.fetchone())
        conn.commit()
        if not row:
            raise Exception("Failed to update warnings")
        return row["count"], _parse_dt(row["expiry"]) or new_expiry

    res = await _run_db(_op)
    if res is None:
        raise Exception("No DB connection")
    return res


async def add_warning_history_async(
    chat_id: int,
    user_id: int,
    warned_by: int = None,
    reason: str = None,
    action_taken: str = "warn",
):
    now_iso = _now_iso()
    exp_iso = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO warning_history (chat_id, user_id, warned_by, reason, action_taken, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, warned_by, reason, action_taken, now_iso, exp_iso),
        )
        conn.commit()

    await _run_db(_op)


async def get_warning_history_async(chat_id: int, user_id: int, limit: int = 5):
    def _op(conn):
        cur = conn.execute(
            """
            SELECT created_at, warned_by, reason, action_taken
            FROM warning_history
            WHERE chat_id = ? AND user_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (chat_id, user_id, limit),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["created_at"] = _parse_dt(r.get("created_at"))
        return rows

    return await _run_db(_op, default=[])


async def clear_warning_async(chat_id: int, user_id: int):
    def _op(conn):
        conn.execute(
            "DELETE FROM warnings WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        conn.commit()

    await _run_db(_op)


async def clean_expired_warnings_async():
    now_iso = _now_iso()

    def _op(conn):
        conn.execute("DELETE FROM warnings WHERE expiry < ?", (now_iso,))
        conn.commit()

    await _run_db(_op)


# ================= USER ACTIVITY & RANKS =================

async def get_user_initial_count(chat_id: int, user_id: int) -> int:
    def _op(conn):
        cur = conn.execute(
            "SELECT initial_count FROM user_activity WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = cur.fetchone()
        return row[0] if row and row[0] is not None else 0

    return await _run_db(_op, default=0)


async def increment_user_initial_count(chat_id: int, user_id: int, max_count: int):
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO user_activity (chat_id, user_id, initial_count, first_seen)
            VALUES (?, ?, 1, ?)
            ON CONFLICT (chat_id, user_id) DO UPDATE
            SET initial_count = MIN(user_activity.initial_count + 1, ?)
            WHERE user_activity.initial_count < ?
            """,
            (chat_id, user_id, now_iso, max_count, max_count),
        )
        conn.commit()

    await _run_db(_op)


# ================= ANALYTICS EVENTS =================

async def log_member_event(chat_id: int, user_id: int, event_type: str):
    """Logs an event like 'join', 'leave', 'spam_block', 'warning'."""
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO member_events (chat_id, user_id, event_type, timestamp)
            VALUES (?, ?, ?, ?)
            """,
            (chat_id, user_id, event_type, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def get_group_analytics_async(chat_id: int, days: int = 1) -> dict:
    """Returns analytics data for a specific group."""
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    def _op(conn):
        cur = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN event_type = 'join' THEN 1 ELSE 0 END), 0) AS joins,
                COALESCE(SUM(CASE WHEN event_type = 'leave' THEN 1 ELSE 0 END), 0) AS leaves,
                COALESCE(SUM(CASE WHEN event_type = 'spam_block' THEN 1 ELSE 0 END), 0) AS spam_blocks,
                COALESCE(SUM(CASE WHEN event_type = 'warning' THEN 1 ELSE 0 END), 0) AS warnings
            FROM member_events
            WHERE chat_id = ? AND timestamp >= ?
            """,
            (chat_id, cutoff_iso),
        )
        record = _row_to_dict(cur, cur.fetchone())

        cur2 = conn.execute(
            """
            SELECT COUNT(*) FROM member_events
            WHERE chat_id = ? AND event_type = 'message' AND timestamp >= ?
            """,
            (chat_id, cutoff_iso),
        )
        msg_row = cur2.fetchone()
        msg_today = msg_row[0] if msg_row else 0

        return {
            "joins": (record["joins"] or 0) if record else 0,
            "leaves": (record["leaves"] or 0) if record else 0,
            "spam_blocks": (record["spam_blocks"] or 0) if record else 0,
            "warnings": (record["warnings"] or 0) if record else 0,
            "messages": msg_today or 0,
        }

    return await _run_db(_op, default={})


async def get_user_profile_data(chat_id: int, user_id: int):
    """Fetches profile data for the /info command."""
    default_profile = {
        "total_messages": 0,
        "first_seen": None,
        "rep_points": 0,
        "warn_count": 0,
        "is_trusted": False,
    }

    def _op(conn):
        cur = conn.execute(
            """
            SELECT total_messages, initial_count, first_seen
            FROM user_activity WHERE chat_id = ? AND user_id = ?
            """,
            (chat_id, user_id),
        )
        row = _row_to_dict(cur, cur.fetchone())

        rep_row = conn.execute(
            "SELECT points FROM reputation WHERE user_id = ?", (user_id,)
        ).fetchone()
        warn_row = conn.execute(
            "SELECT count FROM warnings WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()
        trust_row = conn.execute(
            "SELECT 1 FROM trusted_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()

        return {
            "total_messages": (row["total_messages"] or 0) if row else 0,
            "first_seen": _parse_dt(row["first_seen"]) if row else None,
            "rep_points": (rep_row[0] or 0) if rep_row else 0,
            "warn_count": (warn_row[0] or 0) if warn_row else 0,
            "is_trusted": bool(trust_row),
        }

    return await _run_db(_op, default=default_profile)


# ================= ANNOUNCEMENT SCHEDULER =================

async def add_announcement(chat_id: int, text: str, type_: str, time_val: str) -> int:
    now_iso = _now_iso()

    def _op(conn):
        cur = conn.execute(
            """
            INSERT INTO announcements (chat_id, text, type, time_val, last_run)
            VALUES (?, ?, ?, ?, ?)
            RETURNING id
            """,
            (chat_id, text, type_, time_val, now_iso),
        )
        row = cur.fetchone()
        conn.commit()
        return row[0] if row else -1

    return await _run_db(_op, default=-1)


async def remove_announcement(ann_id: int):
    def _op(conn):
        conn.execute("DELETE FROM announcements WHERE id = ?", (ann_id,))
        conn.commit()

    await _run_db(_op)


async def get_all_announcements():
    def _op(conn):
        cur = conn.execute("SELECT * FROM announcements")
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["last_run"] = _parse_dt(r.get("last_run"))
        return rows

    return await _run_db(_op, default=[])


# ================= RSS FEEDS =================

async def get_rss_feeds():
    def _op(conn):
        cur = conn.execute("SELECT * FROM rss_feeds")
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            if "include_image" in r and r["include_image"] is not None:
                r["include_image"] = bool(r["include_image"])
        return rows

    return await _run_db(_op, default=[])


get_all_rss_feeds = get_rss_feeds


async def add_rss_feed(url: str, chat_id: int):
    def _op(conn):
        conn.execute(
            """
            INSERT INTO rss_feeds (feed_url, target_chat_id)
            VALUES (?, ?)
            ON CONFLICT (feed_url, target_chat_id) DO NOTHING
            """,
            (url, chat_id),
        )
        conn.commit()

    await _run_db(_op)


async def remove_rss_feed(url: str, chat_id: int):
    def _op(conn):
        conn.execute(
            "DELETE FROM rss_feeds WHERE feed_url = ? AND target_chat_id = ?",
            (url, chat_id),
        )
        conn.commit()

    await _run_db(_op)


async def update_rss_last_entry(feed_id: int, entry_id: str):
    def _op(conn):
        conn.execute(
            "UPDATE rss_feeds SET last_entry_id = ? WHERE id = ?",
            (entry_id, feed_id),
        )
        conn.commit()

    await _run_db(_op)


# ================= TRUSTED USERS =================

async def is_user_trusted(chat_id: int, user_id: int) -> bool:
    def _op(conn):
        row = conn.execute(
            "SELECT 1 FROM trusted_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()
        return bool(row)

    return await _run_db(_op, default=False)


async def add_trusted_user(chat_id: int, user_id: int, added_by: int):
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO trusted_users (chat_id, user_id, trusted_by, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            (chat_id, user_id, added_by, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def remove_trusted_user(chat_id: int, user_id: int):
    def _op(conn):
        conn.execute(
            "DELETE FROM trusted_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        conn.commit()

    await _run_db(_op)


# ================= XP SYSTEM =================

async def get_user_xp_data(chat_id: int, user_id: int):
    default_xp = {"xp": 0, "level": 1, "last_xp_at": None}

    def _op(conn):
        cur = conn.execute(
            """
            SELECT xp, level, last_xp_at
            FROM user_xp
            WHERE chat_id = ? AND user_id = ?
            """,
            (chat_id, user_id),
        )
        row = _row_to_dict(cur, cur.fetchone())
        if row:
            row["last_xp_at"] = _parse_dt(row.get("last_xp_at"))
            return row
        return default_xp.copy()

    return await _run_db(_op, default=default_xp)


async def update_user_xp(
    chat_id: int, user_id: int, new_xp: int, new_level: int, update_time: bool = True
):
    now_iso = _now_iso()

    def _op(conn):
        if update_time:
            conn.execute(
                """
                INSERT INTO user_xp (chat_id, user_id, xp, level, last_xp_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                    xp = excluded.xp,
                    level = excluded.level,
                    last_xp_at = excluded.last_xp_at
                """,
                (chat_id, user_id, new_xp, new_level, now_iso),
            )
        else:
            conn.execute(
                """
                INSERT INTO user_xp (chat_id, user_id, xp, level)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                    xp = excluded.xp,
                    level = excluded.level
                """,
                (chat_id, user_id, new_xp, new_level),
            )
        conn.commit()

    await _run_db(_op)


# ================= ACHIEVEMENTS SYSTEM =================

async def seed_default_achievements():
    await _run_db(_seed_default_achievements_sync)


async def get_user_achievements(chat_id: int, user_id: int):
    def _op(conn):
        cur = conn.execute(
            """
            SELECT a.id, a.name, a.description, a.icon, a.xp_reward, ua.earned_at
            FROM user_achievements ua
            JOIN achievements a ON ua.achievement_id = a.id
            WHERE ua.chat_id = ? AND ua.user_id = ?
            ORDER BY ua.earned_at DESC
            """,
            (chat_id, user_id),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["earned_at"] = _parse_dt(r.get("earned_at"))
        return rows

    return await _run_db(_op, default=[])


async def award_achievement(chat_id: int, user_id: int, achievement_id: int) -> bool:
    """Returns True if newly awarded, False if they already had it."""
    now_iso = _now_iso()

    def _op(conn):
        try:
            conn.execute(
                """
                INSERT INTO user_achievements (chat_id, user_id, achievement_id, earned_at)
                VALUES (?, ?, ?, ?)
                """,
                (chat_id, user_id, achievement_id, now_iso),
            )
            conn.commit()
            return True
        except Exception as e:
            msg = str(e).lower()
            if "unique" in msg or "constraint" in msg:
                return False
            logging.error(f"Error awarding achievement: {e}")
            return False

    return await _run_db(_op, default=False)


# ================= REPUTATION SYSTEM =================

async def check_reputation_limits(giver_id: int, receiver_id: int) -> str | None:
    """Returns an error message if limits are exceeded, else None."""
    now = datetime.now(timezone.utc)
    five_min_ago = (now - timedelta(minutes=5)).isoformat()
    one_day_ago = (now - timedelta(days=1)).isoformat()

    def _op(conn):
        row1 = conn.execute(
            """
            SELECT COUNT(*) FROM reputation_history
            WHERE giver_id = ? AND receiver_id = ? AND created_at >= ?
            """,
            (giver_id, receiver_id, five_min_ago),
        ).fetchone()
        if row1 and row1[0] > 0:
            return "You must wait 5 minutes before giving reputation to this user again."

        row2 = conn.execute(
            """
            SELECT COUNT(*) FROM reputation_history
            WHERE giver_id = ? AND created_at >= ?
            """,
            (giver_id, one_day_ago),
        ).fetchone()
        if row2 and row2[0] >= 3:
            return "You have reached your daily limit of 3 reputation points."

        return None

    return await _run_db(_op, default="Database unavailable.")


async def add_reputation(giver_id: int, receiver_id: int, chat_id: int, points: int = 1):
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO reputation (user_id, points) VALUES (?, ?)
            ON CONFLICT (user_id) DO UPDATE SET points = reputation.points + excluded.points
            """,
            (receiver_id, points),
        )
        conn.execute(
            """
            INSERT INTO reputation_history (giver_id, receiver_id, chat_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (giver_id, receiver_id, chat_id, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def get_top_reputation(chat_id: int | None = None, limit=10, offset=0):
    def _op(conn):
        if chat_id is not None:
            cur = conn.execute(
                """
                SELECT r.user_id, r.points
                FROM reputation r
                INNER JOIN user_activity ua ON ua.user_id = r.user_id AND ua.chat_id = ?
                ORDER BY r.points DESC
                LIMIT ? OFFSET ?
                """,
                (chat_id, limit, offset),
            )
        else:
            cur = conn.execute(
                "SELECT user_id, points FROM reputation ORDER BY points DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
        return _rows_to_dicts(cur, cur.fetchall())

    return await _run_db(_op, default=[])


async def get_top_xp(chat_id: int, limit=10, offset=0):
    def _op(conn):
        cur = conn.execute(
            "SELECT user_id, xp, level FROM user_xp WHERE chat_id = ? ORDER BY xp DESC LIMIT ? OFFSET ?",
            (chat_id, limit, offset),
        )
        return _rows_to_dicts(cur, cur.fetchall())

    return await _run_db(_op, default=[])


async def get_top_messages(chat_id: int, limit=10, offset=0):
    def _op(conn):
        cur = conn.execute(
            "SELECT user_id, total_messages FROM user_activity WHERE chat_id = ? ORDER BY total_messages DESC LIMIT ? OFFSET ?",
            (chat_id, limit, offset),
        )
        return _rows_to_dicts(cur, cur.fetchall())

    return await _run_db(_op, default=[])


# ================= BROADCAST / PRIVATE USERS =================

async def log_private_user(user_id: int):
    """Logs a user who has started the bot in private."""
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            "INSERT INTO bot_users (user_id, first_seen) VALUES (?, ?) ON CONFLICT (user_id) DO NOTHING",
            (user_id, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def get_all_bot_users():
    """Fetches all users for broadcast."""
    def _op(conn):
        cur = conn.execute("SELECT user_id FROM bot_users")
        return _rows_to_dicts(cur, cur.fetchall())

    return await _run_db(_op, default=[])


# ================= ADMIN SETTERS =================

async def increment_total_messages(chat_id: int, user_id: int):
    """Increments the total message count for a user (for Ranking)."""
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO user_activity (chat_id, user_id, total_messages, first_seen)
            VALUES (?, ?, 1, ?)
            ON CONFLICT (chat_id, user_id) DO UPDATE SET total_messages = user_activity.total_messages + 1
            """,
            (chat_id, user_id, now_iso),
        )
        conn.commit()

    await _run_db(_op)


# ================= BOT SETTINGS & REQUIRED CHANNELS =================

async def get_bot_setting(key: str, default: str | None = None) -> str | None:
    def _op(conn):
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row and row[0] is not None else default

    return await _run_db(_op, default=default)


async def set_bot_setting(key: str, value: str):
    def _op(conn):
        conn.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )
        conn.commit()

    await _run_db(_op)


async def get_default_file_name() -> str:
    return (await get_bot_setting("default_file", "default")) or "default"


async def set_default_file_name(name: str):
    await set_bot_setting("default_file", name.strip().lower())


async def seed_required_channels(channel_data: dict):
    """Seeds required_channels from config.CHANNEL_DATA once on first boot."""
    seeded = await get_bot_setting("channels_seeded")
    if seeded == "true":
        return

    now_iso = _now_iso()

    def _op(conn):
        row = conn.execute("SELECT COUNT(*) FROM required_channels").fetchone()
        count = row[0] if row else 0
        if count == 0 and channel_data:
            for ch_id, url in channel_data.items():
                title = url.rstrip("/").split("/")[-1]
                conn.execute(
                    """
                    INSERT INTO required_channels (chat_id, title, invite_url, is_active, added_at)
                    VALUES (?, ?, ?, 1, ?)
                    ON CONFLICT (chat_id) DO NOTHING
                    """,
                    (int(ch_id), title, url, now_iso),
                )
        conn.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES ('channels_seeded', 'true')
            ON CONFLICT (key) DO UPDATE SET value = 'true'
            """
        )
        conn.commit()

    await _run_db(_op)


async def get_required_channels(active_only: bool = False) -> list:
    def _op(conn):
        if active_only:
            cur = conn.execute(
                "SELECT * FROM required_channels WHERE is_active = 1 ORDER BY added_at ASC"
            )
        else:
            cur = conn.execute("SELECT * FROM required_channels ORDER BY added_at ASC")
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["is_active"] = bool(r.get("is_active"))
            r["added_at"] = _parse_dt(r.get("added_at"))
        return rows

    return await _run_db(_op, default=[])


async def add_required_channel(chat_id: int, title: str, invite_url: str, added_by: int):
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO required_channels (chat_id, title, invite_url, is_active, added_by, added_at)
            VALUES (?, ?, ?, 1, ?, ?)
            ON CONFLICT (chat_id) DO UPDATE
            SET title = excluded.title, invite_url = excluded.invite_url, is_active = 1
            """,
            (chat_id, title, invite_url, added_by, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def toggle_required_channel(chat_id: int) -> bool | None:
    def _op(conn):
        cur = conn.execute(
            """
            UPDATE required_channels
            SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END
            WHERE chat_id = ?
            RETURNING is_active
            """,
            (chat_id,),
        )
        row = cur.fetchone()
        conn.commit()
        return bool(row[0]) if row else None

    return await _run_db(_op, default=None)


async def remove_required_channel(chat_id: int):
    def _op(conn):
        conn.execute("DELETE FROM required_channels WHERE chat_id = ?", (chat_id,))
        conn.commit()

    await _run_db(_op)


async def update_required_channel(old_chat_id: int, new_chat_id: int, title: str, invite_url: str):
    def _op(conn):
        if old_chat_id == new_chat_id:
            conn.execute(
                "UPDATE required_channels SET title = ?, invite_url = ? WHERE chat_id = ?",
                (title, invite_url, old_chat_id),
            )
        else:
            row = conn.execute(
                "SELECT is_active, added_by, added_at FROM required_channels WHERE chat_id = ?",
                (old_chat_id,),
            ).fetchone()
            is_active = row[0] if row else 1
            added_by = row[1] if row else None
            added_at = row[2] if row else _now_iso()
            conn.execute("DELETE FROM required_channels WHERE chat_id = ?", (old_chat_id,))
            conn.execute(
                """
                INSERT INTO required_channels (chat_id, title, invite_url, is_active, added_by, added_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (chat_id) DO UPDATE SET
                    title = excluded.title,
                    invite_url = excluded.invite_url
                """,
                (new_chat_id, title, invite_url, is_active, added_by, added_at),
            )
        conn.commit()

    await _run_db(_op)


# ================= TEMPLATES & FILE MANAGEMENT =================

def _normalize_template_row(r: dict) -> dict:
    r["is_active"] = bool(r.get("is_active", 1))
    r["require_sub"] = bool(r.get("require_sub", 1))
    r["uploaded_at"] = _parse_dt(r.get("uploaded_at"))
    r["updated_at"] = _parse_dt(r.get("updated_at"))
    return r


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
    clean_name = name.strip().lower()
    ver = (version or "1.0").strip()
    now_iso = _now_iso()
    req_sub_int = 1 if require_sub else 0

    def _op(conn):
        conn.execute(
            """
            INSERT INTO templates (
                name, file_id, file_type, file_url, version, changelog,
                description, is_active, require_sub, uploaded_by, uploaded_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT (name) DO UPDATE SET
                file_id = excluded.file_id,
                file_type = excluded.file_type,
                file_url = excluded.file_url,
                version = excluded.version,
                changelog = COALESCE(excluded.changelog, templates.changelog),
                description = COALESCE(excluded.description, templates.description),
                uploaded_by = excluded.uploaded_by,
                uploaded_at = excluded.uploaded_at,
                updated_at = excluded.updated_at
            """,
            (
                clean_name,
                file_id,
                file_type,
                file_url,
                ver,
                changelog,
                description,
                req_sub_int,
                user_id,
                now_iso,
                now_iso,
            ),
        )
        conn.execute("UPDATE downloads SET is_latest = 0 WHERE name = ?", (clean_name,))
        conn.execute(
            """
            INSERT INTO downloads (name, version, file_id, file_url, description, changelog, release_date, is_latest, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1)
            """,
            (clean_name, ver, file_id, file_url, description, changelog, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def get_template(name: str) -> dict | None:
    clean_name = name.strip().lower()

    def _op(conn):
        cur = conn.execute("SELECT * FROM templates WHERE name = ?", (clean_name,))
        row = _row_to_dict(cur, cur.fetchone())
        return _normalize_template_row(row) if row else None

    return await _run_db(_op, default=None)


async def get_all_templates(active_only: bool = False) -> list:
    def _op(conn):
        if active_only:
            cur = conn.execute(
                """
                SELECT * FROM templates
                WHERE is_active = 1
                ORDER BY (updated_at IS NULL) ASC, updated_at DESC, uploaded_at DESC
                """
            )
        else:
            cur = conn.execute(
                """
                SELECT * FROM templates
                ORDER BY (updated_at IS NULL) ASC, updated_at DESC, uploaded_at DESC
                """
            )
        rows = _rows_to_dicts(cur, cur.fetchall())
        return [_normalize_template_row(r) for r in rows]

    return await _run_db(_op, default=[])


async def update_template_field(name: str, field: str, value):
    allowed = {"is_active", "require_sub", "version", "changelog", "description"}
    if field not in allowed:
        logging.error("Rejected invalid template field: %s", field)
        return
    clean_name = name.strip().lower()
    db_val = (1 if value else 0) if isinstance(value, bool) else value
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            f"UPDATE templates SET {field} = ?, updated_at = ? WHERE name = ?",
            (db_val, now_iso, clean_name),
        )
        if field in ("version", "changelog"):
            conn.execute(
                f"UPDATE downloads SET {field} = ? WHERE name = ? AND is_latest = 1",
                (db_val, clean_name),
            )
        conn.commit()

    await _run_db(_op)


async def delete_template(name: str):
    clean_name = name.strip().lower()

    def _op(conn):
        conn.execute("DELETE FROM templates WHERE name = ?", (clean_name,))
        conn.execute("UPDATE downloads SET is_active = 0 WHERE name = ?", (clean_name,))
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key = 'default_file'"
        ).fetchone()
        current_default = row[0] if row else None
        if current_default and current_default.strip().lower() == clean_name:
            newest_row = conn.execute(
                """
                SELECT name FROM templates
                WHERE is_active = 1
                ORDER BY (updated_at IS NULL) ASC, updated_at DESC, name ASC
                LIMIT 1
                """
            ).fetchone()
            newest = newest_row[0] if newest_row else None
            if newest:
                conn.execute(
                    """
                    INSERT INTO bot_settings (key, value) VALUES ('default_file', ?)
                    ON CONFLICT (key) DO UPDATE SET value = excluded.value
                    """,
                    (newest,),
                )
            else:
                conn.execute("DELETE FROM bot_settings WHERE key = 'default_file'")
        conn.commit()

    await _run_db(_op)


# ================= DOWNLOAD STATISTICS =================

async def increment_download_count(name: str):
    clean_name = name.strip().lower()

    def _op(conn):
        conn.execute(
            "UPDATE templates SET download_count = COALESCE(download_count, 0) + 1 WHERE name = ?",
            (clean_name,),
        )
        conn.execute(
            "UPDATE downloads SET download_count = download_count + 1 WHERE name = ? AND is_latest = 1",
            (clean_name,),
        )
        conn.commit()

    await _run_db(_op)


async def get_download_stats() -> list:
    def _op(conn):
        cur = conn.execute(
            """
            SELECT name, version, download_count, release_date, is_latest
            FROM downloads
            WHERE is_active = 1
            ORDER BY name, release_date DESC
            """
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["is_latest"] = bool(r.get("is_latest"))
            r["release_date"] = _parse_dt(r.get("release_date"))
        return rows

    return await _run_db(_op, default=[])


async def get_download_versions(name: str) -> list:
    clean_name = name.strip().lower()

    def _op(conn):
        cur = conn.execute(
            """
            SELECT version, download_count, release_date, changelog, is_latest
            FROM downloads
            WHERE name = ? AND is_active = 1
            ORDER BY release_date DESC
            """,
            (clean_name,),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["is_latest"] = bool(r.get("is_latest"))
            r["release_date"] = _parse_dt(r.get("release_date"))
        return rows

    return await _run_db(_op, default=[])


async def get_total_downloads() -> int:
    def _op(conn):
        row = conn.execute(
            "SELECT COALESCE(SUM(download_count), 0) FROM templates"
        ).fetchone()
        return (row[0] or 0) if row else 0

    return await _run_db(_op, default=0)


# ================= AI ASSISTANT DATA =================

async def get_user_analysis_data(chat_id: int, user_id: int) -> dict:
    """Aggregates all data about a user for the AI assistant analysis."""
    cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()

    def _op(conn):
        cur_p = conn.execute(
            "SELECT total_messages, initial_count, first_seen FROM user_activity WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        profile = _row_to_dict(cur_p, cur_p.fetchone())

        rep_row = conn.execute(
            "SELECT points FROM reputation WHERE user_id = ?", (user_id,)
        ).fetchone()

        cur_w = conn.execute(
            "SELECT count, expiry FROM warnings WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        warn = _row_to_dict(cur_w, cur_w.fetchone())

        warn_hist_row = conn.execute(
            "SELECT COUNT(*) FROM warning_history WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()

        cur_rw = conn.execute(
            """
            SELECT reason, action_taken, created_at FROM warning_history
            WHERE chat_id = ? AND user_id = ? ORDER BY created_at DESC LIMIT 5
            """,
            (chat_id, user_id),
        )
        recent_warnings = _rows_to_dicts(cur_rw, cur_rw.fetchall())
        for rw in recent_warnings:
            rw["created_at"] = _parse_dt(rw.get("created_at"))

        is_trusted = conn.execute(
            "SELECT 1 FROM trusted_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()

        cur_xp = conn.execute(
            "SELECT xp, level FROM user_xp WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        xp_data = _row_to_dict(cur_xp, cur_xp.fetchone())

        cur_ra = conn.execute(
            """
            SELECT action, reason, result, timestamp FROM audit_log
            WHERE chat_id = ? AND target_id = ? ORDER BY timestamp DESC LIMIT 5
            """,
            (chat_id, user_id),
        )
        recent_actions = _rows_to_dicts(cur_ra, cur_ra.fetchall())
        for ra in recent_actions:
            ra["timestamp"] = _parse_dt(ra.get("timestamp"))

        msg_24h_row = conn.execute(
            """
            SELECT COUNT(*) FROM member_events
            WHERE chat_id = ? AND user_id = ? AND event_type = 'message' AND timestamp >= ?
            """,
            (chat_id, user_id, cutoff_24h),
        ).fetchone()

        return {
            "total_messages": (profile["total_messages"] or 0) if profile else 0,
            "first_seen": _parse_dt(profile["first_seen"]) if profile else None,
            "rep_points": (rep_row[0] or 0) if rep_row else 0,
            "warn_count": (warn["count"] or 0) if warn else 0,
            "warn_expiry": _parse_dt(warn["expiry"]) if warn else None,
            "total_warnings_ever": (warn_hist_row[0] or 0) if warn_hist_row else 0,
            "recent_warnings": recent_warnings,
            "is_trusted": bool(is_trusted),
            "xp": (xp_data["xp"] or 0) if xp_data else 0,
            "level": (xp_data["level"] or 1) if xp_data else 1,
            "recent_actions": recent_actions,
            "messages_24h": (msg_24h_row[0] or 0) if msg_24h_row else 0,
        }

    return await _run_db(_op, default={})


async def set_message_count(chat_id: int, user_id: int, count: int):
    """Manually sets the message count for a user in a specific group."""
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO user_activity (chat_id, user_id, total_messages, first_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (chat_id, user_id) DO UPDATE SET total_messages = excluded.total_messages
            """,
            (chat_id, user_id, count, now_iso),
        )
        conn.commit()

    await _run_db(_op)


async def set_reputation(user_id: int, points: int):
    """Manually sets the reputation points for a user."""
    def _op(conn):
        conn.execute(
            """
            INSERT INTO reputation (user_id, points) VALUES (?, ?)
            ON CONFLICT (user_id) DO UPDATE SET points = excluded.points
            """,
            (user_id, points),
        )
        conn.commit()

    await _run_db(_op)


async def get_user_reputation_rank(user_id: int) -> tuple[str, int]:
    """Gets a user's rank position and total points using SQL RANK()."""
    def _op(conn):
        cur = conn.execute(
            """
            SELECT rank_pos, points FROM (
                SELECT user_id, points,
                    RANK() OVER (ORDER BY points DESC) AS rank_pos
                FROM reputation
            ) ranked
            WHERE user_id = ?
            """,
            (user_id,),
        )
        row = _row_to_dict(cur, cur.fetchone())
        if row:
            return f"No. {row['rank_pos']}", row["points"]
        return "Unranked", 0

    return await _run_db(_op, default=("Unranked", 0))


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
    now_iso = _now_iso()
    is_bot_int = 1 if is_bot else 0

    def _op(conn):
        conn.execute(
            """
            INSERT INTO group_messages (
                chat_id, chat_title, msg_id, user_id, sender_name, username,
                text, media_type, reply_to_msg_id, reply_to_preview, is_bot, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (chat_id, msg_id) DO UPDATE
            SET text = excluded.text,
                chat_title = excluded.chat_title,
                media_type = COALESCE(excluded.media_type, group_messages.media_type)
            """,
            (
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
                is_bot_int,
                now_iso,
            ),
        )
        conn.execute(
            """
            DELETE FROM group_messages
            WHERE chat_id = ?
              AND msg_id NOT IN (
                  SELECT msg_id FROM group_messages
                  WHERE chat_id = ?
                  ORDER BY msg_id DESC
                  LIMIT 100
              )
            """,
            (chat_id, chat_id),
        )
        conn.commit()

    await _run_db(_op)


async def update_logged_message_text(chat_id: int, msg_id: int, new_text: str):
    def _op(conn):
        conn.execute(
            "UPDATE group_messages SET text = ? WHERE chat_id = ? AND msg_id = ?",
            (new_text, chat_id, msg_id),
        )
        conn.commit()

    await _run_db(_op)


async def get_recent_groups():
    def _op(conn):
        cur = conn.execute(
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
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["last_activity"] = _parse_dt(r.get("last_activity"))
        return rows

    return await _run_db(_op, default=[])


async def get_recent_group_messages(chat_id: int, limit: int = 80):
    def _op(conn):
        cur = conn.execute(
            """
            SELECT msg_id, user_id, sender_name, username, text, media_type,
                   reply_to_msg_id, reply_to_preview, is_bot, created_at
            FROM group_messages
            WHERE chat_id = ?
            ORDER BY msg_id DESC
            LIMIT ?
            """,
            (chat_id, limit),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["is_bot"] = bool(r.get("is_bot"))
            r["created_at"] = _parse_dt(r.get("created_at"))
        return list(reversed(rows))

    return await _run_db(_op, default=[])


async def delete_logged_message(chat_id: int, msg_id: int):
    def _op(conn):
        conn.execute(
            "DELETE FROM group_messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        )
        conn.commit()

    await _run_db(_op)


async def get_user_id_by_username(chat_id: int, username: str):
    """Resolves a @username to a user_id from recent group_messages."""
    if not username:
        return None
    clean_username = username.lstrip("@")

    def _op(conn):
        row = conn.execute(
            """
            SELECT user_id FROM group_messages
            WHERE chat_id = ? AND LOWER(username) = LOWER(?)
            ORDER BY msg_id DESC LIMIT 1
            """,
            (chat_id, clean_username),
        ).fetchone()
        return row[0] if row else None

    return await _run_db(_op, default=None)


async def prune_old_member_events(days: int = 90):
    """Prunes member_events older than the specified number of days."""
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    def _op(conn):
        conn.execute("DELETE FROM member_events WHERE timestamp < ?", (cutoff_iso,))
        conn.commit()

    await _run_db(_op)


async def prune_old_logs(days: int = 45):
    """Prunes audit_log, member_events, and warning_history older than `days` days."""
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    def _op(conn):
        conn.execute("DELETE FROM audit_log WHERE timestamp < ?", (cutoff_iso,))
        conn.execute("DELETE FROM member_events WHERE timestamp < ?", (cutoff_iso,))
        conn.execute("DELETE FROM warning_history WHERE created_at < ?", (cutoff_iso,))
        conn.commit()

    await _run_db(_op)


# ================= AUDIT LOG & RAID STATE HELPERS =================

async def log_audit_action(
    chat_id: int,
    actor_id: int | None,
    target_id: int | None,
    action: str,
    reason: str | None = None,
    metadata: dict | None = None,
    result: str = "success",
):
    meta_json = json.dumps(metadata) if metadata else "{}"
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO audit_log (timestamp, chat_id, actor_id, target_id, action, reason, metadata, result)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (now_iso, chat_id, actor_id, target_id, action, reason, meta_json, result),
        )
        conn.commit()

    await _run_db(_op)


async def get_audit_logs(chat_id: int, limit: int = 10) -> list[dict]:
    def _op(conn):
        cur = conn.execute(
            """
            SELECT timestamp, actor_id, target_id, action, reason, result
            FROM audit_log
            WHERE chat_id = ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (chat_id, limit),
        )
        rows = _rows_to_dicts(cur, cur.fetchall())
        for r in rows:
            r["timestamp"] = _parse_dt(r.get("timestamp"))
        return rows

    return await _run_db(_op, default=[])


async def get_raid_state(chat_id: int) -> dict | None:
    def _op(conn):
        cur = conn.execute(
            "SELECT is_active, activated_at, join_count, expires_at FROM raid_state WHERE chat_id = ?",
            (chat_id,),
        )
        row = _row_to_dict(cur, cur.fetchone())
        if not row:
            return None
        row["is_active"] = bool(row.get("is_active"))
        row["activated_at"] = _parse_dt(row.get("activated_at"))
        row["expires_at"] = _parse_dt(row.get("expires_at"))
        return row

    return await _run_db(_op, default=None)


async def set_raid_state(
    chat_id: int,
    is_active: bool,
    join_count: int | None = None,
    expires_at: datetime | None = None,
):
    now_iso = _now_iso()
    exp_iso = _to_iso(expires_at)
    active_int = 1 if is_active else 0

    def _op(conn):
        if join_count is not None or expires_at is not None:
            conn.execute(
                """
                INSERT INTO raid_state (chat_id, is_active, activated_at, join_count, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (chat_id) DO UPDATE SET
                    is_active = excluded.is_active,
                    activated_at = excluded.activated_at,
                    join_count = COALESCE(excluded.join_count, raid_state.join_count),
                    expires_at = COALESCE(excluded.expires_at, raid_state.expires_at)
                """,
                (chat_id, active_int, now_iso, join_count, exp_iso),
            )
        else:
            conn.execute(
                """
                INSERT INTO raid_state (chat_id, is_active, activated_at)
                VALUES (?, ?, ?)
                ON CONFLICT (chat_id) DO UPDATE SET
                    is_active = excluded.is_active,
                    activated_at = excluded.activated_at
                """,
                (chat_id, active_int, now_iso),
            )
        conn.commit()

    await _run_db(_op)


async def clear_raid_state(chat_id: int):
    def _op(conn):
        conn.execute(
            "UPDATE raid_state SET is_active = 0 WHERE chat_id = ?",
            (chat_id,),
        )
        conn.commit()

    await _run_db(_op)


# ================= HUMAN VERIFICATION (MATH CAPTCHA) =================

async def is_user_human_verified(chat_id: int, user_id: int, interval_days: int = 1) -> bool:
    """Returns True if the user verified within the last `interval_days` days."""
    days = max(1, int(interval_days or 1))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    def _op(conn):
        row = conn.execute(
            "SELECT verified_at FROM verified_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()
        if not row or not row[0]:
            return False
        verified_dt = _parse_dt(row[0])
        if not verified_dt:
            return False
        return verified_dt >= cutoff

    return await _run_db(_op, default=False)


async def mark_user_human_verified(chat_id: int, user_id: int):
    """Records or refreshes a user's human verification timestamp."""
    now_iso = _now_iso()

    def _op(conn):
        conn.execute(
            """
            INSERT INTO verified_users (chat_id, user_id, verified_at)
            VALUES (?, ?, ?)
            ON CONFLICT (chat_id, user_id) DO UPDATE SET
                verified_at = excluded.verified_at
            """,
            (chat_id, user_id, now_iso),
        )
        conn.commit()

    await _run_db(_op)
