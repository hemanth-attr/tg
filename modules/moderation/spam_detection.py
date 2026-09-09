import logging
from unidecode import unidecode
from telegram import Message, MessageEntity
from telegram.constants import MessageEntityType
from telegram.ext.filters import MessageFilter
from telegram import MessageOriginChannel

from modules.moderation.link_protection import analyze_links
import config

logger = logging.getLogger(__name__)

async def calculate_risk_score(
    message: Message, 
    text: str, 
    entities: list[MessageEntity] | None, 
    user_id: int, 
    chat_id: int,
    settings: dict,
    is_critical_first_message: bool,
    is_trusted: bool,
    ml_model=None,
    tfidf_vectorizer=None
) -> tuple[int, list[str], str | None]:
    """
    Computes a risk score from 0-100+ for a message.
    Returns: (score, factors, recommended_action)
    """
    score = 0
    factors = []
    
    # 1. Trusted User Bypass
    if is_trusted:
        factors.append("trusted_user (-90%)")
        
    # 2. Forward Detection
    if message.forward_origin:
        if getattr(message.forward_origin, 'type', '') == 'channel' or isinstance(message.forward_origin, MessageOriginChannel):
            score += 40
            factors.append("channel_forward (+40)")
            
    # 3. Emoji Spam
    emoji_count = sum(c in config.SPAM_EMOJIS for c in text)
    if emoji_count > 5:
        penalty = min(50, emoji_count * 5)
        score += penalty
        factors.append(f"excessive_emojis (+{penalty})")
        
    # 4. Keywords
    text_lower = unidecode(text).lower()
    for word in config.SPAM_KEYWORDS:
        if word in text_lower:
            score += 60
            factors.append(f"spam_keyword (+60)")
            break
            
    # 5. Link Analysis
    link_mode = settings.get("link_mode", "normal")
    links_data = analyze_links(text)
    
    # Hidden links check
    hidden_link = False
    if entities:
        for entity in entities:
            if entity.type == MessageEntityType.TEXT_LINK and entity.url:
                hidden_link = True
                if "t.me/" in entity.url.lower() or "telegram.me/" in entity.url.lower():
                    links_data["telegram"] += 1
                else:
                    links_data["unknown"] += 1

    if hidden_link:
        score += 30
        factors.append("hidden_link (+30)")
        
    if links_data["total"] > 0:
        if links_data["dangerous"] > 0:
            score += 100
            factors.append("dangerous_link (+100)")
            
        if links_data["telegram"] > 0:
            score += 80
            factors.append("telegram_link (+80)")
            
        if links_data["shortener"] > 0:
            score += 50
            factors.append("url_shortener (+50)")
            
        if link_mode == "strict" and links_data["unknown"] > 0:
            score += 100
            factors.append("strict_link_block (+100)")
        elif links_data["unknown"] > 0:
            score += 20
            factors.append("unknown_link (+20)")

        if config.BLOCK_ALL_URLS:
            if links_data["unknown"] > 0 or links_data["shortener"] > 0 or links_data["dangerous"] > 0:
                 score += 100
                 factors.append("block_all_urls (+100)")
                 
    # 6. ML Model
    if settings.get("ml_mode", False) and ml_model and tfidf_vectorizer:
        try:
            processed_text = tfidf_vectorizer.transform([text_lower])
            if hasattr(ml_model, 'predict_proba'):
                proba = ml_model.predict_proba(processed_text)[0]
                spam_prob = proba[1] if len(proba) > 1 else proba[0]
                if spam_prob > 0.5:
                    ml_score = int(spam_prob * 100)
                    score += ml_score
                    factors.append(f"ml_prob_{ml_score}% (+{ml_score})")
            else:
                # Fallback to standard predict
                prediction = ml_model.predict(processed_text)[0]
                if prediction == 1:
                    score += 80
                    factors.append("ml_flag (+80)")
        except Exception as e:
            logger.warning(f"ML evaluation failed: {e}")
            
    # 7. First Message Criticality
    if is_critical_first_message:
        score += 20
        factors.append("first_message_strict (+20)")
        if links_data["total"] > 0:
            score += 50
            factors.append("first_message_link (+50)")
            
    # Apply Trust Modifier
    if is_trusted:
        score = int(score * 0.1)
        
    # Decision
    recommended_action = "allow"
    if score >= 81:
        recommended_action = "delete_mute"
    elif score >= 61:
        recommended_action = "delete_warn"
    elif score >= 31:
        recommended_action = "monitor"
        
    return score, factors, recommended_action
