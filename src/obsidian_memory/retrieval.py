"""Hybrid RRF retrieval (SQLite FTS5 BM25 + local ONNX cosine), graph traversal, and budgeted briefs."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

import numpy as np

from obsidian_memory.parser import normalize_wikilink_stem, slugify
from obsidian_memory.store import MemoryStore

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-\.]*")
_CAMEL_RE = re.compile(r"[a-z][A-Z]")
_DIGIT_ID_RE = re.compile(r"\b\d{4,}\b")

_DOC_TYPE_AUTHORITY: dict[str, float] = {
    "kb": 1.25,
    "task": 1.20,
    "handoff": 1.00,
    "wiki": 0.95,
    "note": 0.90,
    "index": 0.60,
}


@dataclass(frozen=True)
class SearchHit:
    chunk_id: int
    file_id: int
    abs_path: str
    rel_path: str
    stem: str
    title: str
    scope: str
    project: str
    doc_type: str
    date_iso: str
    heading: str
    heading_path: str
    line_start: int
    line_end: int
    content: str
    score: float
    bm25_rank: int | None
    vec_rank: int | None


def _extract_query_tokens(query: str) -> list[str]:
    tokens = _TOKEN_RE.findall(query)
    cleaned: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        t = tok.strip(".-_")
        if not t:
            continue
        low = t.lower()
        if low in seen:
            continue
        seen.add(low)
        cleaned.append(t)
    return cleaned


def _extract_exact_identifiers(tokens: list[str]) -> list[str]:
    ids: list[str] = []
    for tok in tokens:
        if (
            "_" in tok
            or "-" in tok
            or "." in tok
            or _CAMEL_RE.search(tok)
            or _DIGIT_ID_RE.search(tok)
            or (tok.isupper() and len(tok) >= 3)
        ):
            ids.append(tok)
    return ids


def _build_fts_expr(tokens: list[str], operator: str = "AND") -> str:
    quoted: list[str] = []
    for tok in tokens:
        safe = tok.replace('"', "")
        if not safe:
            continue
        if len(safe) == 1 and safe.lower() in {"a", "i"}:
            continue
        quoted.append(f'"{safe}"')
    if not quoted:
        return ""
    return f" {operator} ".join(quoted)


def _age_days(date_iso: str, today: dt.date) -> float:
    if not date_iso:
        return 30.0
    try:
        parsed = dt.date.fromisoformat(date_iso[:10])
        return max(0.0, float((today - parsed).days))
    except ValueError:
        return 30.0


def _compact_table_padding(text: str) -> str:
    """Collapse Obsidian wide-padded Markdown table spaces to save context tokens."""
    out_lines: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("|"):
            line = re.sub(r" {2,}", " ", line)
            line = re.sub(r"-{4,}", "---", line)
            line = re.sub(r"(?:\|\s*){3,}$", "|", line)
        out_lines.append(line)
    return "\n".join(out_lines)


def _truncate_clean(text: str, max_chars: int) -> str:
    text = _compact_table_padding(text)
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 24:
        return text[:max_chars]
    cut = text[: max_chars - 18].rstrip()
    nl = cut.rfind("\n")
    if nl > int(len(cut) * 0.65):
        cut = cut[:nl].rstrip()
    return f"{cut}\n… [truncated]"


class HybridRetriever:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def _build_where_clause(
        self,
        scope: str | None = None,
        project: str | None = None,
        doc_type: str | None = None,
        section: str | None = None,
        repo: str | None = None,
        tag: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if scope:
            s = scope.strip().lower()
            clauses.append("(f.scope = ? OR f.scope LIKE ?)")
            params.extend([s, f"%/{s}"])
        if project:
            clauses.append("f.project = ?")
            params.append(slugify(project))
        if doc_type:
            clauses.append("f.doc_type = ?")
            params.append(doc_type.strip().lower())
        if section:
            sec = slugify(section)
            clauses.append("(c.section_slug LIKE ? OR LOWER(c.heading_path) LIKE ?)")
            params.extend([f"%{sec}%", f"%{section.strip().lower()}%"])
        if repo:
            clauses.append("LOWER(f.repos_json) LIKE ?")
            params.append(f"%{repo.strip().lower()}%")
        if tag:
            clauses.append("LOWER(f.tags_json) LIKE ?")
            params.append(f"%{tag.strip().lower()}%")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def search(
        self,
        query: str,
        scope: str | None = None,
        project: str | None = None,
        doc_type: str | None = None,
        section: str | None = None,
        repo: str | None = None,
        tag: str | None = None,
        limit: int | None = None,
        max_per_file: int = 3,
    ) -> list[SearchHit]:
        query = query.strip()
        if not query:
            return []

        top_n = limit or self.store.config.default_limit
        tokens = _extract_query_tokens(query)
        identifiers = _extract_exact_identifiers(tokens)
        where_sql, filter_params = self._build_where_clause(
            scope=scope,
            project=project,
            doc_type=doc_type,
            section=section,
            repo=repo,
            tag=tag,
        )

        # 1. BM25 candidate retrieval via SQLite FTS5.
        bm25_ranks: dict[int, int] = {}
        if tokens:
            expressions: list[str] = []
            if len(tokens) <= 5:
                and_expr = _build_fts_expr(tokens, "AND")
                if and_expr:
                    expressions.append(and_expr)
            or_expr = _build_fts_expr(tokens, "OR")
            if or_expr and or_expr not in expressions:
                expressions.append(or_expr)

            rank_counter = 1
            for expr in expressions:
                fts_where = (
                    f"{where_sql} AND chunks_fts MATCH ?"
                    if where_sql
                    else "WHERE chunks_fts MATCH ?"
                )
                sql = f"""
                    SELECT c.id AS chunk_id, bm25(chunks_fts, 4.0, 2.5, 1.0, 1.5, 1.5) AS bm25_score
                    FROM chunks_fts
                    JOIN chunks c ON c.id = chunks_fts.chunk_id
                    JOIN files f ON f.id = c.file_id
                    {fts_where}
                    ORDER BY bm25_score ASC
                    LIMIT 40
                """
                try:
                    rows = self.store.conn.execute(sql, [*filter_params, expr]).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                for row in rows:
                    cid = int(row["chunk_id"])
                    if cid not in bm25_ranks:
                        bm25_ranks[cid] = rank_counter
                        rank_counter += 1
                if len(bm25_ranks) >= max(top_n * 2, 16):
                    break

        # 2. Exact identifier substring fallback for punctuation-heavy symbols.
        if identifiers and len(bm25_ranks) < top_n:
            for ident in identifiers[:3]:
                like_where = (
                    f"{where_sql} AND LOWER(c.content) LIKE ?"
                    if where_sql
                    else "WHERE LOWER(c.content) LIKE ?"
                )
                rows = self.store.conn.execute(
                    f"""
                    SELECT c.id AS chunk_id
                    FROM chunks c
                    JOIN files f ON f.id = c.file_id
                    {like_where}
                    LIMIT 20
                    """,
                    [*filter_params, f"%{ident.lower()}%"],
                ).fetchall()
                for row in rows:
                    cid = int(row["chunk_id"])
                    if cid not in bm25_ranks:
                        bm25_ranks[cid] = len(bm25_ranks) + 1

        # 3. Dense ONNX vector candidate retrieval via vectorized NumPy dot product.
        vec_ranks: dict[int, int] = {}
        query_vec = self.store.embedder.embed_query(query)
        if query_vec is not None:
            vec_where = (
                f"{where_sql} AND c.embedding IS NOT NULL"
                if where_sql
                else "WHERE c.embedding IS NOT NULL"
            )
            emb_rows = self.store.conn.execute(
                f"""
                SELECT c.id AS chunk_id, c.embedding
                FROM chunks c
                JOIN files f ON f.id = c.file_id
                {vec_where}
                """,
                filter_params,
            ).fetchall()

            if emb_rows:
                dim = int(query_vec.shape[0])
                valid_ids: list[int] = []
                valid_vecs: list[np.ndarray] = []
                expected_bytes = dim * 4
                for row in emb_rows:
                    blob = row["embedding"]
                    if blob and len(blob) == expected_bytes:
                        valid_ids.append(int(row["chunk_id"]))
                        valid_vecs.append(np.frombuffer(blob, dtype=np.float32))
                if valid_vecs:
                    matrix = np.vstack(valid_vecs)
                    sims = matrix @ query_vec
                    k_top = min(40, len(valid_ids))
                    top_idx = np.argpartition(sims, -k_top)[-k_top:]
                    sorted_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
                    for rank_pos, idx in enumerate(sorted_idx, start=1):
                        if float(sims[idx]) > 0.15:
                            vec_ranks[valid_ids[int(idx)]] = rank_pos

        candidate_ids = sorted(set(bm25_ranks.keys()) | set(vec_ranks.keys()))
        if not candidate_ids:
            return []

        superseded_stems = {
            str(r["supersedes"]).lower()
            for r in self.store.conn.execute(
                "SELECT DISTINCT supersedes FROM files WHERE supersedes != ''"
            ).fetchall()
        }

        placeholders = ",".join("?" for _ in candidate_ids)
        rows = self.store.conn.execute(
            f"""
            SELECT
                c.id AS chunk_id, c.file_id, c.heading, c.heading_path,
                c.line_start, c.line_end, c.content,
                f.abs_path, f.rel_path, f.stem, f.stem_lower, f.title,
                f.scope, f.project, f.doc_type, f.date_iso, f.updated_iso
            FROM chunks c
            JOIN files f ON f.id = c.file_id
            WHERE c.id IN ({placeholders})
            """,
            candidate_ids,
        ).fetchall()

        today = dt.date.today()
        rrf_k = float(self.store.config.rrf_k)
        w_bm25 = self.store.config.bm25_weight
        w_vec = self.store.config.vector_weight
        half_life = max(1.0, self.store.config.recency_half_life_days)

        scored: list[SearchHit] = []
        for row in rows:
            cid = int(row["chunk_id"])
            b_rank = bm25_ranks.get(cid)
            v_rank = vec_ranks.get(cid)

            base = 0.0
            if b_rank is not None:
                base += w_bm25 / (rrf_k + float(b_rank))
            if v_rank is not None:
                base += w_vec / (rrf_k + float(v_rank))

            content_str = str(row["content"])
            content_low = content_str.lower()
            heading_low = str(row["heading_path"]).lower()

            if identifiers:
                matched_ids = sum(
                    1
                    for ident in identifiers
                    if ident.lower() in content_low or ident.lower() in heading_low
                )
                if matched_ids > 0:
                    base *= 1.0 + min(0.45, 0.25 * matched_ids)

            dtype = str(row["doc_type"])
            authority = _DOC_TYPE_AUTHORITY.get(dtype, 0.90)

            if dtype in {"handoff", "note"}:
                age = _age_days(str(row["date_iso"]), today)
                recency = 0.65 + 0.35 * math.exp(-age / half_life)
                authority *= recency
                if dtype == "handoff" and str(row["stem_lower"]) in superseded_stems:
                    authority *= 0.75

            final_score = base * authority
            scored.append(
                SearchHit(
                    chunk_id=cid,
                    file_id=int(row["file_id"]),
                    abs_path=str(row["abs_path"]),
                    rel_path=str(row["rel_path"]),
                    stem=str(row["stem"]),
                    title=str(row["title"]),
                    scope=str(row["scope"]),
                    project=str(row["project"]),
                    doc_type=dtype,
                    date_iso=str(row["date_iso"]),
                    heading=str(row["heading"]),
                    heading_path=str(row["heading_path"]),
                    line_start=int(row["line_start"]),
                    line_end=int(row["line_end"]),
                    content=content_str,
                    score=final_score,
                    bm25_rank=b_rank,
                    vec_rank=v_rank,
                )
            )

        scored.sort(key=lambda h: h.score, reverse=True)

        per_file_counts: dict[int, int] = {}
        final_hits: list[SearchHit] = []
        for hit in scored:
            count = per_file_counts.get(hit.file_id, 0)
            if count >= max_per_file:
                continue
            per_file_counts[hit.file_id] = count + 1
            final_hits.append(hit)
            if len(final_hits) >= top_n:
                break

        return final_hits

    def format_search_results(
        self,
        query: str,
        hits: list[SearchHit],
        max_chars: int | None = None,
    ) -> str:
        budget = max_chars or self.store.config.default_max_chars
        if not hits:
            return f"No memory hits found for query: {query!r}"

        mode = (
            "hybrid (FTS5 + ONNX)"
            if self.store.embedder.failure_reason is None and self.store.config.enable_embeddings
            else "FTS5 BM25"
        )
        lines: list[str] = [f"# Search Memory ({mode}): `{query}` ({len(hits)} hits)\n"]
        used = len(lines[0])

        for idx, hit in enumerate(hits, start=1):
            rank_bits = []
            if hit.bm25_rank is not None:
                rank_bits.append(f"bm25:#{hit.bm25_rank}")
            if hit.vec_rank is not None:
                rank_bits.append(f"vec:#{hit.vec_rank}")
            rank_info = ", ".join(rank_bits) or "exact"

            header = (
                f"## {idx}. [[{hit.stem}]] — {hit.heading_path}\n"
                f"- **Path:** `{hit.abs_path}` (L{hit.line_start}-L{hit.line_end})\n"
                f"- **Meta:** scope=`{hit.scope}` | type=`{hit.doc_type}` | date=`{hit.date_iso}` | score=`{hit.score:.4f}` ({rank_info})\n\n"
            )
            remaining = budget - used - len(header) - 4
            if remaining < 180:
                lines.append(
                    f"\n_({len(hits) - idx + 1} more hits omitted to stay within {budget} char budget.)_"
                )
                break

            body = (
                hit.content.split("\n", 1)[1]
                if hit.content.startswith("[") and "\n" in hit.content
                else hit.content
            )
            per_hit_cap = min(remaining, max(600, budget // max(2, min(len(hits), 4))))
            snippet = _truncate_clean(body.strip(), per_hit_cap)
            block = f"{header}{snippet}\n\n"
            lines.append(block)
            used += len(block)

        return _truncate_clean("".join(lines).strip(), budget)

    def resolve_note(self, note: str) -> sqlite3.Row | None:
        raw = note.strip()
        if not raw:
            return None

        row = self.store.conn.execute(
            "SELECT * FROM files WHERE LOWER(abs_path) = ? OR LOWER(rel_path) = ? LIMIT 1",
            (raw.lower(), raw.replace("\\", "/").lower()),
        ).fetchone()
        if row:
            return row

        stem = normalize_wikilink_stem(raw)
        row = self.store.conn.execute(
            "SELECT * FROM files WHERE stem_lower = ? ORDER BY sort_ts DESC LIMIT 1",
            (stem,),
        ).fetchone()
        if row:
            return row

        return self.store.conn.execute(
            """
            SELECT * FROM files
            WHERE stem_lower LIKE ? OR LOWER(title) LIKE ?
            ORDER BY
                CASE doc_type WHEN 'kb' THEN 0 WHEN 'task' THEN 1 WHEN 'index' THEN 2 WHEN 'handoff' THEN 3 ELSE 4 END,
                sort_ts DESC
            LIMIT 1
            """,
            (f"%{stem}%", f"%{raw.lower()}%"),
        ).fetchone()

    def get_note_section(
        self,
        note: str,
        heading: str | None = None,
        headings: list[str] | None = None,
        include_links: bool = True,
        max_chars: int = 6000,
    ) -> str:
        """Fetch an outline (no heading), one section (`heading`), or multiple batched sections (`headings`)."""
        file_row = self.resolve_note(note)
        if not file_row:
            return f"Note not found in indexed vaults: `{note}`"

        fid = int(file_row["id"])
        chunks = self.store.conn.execute(
            "SELECT * FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC",
            (fid,),
        ).fetchall()

        header_lines = [
            f"# [[{file_row['stem']}]] — {file_row['title']}",
            f"- **Path:** `{file_row['abs_path']}`",
            f"- **Meta:** scope=`{file_row['scope']}` | project=`{file_row['project']}` | type=`{file_row['doc_type']}` | date=`{file_row['date_iso']}` | updated=`{file_row['updated_iso']}`",
        ]
        repos = json.loads(str(file_row["repos_json"]))
        if repos:
            header_lines.append(f"- **Repos:** {', '.join(repos)}")

        out_parts: list[str] = ["\n".join(header_lines) + "\n\n"]

        requested: list[str] = []
        if heading and heading.strip():
            requested.append(heading.strip())
        if headings:
            for item in headings:
                cleaned = str(item).strip()
                if cleaned and cleaned not in requested:
                    requested.append(cleaned)

        if not requested:
            out_parts.append("## Outline (pass `heading` or `headings=[...]` to read specific sections)\n")
            for ch in chunks:
                out_parts.append(
                    f"- **{ch['heading_path']}** (L{ch['line_start']}-L{ch['line_end']}, ~{ch['char_len']} chars)\n"
                )
        else:
            matched_ids: set[int] = set()
            matched_chunks = []
            unmatched: list[str] = []

            for req in requested:
                needle = req.lower()
                needle_slug = slugify(req)
                hits_for_req = [
                    ch
                    for ch in chunks
                    if needle in str(ch["heading"]).lower()
                    or needle in str(ch["heading_path"]).lower()
                    or (needle_slug and needle_slug in str(ch["section_slug"]))
                ]
                if not hits_for_req:
                    unmatched.append(req)
                else:
                    for ch in hits_for_req:
                        cid = int(ch["id"])
                        if cid not in matched_ids:
                            matched_ids.add(cid)
                            matched_chunks.append(ch)

            if not matched_chunks:
                available = ", ".join(str(ch["heading"]) for ch in chunks[:15])
                return (
                    f"Heading(s) `{', '.join(requested)}` not found in [[{file_row['stem']}]].\n"
                    f"Available sections: {available}"
                )

            for ch in matched_chunks:
                body = (
                    str(ch["content"]).split("\n", 1)[1]
                    if str(ch["content"]).startswith("[") and "\n" in str(ch["content"])
                    else str(ch["content"])
                )
                out_parts.append(
                    f"### {ch['heading_path']} (L{ch['line_start']}-L{ch['line_end']})\n{body.strip()}\n\n"
                )
            if unmatched:
                out_parts.append(f"_Unmatched headings: {', '.join(unmatched)}_\n\n")

        if include_links:
            outgoing = self.store.conn.execute(
                "SELECT DISTINCT target_stem, target_heading FROM links WHERE source_file_id = ? LIMIT 15",
                (fid,),
            ).fetchall()
            incoming = self.store.conn.execute(
                """
                SELECT DISTINCT f.stem, f.doc_type, f.date_iso
                FROM links l
                JOIN files f ON f.id = l.source_file_id
                WHERE l.resolved_file_id = ?
                ORDER BY f.sort_ts DESC
                LIMIT 10
                """,
                (fid,),
            ).fetchall()
            if outgoing:
                out_parts.append(
                    "**Outgoing links:** "
                    + ", ".join(
                        f"[[{r['target_stem']}{'#' + r['target_heading'] if r['target_heading'] else ''}]]"
                        for r in outgoing
                    )
                    + "\n"
                )
            if incoming:
                out_parts.append(
                    "**Backlinks:** "
                    + ", ".join(f"[[{r['stem']}]] ({r['doc_type']}, {r['date_iso']})" for r in incoming)
                    + "\n"
                )

        return _truncate_clean("".join(out_parts).strip(), max_chars)

    def find_latest_handoff_row(
        self,
        scope: str | None = None,
        project: str | None = None,
        task: str | None = None,
    ) -> sqlite3.Row | None:
        clauses = ["doc_type = 'handoff'"]
        params: list[Any] = []

        if scope:
            s = scope.strip().lower()
            clauses.append("(scope = ? OR scope LIKE ?)")
            params.extend([s, f"%/{s}"])
        if project:
            clauses.append("project = ?")
            params.append(slugify(project))

        if task:
            t_stem = normalize_wikilink_stem(task)
            task_clauses = [
                *clauses,
                """(
                    task_slug = ?
                    OR task_slug LIKE ?
                    OR id IN (SELECT source_file_id FROM links WHERE target_stem = ? OR target_stem LIKE ?)
                    OR id IN (
                        SELECT l.resolved_file_id
                        FROM links l
                        JOIN files tf ON tf.id = l.source_file_id
                        WHERE (tf.stem_lower = ? OR tf.stem_lower LIKE ?) AND l.resolved_file_id IS NOT NULL
                    )
                )""",
            ]
            task_params = [*params, t_stem, f"%{t_stem}%", t_stem, f"%{t_stem}%", t_stem, f"%{t_stem}%"]
            row = self.store.conn.execute(
                f"SELECT * FROM files WHERE {' AND '.join(task_clauses)} ORDER BY sort_ts DESC LIMIT 1",
                task_params,
            ).fetchone()
            if row:
                return row

        return self.store.conn.execute(
            f"SELECT * FROM files WHERE {' AND '.join(clauses)} ORDER BY sort_ts DESC LIMIT 1",
            params,
        ).fetchone()

    def get_latest_handoff(
        self,
        scope: str | None = None,
        project: str | None = None,
        task: str | None = None,
        sections: list[str] | None = None,
        max_chars: int = 6000,
    ) -> str:
        row = self.find_latest_handoff_row(scope=scope, project=project, task=task)
        if not row:
            return f"No handoff found for scope={scope!r}, project={project!r}, task={task!r}."

        fid = int(row["id"])
        chunks = self.store.conn.execute(
            "SELECT * FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC",
            (fid,),
        ).fetchall()

        wanted = [slugify(s) for s in sections] if sections else []
        selected = []
        for ch in chunks:
            if not wanted:
                selected.append(ch)
            else:
                slug = str(ch["section_slug"])
                h_low = str(ch["heading"]).lower()
                if any(w in slug or w in h_low for w in wanted):
                    selected.append(ch)

        if not selected:
            selected = chunks[:3]

        parts = [
            f"# Latest Handoff: [[{row['stem']}]]\n"
            f"- **Path:** `{row['abs_path']}`\n"
            f"- **Meta:** scope=`{row['scope']}` | project=`{row['project']}` | date=`{row['date_iso']}` | ts=`{row['sort_ts']}`\n\n"
        ]
        for ch in selected:
            body = (
                str(ch["content"]).split("\n", 1)[1]
                if str(ch["content"]).startswith("[") and "\n" in str(ch["content"])
                else str(ch["content"])
            )
            parts.append(f"{body.strip()}\n\n")

        return _truncate_clean("".join(parts).strip(), max_chars)

    def get_linked_context(self, note: str, depth: int = 1, max_chars: int = 6000) -> str:
        root_row = self.resolve_note(note)
        if not root_row:
            return f"Note not found in indexed vaults: `{note}`"

        depth = max(1, min(2, depth))
        visited: set[int] = {int(root_row["id"])}
        frontier: list[int] = [int(root_row["id"])]
        out_edges: list[tuple[str, sqlite3.Row]] = []
        in_edges: list[tuple[str, sqlite3.Row]] = []

        for hop in range(1, depth + 1):
            next_frontier: list[int] = []
            for fid in frontier:
                for r in self.store.conn.execute(
                    """
                    SELECT DISTINCT f.*
                    FROM links l
                    JOIN files f ON f.id = l.resolved_file_id
                    WHERE l.source_file_id = ? AND l.resolved_file_id IS NOT NULL
                    ORDER BY f.sort_ts DESC
                    LIMIT 12
                    """,
                    (fid,),
                ).fetchall():
                    nid = int(r["id"])
                    if nid not in visited:
                        visited.add(nid)
                        next_frontier.append(nid)
                        out_edges.append((f"hop {hop}", r))

                for r in self.store.conn.execute(
                    """
                    SELECT DISTINCT f.*
                    FROM links l
                    JOIN files f ON f.id = l.source_file_id
                    WHERE l.resolved_file_id = ?
                    ORDER BY f.sort_ts DESC
                    LIMIT 12
                    """,
                    (fid,),
                ).fetchall():
                    nid = int(r["id"])
                    if nid not in visited:
                        visited.add(nid)
                        next_frontier.append(nid)
                        in_edges.append((f"hop {hop}", r))
            frontier = next_frontier[:12]

        def _summary_line(file_row: sqlite3.Row) -> str:
            ch = self.store.conn.execute(
                "SELECT content FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC LIMIT 1",
                (int(file_row["id"]),),
            ).fetchone()
            excerpt = ""
            if ch:
                raw = str(ch["content"])
                body = raw.split("\n", 1)[1] if raw.startswith("[") and "\n" in raw else raw
                first_lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                excerpt = _truncate_clean(" ".join(first_lines[:2]), 180)
            return (
                f"- **[[{file_row['stem']}]]** (`{file_row['doc_type']}`, `{file_row['scope']}`, {file_row['date_iso']})\n"
                f"  - Path: `{file_row['abs_path']}`\n"
                f"  - Summary: {excerpt}"
            )

        lines = [
            f"# Linked Context for [[{root_row['stem']}]] (depth={depth})\n",
            f"- **Path:** `{root_row['abs_path']}`\n\n",
            f"## Outgoing Links ({len(out_edges)})\n",
        ]
        if out_edges:
            for hop, row in out_edges[:15]:
                lines.append(f"({hop}) {_summary_line(row)}\n")
        else:
            lines.append("- None resolved.\n")

        lines.append(f"\n## Backlinks ({len(in_edges)})\n")
        if in_edges:
            for hop, row in in_edges[:15]:
                lines.append(f"({hop}) {_summary_line(row)}\n")
        else:
            lines.append("- None.\n")

        return _truncate_clean("".join(lines).strip(), max_chars)

    def list_scopes_and_tasks(self) -> str:
        scopes = self.store.conn.execute(
            """
            SELECT scope, COUNT(*) AS total_files,
                   SUM(CASE WHEN doc_type = 'handoff' THEN 1 ELSE 0 END) AS handoff_count,
                   MAX(CASE WHEN doc_type = 'handoff' THEN date_iso ELSE '' END) AS latest_handoff_date
            FROM files
            GROUP BY scope
            ORDER BY handoff_count DESC, total_files DESC
            """
        ).fetchall()

        if not scopes:
            return "No notes indexed yet. Run `reindex` first."

        lines = [
            "# Indexed Scopes & Active Tasks\n",
            "| Scope | Files | Handoffs | Latest Handoff | Central KB / Index | Tasks |",
            "|---|---|---|---|---|---|",
        ]
        for sc in scopes:
            scope_name = str(sc["scope"])
            hubs = self.store.conn.execute(
                """
                SELECT stem FROM files
                WHERE scope = ? AND doc_type IN ('kb', 'index')
                ORDER BY CASE doc_type WHEN 'kb' THEN 0 ELSE 1 END, updated_iso DESC
                LIMIT 3
                """,
                (scope_name,),
            ).fetchall()
            tasks = self.store.conn.execute(
                "SELECT stem FROM files WHERE scope = ? AND doc_type = 'task' ORDER BY updated_iso DESC LIMIT 5",
                (scope_name,),
            ).fetchall()
            hub_str = ", ".join(f"[[{r['stem']}]]" for r in hubs) or "—"
            task_str = ", ".join(f"[[{r['stem']}]]" for r in tasks) or "—"
            lines.append(
                f"| `{scope_name}` | {sc['total_files']} | {sc['handoff_count']} | {sc['latest_handoff_date'] or '—'} | {hub_str} | {task_str} |"
            )

        return "\n".join(lines)

    def get_session_brief(
        self,
        scope: str,
        task: str | None = None,
        max_chars: int | None = None,
    ) -> str:
        """Assemble a strictly budgeted (~2-4k token) fresh-session boot pack."""
        budget = max_chars or self.store.config.brief_max_chars
        scope_clean = scope.strip().lower()

        task_row = None
        if task:
            t_norm = normalize_wikilink_stem(task)
            task_row = self.store.conn.execute(
                """
                SELECT * FROM files
                WHERE (scope = ? OR scope LIKE ?)
                  AND (stem_lower = ? OR stem_lower LIKE ? OR LOWER(title) LIKE ?)
                ORDER BY CASE doc_type WHEN 'task' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, updated_iso DESC
                LIMIT 1
                """,
                (scope_clean, f"%/{scope_clean}", t_norm, f"%{t_norm}%", f"%{task.strip().lower()}%"),
            ).fetchone()

        latest_handoff = self.find_latest_handoff_row(scope=scope_clean, task=task)

        hub_row = None
        if latest_handoff and str(latest_handoff["parent_index"]):
            hub_row = self.resolve_note(str(latest_handoff["parent_index"]))
        if hub_row is None:
            hub_row = self.store.conn.execute(
                """
                SELECT * FROM files
                WHERE (scope = ? OR scope LIKE ?) AND doc_type IN ('kb', 'index')
                ORDER BY CASE doc_type WHEN 'kb' THEN 0 ELSE 1 END, updated_iso DESC
                LIMIT 1
                """,
                (scope_clean, f"%/{scope_clean}"),
            ).fetchone()

        if not task_row and not latest_handoff and not hub_row:
            return (
                f"No notes found for scope `{scope}`"
                + (f" / task `{task}`" if task else "")
                + ".\nCall `list_scopes_and_tasks()` to see available scopes."
            )

        parts: list[str] = [
            f"# Session Boot Brief — scope:`{scope_clean}`"
            + (f" · task:`{task}`" if task else "")
            + "\n\n"
        ]

        if latest_handoff is not None:
            handoff_budget = int(budget * 0.45)
            h_fid = int(latest_handoff["id"])
            h_chunks = self.store.conn.execute(
                "SELECT * FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC",
                (h_fid,),
            ).fetchall()

            priority_slugs = [
                "overview-preamble",
                "next-actions",
                "overview",
                "decisions",
                "repositories",
                "verification",
            ]
            ordered_chunks = []
            seen_ids: set[int] = set()
            for want in priority_slugs:
                for ch in h_chunks:
                    cid = int(ch["id"])
                    if cid not in seen_ids and (
                        want in str(ch["section_slug"])
                        or (want == "overview-preamble" and ch["chunk_index"] == 0)
                    ):
                        ordered_chunks.append(ch)
                        seen_ids.add(cid)

            h_buf = [
                f"## 1. Latest Handoff: [[{latest_handoff['stem']}]] ({latest_handoff['date_iso']})\n",
                f"- **Path:** `{latest_handoff['abs_path']}`\n",
            ]
            repos = json.loads(str(latest_handoff["repos_json"]))
            if repos:
                h_buf.append(f"- **Repos:** {', '.join(repos)}\n")
            h_buf.append("\n")

            for ch in ordered_chunks:
                raw = str(ch["content"])
                body = raw.split("\n", 1)[1] if raw.startswith("[") and "\n" in raw else raw
                h_buf.append(f"{body.strip()}\n\n")
            parts.append(_truncate_clean("".join(h_buf).strip(), handoff_budget) + "\n\n")

        if task_row is not None:
            task_budget = int(budget * 0.35)
            t_chunks = self.store.conn.execute(
                "SELECT * FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC",
                (int(task_row["id"]),),
            ).fetchall()
            t_buf = [
                f"## 2. Active Task Contract: [[{task_row['stem']}]] (updated {task_row['updated_iso']})\n",
                f"- **Path:** `{task_row['abs_path']}`\n\n",
            ]
            for ch in t_chunks:
                slug = str(ch["section_slug"])
                if ch["chunk_index"] == 0 or "next" in slug or "contract" in slug or "current" in slug:
                    raw = str(ch["content"])
                    body = raw.split("\n", 1)[1] if raw.startswith("[") and "\n" in raw else raw
                    t_buf.append(f"{body.strip()}\n\n")
            parts.append(_truncate_clean("".join(t_buf).strip(), task_budget) + "\n\n")

        if hub_row is not None and (task_row is None or int(hub_row["id"]) != int(task_row["id"])):
            hub_budget = int(budget * 0.18)
            hub_chunks = self.store.conn.execute(
                "SELECT heading_path FROM chunks WHERE file_id = ? ORDER BY chunk_index ASC",
                (int(hub_row["id"]),),
            ).fetchall()
            seen_headings: list[str] = []
            for ch in hub_chunks:
                hp = re.sub(r" \(part \d+/\d+\)$", "", str(ch["heading_path"]))
                if hp not in seen_headings:
                    seen_headings.append(hp)
            hub_buf = [
                f"## 3. Central {str(hub_row['doc_type']).upper()}: [[{hub_row['stem']}]] (updated {hub_row['updated_iso']})\n",
                f"- **Path:** `{hub_row['abs_path']}`\n",
                "- **Use `get_note_section(note, headings=[...])` to batch-load only needed sections:**\n",
            ]
            for hp in seen_headings[:20]:
                hub_buf.append(f"  - {hp}\n")
            parts.append(_truncate_clean("".join(hub_buf).strip(), hub_budget) + "\n\n")

        from obsidian_memory.audit import audit_vault

        report = audit_vault(self.store, scope=scope_clean)
        if report.unindexed_handoffs:
            parts.append(
                f"_Drift notice: {len(report.unindexed_handoffs)} handoff(s) in `{scope_clean}` are not linked from the central index. Run `obsidian-memory audit --scope {scope_clean}` to inspect._\n"
            )

        return _truncate_clean("".join(parts).strip(), budget)
