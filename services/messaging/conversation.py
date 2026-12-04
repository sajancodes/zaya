from __future__ import annotations

import re
from typing import Any, Optional

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

_ROMANIZED_NEPALI_MARKERS = {
    "k", "xa", "chha", "cha", "huss", "hus", "hajur", "la", "thik", "ramro",
    "khana", "khayau", "sanchai", "bholi", "aaja", "aba", "tapai", "timi",
    "malai", "sajan", "bhana", "bhandeu", "turunta", "dhanyabad", "namaste",
    "dai", "didi", "bhai", "baini", "kati", "kaha", "kina",
}

_HINGLISH_MARKERS = {
    "kya", "hai", "haan", "nahi", "theek", "accha", "acha", "bhai", "yaar",
    "kal", "abhi", "bolo", "batao", "karo", "shukriya", "namaskar", "kaise",
}

_ENDING_EXACT = {
    "ok", "okay", "kk", "k", "alright", "aight", "sure", "cool", "nice", "got it",
    "noted", "thanks", "thank you", "thx", "ty", "bye", "goodbye", "gn", "good night",
    "goodnight", "see ya", "ttyl", "cya", "take care",
    # Nepali / Romanized Nepali
    "huss", "hus", "la", "la la", "thik xa", "thik chha", "thik cha", "dhanyabad",
    "subha ratri", "ok xa", "la bye", "huncha", "hunxa",
    # Hinglish
    "theek hai", "thik hai", "accha", "acha", "shukriya", "ok bhai", "chal bye",
    # Reactions
    "haha", "hahaha", "lol", "lmao", "👍", "👌", "🙏", "❤️", "😂",
}

_URGENT_PATTERNS = re.compile(
    r"\b("
    r"urgent|emergency|asap|right now|immediately|call me|pick up|help me|hospital|accident|"
    r"tell sajan|pass this along|let sajan know|inform sajan|"
    r"turunta|ahile nai|sajan lai bhana|sajan lai bhandeu|phone uthau|khabar gara|"
    r"abhi|turant|sajan ko batao|sajan ko bolna"
    r")\b",
    re.IGNORECASE,
)

_PASS_ALONG_CALL_RE = re.compile(
    r"(?:"
    r"\b(?:tell|ask|remind|have|let)\s+(?:him|her|them|sajan)\s+(?:to\s+)?(?:call|phone|ring)(?:\s+me)?\b|"
    r"\bcall\s+(?:me|back)\s+when\s+(?:he(?:'s| is)|you(?:'re| are)|free)\b|"
    r"\b(?:free\s+bhayesi|pachi|paxi|sajan\s+lai|uslai|uhalai)\s+.*?\b(?:call|phone)\s+(?:garna|gara)\s+(?:bhana|bhandeu|bhandinus|bhannu)\b|"
    r"\b(?:call|phone)\s+garna\s+(?:bhana|bhandeu|bhandinus)\b|"
    r"\b(?:usko|unhe|sajan\s+ko)\s+(?:bolna|bol\s+dena|kehna|bata\s+dena)\s+.*?\b(?:call|phone)\s+kare\b|"
    r"\bmujhe\s+(?:call|phone)\s+kare\b"
    r")",
    re.IGNORECASE,
)


def is_pass_along_call_request(text: str) -> bool:
    """Return True when a contact explicitly asks the owner to call them back."""
    clean = (text or "").strip()
    if not clean:
        return False
    return bool(_PASS_ALONG_CALL_RE.search(clean))


def detect_language_mix(text: str) -> str:
    """Classify text into en, ne, ne-Latn, hi-Latn, or mixed."""
    clean = (text or "").strip()
    if not clean:
        return "en"
    if _DEVANAGARI_RE.search(clean):
        ascii_words = re.findall(r"[A-Za-z]+", clean)
        return "mixed" if len(ascii_words) >= 2 else "ne"
    tokens = set(re.findall(r"[a-z]+", clean.lower()))
    ne_only = tokens & (_ROMANIZED_NEPALI_MARKERS - _HINGLISH_MARKERS)
    hi_only = tokens & (_HINGLISH_MARKERS - _ROMANIZED_NEPALI_MARKERS)
    if ne_only and hi_only:
        return "mixed"
    ne_hits = len(tokens & _ROMANIZED_NEPALI_MARKERS)
    hi_hits = len(tokens & _HINGLISH_MARKERS)
    if ne_only or ne_hits > hi_hits:
        return "ne-Latn"
    if hi_only or hi_hits >= 1:
        return "hi-Latn"
    return "en"


def is_conversation_ending(text: str) -> bool:
    """Return True when the message is a pure acknowledgement or closing that warrants silence."""
    normalized = re.sub(r"[.!~]+$", "", (text or "").strip().lower())
    normalized = re.sub(r"\s+", " ", normalized)
    if not normalized:
        return True
    if normalized in _ENDING_EXACT:
        return True
    words = normalized.split()
    if 1 < len(words) <= 4 and all(w in _ENDING_EXACT for w in words):
        return True
    if re.fullmatch(r"[\W_]+", normalized):
        return True
    return False


def should_introduce_assistant(history: list[dict[str, Any]], lookback: int = 8) -> bool:
    """Avoid repeating 'Zaya · Sajan Rai's AI assistant' if Zaya already introduced herself recently."""
    for row in history[-lookback:]:
        if row.get("direction") == "outgoing":
            body = str(row.get("text") or "")
            if "AI assistant" in body or "Zaya ·" in body:
                return False
    return True


_NEGATED_URGENCY_RE = re.compile(
    r"\b(not urgent|no emergency|nothing urgent|don't worry|dont worry|no rush|just kidding|jk|false alarm|was an emergency yesterday|was urgent last)\b",
    re.IGNORECASE,
)


def classify_urgency_fast(text: str, contact_profile: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Deterministic urgency & pass-along check separated from reply generation, with negation/historical guards."""
    clean = (text or "").strip()
    if _NEGATED_URGENCY_RE.search(clean):
        return {
            "score": 15,
            "category": "normal",
            "reason": "Negated or historical urgency mention.",
            "notify_owner": False,
            "needs_owner": False,
        }
    if is_pass_along_call_request(clean):
        return {
            "score": 92,
            "category": "urgent",
            "reason": "Explicit call-back pass-along request detected.",
            "notify_owner": True,
            "needs_owner": True,
            "pass_along": True,
            "call_request": True,
        }
    if _URGENT_PATTERNS.search(clean):
        return {
            "score": 90,
            "category": "urgent",
            "reason": "Explicit urgency or pass-along request detected.",
            "notify_owner": True,
            "needs_owner": True,
            "pass_along": True,
            "call_request": False,
        }
    vip = bool(contact_profile and contact_profile.get("vip"))
    if vip and "?" in clean:
        return {
            "score": 65,
            "category": "important",
            "reason": "VIP contact asked a question.",
            "notify_owner": False,
            "needs_owner": True,
        }
    return {
        "score": 15,
        "category": "normal",
        "reason": "Routine message.",
        "notify_owner": False,
        "needs_owner": False,
    }
