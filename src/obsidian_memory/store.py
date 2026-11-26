"""Thread-safe SQLite + FTS5 + BLOB-embedding store with incremental mtime/sha256 sync."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass

from obsidian_memory.config import AppConfig
from obsidian_memory.embedder import LocalEmbedder
from obsidian_memory.parser import ParsedDocument, parse_markdown_file

SCHEMA_VERSION = "1"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    abs_path TEXT NOT NULL UNIQUE,
    stem TEXT NOT NULL,
    stem_lower TEXT NOT NULL,
    title TEXT NOT NULL,
    project TEXT NOT NULL,
    scope TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    status TEXT NOT NULL,
    date_iso TEXT NOT NULL,
    updated_iso TEXT NOT NULL,
    sort_ts TEXT NOT NULL,
    parent_index TEXT NOT NULL,
    task_slug TEXT NOT NULL,
    supersedes TEXT NOT NULL,
    repos_json TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    has_frontmatter INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_scope_type ON files(scope, doc_type, sort_ts DESC);
CREATE INDEX IF NOT EXISTS idx_files_stem_lower ON files(stem_lower);
CREATE INDEX IF NOT EXISTS idx_files_project ON files(project);
CREATE INDEX IF NOT EXISTS idx_files_task ON files(task_slug);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    heading TEXT NOT NULL,
    heading_path TEXT NOT NULL,
    section_slug TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    char_len INTEGER NOT NULL,
    embedding BLOB
);

CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_chunks_section ON chunks(section_slug);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    title,
    heading_path,
    content,
    tags,
    repos,
    tokenize="porter unicode61 tokenchars '_-'"
);

CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    target_raw TEXT NOT NULL,
    target_stem TEXT NOT NULL,
    target_heading TEXT NOT NULL,
    resolved_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_links_source ON links(source_file_id);
CREATE INDEX IF NOT EXISTS idx_links_target_stem ON links(target_stem);
CREATE INDEX IF NOT EXISTS idx_links_resolved ON links(resolved_file_id);
"""


@dataclass(frozen=True)
class SyncStats:
    scanned_files: int
    added_or_updated: int
    skipped_unchanged: int
    removed_files: int
    embedded_chunks: int
    reused_embeddings: int
    embeddings_enabled: bool


class MemoryStore:
    def __init__(self, config: AppConfig, embedder: LocalEmbedder | None = None) -> None:
        self.config = config
        self.embedder = embedder or LocalEmbedder(
            model_name=config.embedding_model,
            enabled=config.enable_embeddings,
            cache_dir=config.model_cache_dir or (config.db_path.parent / "models"),
        )
        self.config.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._last_sync_monotonic: float = 0.0
        self._conn = sqlite3.connect(
            str(self.config.db_path),
            timeout=30.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        with self.lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(SCHEMA_SQL)
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('embedding_model', ?)",
            (self.config.embedding_model,),
        )
        self._conn.commit()

    def sync(
        self,
        force: bool = False,
        compute_embeddings: bool | None = None,
        min_interval_s: float = 0.0,
    ) -> SyncStats:
        """Incrementally sync allowlisted Markdown vaults into SQLite."""
        with self.lock:
            now = time.monotonic()
            if (
                not force
                and min_interval_s > 0.0
                and self._last_sync_monotonic > 0.0
                and (now - self._last_sync_monotonic) < min_interval_s
            ):
                count = int(self._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
                return SyncStats(
                    scanned_files=count,
                    added_or_updated=0,
                    skipped_unchanged=count,
                    removed_files=0,
                    embedded_chunks=0,
                    reused_embeddings=0,
                    embeddings_enabled=self.config.enable_embeddings and self.embedder.failure_reason is None,
                )
            stats = self._sync_unlocked(force=force, compute_embeddings=compute_embeddings)
            self._last_sync_monotonic = time.monotonic()
            return stats

    def _sync_unlocked(
        self,
        force: bool = False,
        compute_embeddings: bool | None = None,
    ) -> SyncStats:
        use_embeddings = (
            self.config.enable_embeddings if compute_embeddings is None else compute_embeddings
        )
        discovered = self.config.iter_markdown_files()
        discovered_map = {str(fpath.resolve()): (root, fpath) for root, fpath in discovered}

        existing_rows = self._conn.execute(
            "SELECT id, abs_path, mtime_ns, size_bytes, sha256 FROM files"
        ).fetchall()
        existing_map = {row["abs_path"]: row for row in existing_rows}

        removed_paths = [p for p in existing_map if p not in discovered_map]
        added_or_updated = 0
        skipped_unchanged = 0
        embedded_chunks = 0
        reused_embeddings = 0

        files_missing_embeddings: set[int] = set()
        if use_embeddings and not force:
            for row in self._conn.execute(
                "SELECT DISTINCT file_id FROM chunks WHERE embedding IS NULL"
            ).fetchall():
                files_missing_embeddings.add(int(row["file_id"]))

        with self._conn:
            for abs_path in removed_paths:
                file_id = int(existing_map[abs_path]["id"])
                self._delete_file_fts(file_id)
                self._conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

            for abs_path, (root, fpath) in discovered_map.items():
                existing = existing_map.get(abs_path)
                try:
                    stat = fpath.stat()
                except OSError:
                    continue

                needs_embed_backfill = (
                    existing is not None and int(existing["id"]) in files_missing_embeddings
                )

                if (
                    not force
                    and existing is not None
                    and not needs_embed_backfill
                    and int(existing["mtime_ns"]) == stat.st_mtime_ns
                    and int(existing["size_bytes"]) == stat.st_size
                ):
                    skipped_unchanged += 1
                    continue

                doc = parse_markdown_file(
                    root=root,
                    file_path=fpath,
                    max_chunk_chars=self.config.max_chunk_chars,
                )

                if (
                    not force
                    and existing is not None
                    and not needs_embed_backfill
                    and existing["sha256"] == doc.sha256
                ):
                    self._conn.execute(
                        "UPDATE files SET mtime_ns = ?, size_bytes = ? WHERE id = ?",
                        (doc.mtime_ns, doc.size_bytes, int(existing["id"])),
                    )
                    skipped_unchanged += 1
                    continue

                emb_new, emb_reused = self._upsert_document(
                    doc=doc,
                    existing_file_id=int(existing["id"]) if existing else None,
                    use_embeddings=use_embeddings,
                )
                embedded_chunks += emb_new
                reused_embeddings += emb_reused
                added_or_updated += 1

            if added_or_updated > 0 or removed_paths or force:
                self._resolve_wikilinks()

        return SyncStats(
            scanned_files=len(discovered_map),
            added_or_updated=added_or_updated,
            skipped_unchanged=skipped_unchanged,
            removed_files=len(removed_paths),
            embedded_chunks=embedded_chunks,
            reused_embeddings=reused_embeddings,
            embeddings_enabled=use_embeddings and self.embedder.failure_reason is None,
        )

    def _delete_file_fts(self, file_id: int) -> None:
        chunk_ids = [
            int(r["id"])
            for r in self._conn.execute("SELECT id FROM chunks WHERE file_id = ?", (file_id,)).fetchall()
        ]
        if chunk_ids:
            placeholders = ",".join("?" for _ in chunk_ids)
            self._conn.execute(
                f"DELETE FROM chunks_fts WHERE chunk_id IN ({placeholders})",
                chunk_ids,
            )

    def _upsert_document(
        self,
        doc: ParsedDocument,
        existing_file_id: int | None,
        use_embeddings: bool,
    ) -> tuple[int, int]:
        cached_embeddings: dict[str, bytes] = {}
        if existing_file_id is not None:
            for row in self._conn.execute(
                "SELECT content_hash, embedding FROM chunks WHERE file_id = ? AND embedding IS NOT NULL",
                (existing_file_id,),
            ).fetchall():
                cached_embeddings[str(row["content_hash"])] = bytes(row["embedding"])
            self._delete_file_fts(existing_file_id)
            self._conn.execute("DELETE FROM chunks WHERE file_id = ?", (existing_file_id,))
            self._conn.execute("DELETE FROM links WHERE source_file_id = ?", (existing_file_id,))
            self._conn.execute(
                """
                UPDATE files SET
                    root_id=?, rel_path=?, stem=?, stem_lower=?, title=?, project=?, scope=?,
                    doc_type=?, status=?, date_iso=?, updated_iso=?, sort_ts=?,
                    parent_index=?, task_slug=?, supersedes=?, repos_json=?, tags_json=?,
                    has_frontmatter=?, mtime_ns=?, size_bytes=?, sha256=?
                WHERE id=?
                """,
                (
                    doc.root_id,
                    doc.rel_path,
                    doc.stem,
                    doc.stem_lower,
                    doc.title,
                    doc.project,
                    doc.scope,
                    doc.doc_type,
                    doc.status,
                    doc.date_iso,
                    doc.updated_iso,
                    doc.sort_ts,
                    doc.parent_index,
                    doc.task_slug,
                    doc.supersedes,
                    json.dumps(list(doc.repos)),
                    json.dumps(list(doc.tags)),
                    int(doc.has_frontmatter),
                    doc.mtime_ns,
                    doc.size_bytes,
                    doc.sha256,
                    existing_file_id,
                ),
            )
            file_id = existing_file_id
        else:
            cur = self._conn.execute(
                """
                INSERT INTO files(
                    root_id, rel_path, abs_path, stem, stem_lower, title, project, scope,
                    doc_type, status, date_iso, updated_iso, sort_ts,
                    parent_index, task_slug, supersedes, repos_json, tags_json,
                    has_frontmatter, mtime_ns, size_bytes, sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc.root_id,
                    doc.rel_path,
                    doc.abs_path,
                    doc.stem,
                    doc.stem_lower,
                    doc.title,
                    doc.project,
                    doc.scope,
                    doc.doc_type,
                    doc.status,
                    doc.date_iso,
                    doc.updated_iso,
                    doc.sort_ts,
                    doc.parent_index,
                    doc.task_slug,
                    doc.supersedes,
                    json.dumps(list(doc.repos)),
                    json.dumps(list(doc.tags)),
                    int(doc.has_frontmatter),
                    doc.mtime_ns,
                    doc.size_bytes,
                    doc.sha256,
                ),
            )
            file_id = int(cur.lastrowid)

        chunk_blobs: list[bytes | None] = [None] * len(doc.chunks)
        to_embed_indices: list[int] = []
        to_embed_texts: list[str] = []
        reused = 0

        for idx, chunk in enumerate(doc.chunks):
            cached = cached_embeddings.get(chunk.content_hash)
            if cached is not None:
                chunk_blobs[idx] = cached
                reused += 1
            elif use_embeddings:
                to_embed_indices.append(idx)
                to_embed_texts.append(chunk.content)

        embedded_new = 0
        if use_embeddings and to_embed_texts:
            blobs = self.embedder.embed_texts(to_embed_texts)
            if len(blobs) == len(to_embed_indices):
                for idx, blob in zip(to_embed_indices, blobs):
                    chunk_blobs[idx] = blob
                embedded_new = len(blobs)

        tags_str = " ".join(doc.tags)
        repos_str = " ".join(doc.repos)

        for chunk, blob in zip(doc.chunks, chunk_blobs):
            cur = self._conn.execute(
                """
                INSERT INTO chunks(
                    file_id, chunk_index, heading, heading_path, section_slug,
                    line_start, line_end, content, content_hash, char_len, embedding
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    chunk.chunk_index,
                    chunk.heading,
                    chunk.heading_path,
                    chunk.section_slug,
                    chunk.line_start,
                    chunk.line_end,
                    chunk.content,
                    chunk.content_hash,
                    len(chunk.content),
                    blob,
                ),
            )
            chunk_id = int(cur.lastrowid)
            self._conn.execute(
                """
                INSERT INTO chunks_fts(chunk_id, title, heading_path, content, tags, repos)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (chunk_id, doc.title, chunk.heading_path, chunk.content, tags_str, repos_str),
            )

        for link in doc.links:
            self._conn.execute(
                """
                INSERT INTO links(source_file_id, target_raw, target_stem, target_heading, resolved_file_id)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (file_id, link.raw, link.target_stem, link.target_heading),
            )

        return embedded_new, reused

    def _resolve_wikilinks(self) -> None:
        stem_map: dict[str, list[tuple[int, str]]] = {}
        file_scopes: dict[int, str] = {}
        for row in self._conn.execute("SELECT id, stem_lower, scope FROM files").fetchall():
            fid = int(row["id"])
            scope = str(row["scope"])
            file_scopes[fid] = scope
            stem_map.setdefault(str(row["stem_lower"]), []).append((fid, scope))

        updates: list[tuple[int | None, int]] = []
        for row in self._conn.execute(
            "SELECT id, source_file_id, target_stem FROM links"
        ).fetchall():
            candidates = stem_map.get(str(row["target_stem"]))
            resolved_id: int | None = None
            if candidates:
                src_scope = file_scopes.get(int(row["source_file_id"]), "")
                same_scope = [fid for fid, sc in candidates if sc == src_scope]
                resolved_id = same_scope[0] if same_scope else candidates[0][0]
            updates.append((resolved_id, int(row["id"])))

        self._conn.executemany("UPDATE links SET resolved_file_id = ? WHERE id = ?", updates)
