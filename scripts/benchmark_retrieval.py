"""Offline retrieval payload benchmark: Old Full-File Loading vs. obsidian-memory MCP.

Runs against `examples/vault` by default, or pass `--config` + `--scenarios <file.json>`
to benchmark against your own Obsidian vault.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from obsidian_memory.config import PACKAGE_ROOT, load_config
from obsidian_memory.retrieval import HybridRetriever
from obsidian_memory.store import MemoryStore

DEFAULT_CONTEXT_WINDOW = 256_000


def _demo_scenarios(vault_root: Path) -> list[dict]:
    return [
        {
            "id": "boot-billing-task",
            "name": "Boot Billing Migration Task",
            "mode": "brief",
            "scope": "acme-api",
            "task": "billing-migration-task",
            "max_chars": 8000,
            "old_files": [
                str(vault_root / "acme-api" / "00 Acme API Knowledge Base.md"),
                str(vault_root / "acme-api" / "billing-migration-task.md"),
                str(vault_root / "acme-api" / "2026-03-10-1430-stripe-webhook-handoff.md"),
            ],
            "required_facts": ["OutboxRetryWorker", "SKIP LOCKED", "BillingOutboxEvents"],
        },
        {
            "id": "exact-symbol",
            "name": "Exact Symbol (StripeWebhookSignatureValidator)",
            "mode": "search",
            "scope": "acme-api",
            "query": "StripeWebhookSignatureValidator",
            "limit": 4,
            "max_chars": 4000,
            "old_files": [
                str(vault_root / "acme-api" / "00 Acme API Knowledge Base.md"),
                str(vault_root / "acme-api" / "2026-03-10-1430-stripe-webhook-handoff.md"),
            ],
            "required_facts": ["StripeWebhookSignatureValidator", "ux_stripe_webhook_event_id"],
        },
        {
            "id": "semantic-auth",
            "name": "Conceptual (Concurrent 401 Token Refresh)",
            "mode": "search",
            "scope": "web-app",
            "query": "how do we prevent concurrent 401 refresh race conditions",
            "limit": 3,
            "max_chars": 4000,
            "old_files": [
                str(vault_root / "web-app" / "WEB-APP.md"),
                str(vault_root / "web-app" / "2026-03-12-0915-auth-refresh-handoff.md"),
                str(vault_root / "web-app" / "2026-03-14-1640-unindexed-drawer-handoff.md"),
            ],
            "required_facts": ["refreshPromiseSingleton", "authFetchClient.ts"],
        },
    ]


def _est_tokens(chars: int) -> int:
    return max(1, round(chars / 3.8))


def _fact_recall(text: str, facts: list[str]) -> tuple[int, int, list[str]]:
    low = text.lower()
    missing = [f for f in facts if f.lower() not in low]
    return len(facts) - len(missing), len(facts), missing


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    p = argparse.ArgumentParser(description="Benchmark full-file loading vs. obsidian-memory MCP retrieval.")
    p.add_argument("--config", default=None, help="Path to config.toml (defaults to resolved config)")
    p.add_argument("--scenarios", default=None, help="Optional JSON file of custom benchmark scenarios")
    p.add_argument("--context-window", type=int, default=DEFAULT_CONTEXT_WINDOW)
    args = p.parse_args()

    cfg = load_config(args.config)
    scenarios = (
        json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
        if args.scenarios
        else _demo_scenarios(PACKAGE_ROOT / "examples" / "vault")
    )

    store = MemoryStore(cfg)
    store.sync(force=False)
    retriever = HybridRetriever(store)
    _ = store.embedder.embed_query("warmup")

    results: list[dict] = []
    try:
        for sc in scenarios:
            old_parts = [
                Path(fp).read_text(encoding="utf-8", errors="replace")
                for fp in sc["old_files"]
                if Path(fp).exists()
            ]
            old_text = "\n\n".join(old_parts)
            old_tokens = _est_tokens(len(old_text))
            old_hits, total_facts, _ = _fact_recall(old_text, sc["required_facts"])

            t0 = time.perf_counter()
            if sc["mode"] == "brief":
                new_text = retriever.get_session_brief(
                    scope=sc["scope"],
                    task=sc.get("task"),
                    max_chars=sc.get("max_chars", 8000),
                )
            else:
                hits = retriever.search(
                    query=sc["query"],
                    scope=sc.get("scope"),
                    limit=sc.get("limit", 5),
                )
                new_text = retriever.format_search_results(
                    query=sc["query"],
                    hits=hits,
                    max_chars=sc.get("max_chars", 6000),
                )
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            new_tokens = _est_tokens(len(new_text))
            new_hits, _, new_missing = _fact_recall(new_text, sc["required_facts"])

            results.append(
                {
                    "id": sc["id"],
                    "name": sc["name"],
                    "old_tokens": old_tokens,
                    "old_ctx_pct": round(old_tokens / args.context_window * 100, 2),
                    "new_tokens": new_tokens,
                    "new_ctx_pct": round(new_tokens / args.context_window * 100, 2),
                    "savings_pct": round((1.0 - new_tokens / old_tokens) * 100, 1) if old_tokens else 0.0,
                    "old_recall": f"{old_hits}/{total_facts}",
                    "new_recall": f"{new_hits}/{total_facts}",
                    "new_missing": new_missing,
                    "latency_ms": latency_ms,
                }
            )
    finally:
        store.close()

    total_old = sum(r["old_tokens"] for r in results)
    total_new = sum(r["new_tokens"] for r in results)
    summary = {
        "total_old_tokens": total_old,
        "total_new_tokens": total_new,
        "overall_savings_pct": round((1.0 - total_new / total_old) * 100, 1) if total_old else 0.0,
        "avg_latency_ms": round(sum(r["latency_ms"] for r in results) / len(results), 1) if results else 0.0,
    }
    print(json.dumps({"summary": summary, "scenarios": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
