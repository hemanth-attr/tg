import os
import re
import logging
from telegram.constants import MessageEntityType
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# ================= FORCE SUB CONFIG =================
FORCE_SUB_CHANNEL_ID = os.environ.get("FORCE_SUB_CHANNEL_ID", "")
FORCE_SUB_CHANNEL_URL = os.environ.get("FORCE_SUB_CHANNEL_URL", "https://t.me/your_channel")

# ================= SPAM CONFIGURATION =================
TOKEN = os.getenv("TOKEN")
if not TOKEN:
    logging.critical("FATAL: TOKEN environment variable not set.")

# === Channel Configuration ===
CHANNEL_DATA = {
    -1002548514150: "https://t.me/Blogger_Templates_Updated",
    -1002810504524: "https://t.me/Plus_UI_Official"
}
CHANNELS = list(CHANNEL_DATA.keys())
JOIN_IMAGE = "https://raw.githubusercontent.com/hemanth-attr/mybot/main/thumbnail.jpg"
FILE_PATH = "https://github.com/hemanth-attr/mybot/raw/main/as/Plus-UI-3.7.0-Updated.zip"
STICKER_ID = "CAACAgUAAxkBAAE7GgABaMbdL0TUWT9EogNP92aPwhOpDHwAAkwXAAKAt9lUs_YoJCwR4mA2BA"
PORT = int(os.environ.get("PORT", 10000))

# Telegram system account IDs (GroupAnonymousBot, Channel, etc.)
TELEGRAM_SYSTEM_IDS = frozenset({136817688, 1087968824, 777000})

# Human admin user IDs — loaded from environment variable
_admin_ids_raw = os.getenv("ADMIN_IDS", "")
ADMIN_USER_IDS = frozenset(
    int(x.strip()) for x in _admin_ids_raw.split(",") if x.strip().isdigit()
)
if not ADMIN_USER_IDS:
    logging.warning("ADMIN_IDS environment variable is empty. No human admins configured.")

# Combined set for backward compatibility — used for permission checks
SYSTEM_BOT_IDS = TELEGRAM_SYSTEM_IDS | ADMIN_USER_IDS

USERNAME_REQUIRED = False

WEBHOOK_URL = os.getenv("WEBHOOK_URL")
WEBHOOK_PATH = "/botupdates"
_DEFAULT_WEBHOOK_SECRET = "a_very_strong_random_string_12345_replace_me"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", _DEFAULT_WEBHOOK_SECRET)
if WEBHOOK_SECRET == _DEFAULT_WEBHOOK_SECRET:
    logging.critical(
        "WEBHOOK_SECRET is using the known default value! "
        "Set a strong, unique random string in your environment variables."
    )

# === URL Blocking Control ===
BLOCK_ALL_URLS = False
ALLOWED_DOMAINS = ["plus-ui.blogspot.com", "plus-ul.blogspot.com", "fineshopdesign.com"]

# === REACTION CONFIG (SAFE LIST ONLY) ===
REACTION_LIST = [
    "🔥", "❤️‍🔥", "👍", "🤔", "😎", "🆒", "🫡", "❤️", "💯", "👀", 
    "☃️", "🌚", "🎄", "⚡️", "🙏", "💘", "🏆", "👌", "👨‍💻", "🤗",
    "🤝", "🍌", "🌭", "🐳", "💊", "🕊️"
]

# === SPAM DETECTION CONFIG ===
SPAM_KEYWORDS = {
    "lottery", "deal", "coupon", "promo", "discount", "referral", "link in bio",
    "join now", "limited time", "don't miss", "hurry", "crypto",
    "investment", "paid group", "buy now"
}
SPAM_EMOJIS = {"😀", "😂", "🔥", "💯", "😍", "❤️", "🥳", "🎉", "💰", "💵", "🤑", "🤩"}
FORMATTING_ENTITY_TYPES = {
    MessageEntityType.BOLD, MessageEntityType.ITALIC, MessageEntityType.CODE,
    MessageEntityType.UNDERLINE, MessageEntityType.STRIKETHROUGH, MessageEntityType.SPOILER,
    MessageEntityType.PRE, MessageEntityType.BLOCKQUOTE
}
MAX_FORMATTING_ENTITIES = 5
MAX_INITIAL_MESSAGES = 3
FLOOD_INTERVAL = 5
FLOOD_MESSAGE_COUNT = 3

URL_FINDER_REGEX = re.compile(r'((?:https?://|www\.|t\.me/)\S+|[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\S*)', re.I)
