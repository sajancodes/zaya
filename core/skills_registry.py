from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from core.execution_policy import TRUST_AUTHENTICATED_REMOTE_OWNER, TRUST_LOCAL_OWNER
from core.runtime_paths import get_memory_dir

_ALLOWED_APPROVAL_TRUST = {TRUST_LOCAL_OWNER, TRUST_AUTHENTICATED_REMOTE_OWNER}


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str
    path: Path
    content_hash: str
    version: str = "1.0.0"
    permissions: tuple[str, ...] = ()
    trusted: bool = False


_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.DOTALL)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_skill_md(path: Path, *, trusted: bool = False) -> Optional[tuple[SkillMetadata, str]]:
    """Parse a SKILL.md file into lightweight metadata, content hash, and body."""
    if not path.is_file() or path.is_symlink():
        return None
    raw = path.read_text(encoding="utf-8", errors="replace")
    content_hash = _sha256_text(raw)
    m = _FRONTMATTER_RE.match(raw)
    meta: dict[str, Any] = {}
    body = raw
    if m:
        fm_text, body = m.group(1), m.group(2)
        for line in fm_text.splitlines():
            if ":" in line and not line.lstrip().startswith("-"):
                k, v = line.split(":", 1)
                meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    name = str(meta.get("name") or path.parent.name).strip()
    desc = str(meta.get("description") or "").strip()
    version = str(meta.get("version") or "1.0.0").strip()
    perms_raw = str(meta.get("permissions") or "").strip()
    perms = tuple(p.strip() for p in perms_raw.split(",") if p.strip()) if perms_raw else ()
    return (
        SkillMetadata(
            name=name,
            description=desc,
            path=path.resolve(),
            content_hash=content_hash,
            version=version,
            permissions=perms,
            trusted=trusted,
        ),
        body,
    )


class AgentSkillsRegistry:
    """Progressive-disclosure Agent Skills (SKILL.md) registry with integrity & traversal guards."""

    def __init__(self) -> None:
        self._skills: dict[str, SkillMetadata] = {}

    def discover(self, root_dir: Path, *, trusted: bool = False) -> int:
        if not root_dir.is_dir():
            return 0
        resolved_root = root_dir.resolve()
        count = 0
        for skill_file in resolved_root.rglob("SKILL.md"):
            if skill_file.is_symlink():
                continue
            try:
                resolved_file = skill_file.resolve()
                resolved_file.relative_to(resolved_root)
            except ValueError:
                continue
            parsed = parse_skill_md(resolved_file, trusted=trusted)
            if not parsed:
                continue
            meta, _ = parsed
            existing = self._skills.get(meta.name)
            # Untrusted files cannot overwrite trusted skills
            if existing is not None and existing.trusted and not trusted:
                continue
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
        """Load skill body only if file still exists, is not a symlink, and matches discovered content_hash."""
        meta = self._skills.get(name)
        if not meta or not meta.path.is_file() or meta.path.is_symlink():
            return None
        parsed = parse_skill_md(meta.path, trusted=meta.trusted)
        if not parsed:
            return None
        fresh_meta, body = parsed
        if fresh_meta.content_hash != meta.content_hash:
            # File mutated after discovery/approval -> invalidate
            del self._skills[name]
            return None
        return body


class MCPServerRegistry:
    """Policy-enforced MCP server registry requiring explicit approval, exact tool allowlists, and scope checks."""

    def __init__(self) -> None:
        self._servers: dict[str, dict[str, Any]] = {}

    def register_server(
        self,
        name: str,
        *,
        approved: bool = False,
        allowed_tools: Optional[set[str]] = None,
        scopes: Optional[set[str]] = None,
        transport_url: str = "",
    ) -> None:
        tools = set(allowed_tools) if allowed_tools is not None else set()
        # Reject broad wildcard tool authorization
        tools.discard("*")
        self._servers[name] = {
            "approved": bool(approved),
            "allowed_tools": tools,
            "scopes": set(scopes) if scopes is not None else set(),
            "transport_url": transport_url,
        }

    def revoke_server(self, name: str) -> None:
        if name in self._servers:
            self._servers[name]["approved"] = False

    def is_tool_allowed(
        self,
        server_name: str,
        tool_name: str,
        *,
        required_scope: Optional[str] = None,
        granted_scopes: Optional[set[str]] = None,
    ) -> bool:
        srv = self._servers.get(server_name)
        if not srv or not srv["approved"]:
            return False
        if tool_name not in srv["allowed_tools"]:
            return False
        if required_scope:
            if required_scope not in srv["scopes"]:
                return False
            if granted_scopes is None or required_scope not in granted_scopes:
                return False
        return True


class MCPClient:
    """Standards-compatible MCP JSON-RPC 2.0 client with mandatory policy & scope enforcement."""

    def __init__(
        self,
        registry: MCPServerRegistry,
        *,
        transport_fn: Optional[Any] = None,
        timeout_s: float = 10.0,
    ) -> None:
        self.registry = registry
        self._transport_fn = transport_fn
        self.timeout_s = timeout_s

    def _rpc(self, server_name: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        srv = self.registry._servers.get(server_name)
        if not srv or not srv["approved"]:
            raise PermissionError(f"MCP server '{server_name}' is not approved.")
        payload = {"jsonrpc": "2.0", "id": int(time.time() * 1000), "method": method, "params": params}
        if self._transport_fn is not None:
            return self._transport_fn(srv["transport_url"], payload)
        import urllib.request
        url = srv.get("transport_url") or ""
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"Unsupported MCP transport URL: {url}")
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def discover_tools(self, server_name: str) -> list[dict[str, Any]]:
        """Discover tools from an approved server, filtering out any tool not in allowed_tools."""
        srv = self.registry._servers.get(server_name)
        if not srv or not srv["approved"]:
            return []
        resp = self._rpc(server_name, "tools/list", {})
        tools = (resp.get("result") or {}).get("tools") or []
        return [t for t in tools if isinstance(t, dict) and t.get("name") in srv["allowed_tools"]]

    def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        required_scope: Optional[str] = None,
        granted_scopes: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        if not self.registry.is_tool_allowed(
            server_name, tool_name, required_scope=required_scope, granted_scopes=granted_scopes
        ):
            raise PermissionError(f"MCP tool '{server_name}.{tool_name}' denied by policy.")
        return self._rpc(server_name, "tools/call", {"name": tool_name, "arguments": arguments})


@dataclass(frozen=True)
class ApprovalRecord:
    approved_by: str
    trust_level: str
    test_artifact_hash: str
    approved_at: float = 0.0


class SkillEvolutionStore:
    """Controlled procedural learning loop with content hashes, authenticated approval records,
    test-artifact verification, revocation, and safe rollback.
    """

    def __init__(self, db_path: Path | str | None = None) -> None:
        if db_path is None:
            db_path = get_memory_dir() / "skill_evolution.db"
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
                status TEXT NOT NULL, -- candidate | active | rolled_back | revoked
                procedure_json TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                provenance TEXT NOT NULL,
                permissions_json TEXT NOT NULL DEFAULT '[]',
                tests_passed INTEGER NOT NULL DEFAULT 0,
                test_artifact_hash TEXT NOT NULL DEFAULT '',
                approved_by TEXT NOT NULL DEFAULT '',
                approved_at REAL,
                successes INTEGER NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                last_used_at REAL,
                PRIMARY KEY (name, version)
            );
            CREATE TABLE IF NOT EXISTS skill_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                detail TEXT NOT NULL,
                created_at REAL NOT NULL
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
        proc_json = json.dumps(procedure, sort_keys=True)
        c_hash = _sha256_text(proc_json)
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM evolved_skills WHERE name=?", (name,)).fetchone()
            ver = int(row["v"]) + 1
            self._conn.execute(
                """
                INSERT INTO evolved_skills (name, version, status, procedure_json, content_hash, provenance, permissions_json, created_at)
                VALUES (?, ?, 'candidate', ?, ?, ?, ?, ?)
                """,
                (name, ver, proc_json, c_hash, provenance, json.dumps(permissions or []), now),
            )
            self._conn.execute(
                "INSERT INTO skill_audit_log (name, version, action, actor, detail, created_at) VALUES (?, ?, 'propose', ?, ?, ?)",
                (name, ver, provenance, c_hash, now),
            )
            self._conn.commit()
            return ver

    def record_sandbox_test(self, name: str, version: int, *, passed: bool, test_artifact_hash: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE evolved_skills SET tests_passed=?, test_artifact_hash=? WHERE name=? AND version=?",
                (1 if (passed and test_artifact_hash) else 0, test_artifact_hash, name, version),
            )
            self._conn.execute(
                "INSERT INTO skill_audit_log (name, version, action, actor, detail, created_at) VALUES (?, ?, 'test', 'sandbox', ?, ?)",
                (name, version, f"passed={passed};hash={test_artifact_hash}", now),
            )
            self._conn.commit()

    def approve_candidate(self, name: str, version: int, approval: ApprovalRecord) -> bool:
        if approval.trust_level not in _ALLOWED_APPROVAL_TRUST or not approval.approved_by or not approval.test_artifact_hash:
            return False
        now = approval.approved_at or time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT status, tests_passed, test_artifact_hash FROM evolved_skills WHERE name=? AND version=?",
                (name, version),
            ).fetchone()
            if not row or row["status"] == "revoked" or not row["tests_passed"] or row["test_artifact_hash"] != approval.test_artifact_hash:
                return False
            self._conn.execute(
                "UPDATE evolved_skills SET status='rolled_back' WHERE name=? AND status='active'",
                (name,),
            )
            self._conn.execute(
                "UPDATE evolved_skills SET status='active', approved_by=?, approved_at=? WHERE name=? AND version=?",
                (approval.approved_by, now, name, version),
            )
            self._conn.execute(
                "INSERT INTO skill_audit_log (name, version, action, actor, detail, created_at) VALUES (?, ?, 'approve', ?, ?, ?)",
                (name, version, approval.approved_by, approval.test_artifact_hash, now),
            )
            self._conn.commit()
            return True

    def revoke_skill(self, name: str, *, actor: str, reason: str) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE evolved_skills SET status='revoked' WHERE name=? AND status IN ('active', 'candidate')",
                (name,),
            )
            self._conn.execute(
                "INSERT INTO skill_audit_log (name, version, action, actor, detail, created_at) VALUES (?, 0, 'revoke', ?, ?, ?)",
                (name, actor, reason, now),
            )
            self._conn.commit()
            return cur.rowcount

    def get_active(self, name: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM evolved_skills WHERE name=? AND status='active' ORDER BY version DESC LIMIT 1",
                (name,),
            ).fetchone()
            return dict(row) if row else None

    def rollback(self, name: str) -> Optional[int]:
        """Roll back only to a previously owner-approved, test-verified version."""
        with self._lock:
            active = self.get_active(name)
            if not active:
                return None
            self._conn.execute(
                "UPDATE evolved_skills SET status='rolled_back' WHERE name=? AND version=?",
                (name, active["version"]),
            )
            prev = self._conn.execute(
                """
                SELECT version FROM evolved_skills
                WHERE name=? AND version < ? AND tests_passed=1 AND approved_by != '' AND status != 'revoked'
                ORDER BY version DESC LIMIT 1
                """,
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
