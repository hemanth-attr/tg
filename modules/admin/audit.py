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
    try:
        await db.log_audit_action(
            chat_id=chat_id,
            actor_id=actor_id,
            target_id=target_id,
            action=action,
            reason=reason,
            metadata=metadata,
            result=result,
        )
    except Exception as e:
        logger.error(f"Error writing to audit log: {e}")


async def get_audit_logs(chat_id: int, limit: int = 10):
    """
    Retrieves recent audit logs for a chat.
    """
    try:
        return await db.get_audit_logs(chat_id, limit=limit)
    except Exception as e:
        logger.error(f"Error reading audit log: {e}")
        return []
