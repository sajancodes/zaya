"""Semantic Vector Recall & Associative Knowledge Action for Zaya.
Created and developed by Sajan Rai.

Enables Jarvis-grade semantic concept matching, architectural memory recall,
and associative knowledge discovery across projects, decisions, and system configurations.
"""
from __future__ import annotations

from typing import Any
import hashlib
import sqlite3

from core.execution_policy import get_trust, require_owner
from core.tool_result import ToolResult
from memory.vector_memory import get_vector_memory
from memory.unified_memory import get_unified_memory, is_live_telemetry_query, resolve_date_range


def semantic_recall(parameters: dict[str, Any], **_kwargs) -> ToolResult:
    """Execute semantic memory recall or knowledge persistence."""
    require_owner()
    action = str(parameters.get("action", "search")).lower().strip()
    memory = get_unified_memory()

    if action == "search":
        query = str(parameters.get("query", "")).strip()
        if not query:
            return ToolResult("failed", "Parameter 'query' is required for semantic search.", {})

        category = parameters.get("category")
        top_k = int(parameters.get("top_k", 5))
        min_score = float(parameters.get("min_score", 0.15))

        if is_live_telemetry_query(query):
            return ToolResult("success", "Check live telemetry for the current value.", {"matches": []})
        top_k = min(5, max(1, top_k))
        try:
            retrieval = memory.retrieve(query, limit=top_k, category=category)
            unified = retrieval["items"]
        except (OSError, sqlite3.Error):
            return ToolResult("failed", "Personal memory is unavailable.", {"matches": []})
        if unified:
            matches = [dict(item, id=item["memory_id"]) for item in unified]
            return ToolResult("success", f"Found {len(matches)} saved facts.", {"matches": matches},
                              evidence=[{"source": "unified_memory", "id": item["id"]} for item in matches])
        if retrieval.get("reason") == "invalid_date" or resolve_date_range(query):
            return ToolResult("success", "No matching facts for the requested date.", {"matches": []})
        # Keep existing vector notes readable while new writes use the unified store.
        matches = get_vector_memory().search(query=query, category=category, top_k=top_k, min_score=min_score)
        if not matches:
            return ToolResult("success", f"No semantic memories matched query '{query}'.", {"matches": []})

        summary = f"Found {len(matches)} semantic memory match(es) for '{query}'."
        evidence = [
            {"source": "vector_memory", "id": m["id"], "score": m["score"], "category": m["category"]}
            for m in matches
        ]
        return ToolResult("success", summary, {"matches": matches}, evidence=evidence)

    elif action == "store":
        text = str(parameters.get("text", "")).strip()
        if not text:
            return ToolResult("failed", "Parameter 'text' is required to store semantic memory.", {})

        category = str(parameters.get("category", "general")).strip()
        doc_id = str(parameters.get("id") or hashlib.sha256(text.encode()).hexdigest()[:16])
        try:
            assigned_id = memory.store(
                category=category, subject_key=f"semantic_tool:{doc_id}", content=text,
                trust_level=get_trust(), source="owner_explicit", owner_consent=True, supersede_existing=True,
            )
        except (OSError, sqlite3.Error):
            return ToolResult("failed", "Could not save personal memory.")
        if assigned_id is None:
            return ToolResult("failed", "This content was blocked by the memory privacy policy.")
        return ToolResult(
            "success",
            f"Stored semantic memory in category '{category}' with ID: {assigned_id}.",
            {"id": assigned_id, "category": category, "text": text},
        )

    elif action == "delete":
        doc_id = str(parameters.get("id", "")).strip()
        if not doc_id:
            return ToolResult("failed", "Parameter 'id' is required to delete semantic memory.", {})

        deleted = memory.purge(doc_id) or get_vector_memory().delete(doc_id)
        if deleted:
            return ToolResult("success", f"Semantic memory '{doc_id}' deleted.", {"id": doc_id})
        return ToolResult("failed", f"Semantic memory '{doc_id}' not found.", {"id": doc_id})

    return ToolResult("failed", f"Unknown action '{action}'. Valid actions are 'search', 'store', 'delete'.", {})


TOOL = {
    "name": "semantic_recall",
    "description": (
        "Search or store concepts in persistent semantic vector memory with associative relationship graph. "
        "Allows recalling notes, preferences, architectural decisions, and configurations even when words do not match lexically."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["search", "store", "delete"],
                "description": "Action to perform: 'search' (default), 'store', or 'delete'.",
            },
            "query": {
                "type": "STRING",
                "description": "Natural language concept or query to search semantically (required for 'search').",
            },
            "text": {
                "type": "STRING",
                "description": "Knowledge or decision text to persist in semantic memory (required for 'store').",
            },
            "category": {
                "type": "STRING",
                "description": "Optional category filter (e.g., 'architecture', 'preference', 'project', 'debugging').",
            },
            "id": {
                "type": "STRING",
                "description": "Explicit document ID for storing or target ID for deleting.",
            },
            "top_k": {
                "type": "INTEGER",
                "description": "Number of semantic results to return (default: 5).",
            },
            "min_score": {
                "type": "NUMBER",
                "description": "Minimum cosine similarity score threshold (default: 0.15).",
            },
        },
        "required": ["action"],
    },
    "handler": semantic_recall,
}
