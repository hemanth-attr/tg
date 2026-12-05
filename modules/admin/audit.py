import json
import logging
from typing import Optional, Any
import database as db

logger = logging.getLogger(__name__)

async def log_action(
    chat_id: int,
    actor_id: Optional[int],
    target_id: Optional[int],
    action: str,
    reason: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    result: str = "success"
):
    """
    Records an action into the audit_log table.
    """
    pool = await db.get_pool()
    if not pool:
        logger.error("Failed to get database pool for audit log.")
        return

    meta_json = json.dumps(metadata) if metadata else "{}"
    
    query = """
        INSERT INTO audit_log 
        (chat_id, actor_id, target_id, action, reason, metadata, result)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
    """
    
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                query,
                chat_id, actor_id, target_id, action, reason, meta_json, result
            )
    except Exception as e:
        logger.error(f"Error writing to audit log: {e}")

async def get_audit_logs(chat_id: int, limit: int = 10):
    """
    Retrieves recent audit logs for a chat.
    """
    pool = await db.get_pool()
    if not pool:
        return []
        
    query = """
        SELECT timestamp, actor_id, target_id, action, reason, result
        FROM audit_log
        WHERE chat_id = $1
        ORDER BY timestamp DESC
        LIMIT $2
    """
    
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(query, chat_id, limit)
            return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"Error reading audit log: {e}")
        return []
