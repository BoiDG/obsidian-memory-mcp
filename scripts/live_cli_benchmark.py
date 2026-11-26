"""Reusable live A/B CLI benchmark (Old Full-File Path vs. obsidian-memory MCP).

Supports any installed coding agent CLI:
  - cursor   : `agent --print --output-format json --model <model>`
  - codex    : `codex exec --json -m <model>`
  - claude   : `claude -p --output-format json --model <model>`
  - opencode : `opencode run --format json -m <model>`

Example:
  python scripts/live_cli_benchmark.py --cli cursor --model "grok-4.6[effort=high,fast=false]" \
    --file ./examples/vault/acme-api/00\ Acme\ API\ Knowledge\ Base.md \
    --scope acme-api \
    --question "Explain the Stripe webhook idempotency contract and outbox retry behavior." \
    --facts StripeWebhookSignatureValidator,BillingOutboxEvents,OutboxRetryWorker
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path


def _build_command(cli: str, model: str, prompt: str) -> list[str]:
    if cli == "cursor":
        exe = shutil.which("agent") or shutil.which("agent.cmd") or shutil.which("agent.ps1")
        if not exe:
            raise FileNotFoundError("Cursor CLI (`agent`) not found on PATH.")
        base = (
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe]
            if exe.lower().endswith(".ps1")
            else [exe]
        )
        cmd = [*base, "--print", "--output-format", "json"]
        if model:
            cmd.extend(["--model", model])
        cmd.append(prompt)
        return cmd
    if cli == "codex":
        exe = shutil.which("codex")
        if not exe:
            raise FileNotFoundError("Codex CLI (`codex`) not found on PATH.")
        cmd = [exe, "exec", "--json"]
        if model:
            cmd.extend(["-m", model])
        cmd.append(prompt)
        return cmd
    if cli == "claude":
        exe = shutil.which("claude")
        if not exe:
            raise FileNotFoundError("Claude Code CLI (`claude`) not found on PATH.")
        cmd = [exe, "-p", "--output-format", "json"]
        if model:
            cmd.extend(["--model", model])
        cmd.append(prompt)
        return cmd
    if cli == "opencode":
        exe = shutil.which("opencode")
        if not exe:
            raise FileNotFoundError("OpenCode CLI (`opencode`) not found on PATH.")
        cmd = [exe, "run", "--format", "json"]
        if model:
            cmd.extend(["-m", model])
        cmd.append(prompt)
        return cmd
    raise ValueError(f"Unsupported CLI: {cli}")


def _extract_metrics(stdout: str) -> dict:
    text_parts: list[str] = []
    usage: dict[str, int] = {}
    tool_calls = 0

    parsed_objs: list[dict] = []
    try:
        obj = json.loads(stdout)
        if isinstance(obj, dict):
            parsed_objs = [obj]
        elif isinstance(obj, list):
            parsed_objs = [x for x in obj if isinstance(x, dict)]
    except json.JSONDecodeError:
        for ln in stdout.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                item = json.loads(ln)
                if isinstance(item, dict):
                    parsed_objs.append(item)
            except json.JSONDecodeError:
                pass

    for ev in parsed_objs:
        if "tool" in str(ev.get("type", "")).lower():
            tool_calls += 1
        for key in ("result", "text"):
            if isinstance(ev.get(key), str) and ev[key].strip():
                text_parts.append(ev[key])
        for nested in ("usage", "stats", "metrics", "token_usage"):
            if isinstance(ev.get(nested), dict):
                for k, v in ev[nested].items():
                    if isinstance(v, (int, float)):
                        usage[k] = int(v)

    answer = text_parts[-1] if text_parts else stdout.strip()
    return {"answer": answer, "usage": usage, "tool_calls": tool_calls}


def _run_one(cli: str, model: str, prompt: str, facts: list[str]) -> dict:
    cmd = _build_command(cli, model, prompt)
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    elapsed_s = round(time.perf_counter() - t0, 2)
    parsed = _extract_metrics(proc.stdout)
    low = parsed["answer"].lower()
    missing = [f for f in facts if f.lower() not in low]
    return {
        "exit_code": proc.returncode,
        "elapsed_s": elapsed_s,
        "facts_hit": f"{len(facts) - len(missing)}/{len(facts)}",
        "missing_facts": missing,
        "answer_chars": len(parsed["answer"]),
        "tool_calls": parsed["tool_calls"],
        "usage": parsed["usage"],
        "stderr_preview": proc.stderr[:250] if proc.stderr else "",
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    p = argparse.ArgumentParser(description="Live A/B CLI benchmark: full-file path vs. obsidian-memory MCP")
    p.add_argument("--cli", choices=["cursor", "codex", "claude", "opencode"], default="cursor")
    p.add_argument("--model", default="")
    p.add_argument("--file", required=True, help="Full Obsidian markdown path for Old-approach baseline")
    p.add_argument("--scope", required=True, help="obsidian-memory scope slug for MCP run")
    p.add_argument("--question", required=True, help="Question to ask both runs")
    p.add_argument("--facts", default="", help="Comma-separated required ground-truth identifiers")
    args = p.parse_args()

    file_path = str(Path(args.file).expanduser().resolve())
    facts = [f.strip() for f in args.facts.split(",") if f.strip()]

    old_prompt = (
        f"{file_path} {args.question} "
        "Respond concisely in plain Markdown text only (do not write files)."
    )
    mcp_prompt = (
        f"Using only the obsidian-memory MCP tools (scope: {args.scope}; do NOT read raw Obsidian .md files from disk), "
        f"{args.question} Keep MCP lookups minimal and batch headings where possible. "
        "Respond concisely in plain Markdown text only (do not write files)."
    )

    old_res = _run_one(args.cli, args.model, old_prompt, facts)
    mcp_res = _run_one(args.cli, args.model, mcp_prompt, facts)
    print(json.dumps({"cli": args.cli, "model": args.model, "old": old_res, "mcp": mcp_res}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
