import os
import logging
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# ================= SPAM CONFIGURATION =================
TOKEN = os.getenv("TOKEN")
if not TOKEN:
    logging.critical("FATAL: TOKEN environment variable not set.")

TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN")
if not TURSO_DATABASE_URL:
    logging.critical("FATAL: TURSO_DATABASE_URL environment variable not set.")
if not TURSO_AUTH_TOKEN:
    logging.critical("FATAL: TURSO_AUTH_TOKEN environment variable not set.")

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
MAX_INITIAL_MESSAGES = 3
FLOOD_INTERVAL = 5
FLOOD_MESSAGE_COUNT = 3
