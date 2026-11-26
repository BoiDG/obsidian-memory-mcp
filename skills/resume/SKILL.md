---
name: resume
description: Boot a fresh coding session from Obsidian local memory via obsidian-memory MCP using a strictly budgeted context pack (tuned for 200k–256k context windows).
argument-hint: "<scope> [optional task or instruction], e.g. 'acme-api' or 'acme-api billing-migration-task'"
disable-model-invocation: true
---

# Resume

Bootstrap a fresh coding session without dumping massive living knowledge bases or old handoffs into context. Target **~2–4k tokens** on boot so >97% of your context window stays free for code.

## 1. Identify scope and task

1. Parse the user's argument (scope, optional task slug, and any immediate instruction).
2. If no scope is provided:
   - Call `list_scopes_and_tasks()` on `obsidian-memory` MCP.
   - Infer the best match from the current repo/branch (`git branch --show-current`) or ask the user which scope to load.

## 2. Load the budgeted boot pack (1 tool call)

Call `get_session_brief(scope="<scope>", task="<task-if-any>", max_chars=8000)`.

**Context discipline rules:**
- **Do NOT** read huge living KBs directly from disk when `obsidian-memory` MCP is available.
- Use the KB outline returned in the brief to batch-load only the exact sections needed via `get_note_section(note="...", headings=["Section A", "Section B"], max_chars=6000)`.
- Only call `search_memory(query="...", scope="<scope>", limit=5, max_chars=4500)` if the task mentions a symbol, error, migration, or prior decision not already in the brief.
- Keep total boot memory under ~15k chars unless the user explicitly asks for full history.

## 3. Cross-check live workspace state

Run a quick read-only check in the active repository listed in the handoff's `Repositories` section:
- `git branch --show-current`
- `git status --short`
- `git log -1 --oneline`

Flag any mismatch immediately (for example, handoff notes uncommitted edits but the working tree is clean or on another branch).

## 4. Present concise readiness readout

Respond concisely with:
1. **Loaded memory:** `[[<latest-handoff-stem>]]` (+ active task contract if present) and date.
2. **Current state:** 2–4 bullets on what is done, uncommitted, or blocked.
3. **Workspace check:** Active branch + clean/dirty status vs. handoff expectation.
4. **Next action #1:** Exact first step from the handoff (proceed immediately if the user's `/resume` prompt included an actionable task; otherwise confirm before mutating files).
5. **Drift warning (only if flagged):** 1-line note if `get_session_brief` reported unindexed handoffs.
