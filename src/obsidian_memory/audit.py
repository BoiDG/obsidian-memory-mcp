"""Non-destructive vault drift auditor and dry-run index backfill helper."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from obsidian_memory.store import MemoryStore


@dataclass(frozen=True)
class DriftItem:
    scope: str
    kind: str
    abs_path: str
    stem: str
    detail: str
    suggested_target: str = ""


@dataclass(frozen=True)
class AuditReport:
    scope_filter: str | None
    total_files: int
    unindexed_handoffs: tuple[DriftItem, ...] = field(default_factory=tuple)
    missing_frontmatter: tuple[DriftItem, ...] = field(default_factory=tuple)
    broken_links: tuple[DriftItem, ...] = field(default_factory=tuple)
    stale_hubs: tuple[DriftItem, ...] = field(default_factory=tuple)

    def format_markdown(self) -> str:
        lines = [
            f"# Vault Audit Report ({self.scope_filter or 'all scopes'} — {self.total_files} indexed files)\n",
            f"- **Unindexed handoffs:** {len(self.unindexed_handoffs)}",
            f"- **Missing YAML frontmatter:** {len(self.missing_frontmatter)}",
            f"- **Broken wikilinks:** {len(self.broken_links)}",
            f"- **Stale central KBs / indexes:** {len(self.stale_hubs)}\n",
        ]

        if self.unindexed_handoffs:
            lines.append("## Unindexed Handoffs (not linked from scope's central KB/index/task)\n")
            for item in self.unindexed_handoffs:
                lines.append(
                    f"- `{item.scope}` · [[{item.stem}]] — {item.detail}"
                    + (f" (add to `{item.suggested_target}`)" if item.suggested_target else "")
                )
            lines.append("")

        if self.stale_hubs:
            lines.append("## Stale Central KBs / Indexes\n")
            for item in self.stale_hubs:
                lines.append(f"- `{item.scope}` · [[{item.stem}]] — {item.detail}")
            lines.append("")

        if self.missing_frontmatter:
            lines.append("## Notes Missing YAML Frontmatter\n")
            for item in self.missing_frontmatter[:40]:
                lines.append(f"- `{item.scope}` · [[{item.stem}]] — {item.detail}")
            if len(self.missing_frontmatter) > 40:
                lines.append(f"- _...and {len(self.missing_frontmatter) - 40} more._")
            lines.append("")

        if self.broken_links:
            lines.append("## Broken [[Wikilinks]]\n")
            for item in self.broken_links[:40]:
                lines.append(f"- `{item.scope}` · [[{item.stem}]] — {item.detail}")
            if len(self.broken_links) > 40:
                lines.append(f"- _...and {len(self.broken_links) - 40} more._")
            lines.append("")

        return "\n".join(lines).strip()


def audit_vault(store: MemoryStore, scope: str | None = None) -> AuditReport:
    params: list[str] = []
    where = ""
    if scope:
        s = scope.strip().lower()
        where = "WHERE scope = ? OR scope LIKE ?"
        params = [s, f"%/{s}"]

    files = store.conn.execute(
        f"SELECT * FROM files {where} ORDER BY scope ASC, sort_ts DESC",
        params,
    ).fetchall()

    by_scope: dict[str, list] = {}
    for row in files:
        by_scope.setdefault(str(row["scope"]), []).append(row)

    unindexed: list[DriftItem] = []
    missing_fm: list[DriftItem] = []
    stale_hubs: list[DriftItem] = []
    broken: list[DriftItem] = []

    for sc, sc_files in by_scope.items():
        hubs = [r for r in sc_files if str(r["doc_type"]) in {"kb", "index", "task"}]
        handoffs = [r for r in sc_files if str(r["doc_type"]) == "handoff"]

        primary_hub = next((r for r in hubs if str(r["doc_type"]) in {"index", "kb"}), hubs[0] if hubs else None)

        linked_from_hubs: set[int] = set()
        if hubs:
            hub_ids = [int(h["id"]) for h in hubs]
            placeholders = ",".join("?" for _ in hub_ids)
            for lrow in store.conn.execute(
                f"SELECT DISTINCT resolved_file_id FROM links WHERE source_file_id IN ({placeholders}) AND resolved_file_id IS NOT NULL",
                hub_ids,
            ).fetchall():
                linked_from_hubs.add(int(lrow["resolved_file_id"]))

            for ho in handoffs:
                if int(ho["id"]) not in linked_from_hubs:
                    unindexed.append(
                        DriftItem(
                            scope=sc,
                            kind="unindexed_handoff",
                            abs_path=str(ho["abs_path"]),
                            stem=str(ho["stem"]),
                            detail=f"date={ho['date_iso']} ({ho['title']})",
                            suggested_target=str(primary_hub["abs_path"]) if primary_hub else "",
                        )
                    )

            if handoffs:
                newest_ho_date = max(str(h["date_iso"]) for h in handoffs)
                for hub in hubs:
                    if str(hub["doc_type"]) in {"kb", "index"} and str(hub["updated_iso"]) < newest_ho_date:
                        stale_hubs.append(
                            DriftItem(
                                scope=sc,
                                kind="stale_hub",
                                abs_path=str(hub["abs_path"]),
                                stem=str(hub["stem"]),
                                detail=f"updated={hub['updated_iso']} < newest handoff {newest_ho_date}",
                            )
                        )

        for frow in sc_files:
            if not int(frow["has_frontmatter"]):
                missing_fm.append(
                    DriftItem(
                        scope=sc,
                        kind="missing_frontmatter",
                        abs_path=str(frow["abs_path"]),
                        stem=str(frow["stem"]),
                        detail=f"inferred type={frow['doc_type']}, date={frow['date_iso']}",
                    )
                )

    file_ids = [int(r["id"]) for r in files]
    if file_ids:
        placeholders = ",".join("?" for _ in file_ids)
        for row in store.conn.execute(
            f"""
            SELECT f.scope, f.abs_path, f.stem, l.target_raw, l.target_stem
            FROM links l
            JOIN files f ON f.id = l.source_file_id
            WHERE l.source_file_id IN ({placeholders})
              AND l.resolved_file_id IS NULL
            ORDER BY f.scope, f.stem
            """,
            file_ids,
        ).fetchall():
            target = str(row["target_stem"])
            if not target or target.startswith("<") or "placeholder" in target:
                continue
            broken.append(
                DriftItem(
                    scope=str(row["scope"]),
                    kind="broken_link",
                    abs_path=str(row["abs_path"]),
                    stem=str(row["stem"]),
                    detail=f"unresolved [[{row['target_raw']}]]",
                )
            )

    return AuditReport(
        scope_filter=scope,
        total_files=len(files),
        unindexed_handoffs=tuple(unindexed),
        missing_frontmatter=tuple(missing_fm),
        broken_links=tuple(broken),
        stale_hubs=tuple(stale_hubs),
    )


def backfill_index_rows(
    store: MemoryStore,
    scope: str | None = None,
    dry_run: bool = True,
) -> str:
    """Preview (default dry_run=True) or apply missing handoff rows into central index tables."""
    report = audit_vault(store, scope=scope)
    if not report.unindexed_handoffs:
        return "No unindexed handoffs found."

    grouped: dict[str, list[DriftItem]] = {}
    for item in report.unindexed_handoffs:
        if item.suggested_target:
            grouped.setdefault(item.suggested_target, []).append(item)

    if not grouped:
        return "Unindexed handoffs found, but no central index/KB target exists in their scopes."

    output: list[str] = [
        f"# Index Backfill ({'DRY RUN — no files modified' if dry_run else 'APPLIED'})\n"
    ]

    table_sep_re = re.compile(r"^\|[\s:\-|]+\|\s*$")

    for target_path_str, items in grouped.items():
        target_path = Path(target_path_str)
        if not store.config.is_allowed_path(target_path) or not target_path.exists():
            output.append(f"- Skipped `{target_path_str}` (outside allowlist or missing).")
            continue

        content = target_path.read_text(encoding="utf-8", errors="replace")
        lines = content.splitlines()

        insert_idx = -1
        col_count = 2
        note_first = True
        for i in range(len(lines) - 1):
            if lines[i].lstrip().startswith("|") and table_sep_re.match(lines[i + 1]):
                headers = [c.strip().lower() for c in lines[i].strip().strip("|").split("|")]
                col_count = len(headers)
                note_first = bool(headers and headers[0] in {"note", "link", "handoff"})
                insert_idx = i + 2
                break

        new_rows: list[str] = []
        for item in items:
            m = re.match(r"date=(\d{4}-\d{2}-\d{2})\s*\((.*)\)", item.detail)
            date_str = m.group(1) if m else ""
            title_str = m.group(2) if m else item.stem
            if col_count == 2 and note_first:
                new_rows.append(f"| [[{item.stem}]] | {title_str} |")
            elif col_count == 3:
                new_rows.append(f"| {date_str} | {title_str} | [[{item.stem}]] |")
            elif col_count == 4:
                new_rows.append(
                    f"| — | {date_str} — {title_str} | Backfilled handoff snapshot | [[{item.stem}]] |"
                )
            else:
                new_rows.append(f"- [[{item.stem}]] — {title_str} ({date_str})")

        output.append(f"## Target: `{target_path}` ({len(new_rows)} rows)")
        for row in new_rows:
            output.append(f"  + {row}")
        output.append("")

        if not dry_run:
            if insert_idx >= 0:
                updated_lines = lines[:insert_idx] + new_rows + lines[insert_idx:]
            else:
                updated_lines = lines + ["", "## Backfilled handoffs", *new_rows]
            target_path.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    return "\n".join(output).strip()
