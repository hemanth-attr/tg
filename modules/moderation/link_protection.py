import re
from urllib.parse import urlparse
import config

# Constants for domains
TRUSTED_DOMAINS = list(dict.fromkeys([
    "youtube.com", "youtu.be", "google.com", "github.com", 
    "stackoverflow.com", "reddit.com", "twitter.com", "x.com",
    "instagram.com", "facebook.com", "linkedin.com", "wikipedia.org",
    "drive.google.com", "docs.google.com",
    *config.ALLOWED_DOMAINS,
]))

_OWN_TG_URLS = {u.lower().rstrip("/") for u in config.CHANNEL_DATA.values() if isinstance(u, str)}

def extract_telegram_target(url: str) -> str | None:
    """Extracts a normalized Telegram target (username, c/<id>, or +<invite>) from a t.me/telegram.me URL."""
    if not url:
        return None
    low = url.strip().lower()
    if "t.me/" not in low and "telegram.me/" not in low:
        return None
    if not low.startswith(("http://", "https://")):
        low = "https://" + low
    try:
        parsed = urlparse(low)
        host = parsed.netloc.split(":")[0].replace("www.", "")
        if host not in ("t.me", "telegram.me"):
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            return None
        if parts[0] == "c" and len(parts) >= 2 and parts[1].isdigit():
            return f"c/{parts[1]}"
        if parts[0] == "joinchat" and len(parts) >= 2:
            return f"+{parts[1]}"
        if parts[0].startswith("+"):
            return parts[0]
        return parts[0]
    except Exception:
        return None

_STATIC_OWN_TG_TARGETS = {
    t for u in _OWN_TG_URLS if (t := extract_telegram_target(u))
}

def get_own_tg_whitelist(
    chat=None,
    bot_username: str | None = None,
    required_channels: list | None = None,
) -> tuple[set[str], set[int]]:
    """Builds dynamic sets of whitelisted Telegram link targets and channel IDs."""
    targets = set(_STATIC_OWN_TG_TARGETS)
    channel_ids = {int(cid) for cid in config.CHANNEL_DATA.keys()}

    if bot_username:
        targets.add(bot_username.lstrip("@").lower())

    if chat:
        try:
            channel_ids.add(int(chat.id))
            cid_str = str(chat.id)
            if cid_str.startswith("-100"):
                targets.add(f"c/{cid_str[4:]}")
            if getattr(chat, "username", None):
                targets.add(chat.username.lstrip("@").lower())
            if getattr(chat, "invite_link", None):
                t = extract_telegram_target(chat.invite_link)
                if t:
                    targets.add(t)
        except Exception:
            pass

    if required_channels:
        for ch in required_channels:
            try:
                if ch.get("chat_id") is not None:
                    channel_ids.add(int(ch["chat_id"]))
                inv = ch.get("invite_url")
                if inv:
                    t = extract_telegram_target(inv)
                    if t:
                        targets.add(t)
            except Exception:
                pass

    return targets, channel_ids

URL_SHORTENERS = [
    "bit.ly", "t.co", "tinyurl.com", "is.gd", "buff.ly", "ow.ly", "goo.gl"
]

DANGEROUS_DOMAINS = [
    "grabify.link", "iplogger.org", "blasze.com"
]

_KNOWN_TLDS = (
    r"com|net|org|io|in|me|co|info|biz|xyz|tv|cc|tk|ml|ga|cf|gq|ru|uk|de|fr|"
    r"jp|cn|br|au|ca|us|edu|gov|dev|app|ai|site|online|store|shop|tech|club|"
    r"pro|top|vip|win|link|click|blogspot\.com|wordpress\.com|github\.io|"
    r"netlify\.app|vercel\.app|pages\.dev"
)
URL_FINDER_REGEX = re.compile(
    rf"(?:https?://[^\s]+|www\.[^\s]+|(?:t\.me|telegram\.me)/[^\s]+|"
    rf"\b[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.(?:{_KNOWN_TLDS})(?:/[^\s]*)?\b)",
    re.I,
)

def classify_url(url: str, own_targets: set[str] | None = None) -> str:
    """Classifies a URL into trusted, shortener, dangerous, telegram, or unknown."""
    tg_target = extract_telegram_target(url)
    if tg_target:
        whitelist = own_targets if own_targets is not None else _STATIC_OWN_TG_TARGETS
        if tg_target in whitelist:
            return "trusted"
        return "telegram"
    normalized = url.lower().rstrip("/")
    if "t.me/" in normalized or "telegram.me/" in normalized:
        return "telegram"
        
    if not url.startswith(('http://', 'https://')):
        temp_url = 'http://' + url
    else:
        temp_url = url
        
    try:
        parsed = urlparse(temp_url)
        domain = parsed.netloc.split(':')[0].lower().replace("www.", "")
        
        # Check against lists (check for subdomains or exact matches)
        if any(domain == d or domain.endswith('.' + d) for d in TRUSTED_DOMAINS):
            return "trusted"
        if any(domain == d or domain.endswith('.' + d) for d in URL_SHORTENERS):
            return "shortener"
        if any(domain == d or domain.endswith('.' + d) for d in DANGEROUS_DOMAINS):
            return "dangerous"
            
        return "unknown"
    except Exception:
        return "invalid"

def analyze_links(text: str, own_targets: set[str] | None = None) -> dict:
    """Finds URLs and returns classification breakdown."""
    found_urls = URL_FINDER_REGEX.findall(text)
    
    valid_urls = []
    for u in found_urls:
        if u.startswith(('http', 'www.')) or len(u.split('.')) > 1:
            valid_urls.append(u)
            
    classifications = {
        "trusted": 0,
        "shortener": 0,
        "dangerous": 0,
        "telegram": 0,
        "unknown": 0,
        "invalid": 0,
        "total": len(valid_urls)
    }
    
    for url in valid_urls:
        cat = classify_url(url, own_targets=own_targets)
        classifications[cat] += 1
        
    return classifications
