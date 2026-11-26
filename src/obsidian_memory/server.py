"""Thread-safe MCP 2.x stdio server exposing 7 lean, strictly budgeted Obsidian memory tools."""

from __future__ import annotations

import logging
import sys
import threading
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from obsidian_memory.audit import audit_vault
from obsidian_memory.config import load_config
from obsidian_memory.retrieval import HybridRetriever
from obsidian_memory.store import MemoryStore

# Keep stdout strictly reserved for MCP JSON-RPC frames.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

mcp = MCPServer("obsidian-memory")

_init_lock = threading.Lock()
_store: MemoryStore | None = None
_retriever: HybridRetriever | None = None


def _get_runtime() -> tuple[MemoryStore, HybridRetriever]:
    global _store, _retriever
    if _store is None:
        with _init_lock:
            if _store is None:
                cfg = load_config()
                _store = MemoryStore(cfg)
                _retriever = HybridRetriever(_store)
    assert _retriever is not None
    return _store, _retriever


@mcp.tool()
def get_session_brief(
    scope: Annotated[str, Field(description="Project/folder scope slug (call list_scopes_and_tasks if unknown).")],
    task: Annotated[str | None, Field(description="Optional task contract slug or title, e.g. 'billing-migration-task'.")] = None,
    max_chars: Annotated[int, Field(description="Strict character budget (default 8000 ≈ 2k tokens).", ge=1000, le=20000)] = 8000,
) -> str:
    """Load a budgeted fresh-session boot pack: latest handoff, active task contract, and central KB outline."""
    store, retriever = _get_runtime()
    with store.lock:
        store.sync(force=False, min_interval_s=2.0)
        return retriever.get_session_brief(scope=scope, task=task, max_chars=max_chars)


@mcp.tool()
def search_memory(
    query: Annotated[str, Field(description="Search query (exact code symbols, migrations, IDs, or conceptual questions).")],
    scope: Annotated[str | None, Field(description="Optional scope filter to narrow search.")] = None,
    doc_type: Annotated[str | None, Field(description="Optional type filter: 'kb', 'task', 'index', 'handoff', 'wiki', 'note'.")] = None,
    section: Annotated[str | None, Field(description="Optional heading filter, e.g. 'Decisions', 'Architecture', 'Next actions'.")] = None,
    limit: Annotated[int, Field(description="Max chunks to return (1-15).", ge=1, le=15)] = 8,
    max_chars: Annotated[int, Field(description="Strict character budget (default 6000).", ge=1000, le=16000)] = 6000,
) -> str:
    """Hybrid RRF search (SQLite FTS5 BM25 + offline ONNX embeddings) with doc-type authority and recency ranking."""
    store, retriever = _get_runtime()
    with store.lock:
        store.sync(force=False, min_interval_s=2.0)
        hits = retriever.search(
            query=query,
            scope=scope,
            doc_type=doc_type,
            section=section,
            limit=limit,
        )
        return retriever.format_search_results(query=query, hits=hits, max_chars=max_chars)


@mcp.tool()
def get_note_section(
    note: Annotated[str, Field(description="Note stem, [[wikilink]], relative path, or absolute path.")],
    heading: Annotated[str | None, Field(description="Single heading substring to fetch (omit both heading & headings for outline).")] = None,
    headings: Annotated[list[str] | None, Field(description="Batch multiple heading substrings in one call to avoid extra round-trips.")] = None,
    include_links: Annotated[bool, Field(description="Include outgoing wikilinks and incoming backlinks.")] = True,
    max_chars: Annotated[int, Field(description="Strict character budget (default 6000; up to 16000 for batched headings).", ge=1000, le=16000)] = 6000,
) -> str:
    """Read an outline, one section, or several batched sections of an indexed Obsidian note without loading huge KBs whole."""
    store, retriever = _get_runtime()
    with store.lock:
        store.sync(force=False, min_interval_s=2.0)
        return retriever.get_note_section(
            note=note,
            heading=heading,
            headings=headings,
            include_links=include_links,
            max_chars=max_chars,
        )


@mcp.tool()
def get_latest_handoff(
    scope: Annotated[str | None, Field(description="Scope slug.")] = None,
    project: Annotated[str | None, Field(description="Optional YAML project slug.")] = None,
    task: Annotated[str | None, Field(description="Optional task contract slug.")] = None,
    sections: Annotated[list[str] | None, Field(description="Optional section names to return, e.g. ['Overview', 'Next actions', 'Decisions'].")] = None,
    max_chars: Annotated[int, Field(description="Strict character budget (default 6000).", ge=1000, le=16000)] = 6000,
) -> str:
    """Return the newest frozen handoff for a scope/project/task, ordered by exact timestamp."""
    store, retriever = _get_runtime()
    with store.lock:
        store.sync(force=False, min_interval_s=2.0)
        return retriever.get_latest_handoff(
            scope=scope,
            project=project,
            task=task,
            sections=sections,
            max_chars=max_chars,
        )


@mcp.tool()
def get_linked_context(
    note: Annotated[str, Field(description="Note stem, [[wikilink]], or path to inspect links around.")],
    depth: Annotated[int, Field(description="Graph traversal depth (1 or 2).", ge=1, le=2)] = 1,
    max_chars: Annotated[int, Field(description="Strict character budget (default 6000).", ge=1000, le=16000)] = 6000,
) -> str:
    """Traverse outgoing [[wikilinks]] and incoming backlinks around a note with compact summaries."""
    store, retriever = _get_runtime()
    with store.lock:
        store.sync(force=False, min_interval_s=2.0)
        return retriever.get_linked_context(note=note, depth=depth, max_chars=max_chars)


@mcp.tool()
def list_scopes_and_tasks() -> str:
    """List all indexed scopes, their central KB/index notes, active task contracts, and handoff counts."""
    store, retriever = _get_runtime()
    with store.lock:
        store.sync(force=False, min_interval_s=2.0)
        return retriever.list_scopes_and_tasks()


@mcp.tool()
def reindex(
    scope: Annotated[str | None, Field(description="Optional scope to include in drift summary after reindexing.")] = None,
    force: Annotated[bool, Field(description="Force full rebuild of all chunks (default false = incremental).")] = False,
) -> str:
    """Incrementally sync Obsidian vaults into SQLite and report index stats plus any central-index drift."""
    store, _ = _get_runtime()
    with store.lock:
        stats = store.sync(force=force)
        report = audit_vault(store, scope=scope)
        lines = [
            "# Reindex Complete",
            f"- **Scanned:** {stats.scanned_files} files",
            f"- **Added/Updated:** {stats.added_or_updated} | **Unchanged:** {stats.skipped_unchanged} | **Removed:** {stats.removed_files}",
            f"- **Embeddings:** {'enabled' if stats.embeddings_enabled else 'BM25 fallback'} (new={stats.embedded_chunks}, reused={stats.reused_embeddings})",
            f"- **Drift ({scope or 'all'}):** {len(report.unindexed_handoffs)} unindexed handoffs, {len(report.stale_hubs)} stale hubs, {len(report.broken_links)} broken wikilinks",
        ]
        if report.unindexed_handoffs:
            sample = ", ".join(f"[[{i.stem}]]" for i in report.unindexed_handoffs[:5])
            lines.append(f"- **Sample unindexed:** {sample}")
        return "\n".join(lines)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
