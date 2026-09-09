import re
from urllib.parse import urlparse

# Constants for domains
TRUSTED_DOMAINS = [
    "youtube.com", "youtu.be", "google.com", "github.com", 
    "stackoverflow.com", "reddit.com", "twitter.com", "x.com",
    "instagram.com", "facebook.com", "linkedin.com", "wikipedia.org",
    "drive.google.com", "docs.google.com"
]

URL_SHORTENERS = [
    "bit.ly", "t.co", "tinyurl.com", "is.gd", "buff.ly", "ow.ly", "goo.gl"
]

DANGEROUS_DOMAINS = [
    "grabify.link", "iplogger.org", "blasze.com"
]

URL_FINDER_REGEX = re.compile(r'(https?://[^\s]+|www\.[^\s]+|[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/[^\s]*)?)')

def classify_url(url: str) -> str:
    """Classifies a URL into trusted, shortener, dangerous, or unknown."""
    if "t.me/" in url.lower() or "telegram.me/" in url.lower():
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

def analyze_links(text: str) -> dict:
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
        cat = classify_url(url)
        classifications[cat] += 1
        
    return classifications
