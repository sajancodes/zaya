from __future__ import annotations

from core.proactive_and_verify import (
    CandidateIntervention,
    PostconditionVerifier,
    ProactiveAction,
    ProactiveScorer,
)
from core.skills_registry import (
    AgentSkillsRegistry,
    MCPServerRegistry,
    SkillEvolutionStore,
)


def test_agent_skills_progressive_disclosure_and_mcp_policy(tmp_path):
    skill_dir = tmp_path / "skills" / "pdf_helper"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: pdf-helper\ndescription: Extract tables from PDF files\nversion: 1.2.0\n---\n\nUse pypdf to extract.",
        encoding="utf-8",
    )
    reg = AgentSkillsRegistry()
    assert reg.discover(tmp_path / "skills") == 1
    matches = reg.match("extract PDF tables")
    assert len(matches) == 1
    assert matches[0].name == "pdf-helper"
    assert matches[0].trusted is False
    assert "Use pypdf" in (reg.load_body("pdf-helper") or "")

    mcp = MCPServerRegistry()
    mcp.register_server("unapproved_srv", approved=False, allowed_tools={"*"})
    assert mcp.is_tool_allowed("unapproved_srv", "read") is False
    mcp.register_server("docs_srv", approved=True, allowed_tools={"query_docs"})
    assert mcp.is_tool_allowed("docs_srv", "query_docs") is True
    assert mcp.is_tool_allowed("docs_srv", "delete_all") is False


def test_skill_evolution_requires_tests_and_approval_and_supports_rollback():
    store = SkillEvolutionStore(":memory:")
    try:
        v1 = store.propose_candidate("clean_logs", {"cmd": "echo v1"}, provenance="session_1")
        # Cannot approve before tests pass or without owner approval
        assert store.approve_candidate("clean_logs", v1, owner_approved=True) is False
        store.mark_tests_passed("clean_logs", v1, True)
        assert store.approve_candidate("clean_logs", v1, owner_approved=False) is False
        assert store.approve_candidate("clean_logs", v1, owner_approved=True) is True
        assert store.get_active("clean_logs")["version"] == 1

        v2 = store.propose_candidate("clean_logs", {"cmd": "echo v2"}, provenance="session_2")
        store.mark_tests_passed("clean_logs", v2, True)
        assert store.approve_candidate("clean_logs", v2, owner_approved=True) is True
        assert store.get_active("clean_logs")["version"] == 2

        rolled = store.rollback("clean_logs")
        assert rolled == 1
        assert store.get_active("clean_logs")["version"] == 1
    finally:
        store.close()


def test_proactive_scorer_and_postcondition_verifier(tmp_path):
    scorer = ProactiveScorer(cooldown_s=300.0, max_per_hour=2)
    low = CandidateIntervention("c1", "anomaly", "Minor CPU spike", 0.2, 0.3, 0.6, 0.2, 0.7)
    assert scorer.select(low, quiet_hours=True, now=100.0) == ProactiveAction.SILENT

    crit = CandidateIntervention("c2", "urgent_message", "Hospital emergency", 0.98, 0.95, 0.95, 0.95, 0.1)
    assert scorer.select(crit, quiet_hours=True, now=105.0) == ProactiveAction.NOTIFY_OWNER

    f = tmp_path / "out.txt"
    assert PostconditionVerifier.verify_file_exists(f)[0] is False
    f.write_text("hello", encoding="utf-8")
    assert PostconditionVerifier.verify_file_exists(f)[0] is True
    assert PostconditionVerifier.verify_message_delivery(None, "SUBMITTED")[0] is False
    assert PostconditionVerifier.verify_message_delivery("prov_1", "SUBMITTED")[0] is True
