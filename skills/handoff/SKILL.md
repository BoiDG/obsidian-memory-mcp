---
name: handoff
description: Save a source-backed session handoff, sync the parent central index/KB, and verify retrieval in obsidian-memory MCP so a fresh session can continue cleanly.
argument-hint: "Optional path or scope (e.g. acme-api, web-app) and what the next session should do."
disable-model-invocation: true
---

# Handoff

Write a short, source-backed handoff for the next fresh session (optimized for a 200k–256k context window). Base it on this chat and on real sources (code, plans, issues). Save one frozen Markdown file, sync its parent central index/task doc, and verify it via `obsidian-memory` MCP.

## 1. Choose where to save

**User path wins.** If the user gives a folder or full path, save there. Create the folder if it does not exist. Do not move the file to another place unless the user asks.

**If the user gives a scope or no path:**
1. Call `list_scopes_and_tasks()` on `obsidian-memory` MCP to see all indexed scopes, their central KB/index notes, and active tasks.
2. Save inside the matching scope folder (for example `<vault>/<scope>/`) alongside its central index or task note.
3. If `obsidian-memory` MCP is unavailable, ask the user for the save folder.

**Filename:** Get current date/time from a tool. Use `YYYY-MM-DD-HHMM-<topic>-handoff.md`. If that name exists, add a short suffix (for example `-2`). Do not delete old handoff notes.

**Trust and safety:**
- Never read or write `Private/` folders or directories outside your allowlisted Obsidian roots.
- If your vault has a system/tier doc (such as `VAULT-SYSTEM.md`), read it and follow its folder tiers.
- If writing inside a git-backed vault, run `git status --short` first and do not overwrite unrelated human edits.
- Never put passwords, API keys, or tokens in the note. State which config key to set, not its value.

## 2. Language (ASD-STE100, about 80%)

Write the handoff body so a busy developer (and a fresh agent session) can scan it fast.

- Use **short sentences**. One idea per sentence when you can.
- Use **common words**. Say "use" not "leverage". Say "start" not "initiate". Say "fix" not "remediate".
- Use **active voice**. "The service writes to BillingOutboxEvents" not "BillingOutboxEvents is written to by the service".
- **Keep real names** when they matter: branch names, class names, file paths, migration IDs, trigger numbers, API routes, module IDs. Do not replace them with vague words.
- **Avoid filler:** "it is important to note", "going forward", "at the end of the day".
- **Limit acronyms.** Spell out the first time if the next agent may not know it (for example "Dead-letter queue (DLQ)").
- Keep heading names exact so `obsidian-memory` MCP can chunk and retrieve each section cleanly.

## 3. Note structure and metadata

UTF-8, no BOM. Start with closed YAML, then content:

```markdown
---
title: "<Product> <specific topic> handoff"
project: <existing-project-slug>
scope: <folder-scope-slug>
type: handoff
status: frozen
date: YYYY-MM-DD
created: YYYY-MM-DD
updated: YYYY-MM-DD
task: ""
parent_index: "[[<Central Index or KB Stem>]]"
supersedes: ""
agent_index: true
repos: []
tags: [programming, workflow]
---

# <Product> <specific topic> handoff

<One short paragraph: goal, what we did, any blocker, and the first next step. Include key IDs and branch names.>

## Overview
<Goal, branches, scope, and what "done" looks like for the user.>

## Architecture
<Which parts talk to which. Or: "Not investigated in this session." Do not mix decisions here.>

## Decisions
<What we chose, why, and what we did not choose.>

## Implementation
<What is in the code now. Separate "done", "planned", and "not checked".>

## Repositories
<Repos, branches, main files. Commits or PRs if known.>

## Verification
<Commands run and result. List what was not run.>

## Next actions
<Ordered steps, blockers, open questions.>

## Suggested skills
<Skill names and why the next agent should open them.>

## Sources
<Paths, plans, issues, commits. Short summary next to each reference.>
```

Metadata rules:
- `type: handoff` and `status: frozen` — required for `get_latest_handoff` and `get_session_brief`.
- `scope` — lowercase folder/workstream slug (for example `acme-api`, `web-app`). Keeps scopes separated even when multiple streams share the same `project`.
- `task` — stem of the living task contract note if this session belongs to a multi-session task (for example `billing-migration-task`); otherwise `""`.
- `parent_index` — wikilink to the central index or KB in the same scope (for example `"[[00 Acme API Knowledge Base]]"` or `"[[WEB-APP]]"`).
- `supersedes` — optional wikilink to the previous handoff if this note replaces its open work (causes the older handoff to rank lower in RAG search).
- `date` — session date `YYYY-MM-DD`. When editing an old handoff, keep `date` and change `updated`.
- `agent_index: true` — unquoted boolean.
- `repos` / `tags` — flat string lists.

Use the heading names exactly. Put decisions under `Decisions`, not under `Architecture`.

Put key identifiers in the first ~700 characters of each section so MCP section chunks stand alone.

For multi-step workflows (for example approval pipelines or state machines), state who acts, in what order, which stages are skipped, and when state changes. Say "unknown" if the chat did not show it.

## 4. Sync the parent central index & living docs (Mandatory)

Do **not** leave the new handoff orphaned. Before finishing:

1. Locate the central index / KB in the same folder (for example `00 Acme API Knowledge Base.md`, `WEB-APP.md`, or `<task>.md` such as `billing-migration-task.md`).
2. Add one concise row linking `[[<new-handoff-stem>]]` to its handoffs/sessions table, preserving the table's existing order (newest-first vs. chronological).
3. Bump `updated: YYYY-MM-DD` (or `Last synced: YYYY-MM-DD`) on that central note.
4. If this session changed a core contract (route, schema/migration, API shape, workflow rule, or background job), update the affected section of the living task note or KB — or explicitly note what still needs syncing under `Next actions`.
5. If a task note exists (for example `billing-migration-task.md`), update BOTH the task note and its parent KB if core behavior changed.

## 5. Provenance and secrets

Point to plans and code; do not paste long specs. Next to each link or path, add one line on what it proves.

Never put passwords, API keys, or tokens in the handoff or central index.

## 6. Validate, reindex, and report

1. Re-read the saved handoff file. Check YAML, H1, all required headings, no placeholders, no secrets.
2. If `obsidian-memory` MCP tools are available:
   - Call `reindex(scope="<scope>")` to index the new handoff and updated central doc immediately.
   - Call `get_latest_handoff(scope="<scope>", sections=["Overview", "Next actions"])` to confirm it returns this handoff.
   - Call `search_memory(query="<distinctive identifier from this session>", scope="<scope>", limit=3)` to confirm hybrid retrieval hits the new note.
   - If match fails or tools are missing, report **saved locally; MCP retrieval not verified**.
3. End with:
   - Full save path of the handoff
   - Which central index/task doc(s) were updated
   - Exact `/resume <scope>` (or `/resume <scope> <task>`) command for the next fresh session
   - MCP index & drift status

Do not restart MCP or poll repeatedly to force a match.
