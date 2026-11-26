---
name: handoff
description: Save a source-backed session handoff, sync the parent central index/KB, and verify retrieval in obsidian-memory MCP so a fresh session can continue cleanly.
argument-hint: "Optional scope/path (e.g. 'acme-api' or 'billing-migration-task') and what the next session should do."
disable-model-invocation: true
---

# Handoff

Write a concise, source-backed handoff for the next fresh coding session (tuned to prevent compaction degradation on 200k–256k context windows). Base it on this conversation and real sources (code, diffs, plans, issues). Save one frozen Markdown file, sync its parent central index/task doc, and verify retrieval via `obsidian-memory` MCP.

## 1. Choose where to save

**User path wins.** If the user gives a folder or full path, save there. Create the folder if it does not exist.

**If the user gives a scope or no path:**
1. Call `list_scopes_and_tasks()` on `obsidian-memory` MCP to discover indexed scopes and their central index/KB paths.
2. Save inside that scope's vault folder alongside its central index or task note.
3. If `obsidian-memory` is unavailable, ask the user for the target folder.

**Filename:** Get the current date/time from a tool. Use `YYYY-MM-DD-HHMM-<topic>-handoff.md`. If that name exists, add `-2`. Never delete older handoff notes.

**Trust & safety:**
- Never read or write `Private/` folders or directories outside your allowlisted Obsidian roots.
- Never store passwords, API keys, tokens, or credentials in Markdown. State which config/env key to set, never its value.
- If the vault is Git-backed, run `git status --short` first and do not overwrite unrelated edits.

## 2. Writing style (concise technical English)

Write so a busy developer (and a fresh LLM session) can scan fast:
- Short sentences, active voice, one idea per sentence.
- Keep real identifiers: branch names, file paths, class/function names, migration IDs, table names, API routes.
- Avoid filler ("it is important to note", "going forward").
- Keep heading names exact so `obsidian-memory` MCP chunks and retrieves each section cleanly.

## 3. Note structure and YAML metadata

UTF-8, no BOM:

```markdown
---
title: "<Scope> <specific topic> handoff"
project: <project-slug>
scope: <scope-slug>
type: handoff
status: frozen
date: YYYY-MM-DD
created: YYYY-MM-DD
updated: YYYY-MM-DD
task: ""
parent_index: "[[<Central Index or KB Stem>]]"
supersedes: ""
repos: []
tags: [programming, workflow]
---

# <Scope> <specific topic> handoff

<One short paragraph: goal, what shipped, any blocker, and exact first next step. Include key IDs and branch names.>

## Overview
<Goal, branches, scope, and what "done" looks like.>

## Architecture
<Which components talk to which. Or: "Not investigated in this session." Keep decisions out of this section.>

## Decisions
<What we chose, why, and what we rejected.>

## Implementation
<What is in the code now. Separate "done", "planned", and "not checked".>

## Repositories
<Repos, branches, dirty files, commits, or PRs.>

## Verification
<Exact commands run and results. List what was not run.>

## Next actions
<Ordered steps, blockers, open questions.>

## Suggested skills
<Optional skill names the next session should load.>

## Sources
<File paths, plans, issues, commits — one line on what each proves.>
```

Metadata rules:
- `type: handoff` and `status: frozen` — used by `get_latest_handoff` and `get_session_brief`.
- `scope` — lowercase workstream/folder slug so unrelated streams never collide.
- `task` — stem of the living task contract note if part of a multi-session task; otherwise `""`.
- `parent_index` — wikilink to the central index or living KB in the same scope.
- `supersedes` — optional wikilink to an older handoff whose open work this replaces (lowers the older note's RAG rank).
- Put key identifiers in the first ~700 characters of each section so chunks stand alone.

## 4. Sync the parent central index & living docs (Mandatory)

Do **not** leave the new handoff orphaned:
1. Locate the central index / living KB (or active task contract) in the same scope folder.
2. Add one concise row linking `[[<new-handoff-stem>]]` to its handoffs/sessions table.
3. Bump `updated: YYYY-MM-DD` (or `Last synced`) on that central note.
4. If this session changed a core contract (route, schema/migration, API shape, or architecture rule), update the affected section of the living KB/task doc — or list what needs updating under `Next actions`.

## 5. Validate, reindex, and report

1. Re-read the saved handoff. Check YAML, H1, required headings, no placeholders, no secrets.
2. If `obsidian-memory` MCP tools are available:
   - Call `reindex(scope="<scope>")` to sync the new handoff and central index immediately.
   - Call `get_latest_handoff(scope="<scope>", sections=["Overview", "Next actions"])` to confirm it returns this handoff.
   - Call `search_memory(query="<distinctive identifier from this session>", scope="<scope>", limit=3)` to confirm hybrid retrieval hits it.
3. End with:
   - Full save path of the handoff
   - Central index / task doc(s) updated
   - Exact `/resume <scope>` (or `/resume <scope> <task>`) command for the next fresh session
   - MCP index & drift status
