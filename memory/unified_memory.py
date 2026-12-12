from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from core.execution_policy import (
    TRUST_AUTHENTICATED_REMOTE_OWNER,
    TRUST_LOCAL_OWNER,
    TRUST_UNKNOWN,
)
from core.personal_memory import SensitiveDataGuard
from core.runtime_paths import get_memory_dir

_ALLOWED_MEMORY_TRUST = {TRUST_LOCAL_OWNER, TRUST_AUTHENTICATED_REMOTE_OWNER}


class UnifiedCategory(str, Enum):
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    WORKING = "working"
    PROSPECTIVE = "prospective"
    RELATIONSHIP = "relationship"


_RELATIVE_DAY_OFFSETS = {
    "today": 0,
    "tonight": 0,
    "this morning": 0,
    "aaja": 0,
    "आज": 0,
    "हिजो": -1,
    "अस्ति": -2,
    "भोलि": 1,
    "yesterday": -1,
    "last night": -1,
    "previous day": -1,
    "hijo": -1,
    "kal": -1,
    "day before yesterday": -2,
    "asti": -2,
    "tomorrow": 1,
    "bholi": 1,
    "day after tomorrow": 2,
    "parsi": 2,
}

_LIVE_TELEMETRY_RE = re.compile(
    r"\b(current|right now|live|at the moment)\b.*\b(cpu|gpu|ram|memory usage|network|battery|disk|temperature|fps|wifi)\b"
    r"|\b(cpu|gpu|ram|battery|network|disk)\s+(usage|load|temp|temperature|status|speed)\s*(now|currently)?\b",
    re.IGNORECASE,
)

_HYPOTHETICAL_OR_QUOTED_RE = re.compile(
    r"^(?:if\s+|suppose\s+|imagine\s+|pretend\s+|what if\s+|maybe\s+|perhaps\s+|in a story\s+|in the movie\s+)"
    r"|\b(?:he said|she said|they said|someone told me|hypothetically|fictional)\b"
    r'|^["\'].*["\']$',
    re.IGNORECASE,
)

_EPISODIC_PATTERNS = [
    re.compile(
        r"^(?:i|we)\s+(?:also\s+)?(ate|had|drank|ordered|cooked|studied|learned|practiced|worked on|coded|built|wrote|played|ran|walked|visited|went to|watched|read|finished|bought|met|started|fixed)\s+(.+?)(?:\s+(yesterday|today|last night|this morning|day before yesterday))?[.!?]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(ate|had|drank|ordered|cooked|studied|learned|practiced|worked on|coded|built|wrote|played|ran|walked|visited|went to|watched|read|finished|bought|met|started|fixed)\s+(.+?)(?:\s+(yesterday|today|last night|this morning|day before yesterday))?[.!?]*$",
        re.IGNORECASE,
    ),
    re.compile(r"^मैले\s+(?:(हिजो|आज|अस्ति)\s+)?(.+?)\s+(खाएँ|खाए|खाएको|गरेँ|गएँ|किनेँ|भेटेँ)[।.!?]*$"),
    # Romanized Nepali episodic: "maile hijo momo khaye"
    re.compile(
        r"^maile\s+(?:(hijo|aaja|asti)\s+)?(.+?)\s+(khaye|khayeko|gare|gaye|kinde|bhete)[.!?]*$",
        re.IGNORECASE,
    ),
]
_PREFERENCE_PATTERNS = [
    re.compile(r"^my\s+favou?rite\s+([a-z0-9 _-]+?)\s+is\s+(.+?)[.!?]*$", re.IGNORECASE),
    re.compile(r"^mero\s+favorite\s+([a-z0-9 _-]+?)\s+(.+?)\s+ho[.!?]*$", re.IGNORECASE),
    re.compile(r"^i\s+(prefer|like|love|hate|dislike|use)\s+(.+?)[.!?]*$", re.IGNORECASE),
]
_PROSPECTIVE_PATTERNS = [
    re.compile(
        r"^(?:i\s+have|we\s+have|there\s+is)\s+(?:a|an)?\s*(meeting|deadline|appointment|flight|call|exam|interview)\s+(.+?)[.!?]*$",
        re.IGNORECASE,
    ),
]
_CORRECTION_RE = re.compile(r"^(?:actually|correction|no|wait)\b[:,]?\s*(.+)$", re.IGNORECASE)

_EXTRA_SECRET_RE = re.compile(
    r"(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z\-_]{35}|AKIA[0-9A-Z]{16})"
)


def _is_sensitive_text(text: str) -> bool:
    blocked, _ = SensitiveDataGuard.inspect(text)
    return blocked or bool(_EXTRA_SECRET_RE.search(text or ""))


def is_live_telemetry_query(query: str) -> bool:
    """Return True when the query asks for live hardware/device state that must NOT be answered from old memory."""
    return bool(_LIVE_TELEMETRY_RE.search((query or "").strip()))


def resolve_date_range(text: str, reference_dt: Optional[datetime] = None) -> Optional[tuple[str, str]]:
    """Resolve relative dates or ranges ('yesterday', 'last week', ISO date) to (start_iso, end_iso)."""
    ref = reference_dt or datetime.now().astimezone()
    low = (text or "").lower()
    if re.search(r"\blast\s+week\b", low):
        start = (ref - timedelta(days=7)).date().isoformat()
        end = (ref - timedelta(days=1)).date().isoformat()
        return start, end
    for phrase, offset in sorted(_RELATIVE_DAY_OFFSETS.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"(?<![\w\u0900-\u097F]){re.escape(phrase)}(?![\w\u0900-\u097F])", low):
            d = (ref + timedelta(days=offset)).date().isoformat()
            return d, d
    weekday = re.search(r"\b(last|next|this)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", low)
    if weekday:
        direction, name = weekday.groups()
        weekday_index = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday").index(name)
        delta = weekday_index - ref.weekday()
        if direction == "last":
            delta = -((-delta) % 7 or 7)
        elif direction == "next":
            delta = delta % 7 or 7
        day = (ref + timedelta(days=delta)).date().isoformat()
        return day, day
    m = re.search(r"\b(\d+)\s+days?\s+ago\b", low)
    if m:
        try:
            d = (ref - timedelta(days=int(m.group(1)))).date().isoformat()
        except (OverflowError, ValueError):
            return None
        return d, d
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", low)
    if m_iso:
        try:
            day = datetime.fromisoformat(m_iso.group(1)).date().isoformat()
        except ValueError:
            return None
        return day, day
    return None


def resolve_relative_date(text: str, reference_dt: Optional[datetime] = None) -> Optional[str]:
    dr = resolve_date_range(text, reference_dt)
    # A range is not evidence that the event happened on its first day.
    return dr[0] if dr and dr[0] == dr[1] else None


_SEMANTIC_SYNONYMS: dict[str, tuple[str, ...]] = {
    "ate": ("eat", "khaye", "खाएँ", "खाएको", "had", "meal", "food", "lunch", "dinner", "breakfast", "snack"),
    "eat": ("ate", "khaye", "खाएँ", "खाएको", "had", "meal", "food", "lunch", "dinner", "breakfast", "sandwich"),
    "had": ("ate", "eat", "meal", "food", "lunch", "dinner", "breakfast"),
    "lunch": ("eat", "ate", "had", "meal", "food", "sandwich"),
    "sandwich": ("food", "meal", "lunch", "bread", "eat"),
    "study": ("studied", "subject", "learn", "learned", "course"),
    "studied": ("study", "subject", "learn", "learned", "course"),
    "subject": ("study", "studied", "course", "topic", "physics", "math"),
    "physics": ("subject", "study", "studied", "science"),
    "momo": ("food", "meal", "dumpling", "lunch", "dinner"),
    "coffee": ("drink", "beverage", "caffeine", "morning"),
    "editor": ("ide", "code", "coding", "tool"),
    "meeting": ("call", "sync", "appointment", "calendar", "client"),
    "meal": ("eat", "ate", "food", "momo", "lunch", "dinner"),
    "khaye": ("eat", "ate", "meal", "food", "khayeko", "खाएँ", "खाएको"),
    "khayeko": ("eat", "ate", "khaye", "meal", "food"),
    "खाएँ": ("ate", "eat", "khaye", "खाएको"),
    "खाएको": ("ate", "eat", "khaye", "खाएँ"),
    "workstation": ("laptop", "computer", "desktop"),
    "upgrade": ("bought", "replaced", "upgraded"),
    "hobbies": ("like", "love", "playing", "gaming", "guitar"),
    "work": ("worked", "project", "meeting", "finished", "built"),
    "visit": ("visited", "went", "trip"),
    "play": ("played", "playing"),
    "finish": ("finished", "completed"),
    "buy": ("bought", "purchased"),
    "meet": ("met", "meeting"),
}


_QUERY_STOP = frozenset(
    "what did do was were is are be am i me my you your the a an and for of on in it to "
    "about how when why which where please tell thai yesterday today tomorrow previous day days ago "
    "last next this week now that had have has owner remember recall doing happened "
    "monday tuesday wednesday thursday friday saturday sunday "
    "maile malai mero ke k thiyo aaja hijo asti bholi parsi मैले के थियो हिजो आज अस्ति भोलि".split()
)


def _stem(token: str) -> str:
    """Light plural normalization so "cats" matches "cat"."""
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _synonyms_for(term: str) -> tuple[str, ...]:
    """Synonym lookup tolerant of stemming: "hobbie" (stemmed) must still
    find the "hobbies" entry, as must "hobby" variants."""
    vals = _SEMANTIC_SYNONYMS.get(term)
    if vals:
        return vals
    plural = term + "s"
    if plural in _SEMANTIC_SYNONYMS:
        return _SEMANTIC_SYNONYMS[plural]
    return _SEMANTIC_SYNONYMS.get(_stem(term), ())


def _search_terms(text: str) -> set[str]:
    # Keep Devanagari combining marks attached to their base characters.
    return {_stem(t) for t in re.findall(r"[\u0900-\u097F]+|[^\W_]+", (text or "").casefold())} - _QUERY_STOP


def _compute_embedding(text: str, dim: int = 96) -> list[float]:
    """Deterministic semantic + subword embedding (L2-normalized) with synonym expansion."""
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9\u0900-\u097F]+", (text or "").lower())
    for raw_tok in tokens:
        tok = _stem(raw_tok)
        features = [tok]
        for syn in _SEMANTIC_SYNONYMS.get(tok, ()):
            features.append(syn)
        for syn in _SEMANTIC_SYNONYMS.get(raw_tok, ()):
            if syn not in features:
                features.append(syn)
        if len(tok) >= 4:
            features.extend(tok[i : i + 3] for i in range(len(tok) - 2))
        for feat in features:
            h = int.from_bytes(hashlib.blake2b(feat.encode("utf-8"), digest_size=4).digest(), "little")
            idx = h % dim
            sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
            weight = 1.0 if feat == tok else (0.65 if feat in _synonyms_for(tok) or feat in _SEMANTIC_SYNONYMS.get(raw_tok, ()) else 0.35)
            vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [round(v / norm, 5) for v in vec]
    return vec


def _semantic_buckets(vec: list[float], top_k: int = 8) -> list[int]:
    """Return top-K active coordinate bucket IDs for indexed semantic candidate lookup."""
    indexed = sorted(((abs(v), i) for i, v in enumerate(vec) if abs(v) > 0.05), reverse=True)
    return [i for _, i in indexed[:top_k]]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


@dataclass
class ExtractedFact:
    category: UnifiedCategory
    subject_key: str
    content: str
    event_date: Optional[str] = None
    confidence: float = 0.85
    sensitivity: str = "normal"
    is_correction: bool = False
    correction_target: str = ""
    activity_verb: str = ""


def extract_facts_deterministic(
    user_text: str,
    *,
    reference_dt: Optional[datetime] = None,
) -> list[ExtractedFact]:
    """Deterministically extract multiple structured facts from confirmed owner statements."""
    raw = (user_text or "").strip()
    if not raw or len(raw) < 4:
        return []
    if _is_sensitive_text(raw):
        return []

    ref = reference_dt or datetime.now().astimezone()
    # A direct address is not part of the fact itself. Do not strip arbitrary
    # prefixes: embedded first-person statements may be quoted or reported.
    raw = re.sub(r"^(?:hey\s+)?(?:zaya|jarvis)\b[,:]?\s+", "", raw, count=1, flags=re.I)
    if (_HYPOTHETICAL_OR_QUOTED_RE.search(raw)
            or re.search(r"""["“‘]\s*(?:i|we|maile)\b""", raw, re.I)
            or re.search(r"(?:^|\s)'\s*(?:i|we|maile)\b", raw, re.I)):
        return []
    # Split coordinated clauses, not coordinated objects such as "guitar and gaming".
    clauses = [c.strip() for c in re.split(
        r"[;\n]+|\.(?=\s|$)|\s+\band\b\s+(?=(?:i|we|maile|my|mero|"
        r"ate|had|drank|ordered|cooked|studied|learned|practiced|worked on|coded|built|"
        r"wrote|played|ran|walked|visited|went to|watched|read|finished|bought|met|"
        r"started|fixed)\b)", raw, flags=re.I,
    ) if c.strip()]
    facts: list[ExtractedFact] = []

    for idx, clause in enumerate(clauses):
        if "?" in clause:
            continue
        if _HYPOTHETICAL_OR_QUOTED_RE.search(clause):
            continue

        is_corr = False
        clean = clause
        m_corr = _CORRECTION_RE.match(clause)
        if m_corr:
            is_corr = True
            clean = m_corr.group(1).strip()

        if _HYPOTHETICAL_OR_QUOTED_RE.search(clean) or re.search(r"\b(?:if|unless)\b", clean, re.I):
            continue
        event_date = resolve_relative_date(clean, ref)
        correction_target = ""
        if is_corr:
            clean, _, correction_target = re.sub(r",\s+not\s+", " --not-- ", clean, count=1, flags=re.I).partition(" --not-- ")

        matched = False
        for pat in _EPISODIC_PATTERNS:
            if pat is _EPISODIC_PATTERNS[1] and idx == 0:
                continue
            m = pat.search(clean)
            if m:
                when = event_date
                if pat in _EPISODIC_PATTERNS[2:]:
                    obj = m.group(2).strip()
                    verb = m.group(3).lower()
                    content = f"Owner {verb} {obj}"
                else:
                    verb = m.group(1).lower()
                    obj = m.group(2).strip()
                    if verb == "had" and re.match(r"(?:(?:a|an|the)\s+)?(?:meeting|appointment|interview|call)\b", obj, re.I):
                        verb = "attended"
                    content = f"Owner {verb} {obj}"
                content += f" on {when}." if when else "."
                slug = hashlib.blake2b(content.lower().encode("utf-8"), digest_size=4).hexdigest()
                facts.append(
                    ExtractedFact(
                        category=UnifiedCategory.EPISODIC,
                        subject_key=f"episodic:{when or 'undated'}:{slug}",
                        content=content,
                        event_date=when,
                        confidence=0.90,
                        is_correction=is_corr,
                        correction_target=correction_target.strip(),
                        activity_verb=verb,
                    )
                )
                matched = True
                break
        if matched:
            continue

        for pat in _PROSPECTIVE_PATTERNS:
            m = pat.search(clean)
            if m:
                kind = m.group(1).lower()
                detail = m.group(2).strip()
                slug = hashlib.blake2b(f"{kind}:{detail}".lower().encode("utf-8"), digest_size=4).hexdigest()
                facts.append(
                    ExtractedFact(
                        category=UnifiedCategory.PROSPECTIVE,
                        subject_key=f"prospective:{kind}:{slug}",
                        content=f"Upcoming {kind}: {detail}" + (f" (date: {event_date})" if event_date else ""),
                        event_date=event_date,
                        confidence=0.88,
                        is_correction=is_corr,
                    )
                )
                matched = True
                break
        if matched:
            continue

        for pat in _PREFERENCE_PATTERNS:
            m = pat.search(clean)
            if m:
                key_part = re.sub(r"\s+", "_", m.group(1).strip().lower())[:40]
                if pat is _PREFERENCE_PATTERNS[-1]:
                    key_part = "interest:" + " ".join(m.group(2).lower().split())[:80]
                facts.append(
                    ExtractedFact(
                        category=UnifiedCategory.SEMANTIC,
                        subject_key=f"pref:{key_part}",
                        content=clean,
                        event_date=event_date,
                        confidence=0.86,
                        is_correction=is_corr,
                    )
                )
                break

    return facts


class UnifiedMemoryService:
    """Authoritative SQLite FTS5 + cached semantic embedding memory service."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path is None:
            db_path = get_memory_dir() / "unified_memory.db"
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS unified_memories (
                    memory_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    subject_key TEXT NOT NULL,
                    content TEXT NOT NULL,
                    embedding_json TEXT NOT NULL DEFAULT '[]',
                    source TEXT NOT NULL DEFAULT 'owner_interaction',
                    observed_at REAL NOT NULL,
                    event_date TEXT,
                    valid_from REAL,
                    valid_until REAL,
                    confidence REAL NOT NULL DEFAULT 0.85,
                    sensitivity TEXT NOT NULL DEFAULT 'normal',
                    owner_scope TEXT NOT NULL DEFAULT 'owner',
                    revision INTEGER NOT NULL DEFAULT 1,
                    superseded_by TEXT,
                    active INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_um_cat_key ON unified_memories (category, subject_key, active);
                CREATE INDEX IF NOT EXISTS idx_um_event_date ON unified_memories (event_date, active);

                CREATE VIRTUAL TABLE IF NOT EXISTS unified_memories_fts USING fts5(
                    memory_id UNINDEXED,
                    category UNINDEXED,
                    subject_key,
                    content,
                    event_date
                );

                CREATE TABLE IF NOT EXISTS unified_memory_sem_idx (
                    bucket INTEGER NOT NULL,
                    memory_id TEXT NOT NULL,
                    PRIMARY KEY (bucket, memory_id)
                );
                """
            )
            # Safe migration for pre-existing tables without embedding_json
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(unified_memories)").fetchall()}
            if "embedding_json" not in cols:
                self._conn.execute("ALTER TABLE unified_memories ADD COLUMN embedding_json TEXT NOT NULL DEFAULT '[]'")
            self._conn.execute(
                "DELETE FROM unified_memory_sem_idx WHERE memory_id IN "
                "(SELECT memory_id FROM unified_memories WHERE active=0)"
            )
            self._conn.commit()
            # Backfill migrated rows whose embedding was never computed
            # (embedding_json='[]' parses fine, then cosine reads 0.0 forever
            # and the semantic index never surfaces them as candidates).
            stale = self._conn.execute(
                "SELECT memory_id, content, embedding_json FROM unified_memories WHERE active=1").fetchall()
            for row in stale:
                try:
                    emb = json.loads(row["embedding_json"] or "[]")
                except Exception:
                    emb = []
                if not emb or len(emb) != 96:
                    fresh = _compute_embedding(row["content"])
                    self._conn.execute(
                        "UPDATE unified_memories SET embedding_json=? WHERE memory_id=?",
                        (json.dumps(fresh), row["memory_id"]))
                    self._conn.execute(
                        "DELETE FROM unified_memory_sem_idx WHERE memory_id=?", (row["memory_id"],))
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO unified_memory_sem_idx (bucket, memory_id) VALUES (?, ?)",
                        [(b, row["memory_id"]) for b in _semantic_buckets(fresh)])
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def store(
        self,
        *,
        category: UnifiedCategory | str,
        subject_key: str,
        content: str,
        source: str = "owner_interaction",
        trust_level: str = TRUST_UNKNOWN,
        owner_consent: bool = True,
        event_date: Optional[str] = None,
        confidence: float = 0.85,
        sensitivity: str = "normal",
        supersede_existing: bool = False,
        observed_at: Optional[float] = None,
    ) -> Optional[str]:
        """Persist a memory item after fail-closed trust, consent, provenance, and SensitiveDataGuard checks."""
        if not owner_consent or trust_level not in _ALLOWED_MEMORY_TRUST:
            return None
        if source in {"assistant_guess", "external_message", "web_content", "untrusted_document"}:
            return None
        if _is_sensitive_text(content):
            return None

        cat = category.value if isinstance(category, UnifiedCategory) else str(category)
        now = observed_at if observed_at is not None else time.time()
        mid = f"mem_{uuid.uuid4().hex[:12]}"
        emb = _compute_embedding(content)
        emb_json = json.dumps(emb)

        with self._lock, self._conn:
            existing_rows = self._conn.execute(
                "SELECT memory_id, content, revision FROM unified_memories WHERE category=? AND subject_key=? AND active=1 ORDER BY revision DESC",
                (cat, subject_key),
            ).fetchall()
            existing = existing_rows[0] if existing_rows else None

            for row in existing_rows:
                if row["content"].strip().lower() == content.strip().lower():
                    return str(row["memory_id"])

            rev = 1
            if existing_rows and supersede_existing:
                # Deactivate *every* active row for this key, not just the
                # newest — duplicates otherwise co-exist after supersession.
                rev = max(int(r["revision"]) for r in existing_rows) + 1
                for row in existing_rows:
                    self._conn.execute(
                        "UPDATE unified_memories SET active=0, superseded_by=?, valid_until=? WHERE memory_id=?",
                        (mid, now, row["memory_id"]),
                    )
                    self._conn.execute(
                        "DELETE FROM unified_memories_fts WHERE memory_id=?",
                        (row["memory_id"],),
                    )
                    self._conn.execute(
                        "DELETE FROM unified_memory_sem_idx WHERE memory_id=?",
                        (row["memory_id"],),
                    )

            self._conn.execute(
                """
                INSERT INTO unified_memories (
                    memory_id, category, subject_key, content, embedding_json, source,
                    observed_at, event_date, valid_from, confidence, sensitivity, revision, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (mid, cat, subject_key, content, emb_json, source, now, event_date, now, confidence, sensitivity, rev),
            )
            self._conn.execute(
                "INSERT INTO unified_memories_fts (memory_id, category, subject_key, content, event_date) VALUES (?, ?, ?, ?, ?)",
                (mid, cat, subject_key, content, event_date or ""),
            )
            for b in _semantic_buckets(emb):
                self._conn.execute(
                    "INSERT OR IGNORE INTO unified_memory_sem_idx (bucket, memory_id) VALUES (?, ?)",
                    (b, mid),
                )
            return mid

    def learn_from_interaction(
        self,
        user_text: str,
        *,
        reference_dt: Optional[datetime] = None,
        auto_memory_enabled: bool = False,
        owner_consent: bool = False,
        trust_level: str = TRUST_UNKNOWN,
    ) -> list[str]:
        """Automatic learning pipeline invoked after accepted owner interactions (fail-closed)."""
        if not auto_memory_enabled or not owner_consent or trust_level not in _ALLOWED_MEMORY_TRUST:
            return []
        facts = extract_facts_deterministic(user_text, reference_dt=reference_dt)
        stored_ids: list[str] = []
        for fact in facts:
            with self._lock:
                subject, content, date = fact.subject_key, fact.content, fact.event_date
                supersede = fact.is_correction or fact.category == UnifiedCategory.SEMANTIC
                if fact.is_correction and fact.category == UnifiedCategory.EPISODIC:
                    match = self._correction_match(fact)
                    if match is None:
                        # Ambiguous/no prior event: keep the corrected fact as
                        # a new row instead of discarding the owner's words.
                        supersede = False
                    else:
                        subject, date = match["subject_key"], date or match["event_date"]
                        if date and not fact.event_date:
                            content = content.rstrip(".") + f" on {date}."
                elif fact.is_correction and subject.startswith("pref:interest:"):
                    # Single-valued predicates (use/prefer): an explicit
                    # correction replaces the prior value for the same verb
                    # instead of keying by the new object (which never matches).
                    vm = re.search(r"\b(use|prefer)\b", content, re.I)
                    if vm:
                        verb = vm.group(1).lower()
                        priors = self._conn.execute(
                            "SELECT subject_key, content FROM unified_memories "
                            "WHERE active=1 AND category=? AND subject_key LIKE 'pref:interest:%'",
                            (UnifiedCategory.SEMANTIC.value,)).fetchall()
                        same_verb = [r for r in priors
                                     if re.search(rf"\b{verb}\b", r["content"], re.I)]
                        if len(same_verb) == 1:
                            subject = same_verb[0]["subject_key"]
                mid = self.store(
                    category=fact.category, subject_key=subject, content=content,
                    source="owner_interaction", trust_level=trust_level,
                    owner_consent=owner_consent, event_date=date,
                    confidence=fact.confidence, sensitivity=fact.sensitivity,
                    supersede_existing=supersede,
                    observed_at=(reference_dt.timestamp() if reference_dt else None),
                )
            if mid:
                stored_ids.append(mid)
        return stored_ids

    def _correction_match(self, fact: ExtractedFact):
        rows = self._conn.execute(
            "SELECT subject_key, content, event_date FROM unified_memories "
            "WHERE active=1 AND category=? AND (? IS NULL OR event_date IS NULL OR event_date=?) "
            "AND content LIKE ? ORDER BY observed_at DESC",
            (UnifiedCategory.EPISODIC.value, fact.event_date, fact.event_date,
             f"Owner {fact.activity_verb} %"),
        ).fetchall()
        if fact.correction_target:
            target = re.sub(r"^(?:a|an|the)\s+", "", fact.correction_target.lower()).rstrip(".?!")
            # Drop a trailing temporal phrase ("momo yesterday", "on 2026-12-11"):
            # stored content carries the resolved date, never the raw phrase.
            target = re.sub(r"\s+(?:yesterday|today|tomorrow|last night|on\s+\d{4}-\d{2}-\d{2}|\d{4}-\d{2}-\d{2}|\d+\s+days?\s+ago)$",
                            "", target).strip().rstrip(".?!")
            rows = [row for row in rows if re.search(rf"\b{re.escape(target)}\b", row["content"], re.I)]
        return rows[0] if len(rows) == 1 else None

    def forget(self, memory_id: str) -> bool:
        """Soft-deactivate a memory (keeps revision history, removes from active FTS & semantic indexes)."""
        with self._lock:
            cur = self._conn.execute("UPDATE unified_memories SET active=0 WHERE memory_id=?", (memory_id,))
            self._conn.execute("DELETE FROM unified_memories_fts WHERE memory_id=?", (memory_id,))
            self._conn.execute("DELETE FROM unified_memory_sem_idx WHERE memory_id=?", (memory_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def purge(self, memory_id: str) -> bool:
        """Permanently delete a memory record and all its index entries."""
        with self._lock:
            self._conn.execute("DELETE FROM unified_memories_fts WHERE memory_id=?", (memory_id,))
            self._conn.execute("DELETE FROM unified_memory_sem_idx WHERE memory_id=?", (memory_id,))
            cur = self._conn.execute("DELETE FROM unified_memories WHERE memory_id=?", (memory_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def migrate_from_legacy_dict(self, memory_dict: dict[str, Any], *, trust_level: str = TRUST_LOCAL_OWNER) -> int:
        """Safely migrate existing legacy memory_manager entries without losing data."""
        if trust_level not in _ALLOWED_MEMORY_TRUST or not isinstance(memory_dict, dict):
            return 0
        migrated = 0
        for cat, entries in memory_dict.items():
            if not isinstance(entries, dict):
                continue
            for key, val in entries.items():
                text = val.get("value") if isinstance(val, dict) else str(val)
                if text and self.store(
                    category=UnifiedCategory.SEMANTIC,
                    subject_key=f"legacy:{cat}:{key}",
                    content=f"{key}: {text}",
                    source="legacy_migration",
                    trust_level=trust_level,
                ):
                    migrated += 1
        return migrated

    def export_all(self, *, include_sensitive: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if include_sensitive:
                rows = self._conn.execute("SELECT * FROM unified_memories WHERE active=1 ORDER BY observed_at DESC").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM unified_memories WHERE active=1 AND sensitivity='normal' ORDER BY observed_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def retrieve(
        self,
        query: str,
        *,
        limit: int = 5,
        reference_dt: Optional[datetime] = None,
        max_tokens: int = 1500,
        category: str | None = None,
    ) -> dict[str, Any]:
        """Indexed FTS5 + date-index candidate retrieval with cached-embedding RRF reranking."""
        if is_live_telemetry_query(query):
            return {
                "abstain": True,
                "reason": "live_telemetry_requires_authoritative_source",
                "items": [],
                "context": "",
            }

        if limit <= 0 or max_tokens <= 0:
            return {"abstain": True, "reason": "budget_exhausted", "items": [], "context": ""}
        limit = min(5, limit)  # owner-recall cap: at most five memories
        date_range = resolve_date_range(query, reference_dt)
        if date_range is None and re.search(r"\b(?:\d+\s+days?\s+ago|20\d{2}-\d{2}-\d{2})\b", query or "", re.I):
            return {"abstain": True, "reason": "invalid_date", "items": [], "context": ""}
        tokens = sorted((term for term in _search_terms(query) if not term.isdigit()), key=lambda t: (-len(t), t))
        date_args = (date_range[0], *date_range) if date_range else (None, None, None)
        if not tokens and not date_range:
            return {"abstain": True, "reason": "empty_query", "items": [], "context": ""}

        with self._lock:
            fts_ranks: dict[str, int] = {}
            candidate_ids: set[str] = set()
            if tokens:
                expanded_tokens: list[str] = []
                for t in tokens[:10]:
                    if t not in expanded_tokens:
                        expanded_tokens.append(t)
                    for syn in _synonyms_for(t)[:5]:
                        if syn not in expanded_tokens:
                            expanded_tokens.append(syn)
                fts_q = " OR ".join(f'"{t}"' for t in expanded_tokens[:24])
                try:
                    fts_rows = self._conn.execute(
                        "SELECT f.memory_id FROM unified_memories_fts f "
                        "JOIN unified_memories m ON m.memory_id=f.memory_id "
                        "WHERE unified_memories_fts MATCH ? AND m.active=1 AND m.sensitivity='normal' "
                        "AND (? IS NULL OR m.event_date BETWEEN ? AND ?) "
                        "AND (? IS NULL OR m.category=?) ORDER BY rank, m.observed_at DESC, m.memory_id LIMIT 80",
                        (fts_q, *date_args, category, category),

                    ).fetchall()
                    for idx, r in enumerate(fts_rows):
                        fts_ranks[r["memory_id"]] = idx + 1
                        candidate_ids.add(r["memory_id"])
                except sqlite3.OperationalError:
                    pass

            if date_range and not tokens:
                d_rows = self._conn.execute(
                    "SELECT memory_id FROM unified_memories WHERE active=1 AND sensitivity='normal' "
                    "AND event_date BETWEEN ? AND ? AND (? IS NULL OR category=?) ORDER BY observed_at DESC, memory_id LIMIT 80",
                    (*date_range, category, category),
                ).fetchall()
                for r in d_rows:
                    candidate_ids.add(r["memory_id"])

            q_emb = _compute_embedding(query)
            q_buckets = _semantic_buckets(q_emb)
            if q_buckets:
                b_ph = ",".join("?" for _ in q_buckets)
                sem_rows = self._conn.execute(
                    f"SELECT m.memory_id FROM unified_memory_sem_idx i JOIN unified_memories m "
                    f"ON m.memory_id=i.memory_id WHERE i.bucket IN ({b_ph}) "
                    f"AND m.active=1 AND m.sensitivity='normal' "
                    f"AND (? IS NULL OR m.event_date BETWEEN ? AND ?) AND (? IS NULL OR m.category=?) GROUP BY m.memory_id "
                    f"ORDER BY COUNT(*) DESC, m.observed_at DESC, m.memory_id LIMIT 80",
                    (*q_buckets, *date_args, category, category),

                ).fetchall()
                for r in sem_rows:
                    candidate_ids.add(r["memory_id"])

            if not candidate_ids:
                return {"abstain": True, "reason": "no_relevant_match", "items": [], "context": ""}

            placeholders = ",".join("?" for _ in candidate_ids)
            cand_rows = self._conn.execute(
                f"SELECT * FROM unified_memories WHERE active=1 AND memory_id IN ({placeholders})",
                tuple(candidate_ids),
            ).fetchall()

            # Enforce strict temporal correctness when query specifies a date/range
            if date_range:
                cand_rows = [
                    r for r in cand_rows
                    if r["event_date"] and date_range[0] <= r["event_date"] <= date_range[1]
                ]
            if not cand_rows:
                return {"abstain": True, "reason": "no_match_for_requested_date", "items": [], "context": ""}

            sim_scores: list[tuple[str, float]] = []
            for row in cand_rows:
                try:
                    emb = json.loads(row["embedding_json"] or "[]")
                except Exception:
                    emb = []
                if not emb or len(emb) != len(q_emb):
                    emb = _compute_embedding(row["content"])
                sim = _cosine(q_emb, emb)
                sim_scores.append((row["memory_id"], sim))
            sim_scores.sort(key=lambda x: -x[1])
            sim_ranks = {mid: idx + 1 for idx, (mid, sim) in enumerate(sim_scores) if sim >= 0.20}
            query_terms = set(tokens)
            expanded_query = query_terms.union(*(set(_synonyms_for(term)) for term in query_terms))

            by_id = {r["memory_id"]: dict(r) for r in cand_rows}
            fused: list[tuple[float, dict[str, Any]]] = []
            for mid, item in by_id.items():
                item_terms = _search_terms(item["content"])
                concepts = item_terms.union(*(set(_synonyms_for(term)) for term in item_terms))
                if tokens and mid not in sim_ranks and not (expanded_query & item_terms or query_terms & concepts):
                    continue  # Hash collisions and matching dates are not evidence of relevance.
                    # (Candidates that already cleared the cosine threshold are
                    # relevant even without a shared lexical/synonym token.)
                rrf = 0.0
                if mid in fts_ranks:
                    rrf += 1.0 / (60.0 + fts_ranks[mid])
                if mid in sim_ranks:
                    rrf += 1.0 / (60.0 + sim_ranks[mid])
                if date_range and item.get("event_date"):
                    rrf += 0.04
                fused.append((rrf, item))

            fused.sort(key=lambda x: (-x[0], -x[1]["observed_at"]))
            selected: list[dict[str, Any]] = []
            char_budget = max_tokens * 4
            used_chars = 0
            lines: list[str] = []
            for _, item in fused[:limit]:
                prefix = f"- [{item['category']}] "
                if item.get("event_date") and item["event_date"] not in item["content"]:
                    prefix += f"{item['event_date']} · "
                remaining = char_budget - used_chars - (1 if lines else 0)
                if remaining <= len(prefix) + 4:
                    break
                content_text = item["content"]
                if len(prefix) + len(content_text) > remaining:
                    content_text = content_text[: max(0, remaining - len(prefix) - 3)] + "..."
                line = prefix + content_text
                lines.append(line)
                bounded_item = dict(item)
                bounded_item["content"] = content_text
                bounded_item.pop("embedding_json", None)
                selected.append(bounded_item)
                used_chars += len(line) + (1 if len(lines) > 1 else 0)

            return {
                "abstain": len(selected) == 0,
                "reason": "ok" if selected else ("budget_exhausted" if fused else "no_relevant_match"),
                "items": selected,
                "context": "\n".join(lines),
            }


_global_memory: Optional[UnifiedMemoryService] = None


def get_unified_memory() -> UnifiedMemoryService:
    global _global_memory
    if _global_memory is None:
        _global_memory = UnifiedMemoryService()
    return _global_memory
