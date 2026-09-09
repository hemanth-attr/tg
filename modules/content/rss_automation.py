import logging
import feedparser
from telegram.ext import ContextTypes
import database as db

logger = logging.getLogger(__name__)

async def check_rss_feeds(context: ContextTypes.DEFAULT_TYPE):
    """
    Periodic job to fetch RSS feeds and post new entries to target chats.
    """
    logger.info("Running scheduled RSS check...")
    feeds = await db.get_all_rss_feeds()
    if not feeds:
        return
        
    for feed in feeds:
        feed_id = feed['id']
        feed_url = feed['feed_url']
        last_entry_id = feed['last_entry_id']
        target_chat_id = feed['target_chat_id']
        
        try:
            parsed = feedparser.parse(feed_url)
            
            if not parsed.entries:
                continue
                
            latest_entry = parsed.entries[0]
            entry_id = latest_entry.get('id', latest_entry.get('link', ''))
            
            if not entry_id:
                continue
                
            if entry_id != last_entry_id:
                # We found a new entry!
                title = latest_entry.get('title', 'New Update')
                link = latest_entry.get('link', feed_url)
                
                msg = f"📰 <b>{title}</b>\n\n🔗 <a href='{link}'>Read More</a>"
                
                try:
                    await context.bot.send_message(
                        chat_id=target_chat_id,
                        text=msg,
                        parse_mode="HTML"
                    )
                    # Update DB with new last_entry_id
                    await db.update_rss_last_entry(feed_id, entry_id)
                    logger.info(f"Posted new RSS entry to {target_chat_id}")
                except Exception as e:
                    logger.error(f"Failed to post RSS update to {target_chat_id}: {e}")
                    
        except Exception as e:
            logger.error(f"Failed to parse feed {feed_url}: {e}")
