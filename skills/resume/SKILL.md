---
name: resume
description: Boot a fresh coding session from Obsidian local memory via obsidian-memory MCP using a strictly budgeted context pack (tuned for 200k–256k context windows).
argument-hint: "<scope> [optional task or instruction], e.g. 'acme-api' or 'acme-api billing-migration-task'"
disable-model-invocation: true
---

# Resume

Bootstrap a fresh coding session cleanly without burning context on full living knowledge bases or old handoffs. Target **~2–4k tokens** of retrieved memory so >97% of the context window stays free for code.

## 1. Identify scope and task

1. Parse the user's argument:
   - Examples: `/resume acme-api`, `/resume acme-api billing-migration-task`, `/resume web-app`.
   - Also capture any extra instruction or question in the prompt (for example `/resume acme-api run the staging replay`).
2. If the user gave no scope:
   - Call `list_scopes_and_tasks()` from `obsidian-memory` MCP.
   - Infer the best match from the current workspace repo/branch (`git branch --show-current`) or ask the user which scope to load.

## 2. Load the budgeted boot pack (1 tool call)

Call `get_session_brief(scope="<scope>", task="<task-if-any>", max_chars=8000)` on `obsidian-memory` MCP.

**Context discipline rules:**
- **Do NOT** read huge living KBs directly from disk when `obsidian-memory` MCP is available.
- Use the KB outline returned by `get_session_brief` to batch-load only the exact sections you need via `get_note_section(note="...", headings=["Section A", "Section B"], max_chars=6000)`.
- Only call `search_memory(query="...", scope="<scope>", limit=5, max_chars=4500)` if the user's task mentions a specific error, entity, migration, or prior decision not already covered in the brief.
- Never load more than ~15k chars of Obsidian notes during boot unless the user explicitly asks for full history.

## 3. Cross-check live workspace state

Run a fast read-only check in the active repo(s) listed in the handoff's `Repositories` section:
- `git branch --show-current`
- `git status --short`
- `git log -1 --oneline`

Flag any mismatch immediately (for example: handoff says code is uncommitted, but working tree is clean or on a different branch).

## 4. Present concise readiness readout (ASD-STE100)

Respond concisely in active voice with short sentences:
1. **Loaded memory:** `[[<latest-handoff-stem>]]` (+ active task contract if any) and date.
2. **Current state:** 2–4 bullets on what is done, uncommitted, or blocked.
3. **Workspace check:** Active branch + clean/dirty status vs. handoff expectation.
4. **Next action #1:** Exact first step from the handoff (start executing immediately if the user's `/resume` message gave a direct task to do; otherwise confirm before running mutations).
5. **Drift warning (only if reported):** 1-line note if `get_session_brief` flagged unindexed handoffs.
