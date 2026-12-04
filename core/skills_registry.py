from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str
    path: Path
    version: str = "1.0.0"
    permissions: tuple[str, ...] = ()
    trusted: bool = False


_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)


def parse_skill_md(path: Path, *, trusted: bool = False) -> Optional[tuple[SkillMetadata, str]]:
    """Parse a SKILL.md file into lightweight metadata and body (progressively loaded)."""
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8", errors="replace")
    m = _FRONTMATTER_RE.match(raw)
    meta: dict[str, Any] = {}
    body = raw
    if m:
        fm_text, body = m.group(1), m.group(2)
        for line in fm_text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    name = str(meta.get("name") or path.parent.name).strip()
    desc = str(meta.get("description") or "").strip()
    version = str(meta.get("version") or "1.0.0").strip()
    perms_raw = str(meta.get("permissions") or "").strip()
    perms = tuple(p.strip() for p in perms_raw.split(",") if p.strip()) if perms_raw else ()
    return SkillMetadata(name=name, description=desc, path=path, version=version, permissions=perms, trusted=trusted), body


class AgentSkillsRegistry:
    """Progressive-disclosure Agent Skills (SKILL.md) registry."""

    def __init__(self) -> None:
        self._skills: dict[str, SkillMetadata] = {}

    def discover(self, root_dir: Path, *, trusted: bool = False) -> int:
        if not root_dir.is_dir():
            return 0
        count = 0
        for skill_file in root_dir.rglob("SKILL.md"):
            parsed = parse_skill_md(skill_file, trusted=trusted)
            if parsed:
                meta, _ = parsed
                self._skills[meta.name] = meta
                count += 1
        return count

    def list_metadata(self) -> list[SkillMetadata]:
        return list(self._skills.values())

    def match(self, query: str, limit: int = 3) -> list[SkillMetadata]:
        tokens = set(re.findall(r"[a-z0-9]+", (query or "").lower()))
        if not tokens:
            return []
        scored: list[tuple[int, SkillMetadata]] = []
        for meta in self._skills.values():
            hay = f"{meta.name} {meta.description}".lower()
            hits = sum(1 for t in tokens if t in hay)
            if hits > 0:
                scored.append((hits, meta))
        scored.sort(key=lambda x: -x[0])
        return [m for _, m in scored[:limit]]

    def load_body(self, name: str) -> Optional[str]:
        meta = self._skills.get(name)
        if not meta:
            return None
        parsed = parse_skill_md(meta.path, trusted=meta.trusted)
        return parsed[1] if parsed else None


class MCPServerRegistry:
    """Policy-enforced MCP server registry requiring explicit approval and tool allowlists."""

    def __init__(self) -> None:
        self._servers: dict[str, dict[str, Any]] = {}

    def register_server(
        self,
        name: str,
        *,
        approved: bool = False,
        allowed_tools: Optional[set[str]] = None,
        scopes: Optional[set[str]] = None,
    ) -> None:
        self._servers[name] = {
            "approved": bool(approved),
            "allowed_tools": set(allowed_tools) if allowed_tools is not None else set(),
            "scopes": set(scopes) if scopes is not None else set(),
        }

    def is_tool_allowed(self, server_name: str, tool_name: str) -> bool:
        srv = self._servers.get(server_name)
        if not srv or not srv["approved"]:
            return False
        allowed = srv["allowed_tools"]
        return "*" in allowed or tool_name in allowed


class SkillEvolutionStore:
    """Controlled procedural learning loop: candidate -> test -> approve -> version -> reuse -> rollback."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS evolved_skills (
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                status TEXT NOT NULL, -- candidate | active | rolled_back
                procedure_json TEXT NOT NULL,
                provenance TEXT NOT NULL,
                permissions_json TEXT NOT NULL DEFAULT '[]',
                tests_passed INTEGER NOT NULL DEFAULT 0,
                successes INTEGER NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                last_used_at REAL,
                PRIMARY KEY (name, version)
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def propose_candidate(
        self,
        name: str,
        procedure: dict[str, Any],
        *,
        provenance: str,
        permissions: Optional[list[str]] = None,
    ) -> int:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM evolved_skills WHERE name=?", (name,)).fetchone()
            ver = int(row["v"]) + 1
            self._conn.execute(
                """
                INSERT INTO evolved_skills (name, version, status, procedure_json, provenance, permissions_json, created_at)
                VALUES (?, ?, 'candidate', ?, ?, ?, ?)
                """,
                (name, ver, json.dumps(procedure), provenance, json.dumps(permissions or []), now),
            )
            self._conn.commit()
            return ver

    def mark_tests_passed(self, name: str, version: int, passed: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE evolved_skills SET tests_passed=? WHERE name=? AND version=?",
                (1 if passed else 0, name, version),
            )
            self._conn.commit()

    def approve_candidate(self, name: str, version: int, *, owner_approved: bool = False) -> bool:
        if not owner_approved:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT tests_passed FROM evolved_skills WHERE name=? AND version=?",
                (name, version),
            ).fetchone()
            if not row or not row["tests_passed"]:
                return False
            self._conn.execute(
                "UPDATE evolved_skills SET status='rolled_back' WHERE name=? AND status='active'",
                (name,),
            )
            self._conn.execute(
                "UPDATE evolved_skills SET status='active' WHERE name=? AND version=?",
                (name, version),
            )
            self._conn.commit()
            return True

    def record_outcome(self, name: str, version: int, *, success: bool) -> None:
        now = time.time()
        col = "successes" if success else "failures"
        with self._lock:
            self._conn.execute(
                f"UPDATE evolved_skills SET {col} = {col} + 1, last_used_at=? WHERE name=? AND version=?",
                (now, name, version),
            )
            self._conn.commit()

    def get_active(self, name: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM evolved_skills WHERE name=? AND status='active' ORDER BY version DESC LIMIT 1",
                (name,),
            ).fetchone()
            return dict(row) if row else None

    def rollback(self, name: str) -> Optional[int]:
        with self._lock:
            active = self.get_active(name)
            if not active:
                return None
            self._conn.execute(
                "UPDATE evolved_skills SET status='rolled_back' WHERE name=? AND version=?",
                (name, active["version"]),
            )
            prev = self._conn.execute(
                "SELECT version FROM evolved_skills WHERE name=? AND version < ? AND tests_passed=1 ORDER BY version DESC LIMIT 1",
                (name, active["version"]),
            ).fetchone()
            if prev:
                self._conn.execute(
                    "UPDATE evolved_skills SET status='active' WHERE name=? AND version=?",
                    (name, prev["version"]),
                )
                self._conn.commit()
                return int(prev["version"])
            self._conn.commit()
            return None
