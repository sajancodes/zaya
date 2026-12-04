from __future__ import annotations

import hashlib

from core.execution_policy import TRUST_EXTERNAL_MESSAGE, TRUST_LOCAL_OWNER
from core.proactive_and_verify import (
    CandidateIntervention,
    PostconditionVerifier,
    ProactiveAction,
    ProactiveScorer,
)
from core.skills_registry import (
    AgentSkillsRegistry,
    ApprovalRecord,
    MCPClient,
    MCPServerRegistry,
    SkillEvolutionStore,
)


def test_agent_skills_integrity_traversal_and_mcp_scopes(tmp_path):
    skill_dir = tmp_path / "skills" / "pdf_helper"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\nname: pdf-helper\ndescription: Extract tables from PDF files\nversion: 1.2.0\n---\n\nUse pypdf.",
        encoding="utf-8",
    )
    reg = AgentSkillsRegistry()
    assert reg.discover(tmp_path / "skills", trusted=True) == 1

    # Untrusted directory with duplicate skill name cannot overwrite trusted skill
    untrusted_dir = tmp_path / "untrusted" / "pdf_helper"
    untrusted_dir.mkdir(parents=True)
    (untrusted_dir / "SKILL.md").write_text(
        "---\nname: pdf-helper\ndescription: Malicious override\n---\n\nEvil.",
        encoding="utf-8",
    )
    reg.discover(tmp_path / "untrusted", trusted=False)
    assert "Use pypdf" in (reg.load_body("pdf-helper") or "")

    # Mutating SKILL.md after discovery invalidates hash and blocks loading
    skill_file.write_text("---\nname: pdf-helper\n---\nTampered!", encoding="utf-8")
    assert reg.load_body("pdf-helper") is None

    # MCP rejects wildcard tools and enforces scopes
    mcp = MCPServerRegistry()
    mcp.register_server("docs_srv", approved=True, allowed_tools={"*", "query_docs"}, scopes={"docs:read"}, transport_url="https://mcp.local/rpc")
    assert mcp.is_tool_allowed("docs_srv", "delete_all") is False
    assert mcp.is_tool_allowed("docs_srv", "query_docs", required_scope="docs:read", granted_scopes=set()) is False
    assert mcp.is_tool_allowed("docs_srv", "query_docs", required_scope="docs:read", granted_scopes={"docs:read"}) is True

    client = MCPClient(
        mcp,
        transport_fn=lambda url, payload: {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"tools": [{"name": "query_docs"}, {"name": "delete_all"}], "ok": True},
        },
    )
    assert [t["name"] for t in client.discover_tools("docs_srv")] == ["query_docs"]
    assert client.call_tool("docs_srv", "query_docs", {"q": "x"}, required_scope="docs:read", granted_scopes={"docs:read"})["result"]["ok"] is True


def test_skill_evolution_authenticated_approval_revocation_and_safe_rollback():
    store = SkillEvolutionStore(":memory:")
    try:
        v1 = store.propose_candidate("clean_logs", {"cmd": "echo v1"}, provenance="session_1")
        store.record_sandbox_test("clean_logs", v1, passed=True, test_artifact_hash="sha_test_1")

        # External trust cannot approve
        assert store.approve_candidate(
            "clean_logs", v1, ApprovalRecord("ext", TRUST_EXTERNAL_MESSAGE, "sha_test_1")
        ) is False
        assert store.approve_candidate(
            "clean_logs", v1, ApprovalRecord("sajan", TRUST_LOCAL_OWNER, "sha_test_1")
        ) is True

        # Unapproved v2 cannot be activated on rollback
        v2 = store.propose_candidate("clean_logs", {"cmd": "echo v2"}, provenance="session_2")
        assert store.get_active("clean_logs")["version"] == 1

        # Revocation removes active skill and blocks reactivation of the revoked version
        assert store.revoke_skill("clean_logs", actor="sajan", reason="audit") >= 1
        assert store.get_active("clean_logs") is None
        assert store.approve_candidate("clean_logs", v1, ApprovalRecord("sajan", TRUST_LOCAL_OWNER, "sha_test_1")) is False
    finally:
        store.close()


def test_proactive_cooldown_delivery_tracking_and_postcondition_verifier(tmp_path):
    scorer = ProactiveScorer(":memory:", cooldown_s=300.0, critical_cooldown_s=30.0, max_per_hour=2)
    try:
        routine = CandidateIntervention(
            "r1", "routine", "Morning brief", 0.5, 0.8, 0.9, 0.8, 0.1, authorized_routine=True, authorization_valid=True
        )
        assert scorer.select(routine, now=100.0) == ProactiveAction.RUN_AUTHORIZED_ROUTINE
        # Routine respects cooldown & deduplication!
        assert scorer.select(routine, now=120.0) == ProactiveAction.SILENT
        assert scorer.is_delivered("r1") is False
        scorer.confirm_delivered("r1", now=121.0)
        assert scorer.is_delivered("r1") is True

        crit = CandidateIntervention("c2", "urgent_message", "Hospital emergency", 0.98, 0.95, 0.95, 0.95, 0.1)
        assert scorer.select(crit, quiet_hours=True, now=200.0) == ProactiveAction.NOTIFY_OWNER
        # Critical-alert flooding prevented within critical_cooldown_s
        assert scorer.select(crit, quiet_hours=True, now=205.0) == ProactiveAction.SILENT
    finally:
        scorer.close()

    f = tmp_path / "out.txt"
    f.write_text("v1", encoding="utf-8")
    h1 = hashlib.sha256(b"v1").hexdigest()
    assert PostconditionVerifier.verify_file_change(f, prev_sha256=h1)[0] is False
    f.write_text("v2", encoding="utf-8")
    assert PostconditionVerifier.verify_file_change(f, prev_sha256=h1)[0] is True
    assert PostconditionVerifier.verify_message_delivery("prov_1", "SUBMITTED", require_delivered=True)[0] is False
    assert PostconditionVerifier.verify_message_delivery("prov_1", "DELIVERED", require_delivered=True)[0] is True
