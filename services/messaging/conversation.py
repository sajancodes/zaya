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
    # Devanagari acknowledgements
    "धन्यवाद", "ठीक छ", "हुन्छ", "भयो", "धन्यवाद।",
    # Reactions
    "haha", "hahaha", "lol", "lmao", "👍", "👌", "🙏", "❤️", "😂",
}

_URGENT_PATTERNS = re.compile(
    r"\b(urgent|emergency|asap)\b"
    r"|\b(?:call|phone|tell|inform|let|come|send)\b[^.!?]{0,30}\b(right now|immediately)\b"
    r"|\b(right now|immediately)\b[^.!?]{0,30}\b(?:call|phone|tell|come)\b"
    r"|\bcall me\b|\bpick up\b"
    r"|\bhelp\s+(?:me|us)\b[^.!?]{0,40}\b(urgent|emergency|hospital|accident|asap|right now|immediately)\b"
    r"|\b(?:in|to|at)\s+(?:the\s+)?hospital\b|\b(?:met with|had|was in|involved in) an accident\b"
    r"|\b(tell sajan|pass this along|let sajan know|inform sajan)\b"
    r"|\bturunta\b|\bahile nai\b|\bsajan lai bhana\b|\bsajan lai bhandeu\b|\bphone uthau\b|\bkhabar gara\b"
    r"|\b(?:abhi|turant)\b[^.!?]{0,30}\b(call|phone|tell|batao|bolna|uthau)\b"
    r"|\b(call|phone|tell|batao|bolna|uthau)\b[^.!?]{0,30}\b(?:abhi|turant)\b"
    r"|\bsajan ko batao\b|\bsajan ko bolna\b",
    re.IGNORECASE,
)

_PASS_ALONG_CALL_RE = re.compile(
    r"(?:"
    r"\b(?:tell|ask|remind|have|let)\s+(?:him|her|them|sajan)\s+(?:to\s+)?(?:call|phone|ring|message|text)(?:\s+(?:me|back|us))?\b|"
    r"\bcall\s+(?:me|back)\s+when\s+(?:he(?:'s| is)|you(?:'re| are)|free)\b|"
    r"\b(?:free\s+bhayesi|pachi|paxi|sajan\s+lai|uslai|uhalai)\s+.*?\b(?:call|phone)\s+(?:garna|gara)\s+(?:bhana|bhandeu|bhandinus|bhannu|bhannus|bhani\s*dinus|bhanidinus)\b|"
    r"\b(?:call|phone)\s+garna\s+(?:bhana|bhandeu|bhandinus|bhannus)\b|"
    r"\b(?:usko|unhe|sajan\s+ko)\s+(?:bolna|bol\s+dena|kehna|bata\s+dena)\s+.*?\b(?:call|phone)\s+kare\b|"
    r"\bmujhe\s+(?:call|phone)\s+kare\b|"
    r"(?:सजनलाई|उसलाई|सजनले|त्यसलाई)[^।\n]*फोन[^।\n]*(?:गर्न\s*)?(?:भन्नुस्|भनिदिनुस्|भन्नु)"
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
    if ne_only and hi_only and len(ne_only) >= 2 and len(hi_only) >= 2:
        return "mixed"
    ne_hits = len(tokens & _ROMANIZED_NEPALI_MARKERS)
    hi_hits = len(tokens & _HINGLISH_MARKERS)
    # Require substantive Nepali evidence: one marker token (a proper noun
    # like "Sajan", or the syllable "la") inside an English sentence must not
    # flip the whole message to ne-Latn.
    if ne_hits >= 2 and ne_hits > hi_hits:
        return "ne-Latn"
    if hi_hits >= 1 and hi_hits > ne_hits:
        return "hi-Latn"
    if ne_hits >= 1 and len(tokens) <= 2 and not hi_only:
        return "ne-Latn"
    return "en"


def is_conversation_ending(text: str) -> bool:
    """Return True when the message is a pure acknowledgement or closing that warrants silence."""
    raw = (text or "").strip().lower()
    if not raw:
        return False
    normalized = re.sub(r"[.!~,]+$", "", raw)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if re.search(r"\w", normalized):
        # Strip trailing emoji/punctuation attached to words ("thanks👍").
        normalized = re.sub(r"[^\w\s]+$", "", normalized).strip()
    if not normalized:
        # Pure punctuation/emoji: only known reaction tokens count as endings
        # ("???" is a prompt awaiting an answer, not a closing).
        return raw in _ENDING_EXACT
    if normalized in _ENDING_EXACT:
        return True
    # Greedy segmentation into known ending phrases ("good night" +
    # "take care", "thank you so much") — every word must be consumed.
    phrases = {tuple(p.split()) for p in _ENDING_EXACT}
    words = normalized.split()
    if len(words) > 8:
        return False
    reachable = {0}
    for i in range(len(words)):
        if i not in reachable:
            continue
        for n in (1, 2, 3):
            if tuple(words[i:i + n]) in phrases:
                reachable.add(i + n)
    return len(words) in reachable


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
    clean = (text or "").strip().replace("’", "'").replace("‘", "'")
    # Clause-local negation: a reassurance in one clause must not cancel an
    # urgent/pass-along clause elsewhere ("don't worry — actually it IS
    # urgent"), and a negated clause alone stays routine.
    clauses = [c for c in re.split(r"[,;—]|\bbut\b|\bactually\b", clean, flags=re.IGNORECASE) if c.strip()]
    live = [c for c in clauses if not _NEGATED_URGENCY_RE.search(c)]
    if clauses and not live:
        return {
            "score": 15,
            "category": "normal",
            "reason": "Negated or historical urgency mention.",
            "notify_owner": False,
            "needs_owner": False,
        }
    clean = " ".join(live) if live else clean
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
