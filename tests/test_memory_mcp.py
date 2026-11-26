"""Unit and integration tests for obsidian-memory-mcp."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from obsidian_memory.audit import audit_vault, backfill_index_rows
from obsidian_memory.cli import main as cli_main
from obsidian_memory.config import AppConfig, RootConfig, load_config
from obsidian_memory.embedder import LocalEmbedder
from obsidian_memory.parser import parse_markdown_file
from obsidian_memory.retrieval import HybridRetriever
from obsidian_memory.store import MemoryStore


class FakeEmbedder(LocalEmbedder):
    """Deterministic lightweight bag-of-concept embedder for fast offline unit tests."""

    def __init__(self) -> None:
        super().__init__(model_name="fake-test", enabled=True)
        self._concepts = [
            ("webhook", "stripe", "idempotency", "outbox", "retry", "billing"),
            ("auth", "token", "refresh", "jwt", "session", "concurrent"),
            ("drawer", "radix", "sheet", "notification", "keyboard"),
            ("migration", "schema", "postgres", "index", "table"),
        ]

    def _vec(self, text: str) -> np.ndarray:
        low = text.lower()
        v = np.zeros(len(self._concepts) + 1, dtype=np.float32)
        for i, words in enumerate(self._concepts):
            v[i] = sum(low.count(w) for w in words)
        v[-1] = 0.05
        norm = float(np.linalg.norm(v))
        return v / norm if norm > 0 else v

    def embed_texts(self, texts):
        return [self._vec(t).tobytes() for t in texts]

    def embed_query(self, query: str):
        return self._vec(query)


def _make_vault_fixture(tmp_path: Path) -> AppConfig:
    work = tmp_path / "Obsidian" / "Work"
    api = work / "acme-api"
    web = work / "web-app"
    private_dir = work / "Private"
    outside_personal = tmp_path / "Obsidian" / "PersonalJournal"
    wiki = tmp_path / "Obsidian" / "Wiki" / "concepts"

    for d in [api, web, private_dir, outside_personal, wiki]:
        d.mkdir(parents=True, exist_ok=True)

    (outside_personal / "diary.md").write_text("# Private diary\nNEVER_INDEX_PERSONAL", encoding="utf-8")
    (private_dir / "secrets.md").write_text("# Private\nNEVER_INDEX_SECRET", encoding="utf-8")
    (work / ".obsidian").mkdir(exist_ok=True)
    (work / ".obsidian" / "workspace.md").write_text("# Internal", encoding="utf-8")

    (web / "WEB-APP.md").write_text(
        """---
title: "Web App Index"
project: acme
type: index
date: 2026-03-12
updated: 2026-03-12
repos: [acme-web]
---

# Web App index

## Handoffs (newest first)

| Note | Topic |
|---|---|
| [[2026-03-12-0915-auth-refresh-handoff]] | Silent token refresh race condition |
""",
        encoding="utf-8",
    )

    (web / "2026-03-12-0915-auth-refresh-handoff.md").write_text(
        """---
title: "Web App silent token refresh handoff"
project: acme
type: handoff
date: 2026-03-12
repos: [acme-web]
tags: [frontend, auth]
---

# Web App silent token refresh handoff

Deduplicated concurrent 401 refresh calls in `authFetchClient.ts`.

## Decisions
- Queue concurrent 401 requests behind `refreshPromiseSingleton`.

## Next actions
1. Add Playwright regression test for concurrent expired tokens.
""",
        encoding="utf-8",
    )

    (web / "2026-03-14-1640-unindexed-drawer-handoff.md").write_text(
        """---
title: "Web App notification drawer handoff"
project: acme
type: handoff
date: 2026-03-14
repos: [acme-web]
tags: [frontend, ui]
---

# Web App notification drawer handoff

Built keyboard-accessible drawer with Radix Sheet.

## Next actions
1. Add empty-state copy.
""",
        encoding="utf-8",
    )

    # Legacy KB without YAML frontmatter + fenced code block containing fake heading.
    (api / "00 Acme API Knowledge Base.md").write_text(
        """# Acme API Knowledge Base (Central)

Living doc for billing and webhook architecture.

## 1. Linked Session Handoffs

| Date | Summary | Note |
|---|---|---|
| 2026-03-10 | Stripe webhook idempotency | [[2026-03-10-1430-stripe-webhook-handoff]] |

## 2. Webhook Idempotency

```python
# ## FakeHeadingInsideCodeFence
validator = StripeWebhookSignatureValidator()
```

Deduplicates via unique index `ux_stripe_webhook_event_id` on `StripeWebhookEvents`.

## 3. Retry Policy

`OutboxRetryWorker` retries up to 5 times using `FOR UPDATE SKIP LOCKED`.
""",
        encoding="utf-8",
    )

    (api / "billing-migration-task.md").write_text(
        """---
title: "Billing v2 migration task"
project: acme
type: task
date: 2026-03-08
updated: 2026-03-10
repos: [acme-api, acme-worker]
---

# Billing v2 migration task

## Current contract
1. Persist to `StripeWebhookEvents` before enqueuing `BillingOutboxEvents`.

## Next
1. Run 1,000-event staging replay.
""",
        encoding="utf-8",
    )

    (api / "2026-03-10-1430-stripe-webhook-handoff.md").write_text(
        """---
title: "Acme API Stripe webhook handoff"
project: acme
type: handoff
date: 2026-03-10
repos: [acme-api]
---

# Acme API Stripe webhook handoff

Task: [[billing-migration-task]]. Also references [[missing-note-link]].

## Decisions
- Use transactional `ON CONFLICT DO NOTHING` instead of Redis locks.

## Next actions
1. Run staging replay against 1,000 synthetic events.
""",
        encoding="utf-8",
    )

    (wiki / "idempotency.md").write_text("# Idempotency\nDesign pattern note.", encoding="utf-8")

    return AppConfig(
        db_path=tmp_path / "cache" / "index.db",
        enable_embeddings=True,
        roots=(
            RootConfig(id="work", path=work, default_project="acme", scope_prefix=""),
            RootConfig(id="wiki", path=tmp_path / "Obsidian" / "Wiki", default_project="wiki", scope_prefix="wiki", default_doc_type="wiki"),
        ),
    )


def test_security_blocks_private_and_outside_roots(tmp_path: Path) -> None:
    cfg = _make_vault_fixture(tmp_path)
    discovered = [p.name for _, p in cfg.iter_markdown_files()]

    assert "diary.md" not in discovered
    assert "secrets.md" not in discovered
    assert "workspace.md" not in discovered
    assert "WEB-APP.md" in discovered
    assert "00 Acme API Knowledge Base.md" in discovered
    assert "idempotency.md" in discovered

    assert not cfg.is_allowed_path(tmp_path / "Obsidian" / "Work" / "Private" / "secrets.md")
    assert not cfg.is_allowed_path(tmp_path / "Obsidian" / "PersonalJournal" / "diary.md")


def test_parser_code_fences_legacy_kb_and_scope_prefix(tmp_path: Path) -> None:
    cfg = _make_vault_fixture(tmp_path)
    kb_path = tmp_path / "Obsidian" / "Work" / "acme-api" / "00 Acme API Knowledge Base.md"
    doc = parse_markdown_file(cfg.roots[0], kb_path)

    assert doc.has_frontmatter is False
    assert doc.doc_type == "kb"
    assert doc.scope == "acme-api"
    headings = [c.heading for c in doc.chunks]
    assert "FakeHeadingInsideCodeFence" not in headings
    assert "2. Webhook Idempotency" in headings

    wiki_doc = parse_markdown_file(cfg.roots[1], tmp_path / "Obsidian" / "Wiki" / "concepts" / "idempotency.md")
    assert wiki_doc.scope == "wiki/concepts"
    assert wiki_doc.doc_type == "wiki"


def test_incremental_sync_and_embedding_reuse(tmp_path: Path) -> None:
    cfg = _make_vault_fixture(tmp_path)
    store = MemoryStore(cfg, embedder=FakeEmbedder())
    try:
        s1 = store.sync()
        assert s1.scanned_files == 7
        assert s1.added_or_updated == 7
        assert s1.embedded_chunks > 0

        s2 = store.sync()
        assert s2.added_or_updated == 0
        assert s2.skipped_unchanged == 7

        web_idx = tmp_path / "Obsidian" / "Work" / "web-app" / "WEB-APP.md"
        web_idx.write_text(web_idx.read_text(encoding="utf-8") + "\n## Quick Links\nStaging URL.\n", encoding="utf-8")
        s3 = store.sync()
        assert s3.added_or_updated == 1
        assert s3.reused_embeddings >= 1
        assert s3.embedded_chunks == 1
    finally:
        store.close()


def test_hybrid_search_batched_headings_and_brief(tmp_path: Path) -> None:
    cfg = _make_vault_fixture(tmp_path)
    store = MemoryStore(cfg, embedder=FakeEmbedder())
    try:
        store.sync()
        ret = HybridRetriever(store)

        # Exact symbol hit in KB chunk.
        sym_hits = ret.search("StripeWebhookSignatureValidator", scope="acme-api")
        assert sym_hits
        assert sym_hits[0].doc_type == "kb"
        assert "Webhook Idempotency" in sym_hits[0].heading

        # Semantic query hits handoff (not just the link-table index).
        sem_hits = ret.search("how do we handle concurrent 401 refresh tokens", scope="web-app")
        assert sem_hits
        assert sem_hits[0].stem == "2026-03-12-0915-auth-refresh-handoff"

        # Multi-heading batched fetch returns both sections in one call with one header.
        batched = ret.get_note_section(
            "00 Acme API Knowledge Base",
            headings=["Webhook Idempotency", "Retry Policy"],
            max_chars=5000,
        )
        assert "StripeWebhookSignatureValidator" in batched
        assert "FOR UPDATE SKIP LOCKED" in batched
        assert batched.count("# [[00 Acme API Knowledge Base]]") == 1

        # Strict brief budget.
        brief = ret.get_session_brief(scope="acme-api", task="billing-migration-task", max_chars=2500)
        assert len(brief) <= 2500
        assert "2026-03-10-1430-stripe-webhook-handoff" in brief
        assert "Active Task Contract" in brief
        assert "Central KB" in brief
    finally:
        store.close()


def test_audit_and_dry_run_backfill(tmp_path: Path) -> None:
    cfg = _make_vault_fixture(tmp_path)
    store = MemoryStore(cfg, embedder=FakeEmbedder())
    try:
        store.sync()
        report = audit_vault(store)

        unindexed = {i.stem for i in report.unindexed_handoffs}
        assert "2026-03-14-1640-unindexed-drawer-handoff" in unindexed

        missing_fm = {i.stem for i in report.missing_frontmatter}
        assert "00 Acme API Knowledge Base" in missing_fm

        assert any("missing-note-link" in i.detail for i in report.broken_links)

        web_idx = tmp_path / "Obsidian" / "Work" / "web-app" / "WEB-APP.md"
        before = web_idx.read_text(encoding="utf-8")
        preview = backfill_index_rows(store, scope="web-app", dry_run=True)
        assert "DRY RUN" in preview
        assert "[[2026-03-14-1640-unindexed-drawer-handoff]]" in preview
        assert web_idx.read_text(encoding="utf-8") == before
    finally:
        store.close()


def test_parallel_thread_safety(tmp_path: Path) -> None:
    cfg = _make_vault_fixture(tmp_path)
    store = MemoryStore(cfg, embedder=FakeEmbedder())
    try:
        store.sync()
        ret = HybridRetriever(store)

        def _worker(i: int) -> str:
            with store.lock:
                store.sync(force=False, min_interval_s=2.0)
                if i % 2 == 0:
                    return ret.get_note_section(
                        "00 Acme API Knowledge Base",
                        headings=["Webhook Idempotency", "Retry Policy"],
                    )
                hits = ret.search("StripeWebhookSignatureValidator", scope="acme-api")
                return ret.format_search_results("StripeWebhookSignatureValidator", hits)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(12)))
        assert all("StripeWebhookSignatureValidator" in r for r in results)
    finally:
        store.close()


def test_init_cli_generates_valid_config_and_installs_skills(tmp_path: Path) -> None:
    vault = tmp_path / "MyVault"
    vault.mkdir()
    out_cfg = tmp_path / "generated.toml"
    skills_dir = tmp_path / "skills-out"

    rc = cli_main(
        [
            "init",
            "--vault",
            str(vault),
            "--output",
            str(out_cfg),
            "--install-skills",
            "--skills-dir",
            str(skills_dir),
        ]
    )
    assert rc == 0
    assert out_cfg.exists()
    assert (skills_dir / "handoff" / "SKILL.md").exists()
    assert (skills_dir / "resume" / "SKILL.md").exists()

    loaded = load_config(out_cfg)
    assert len(loaded.roots) == 1
    assert loaded.roots[0].path.resolve() == vault.resolve()
