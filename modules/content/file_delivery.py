import html
import logging
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.constants import ParseMode, ChatAction
from config import CHANNEL_DATA
import database as db

logger = logging.getLogger(__name__)

async def check_user_subscription(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Checks if the user is subscribed to all required channels."""
    for channel_id in CHANNEL_DATA.keys():
        try:
            member = await context.bot.get_chat_member(chat_id=channel_id, user_id=user_id)
            if member.status in ['left', 'kicked']:
                return False
        except Exception as e:
            logger.warning(f"Could not check subscription for {user_id} in {channel_id}: {e}")
            return False
    return True

async def send_join_message(update: Update, context: ContextTypes.DEFAULT_TYPE, file_id: str = None):
    """Sends a message asking the user to join the required channels."""
    user = update.effective_user
    buttons = []
    
    for i, (channel_id, url) in enumerate(CHANNEL_DATA.items()):
        buttons.append([InlineKeyboardButton(f"📢 Join Channel {i+1}", url=url)])
        
    cb_data = f"verify_{file_id}" if file_id else "verify_general"
    buttons.append([InlineKeyboardButton("✅ I Have Joined", callback_data=cb_data)])
    
    markup = InlineKeyboardMarkup(buttons)
    
    text = (
        f"Hello {user.first_name}!\n\n"
        "To use this bot and access files, you must join our official channels. "
        "Please join using the buttons below, then click **'I Have Joined'**."
    )
    
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)
    else:
        await update.message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.MARKDOWN)

async def verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the verify button press."""
    query = update.callback_query
    user = update.effective_user
    
    await query.answer()
    
    is_subscribed = await check_user_subscription(context, user.id)
    
    if is_subscribed:
        parts = query.data.split('_', 1)
        file_id = parts[1] if len(parts) > 1 and parts[1] != "general" else None
        
        await query.edit_message_text("✅ **Verification Successful!** Thank you for joining.", parse_mode=ParseMode.MARKDOWN)
        
        if file_id:
            await deliver_file(update, context, file_id)
    else:
        await context.bot.answer_callback_query(query.id, "❌ You have not joined all channels yet!", show_alert=True)

async def deliver_file(update: Update, context: ContextTypes.DEFAULT_TYPE, template_name: str):
    """Delivers a file and tracks the download."""
    chat_id = update.effective_chat.id
    
    template = await db.get_template(template_name)
    if not template:
        await context.bot.send_message(chat_id, f"❌ The requested file '{template_name}' was not found.")
        return
        
    try:
        if template['file_type'] == "document":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_DOCUMENT)
            await context.bot.send_document(chat_id=chat_id, document=template['file_id'], caption="🎉 Here is your requested file!")
        elif template['file_type'] == "photo":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_PHOTO)
            await context.bot.send_photo(chat_id=chat_id, photo=template['file_id'], caption="🎉 Here is your requested file!")
        elif template['file_type'] == "video":
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.UPLOAD_VIDEO)
            await context.bot.send_video(chat_id=chat_id, video=template['file_id'], caption="🎉 Here is your requested file!")
        
        # Track download
        await db.increment_download_count(template_name)
            
    except Exception as e:
        logger.error(f"Error sending file: {e}")
        await context.bot.send_message(chat_id, "❌ Sorry, I couldn't deliver the file at this time.")

async def getfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles the /getfile command."""
    if update.effective_chat.type != "private":
        await update.message.reply_text("This command only works in private messages.")
        return
        
    template_name = "default"
    if context.args:
        template_name = context.args[0].lower()
        
    is_subscribed = await check_user_subscription(context, update.effective_user.id)
    if is_subscribed:
        await deliver_file(update, context, template_name)
    else:
        await send_join_message(update, context, template_name)

async def upload_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Upload a file as a template with optional version and changelog.
    Usage: /upload <name> [version] [changelog text]
    Reply to a file/photo/video.
    """
    user = update.effective_user
    chat = update.effective_chat
    if chat.type != "private":
        await update.message.reply_text("Please use this command in a private chat.")
        return
        
    from config import SYSTEM_BOT_IDS
    if user.id not in SYSTEM_BOT_IDS:
        return 
        
    if not update.message.reply_to_message or not (update.message.reply_to_message.document or update.message.reply_to_message.photo or update.message.reply_to_message.video):
        await update.message.reply_text(
            "📦 **Upload Template**\n"
            "Reply to a file/photo/video with:\n"
            "`/upload <name>`\n"
            "`/upload <name> <version>`\n"
            "`/upload <name> <version> <changelog>`",
            parse_mode=ParseMode.MARKDOWN
        )
        return
        
    if not context.args:
        await update.message.reply_text("Please provide a name: `/upload <name>`", parse_mode=ParseMode.MARKDOWN)
        return
        
    name = context.args[0].lower()
    version = context.args[1] if len(context.args) > 1 else None
    changelog = " ".join(context.args[2:]) if len(context.args) > 2 else None
    
    msg = update.message.reply_to_message
    
    file_id = ""
    file_type = ""
    if msg.document:
        file_id = msg.document.file_id
        file_type = "document"
    elif msg.photo:
        file_id = msg.photo[-1].file_id
        file_type = "photo"
    elif msg.video:
        file_id = msg.video.file_id
        file_type = "video"
        
    await db.add_template(name, file_id, file_type, user.id, version=version, changelog=changelog)
    
    result = f"✅ Template `{name}` saved successfully!"
    if version:
        result += f"\n📦 Version: `{version}`"
    if changelog:
        result += f"\n📝 Changelog: {changelog}"
    
    await update.message.reply_text(result, parse_mode=ParseMode.MARKDOWN)
    
    # Auto-announce to channels if version is provided
    if version:
        announce_text = (
            f"🆕 <b>New Version Available!</b>\n\n"
            f"📦 <b>{html.escape(name.upper())}</b> v{html.escape(version)}\n"
        )
        if changelog:
            announce_text += f"\n✨ <b>What's new:</b>\n{html.escape(changelog)}\n"
        
        announce_text += f"\n<i>Use the bot to download the latest version.</i>"
        
        for channel_id in CHANNEL_DATA.keys():
            try:
                await context.bot.send_message(
                    chat_id=channel_id,
                    text=announce_text,
                    parse_mode=ParseMode.HTML
                )
            except Exception as e:
                logger.warning(f"Failed to announce version to {channel_id}: {e}")

async def dlstats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Shows download statistics. Admin only."""
    user = update.effective_user
    from config import SYSTEM_BOT_IDS
    
    # Allow in private for system admins, or in groups for group admins
    if update.effective_chat.type != "private":
        try:
            admins = await context.bot.get_chat_administrators(update.effective_chat.id)
            admin_ids = {a.user.id for a in admins}
            if user.id not in admin_ids and user.id not in SYSTEM_BOT_IDS:
                await update.message.reply_text("⛔ Only admins can use this command.")
                return
        except Exception as e:
            logger.warning(f"Could not fetch admins for dlstats: {e}")
            if user.id not in SYSTEM_BOT_IDS:
                return
    elif user.id not in SYSTEM_BOT_IDS:
        return
    
    total = await db.get_total_downloads()
    stats = await db.get_download_stats()
    templates = await db.get_all_templates()
    
    text = (
        f"📈 <b>Download Statistics</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📦 Total Downloads: <b>{total:,}</b>\n\n"
    )
    
    if stats:
        text += "<b>📊 Per Version:</b>\n"
        current_name = ""
        for row in stats:
            name = row['name']
            if name != current_name:
                text += f"\n📦 <b>{html.escape(name.upper())}</b>\n"
                current_name = name
            
            latest = " 🆕" if row['is_latest'] else ""
            date_str = row['release_date'].strftime("%d %b %Y") if row['release_date'] else "?"
            text += f"  v{row['version']} — {row['download_count']:,} downloads ({date_str}){latest}\n"
    elif templates:
        text += "<b>📂 Available Templates:</b>\n"
        for t in templates:
            date_str = t['uploaded_at'].strftime("%d %b %Y") if t['uploaded_at'] else "?"
            text += f"• {html.escape(t['name'])} ({t['file_type']}) — {date_str}\n"
    else:
        text += "<i>No templates uploaded yet.</i>"
    
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)
