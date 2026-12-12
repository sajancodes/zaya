import json
import re
import shutil
from datetime import datetime, timezone
from threading import RLock
from pathlib import Path
import sys
import os
import tempfile
from copy import deepcopy
from memory.fact_policy import active as fact_active, confidence as fact_confidence, expiry as fact_expiry


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        from core.runtime_paths import get_user_data_dir
        return get_user_data_dir()
    return Path(__file__).resolve().parent.parent


BASE_DIR         = get_base_dir()
MEMORY_PATH      = BASE_DIR / "memory" / "long_term.json"
_lock            = RLock()
MAX_VALUE_LENGTH = 380

# ── Why there are two very different numbers here ────────────────────────────
#
# There used to be one: MEMORY_MAX_CHARS = 2200, applied to the whole store. It
# was a *storage* limit, and it existed only because the entire memory was
# pasted into the system prompt on every connect — so growing the memory grew
# every single request. When it filled, _trim_to_limit() deleted the oldest
# entries and printed one line to a console nobody reads. A memory described as
# "deeply remembers projects, preferences and personal context" was in practice
# two pages long, and quietly forgot your sister's name after a few weeks.
#
# Storage and prompt budget are now separate concerns:
#
#   MEMORY_MAX_CHARS  — a runaway guard, not a feature limit. Nothing normal
#                       reaches it; a bug writing in a loop does.
#   PROMPT_CORE_CHARS — what actually rides in the system prompt every session.
#                       Smaller than the old whole-memory dump, so sessions
#                       start *faster* than before, not slower.
#
# Everything above the core stays on disk and is fetched on demand by the
# recall_memory tool — see search_memory() and format_memory_for_prompt().
MEMORY_MAX_CHARS  = 200_000
PROMPT_CORE_CHARS = 900
PROMPT_INDEX_CHARS = 420
# Most entries any one category may contribute to the core block, so a person
# with forty stored preferences still gets their sister into the prompt.
PROMPT_MAX_PER_CATEGORY = 6

def _empty_memory() -> dict:
    return {
        "identity":      {},
        "preferences":   {},
        "projects":      {},
        "relationships": {},
        "wishes":        {},
        "notes":         {},
    }

def _sanitize_memory(data) -> dict | None:
    """Validate top-level shape; each known category must be a dict."""
    if not isinstance(data, dict):
        return None
    base = _empty_memory()
    for key in base:
        if not isinstance(data.get(key), dict):
            data[key] = {}
    if "sessions" in data and not isinstance(data["sessions"], list):
        data["sessions"] = []
    return data


def _memory_bak_path() -> Path:
    return MEMORY_PATH.with_suffix(".json.bak")


def load_memory(*, strict=False) -> dict:
    if not MEMORY_PATH.exists():
        return _empty_memory()
    with _lock:
        try:
            data = _sanitize_memory(json.loads(MEMORY_PATH.read_text(encoding="utf-8")))
            if data is None:
                raise ValueError('Memory must be a JSON object.')
            return data
        except Exception as e:
            if strict:
                raise
            # Fall back to the last successfully saved backup before giving
            # up: a torn main file must not silently erase every fact.
            try:
                data = _sanitize_memory(json.loads(_memory_bak_path().read_text(encoding="utf-8")))
                if data is not None:
                    print(f"[Memory] ⚠️ Load error ({e}); recovered from backup.")
                    return data
            except Exception:
                pass
            print(f"[Memory] ⚠️ Load error: {e}")
            return _empty_memory()

def _all_entries(memory: dict) -> list[tuple]:
    entries = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            if isinstance(entry, dict) and "value" in entry:
                entries.append((cat, key, entry))
            elif isinstance(entry, str) and entry:
                # Legacy bare-string entries are trim candidates too.
                entries.append((cat, key, {"value": entry, "updated": ""}))
    return entries


# Set by main.py so a trim can reach the activity log. Deleting something a
# person told you and mentioning it only on stdout is how a memory loses trust.
_trim_notifier = None


def set_trim_notifier(fn) -> None:
    """Register a callable(str) that surfaces trims to the user."""
    global _trim_notifier
    _trim_notifier = fn


def _trim_to_limit(memory: dict) -> dict:
    if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
        return memory
    entries = _all_entries(memory)
    entries.sort(key=lambda t: t[2].get("updated") or "0000-00-00")
    dropped = []
    for cat, key, _ in entries:
        if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
            break
        del memory[cat][key]
        dropped.append(f"{cat}/{key}")
        print(f"[Memory] 🗑️  Trimmed {cat}/{key}")
        try:
            from memory.knowledge_store import get_knowledge_store
            get_knowledge_store().delete_fact(cat, key)
        except Exception:
            pass
        try:
            from core.personal_memory import get_memory_brain
            get_memory_brain().forget_memory(key, category=cat)
        except Exception:
            pass
    if dropped and _trim_notifier:
        try:
            _trim_notifier(
                f"SYS: Memory full — forgot {len(dropped)} oldest entries "
                f"({', '.join(dropped[:3])}{'…' if len(dropped) > 3 else ''})"
            )
        except Exception:
            pass
    return memory

def save_memory(memory: dict) -> None:
    if not isinstance(memory, dict):
        return
    memory = _trim_to_limit(memory)
    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=MEMORY_PATH.parent,
                    prefix='.zaya-memory-', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(memory, stream, indent=2, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, MEMORY_PATH)
            try:
                shutil.copyfile(MEMORY_PATH, _memory_bak_path())
            except Exception:
                pass  # backup is best-effort; the atomic replace already landed
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


CATEGORY_VALUE_LENGTHS: dict[str, int] = {
    "identity": 380,
    "preferences": 380,
    "relationships": 380,
    "wishes": 500,
    "projects": 1200,
    "notes": 1200,
}


def _truncate_value(val: str, category: str = "") -> str:
    limit = CATEGORY_VALUE_LENGTHS.get(category.lower(), MAX_VALUE_LENGTH)
    if isinstance(val, str) and len(val) > limit:
        return val[:limit].rstrip() + "…"
    return val


def _recursive_update(target: dict, updates: dict, category: str = "") -> bool:
    changed = False
    for key, value in updates.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, dict) and "value" not in value:
            cat_name = category or key
            if key not in target or not isinstance(target[key], dict):
                target[key] = {}
                changed = True
            if _recursive_update(target[key], value, cat_name):
                changed = True
        else:
            cat_name = category or str(value.get("category", "") if isinstance(value, dict) else "")
            new_val  = _truncate_value(str(value["value"] if isinstance(value, dict) else value), cat_name)
            from core.personal_memory import SensitiveDataGuard
            is_sens, _ = SensitiveDataGuard.inspect(f"{key} {new_val}")
            if is_sens:
                print(f"[Memory] ⚠️ Blocked storing sensitive credential: {key}")
                continue
            existing = target.get(key, {})
            previous = existing if isinstance(existing, dict) else {}
            metadata = value if isinstance(value, dict) else {}
            confidence = fact_confidence(metadata.get("confidence", previous.get('confidence', 1.0)))
            if confidence < 0.7:
                continue
            try:
                expires_at = fact_expiry(metadata.get('expires_at', previous.get('expires_at')))
            except (TypeError, ValueError, OverflowError):
                continue
            now = datetime.now(timezone.utc).isoformat()
            entry = {"value": new_val, "updated": now[:10], "category": cat_name,
                     "source": metadata.get("source", previous.get('source', "user")), "confidence": confidence,
                     "created_at": previous.get("created_at", now), "updated_at": now,
                     "last_used_at": previous.get("last_used_at"), "expires_at": expires_at}
            if not isinstance(existing, dict) or any(existing.get(k) != entry.get(k) for k in
                    ('value', 'category', 'source', 'confidence', 'expires_at')):
                target[key] = entry
                changed = True
    return changed


def update_memory(memory_update: dict) -> dict:
    if not isinstance(memory_update, dict) or not memory_update:
        return load_memory()
    with _lock:
        memory = load_memory(strict=True)
        before = deepcopy(memory)
        if _recursive_update(memory, memory_update):
            save_memory(memory)
            accepted = {cat: {key: entry for key, entry in items.items()
                            if before.get(cat, {}).get(key) != entry}
                        for cat, items in memory.items() if isinstance(items, dict)}
            print(f"[Memory] Saved: {list(memory_update.keys())}")
            try:
                from memory.knowledge_store import get_knowledge_store
                get_knowledge_store().sync_from_json(accepted)
            except Exception as error:
                print(f'[Memory] Search index sync unavailable ({type(error).__name__}); JSON facts remain saved.')
    return memory

def _entry_value(entry) -> str:
    """Accept both the {'value': ..., 'updated': ...} shape and a bare string,
    because early versions of the store wrote plain strings."""
    if isinstance(entry, dict):
        if not fact_active(entry):
            return ''
        return str(entry.get("value", "") or "").strip()
    return str(entry or "").strip()


def _pretty(key: str) -> str:
    return key.replace("_", " ").strip()


# Identity is always in the prompt; these categories compete for the remaining
# budget by recency.
_CATEGORY_LABELS = {
    "preferences":   "Preferences",
    "projects":      "Active projects / goals",
    "relationships": "People in their life",
    "wishes":        "Wishes / plans",
    "notes":         "Notes",
}

_IDENTITY_FIELDS = ["name", "age", "birthday", "city", "job",
                    "language", "school", "nationality"]


def format_memory_for_prompt(memory: dict | None) -> str:
    """Build the memory block that goes into the system prompt.

    This used to dump everything. It now sends three things:

      1. IDENTITY  - always, in full. It is small, and it is wrong for the
         assistant to have to look up your name.
      2. RECENT    - the most recently updated entries from every other
         category, up to PROMPT_CORE_CHARS. Recency is the cheapest useful
         relevance signal available without embeddings.
      3. AN INDEX  - the *keys* of everything else, values omitted.

    Point 3 is what makes recall work at all. A model cannot decide to look
    something up if it does not know the thing exists: with only points 1 and 2,
    "who is Ayse?" would get "I don't know" while ayse_sister sat on disk
    unread. The index costs a few hundred characters and turns recall from a
    gamble into a lookup.

    Net effect on latency: this block is SMALLER than the old full dump, so
    every session connects with fewer tokens. Occasionally the model spends one
    extra round trip on recall_memory - covered by the acknowledgment it
    already speaks before any slow step."""
    if not memory:
        return ""

    core_lines: list[str] = []

    # 1. Identity - always first, but inside the same core budget: overflow
    # names fall through to the recall index like everything else.
    identity = memory.get("identity", {}) or {}
    _id_used = 0
    identity_overflow: list[str] = []

    def _add_identity(name: str, line: str) -> None:
        nonlocal _id_used
        if _id_used + len(line) + 1 <= PROMPT_CORE_CHARS:
            core_lines.append(line)
            _id_used += len(line) + 1
        else:
            identity_overflow.append(name)

    for field in _IDENTITY_FIELDS:
        val = _entry_value(identity.get(field))
        if not val:
            continue
        if field == "language":
            # Labelled as an observation, not a setting. A bare "Language:
            # English" line written months ago reads like a standing order and
            # was one of the reasons a Turkish question came back in English.
            _add_identity(field.title(),
                f"Has spoken to you in: {val} (an observation about the past — "
                f"always answer in the language of their CURRENT message)")
        else:
            _add_identity(field.title(), f"{field.title()}: {val}")
    for key, entry in identity.items():
        if key in _IDENTITY_FIELDS:
            continue
        val = _entry_value(entry)
        if val:
            _add_identity(_pretty(key), f"{_pretty(key).title()}: {val}")

    # 2. Everything else, most recently updated first
    rest: list[tuple[str, str, str, str]] = []   # (updated, cat, key, value)
    for cat in _CATEGORY_LABELS:
        for key, entry in (memory.get(cat, {}) or {}).items():
            val = _entry_value(entry)
            if not val:
                continue
            updated = (entry.get("updated", "") if isinstance(entry, dict) else "") or "0000-00-00"
            rest.append((updated, cat, key, val))
    rest.sort(key=lambda t: t[0], reverse=True)

    used    = sum(len(l) + 1 for l in core_lines)
    shown: dict[str, list[str]] = {}
    overflow: dict[str, list[str]] = {}

    # Recency decides order, but no single category may take the whole budget.
    # Without the cap, someone with forty stored preferences gets a prompt that
    # is forty preferences and not one person's name — the categories that
    # matter most in conversation are also the ones that change least often, so
    # pure recency systematically buries them.
    per_cat_used: dict[str, int] = {}
    for _updated, cat, key, val in rest:
        line = f"  - {_pretty(key).title()}: {val}"
        if (per_cat_used.get(cat, 0) < PROMPT_MAX_PER_CATEGORY
                and used + len(line) + 1 <= PROMPT_CORE_CHARS):
            shown.setdefault(cat, []).append(line)
            per_cat_used[cat] = per_cat_used.get(cat, 0) + 1
            used += len(line) + 1
        else:
            overflow.setdefault(cat, []).append(_pretty(key))

    # The index is a table of contents, so it is interleaved across categories
    # rather than continuing in recency order. Sorted by recency it would list
    # twenty-four preferences before the first relationship, and the one entry
    # the index exists for — the old fact the model has no other way to know
    # about — would fall off the end.
    indexed: list[str] = list(identity_overflow)
    if overflow:
        cats  = [c for c in _CATEGORY_LABELS if overflow.get(c)]
        cursor = {c: 0 for c in cats}
        while cats:
            for cat in list(cats):
                i = cursor[cat]
                if i >= len(overflow[cat]):
                    cats.remove(cat)
                    continue
                indexed.append(overflow[cat][i])
                cursor[cat] = i + 1

    for cat, label in _CATEGORY_LABELS.items():
        if shown.get(cat):
            core_lines.append("")
            core_lines.append(f"{label}:")
            core_lines.extend(shown[cat])

    if not core_lines and not indexed:
        return ""

    out = [
        "[WHAT YOU KNOW ABOUT THIS PERSON — use naturally, never recite like a list]",
        *core_lines,
    ]

    # 3. The index of what is on disk but not in this prompt
    if indexed:
        budget, names = PROMPT_INDEX_CHARS, []
        for n in indexed:
            if budget - len(n) - 2 < 0:
                break
            names.append(n)
            budget -= len(n) + 2
        if names:
            out.append("")
            out.append(
                "[ALSO REMEMBERED — values not shown here. Call recall_memory "
                "with a keyword to read any of these before saying you do not know]"
            )
            out.append(", ".join(names)
                       + (f" (+{len(indexed) - len(names)} more)"
                          if len(indexed) > len(names) else ""))

    return "\n".join(out) + "\n"


# ── Recall ────────────────────────────────────────────────────────────────────

def _score(query_words: list[str], cat: str, key: str, value: str) -> int:
    """Cheap lexical relevance. No embeddings, no network, no model call - this
    runs in well under a millisecond, which is the entire point: recall must
    cost one model round trip, never two."""
    hay_key = _pretty(key).lower()
    hay_val = value.lower()
    key_tokens = set(re.findall(r"[^\W_]+", hay_key))
    val_tokens = set(re.findall(r"[^\W_]+", hay_val))
    score   = 0
    for w in query_words:
        if not w:
            continue
        if w == hay_key:
            score += 10
        elif w in key_tokens:
            score += 6
        elif any(t.startswith(w) or w.startswith(t) for t in key_tokens):
            score += 3
        if w in val_tokens:
            score += 3
        elif any(t.startswith(w) or w.startswith(t) for t in val_tokens):
            score += 1
        if w == cat.lower():
            score += 1
    return score


def search_memory(query: str, limit: int = 5) -> str:
    limit = max(0, min(5, int(limit)))  # owner-recall cap: at most five
    with _lock:
        return _search_memory_locked(query, limit)


def _search_memory_locked(query: str, limit: int = 5) -> str:
    """Find stored facts matching `query`. Backs the recall_memory tool.

    KnowledgeStore (FTS5 BM25) hits are merged with a JSON scan; long_term.json
    is authoritative — index-only "ghost" facts (deleted from JSON) are dropped,
    mirrored facts take the JSON value, and JSON-only facts are never hidden
    behind an index hit.
    """
    current = load_memory()
    json_index: dict[tuple[str, str], object] = {}
    for cat, items in current.items():
        if isinstance(items, dict):
            for k, e in items.items():
                json_index[(str(cat).lower(), str(k).lower())] = e

    merged: list[dict] = []
    seen: set[tuple[str, str]] = set()
    try:
        from memory.knowledge_store import get_knowledge_store
        ks_results = get_knowledge_store().search_hybrid(query, limit=limit)
        for result in ks_results:
            pair = (str(result['category']).lower(), str(result['key']).lower())
            entry = json_index.get(pair)
            if entry is None:
                continue  # ghost: in the index but deleted from authoritative JSON
            value = _entry_value(entry)
            if not value:
                continue
            merged.append({'category': result['category'], 'key': result['key'], 'value': value})
            seen.add(pair)
    except Exception:
        pass

    words = [w for w in re.split(r"[^\w]+", (query or "").lower()) if len(w) > 1]
    json_rows: list[tuple[int, str, str, str]] = []
    for cat, items in current.items():
        if not isinstance(items, dict):
            continue                     # skip 'sessions', which is a list
        for key, entry in items.items():
            if (str(cat).lower(), str(key).lower()) in seen:
                continue
            val = _entry_value(entry)
            if not val:
                continue
            s = _score(words, cat, key, val) if words else 1
            if s > 0:
                json_rows.append((s, cat, key, val))
    json_rows.sort(key=lambda r: (-r[0], r[2]))
    for _s, cat, key, val in json_rows:
        if len(merged) >= limit:
            break
        merged.append({'category': cat, 'key': key, 'value': val})

    if not merged:
        return (f"Nothing stored about '{query}'." if query
                else "I have not stored anything about this person yet.")

    lines = [f"{r['category']}/{_pretty(r['key'])}: {r['value']}" for r in merged[:limit]]
    head = (f"Stored facts matching '{query}':" if query
            else "Everything currently stored:")
    return head + "\n" + "\n".join(lines)


def all_entries_for_ui() -> list[dict]:
    """Flat list for the memory panel: what Zaya knows, and when it learned it.
    Sorted newest first so the panel opens on what changed most recently."""
    memory = load_memory()
    rows = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            val = _entry_value(entry)
            if not val:
                continue
            rows.append({
                "category": cat,
                "key":      key,
                "value":    val,
                "updated":  (entry.get("updated", "") if isinstance(entry, dict) else ""),
            })
    rows.sort(key=lambda r: (r["updated"] or "0000-00-00"), reverse=True)
    return rows

def remember(key: str, value: str, category: str = "notes") -> str:
    valid = {"identity", "preferences", "projects", "relationships", "wishes", "notes"}
    if category not in valid:
        category = "notes"
    from core.personal_memory import SensitiveDataGuard, get_memory_brain
    is_sens, reason = SensitiveDataGuard.inspect(f"{key} {value}")
    if is_sens:
        return f"Blocked: {reason}"
    get_memory_brain().remember(key, value, category=category, explicit_consent=True)
    update_memory({category: {key: {"value": value}}})
    return f"Remembered: {category}/{key} = {value}"


def forget(key: str, category: str = "notes") -> str:
    # Durable JSON delete FIRST: if the save fails, nothing else has been
    # touched and the fact is not half-forgotten (previously the indexes were
    # deleted first and a failed JSON save resurrected the fact on search).
    with _lock:
        memory = load_memory(strict=True)
        cat = memory.get(category, {})
        in_json = key in cat
        if in_json:
            del cat[key]
            memory[category] = cat
            save_memory(memory)
    from core.personal_memory import get_memory_brain
    get_memory_brain().forget_memory(key, category=category)
    from memory.knowledge_store import get_knowledge_store
    store = get_knowledge_store()
    sql_exists = store.get_fact(category, key) is not None
    store.delete_fact(category, key)
    if store.get_fact(category, key) is not None:
        raise RuntimeError('Memory search index could not forget this fact.')
    if in_json or sql_exists:
        return f"Forgotten: {category}/{key}"
    return f"Not found: {category}/{key}"


forget_memory = forget


# ── Session memory ─────────────────────────────────────────────────────────────

_SESSION_MAX = 3   # safety cap — in practice 0-1 entries after pop


def save_session_summary(summary: str, language: str = "") -> None:
    with _lock:
        return _save_session_summary_locked(summary, language)


def _save_session_summary_locked(summary: str, language: str = '') -> None:
    """Append a 1-2 sentence session summary to long_term.json['sessions']."""
    summary = (summary or "").strip()
    if not summary:
        return
    memory   = load_memory(strict=True)
    sessions = memory.get("sessions", [])
    if not isinstance(sessions, list):
        sessions = []
    entry: dict = {
        "date":    datetime.now().strftime("%Y-%m-%d"),
        "summary": summary[:280],
    }
    if language:
        entry["language"] = language
    sessions.append(entry)
    memory["sessions"] = sessions[-_SESSION_MAX:]
    save_memory(memory)
    print(f"[Memory] 📝 Session saved ({entry['date']}): {summary[:60]}…")


def pop_last_session() -> dict | None:
    """
    Return AND remove the most recent session entry.
    Calling this consumes the entry so it is never repeated in future briefings.
    """
    with _lock:
        if not MEMORY_PATH.exists():
            return None
        try:
            memory   = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
            sessions = memory.get("sessions", [])
            if not isinstance(sessions, list) or not sessions:
                return None
            entry = sessions.pop()          # remove the last entry
            memory["sessions"] = sessions
            save_memory(memory)
            return entry
        except Exception as e:
            print(f"[Memory] ⚠️ pop_last_session error: {e}")
            return None
