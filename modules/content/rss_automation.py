import html
import logging
import asyncio
import httpx
import feedparser
from telegram.ext import ContextTypes
from telegram.constants import ParseMode
import database as db

logger = logging.getLogger(__name__)

def _extract_image_url(entry) -> str | None:
    """Attempts to extract an image/thumbnail URL from an RSS entry."""
    # 1. Check media_content (common in many feeds)
    media = entry.get('media_content', [])
    for m in media:
        if m.get('medium') == 'image' or (m.get('type', '').startswith('image')):
            return m.get('url')
    
    # 2. Check media_thumbnail
    thumbnails = entry.get('media_thumbnail', [])
    if thumbnails:
        return thumbnails[0].get('url')
    
    # 3. Check enclosures
    enclosures = entry.get('enclosures', [])
    for enc in enclosures:
        if enc.get('type', '').startswith('image'):
            return enc.get('href') or enc.get('url')
    
    # 4. Try to find <img> in summary/content
    summary = entry.get('summary', '') or entry.get('description', '')
    if '<img' in summary:
        import re
        img_match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', summary)
        if img_match:
            return img_match.group(1)
    
    return None

def _extract_categories(entry) -> list[str]:
    """Extracts category/tag names from an RSS entry."""
    tags = entry.get('tags', [])
    return [t.get('term', '') for t in tags if t.get('term')]

def _clean_html(text: str) -> str:
    """Removes HTML tags and cleans up description text."""
    import re
    clean = re.sub(r'<[^>]+>', '', text)
    clean = clean.replace('&nbsp;', ' ').replace('&amp;', '&')
    clean = clean.replace('&lt;', '<').replace('&gt;', '>')
    clean = clean.strip()
    # Limit length
    if len(clean) > 200:
        clean = clean[:200] + "..."
    return clean

def _format_rich_post(entry, feed_template: str | None = None) -> str:
    """Formats an RSS entry into a rich Telegram post."""
    title = html.escape(entry.get('title', 'New Update'))
    link = entry.get('link', '')
    
    # Extract description
    raw_desc = entry.get('summary', '') or entry.get('description', '')
    description = _clean_html(raw_desc) if raw_desc else ""
    
    # Extract categories
    categories = _extract_categories(entry)
    cat_text = " • ".join([f"#{html.escape(c.replace(' ', '_'))}" for c in categories[:4]]) if categories else ""
    
    # Extract publish date
    published = entry.get('published', '') or entry.get('updated', '')
    date_text = ""
    if published:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(published)
            date_text = dt.strftime("%d %b %Y")
        except Exception:
            date_text = published[:20]
    
    # Extract author
    author = entry.get('author', '')
    
    # If custom template is provided, use it
    if feed_template:
        try:
            msg = feed_template.replace("{title}", title)
            msg = msg.replace("{link}", link)
            msg = msg.replace("{description}", html.escape(description))
            msg = msg.replace("{date}", date_text)
            msg = msg.replace("{author}", html.escape(author))
            msg = msg.replace("{categories}", cat_text)
            return msg
        except Exception:
            pass
    
    # Default rich format
    msg = f"╭────────────────────╮\n"
    msg += f"│ 🆕 <b>NEW POST</b>\n"
    msg += f"╰────────────────────╯\n\n"
    msg += f"📰 <b>{title}</b>\n"
    
    if description:
        msg += f"\n{html.escape(description)}\n"
    
    if date_text:
        msg += f"\n📅 {date_text}"
    if author:
        msg += f"  ✍️ {html.escape(author)}"
    if cat_text:
        msg += f"\n🏷 {cat_text}"
    
    msg += f"\n\n👇 <a href='{link}'>📖 Read More</a>"
    
    return msg


async def check_rss_feeds(context: ContextTypes.DEFAULT_TYPE):
    """
    Periodic job to fetch RSS feeds and post new entries to target chats.
    Rich formatting with optional image support.
    """
    logger.info("Running scheduled RSS check...")
    feeds = await db.get_all_rss_feeds()
    if not feeds:
        return
        
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for feed in feeds:
            feed = dict(feed)
            feed_id = feed['id']
            feed_url = feed['feed_url']
            last_entry_id = feed['last_entry_id']
            target_chat_id = feed['target_chat_id']
            feed_template = feed.get('template', None)
            include_image = feed.get('include_image', False)
            
            try:
                resp = await client.get(feed_url)
                resp.raise_for_status()
                parsed = await asyncio.to_thread(feedparser.parse, resp.text)
                
                if not parsed.entries:
                    continue
                    
                new_entries = []
                for entry in parsed.entries:
                    eid = entry.get('id', entry.get('link', ''))
                    if not eid:
                        continue
                    if eid == last_entry_id:
                        break
                    new_entries.append((eid, entry))

                if not new_entries:
                    continue

                if not last_entry_id:
                    new_entries = [new_entries[0]]
                else:
                    new_entries = new_entries[:5]

                for entry_id, entry in reversed(new_entries):
                    msg = _format_rich_post(entry, feed_template)
                    image_url = _extract_image_url(entry) if include_image else None
                    
                    try:
                        if image_url:
                            try:
                                await context.bot.send_photo(
                                    chat_id=target_chat_id,
                                    photo=image_url,
                                    caption=msg,
                                    parse_mode=ParseMode.HTML
                                )
                            except Exception as img_err:
                                logger.warning(f"Failed to send RSS image, falling back to text: {img_err}")
                                await context.bot.send_message(
                                    chat_id=target_chat_id,
                                    text=msg,
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=False
                                )
                        else:
                            await context.bot.send_message(
                                chat_id=target_chat_id,
                                text=msg,
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=False
                            )
                        
                        await db.update_rss_last_entry(feed_id, entry_id)
                        logger.info(f"Posted new RSS entry {entry_id} to {target_chat_id}")
                    except Exception as e:
                        logger.error(f"Failed to post RSS update to {target_chat_id}: {e}")
                        break
                        
            except Exception as e:
                logger.error(f"Failed to fetch/parse feed {feed_url}: {e}")
