from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from core.personal_memory import SensitiveDataGuard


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
    "yesterday": -1,
    "last night": -1,
    "day before yesterday": -2,
    "tomorrow": 1,
    "day after tomorrow": 2,
}

_LIVE_TELEMETRY_RE = re.compile(
    r"\b(current|right now|live|at the moment)\b.*\b(cpu|gpu|ram|memory usage|network|battery|disk|temperature|fps|wifi)\b"
    r"|\b(cpu|gpu|ram|battery|network|disk)\s+(usage|load|temp|temperature|status|speed)\s*(now|currently)?\b",
    re.IGNORECASE,
)

_EPISODIC_PATTERNS = [
    re.compile(r"\b(?:i|we)\s+(ate|had|cooked|visited|went to|watched|read|finished|bought|met|started|fixed)\s+(.+?)(?:\s+(yesterday|today|last night|this morning|day before yesterday))?[.!?]*$", re.IGNORECASE),
]
_PREFERENCE_PATTERNS = [
    re.compile(r"\bmy\s+favorite\s+([a-z0-9 _-]+?)\s+is\s+(.+?)[.!?]*$", re.IGNORECASE),
    re.compile(r"\bi\s+(prefer|like|love|hate|dislike|use)\s+(.+?)[.!?]*$", re.IGNORECASE),
]
_PROSPECTIVE_PATTERNS = [
    re.compile(r"\b(?:i\s+have|we\s+have|there\s+is)\s+(?:a|an)?\s*(meeting|deadline|appointment|flight|call|exam|interview)\s+(.+?)[.!?]*$", re.IGNORECASE),
]
_CORRECTION_RE = re.compile(r"^(?:actually|correction|no,|wait,)\s*(.+)$", re.IGNORECASE)


def is_live_telemetry_query(query: str) -> bool:
    """Return True when the query asks for live hardware/device state that must NOT be answered from old memory."""
    return bool(_LIVE_TELEMETRY_RE.search((query or "").strip()))


def resolve_relative_date(text: str, reference_dt: Optional[datetime] = None) -> Optional[str]:
    """Resolve relative date mentions in text to ISO YYYY-MM-DD in owner's local timezone."""
    ref = reference_dt or datetime.now().astimezone()
    low = (text or "").lower()
    for phrase, offset in sorted(_RELATIVE_DAY_OFFSETS.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return (ref + timedelta(days=offset)).date().isoformat()
    m = re.search(r"\b(\d+)\s+days?\s+ago\b", low)
    if m:
        return (ref - timedelta(days=int(m.group(1)))).date().isoformat()
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", low)
    if m_iso:
        return m_iso.group(1)
    return None


@dataclass
class ExtractedFact:
    category: UnifiedCategory
    subject_key: str
    content: str
    event_date: Optional[str] = None
    confidence: float = 0.85
    sensitivity: str = "normal"
    is_correction: bool = False


_EXTRA_SECRET_RE = re.compile(
    r"(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z\-_]{35}|AKIA[0-9A-Z]{16})"
)


def _is_sensitive_text(text: str) -> bool:
    blocked, _ = SensitiveDataGuard.inspect(text)
    return blocked or bool(_EXTRA_SECRET_RE.search(text or ""))


def extract_facts_deterministic(
    user_text: str,
    *,
    reference_dt: Optional[datetime] = None,
) -> list[ExtractedFact]:
    """Deterministically extract structured durable facts without calling an LLM."""
    raw = (user_text or "").strip()
    if not raw or len(raw) < 4:
        return []
    if "?" in raw and not raw.lower().startswith("actually"):
        return []

    if _is_sensitive_text(raw):
        return []

    ref = reference_dt or datetime.now().astimezone()
    is_corr = False
    clean = raw
    m_corr = _CORRECTION_RE.match(raw)
    if m_corr:
        is_corr = True
        clean = m_corr.group(1).strip()

    event_date = resolve_relative_date(clean, ref)
    facts: list[ExtractedFact] = []

    for pat in _EPISODIC_PATTERNS:
        m = pat.search(clean)
        if m:
            verb = m.group(1).lower()
            obj = m.group(2).strip()
            when = event_date or ref.date().isoformat()
            facts.append(
                ExtractedFact(
                    category=UnifiedCategory.EPISODIC,
                    subject_key=f"episodic:{verb}:{when}",
                    content=f"Owner {verb} {obj} on {when}.",
                    event_date=when,
                    confidence=0.90,
                    is_correction=is_corr,
                )
            )
            return facts

    for pat in _PROSPECTIVE_PATTERNS:
        m = pat.search(clean)
        if m:
            kind = m.group(1).lower()
            detail = m.group(2).strip()
            facts.append(
                ExtractedFact(
                    category=UnifiedCategory.PROSPECTIVE,
                    subject_key=f"prospective:{kind}",
                    content=f"Upcoming {kind}: {detail}" + (f" (date: {event_date})" if event_date else ""),
                    event_date=event_date,
                    confidence=0.88,
                    is_correction=is_corr,
                )
            )
            return facts

    for pat in _PREFERENCE_PATTERNS:
        m = pat.search(clean)
        if m:
            key_part = re.sub(r"\s+", "_", m.group(1).strip().lower())[:40]
            val = m.group(2).strip()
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
            return facts

    return facts


def _char_trigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", " ", (text or "").lower().strip())
    if len(s) < 3:
        return {s} if s else set()
    return {s[i : i + 3] for i in range(len(s) - 2)}


def _jaccard_trigram(a: str, b: str) -> float:
    ta, tb = _char_trigrams(a), _char_trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class UnifiedMemoryService:
    """Authoritative SQLite FTS5 + trigram hybrid memory service across 6 categories."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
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
                """
            )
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
        event_date: Optional[str] = None,
        confidence: float = 0.85,
        sensitivity: str = "normal",
        supersede_existing: bool = False,
        observed_at: Optional[float] = None,
    ) -> Optional[str]:
        """Persist a memory item after checking SensitiveDataGuard. Never stores secrets."""
        if _is_sensitive_text(content):
            return None
        if source == "assistant_guess":
            return None

        cat = category.value if isinstance(category, UnifiedCategory) else str(category)
        now = observed_at if observed_at is not None else time.time()
        mid = f"mem_{uuid.uuid4().hex[:12]}"

        with self._lock:
            existing = self._conn.execute(
                "SELECT memory_id, content, revision FROM unified_memories WHERE category=? AND subject_key=? AND active=1 ORDER BY revision DESC LIMIT 1",
                (cat, subject_key),
            ).fetchone()

            if existing is not None and existing["content"].strip().lower() == content.strip().lower():
                return str(existing["memory_id"])

            rev = 1
            if existing is not None and supersede_existing:
                rev = int(existing["revision"]) + 1
                self._conn.execute(
                    "UPDATE unified_memories SET active=0, superseded_by=?, valid_until=? WHERE memory_id=?",
                    (mid, now, existing["memory_id"]),
                )
                self._conn.execute(
                    "DELETE FROM unified_memories_fts WHERE memory_id=?",
                    (existing["memory_id"],),
                )

            self._conn.execute(
                """
                INSERT INTO unified_memories (
                    memory_id, category, subject_key, content, source,
                    observed_at, event_date, valid_from, confidence, sensitivity, revision, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (mid, cat, subject_key, content, source, now, event_date, now, confidence, sensitivity, rev),
            )
            self._conn.execute(
                "INSERT INTO unified_memories_fts (memory_id, category, subject_key, content, event_date) VALUES (?, ?, ?, ?, ?)",
                (mid, cat, subject_key, content, event_date or ""),
            )
            self._conn.commit()
            return mid

    def learn_from_interaction(
        self,
        user_text: str,
        *,
        reference_dt: Optional[datetime] = None,
        auto_memory_enabled: bool = True,
    ) -> list[str]:
        """Automatic learning pipeline invoked after accepted owner interactions."""
        if not auto_memory_enabled:
            return []
        facts = extract_facts_deterministic(user_text, reference_dt=reference_dt)
        stored_ids: list[str] = []
        for fact in facts:
            mid = self.store(
                category=fact.category,
                subject_key=fact.subject_key,
                content=fact.content,
                source="owner_interaction",
                event_date=fact.event_date,
                confidence=fact.confidence,
                sensitivity=fact.sensitivity,
                supersede_existing=fact.is_correction or fact.category == UnifiedCategory.SEMANTIC,
                observed_at=(reference_dt.timestamp() if reference_dt else None),
            )
            if mid:
                stored_ids.append(mid)
        return stored_ids

    def forget(self, memory_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("UPDATE unified_memories SET active=0 WHERE memory_id=?", (memory_id,))
            self._conn.execute("DELETE FROM unified_memories_fts WHERE memory_id=?", (memory_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def export_all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM unified_memories WHERE active=1 ORDER BY observed_at DESC").fetchall()
            return [dict(r) for r in rows]

    def retrieve(
        self,
        query: str,
        *,
        limit: int = 6,
        reference_dt: Optional[datetime] = None,
        max_tokens: int = 1500,
    ) -> dict[str, Any]:
        """Hybrid FTS5 + trigram RRF retrieval with temporal correctness and live-telemetry guard."""
        if is_live_telemetry_query(query):
            return {
                "abstain": True,
                "reason": "live_telemetry_requires_authoritative_source",
                "items": [],
                "context": "",
            }

        target_date = resolve_relative_date(query, reference_dt)
        tokens = [t for t in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(t) >= 2]
        if not tokens and not target_date:
            return {"abstain": True, "reason": "empty_query", "items": [], "context": ""}

        with self._lock:
            fts_ranks: dict[str, int] = {}
            if tokens:
                fts_q = " OR ".join(f'"{t}"' for t in tokens[:10])
                try:
                    fts_rows = self._conn.execute(
                        "SELECT memory_id FROM unified_memories_fts WHERE unified_memories_fts MATCH ? ORDER BY rank LIMIT 25",
                        (fts_q,),
                    ).fetchall()
                    for idx, r in enumerate(fts_rows):
                        fts_ranks[r["memory_id"]] = idx + 1
                except sqlite3.OperationalError:
                    pass

            all_active = self._conn.execute("SELECT * FROM unified_memories WHERE active=1").fetchall()
            if not all_active:
                return {"abstain": True, "reason": "no_memories", "items": [], "context": ""}

            # Trigram similarity ranking
            sim_scores: list[tuple[str, float]] = []
            for row in all_active:
                sim = _jaccard_trigram(query, row["content"])
                if target_date and row["event_date"] == target_date:
                    sim += 0.55
                if sim > 0.05 or row["memory_id"] in fts_ranks:
                    sim_scores.append((row["memory_id"], sim))
            sim_scores.sort(key=lambda x: -x[1])
            sim_ranks = {mid: idx + 1 for idx, (mid, _) in enumerate(sim_scores[:25])}

            # Reciprocal Rank Fusion (k=60)
            by_id = {r["memory_id"]: dict(r) for r in all_active}
            fused: list[tuple[float, dict[str, Any]]] = []
            for mid in set(fts_ranks) | set(sim_ranks):
                rrf = 0.0
                if mid in fts_ranks:
                    rrf += 1.0 / (60.0 + fts_ranks[mid])
                if mid in sim_ranks:
                    rrf += 1.0 / (60.0 + sim_ranks[mid])
                item = by_id[mid]
                if target_date and item.get("event_date") == target_date:
                    rrf += 0.04
                fused.append((rrf, item))

            fused.sort(key=lambda x: (-x[0], -x[1]["observed_at"]))
            selected: list[dict[str, Any]] = []
            char_budget = max_tokens * 4
            used_chars = 0
            for _, item in fused[:limit]:
                line = f"[{item['category']}] {item['content']}"
                if used_chars + len(line) > char_budget and selected:
                    break
                selected.append(item)
                used_chars += len(line) + 1

            context = "\n".join(f"- [{it['category']}] {it['content']}" for it in selected)
            return {
                "abstain": len(selected) == 0,
                "reason": "ok" if selected else "no_relevant_match",
                "items": selected,
                "context": context,
            }
