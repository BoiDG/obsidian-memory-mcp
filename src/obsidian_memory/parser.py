"""Markdown, YAML frontmatter, wikilink, and heading-aware chunk parser."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from obsidian_memory.config import RootConfig

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,3})[ \t]+(.+?)[ \t]*#*$")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\r\n]+)\]\]")
_FILENAME_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:-(\d{2})(\d{2}))?")
_ISO_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    return _SLUG_CLEAN_RE.sub("-", text.strip().lower()).strip("-")


def normalize_wikilink_stem(raw: str) -> str:
    cleaned = raw.strip().strip('"').strip("'")
    if cleaned.startswith("[[") and cleaned.endswith("]]"):
        cleaned = cleaned[2:-2]
    cleaned = cleaned.split("|", 1)[0].split("#", 1)[0].strip()
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    return cleaned.strip().lower()


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def _coerce_date(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dt.datetime, dt.date)):
        return value.strftime("%Y-%m-%d")
    match = _ISO_DATE_RE.search(str(value))
    return match.group(1) if match else ""


@dataclass(frozen=True)
class ParsedLink:
    raw: str
    target_stem: str
    target_heading: str


@dataclass(frozen=True)
class ParsedChunk:
    chunk_index: int
    heading: str
    heading_path: str
    section_slug: str
    line_start: int
    line_end: int
    content: str
    content_hash: str


@dataclass(frozen=True)
class ParsedDocument:
    root_id: str
    rel_path: str
    abs_path: str
    stem: str
    stem_lower: str
    title: str
    project: str
    scope: str
    doc_type: str
    status: str
    date_iso: str
    updated_iso: str
    sort_ts: str
    parent_index: str
    task_slug: str
    supersedes: str
    repos: tuple[str, ...]
    tags: tuple[str, ...]
    has_frontmatter: bool
    mtime_ns: int
    size_bytes: int
    sha256: str
    chunks: tuple[ParsedChunk, ...] = field(default_factory=tuple)
    links: tuple[ParsedLink, ...] = field(default_factory=tuple)


def _infer_scope(root: RootConfig, rel_path: Path, fm: dict[str, Any]) -> str:
    explicit = str(fm.get("scope", "") or "").strip()
    if explicit:
        return "/".join(slugify(part) for part in explicit.split("/") if slugify(part)) or slugify(explicit)

    prefix = root.scope_prefix.strip().strip("/")
    parts = rel_path.parts
    if len(parts) > 1:
        folder_slug = slugify(parts[0])
        return f"{prefix}/{folder_slug}" if prefix else folder_slug
    return prefix or slugify(root.id)


def _infer_doc_type(root: RootConfig, stem: str, fm: dict[str, Any], body_preview: str = "") -> str:
    stem_l = stem.lower()
    raw_type = str(fm.get("type", "") or "").strip().lower()

    if stem_l.endswith("-task") or stem_l.endswith(" task") or raw_type in {"task", "contract"}:
        return "task"
    if raw_type in {"kb", "knowledge-base", "knowledge_base", "living-doc"}:
        return "kb"
    if raw_type in {"handoff", "session"}:
        return "handoff"
    if raw_type in {"index", "moc", "hub"}:
        return "index"
    if raw_type in {"wiki", "concept", "entity", "comparison", "query"}:
        return "wiki"

    preview_l = body_preview[:1500].lower()
    if (
        "knowledge base" in stem_l
        or "combined" in stem_l
        or stem_l.startswith("00 ")
        or "supersedes for navigation" in preview_l
        or "living doc" in preview_l
    ):
        return "kb"
    if "handoff" in stem_l or stem_l.startswith("session-"):
        return "handoff"
    if stem_l in {"index", "home", "readme", "00 start here"}:
        return "index"
    if root.default_doc_type:
        return root.default_doc_type.strip().lower()
    return "note"


def _extract_timestamps(stem: str, fm: dict[str, Any], mtime_ns: int) -> tuple[str, str, str]:
    mtime_dt = dt.datetime.fromtimestamp(mtime_ns / 1_000_000_000)
    mtime_date = mtime_dt.strftime("%Y-%m-%d")

    fm_date = _coerce_date(fm.get("date")) or _coerce_date(fm.get("created"))
    fm_updated = _coerce_date(fm.get("updated"))

    fn_match = _FILENAME_TS_RE.search(stem)
    fn_date = fn_match.group(1) if fn_match else ""
    fn_hh = fn_match.group(2) if fn_match and fn_match.group(2) else ""
    fn_mm = fn_match.group(3) if fn_match and fn_match.group(3) else ""

    date_iso = fm_date or fn_date or mtime_date
    updated_iso = fm_updated or date_iso or mtime_date

    if fn_date and fn_hh and fn_mm:
        sort_ts = f"{fn_date}T{fn_hh}:{fn_mm}:00"
    elif date_iso:
        time_part = mtime_dt.strftime("%H:%M:%S") if date_iso == mtime_date else "00:00:00"
        sort_ts = f"{date_iso}T{time_part}"
    else:
        sort_ts = mtime_dt.strftime("%Y-%m-%dT%H:%M:%S")

    return date_iso, updated_iso, sort_ts


def _extract_wikilinks(body: str) -> tuple[ParsedLink, ...]:
    links: list[ParsedLink] = []
    seen: set[tuple[str, str]] = set()
    in_fence = False

    for line in body.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in _WIKILINK_RE.finditer(line):
            raw = match.group(1).strip()
            target_part = raw.split("|", 1)[0].strip()
            if "#" in target_part:
                note_part, heading_part = target_part.split("#", 1)
            else:
                note_part, heading_part = target_part, ""
            stem = normalize_wikilink_stem(note_part)
            if not stem:
                continue
            key = (stem, heading_part.strip())
            if key in seen:
                continue
            seen.add(key)
            links.append(
                ParsedLink(
                    raw=raw,
                    target_stem=stem,
                    target_heading=heading_part.strip(),
                )
            )
    return tuple(links)


def _split_large_section(text: str, max_chars: int, base_line: int) -> list[tuple[str, int, int]]:
    """Split oversized sections along paragraph or Markdown table row boundaries."""
    if len(text) <= max_chars:
        line_count = max(1, text.count("\n") + 1)
        return [(text, base_line, base_line + line_count - 1)]

    lines = text.splitlines()
    pieces: list[tuple[str, int, int]] = []
    buf: list[str] = []
    buf_len = 0
    piece_start = base_line
    active_table_header: list[str] = []

    def _flush(end_line: int) -> None:
        nonlocal buf, buf_len
        if buf:
            joined = "\n".join(buf).strip()
            if joined:
                pieces.append((joined, piece_start, end_line))
        buf = []
        buf_len = 0

    for idx, line in enumerate(lines):
        curr_line_no = base_line + idx
        if (
            line.lstrip().startswith("|")
            and idx + 1 < len(lines)
            and re.match(r"^\s*\|[\s:\-|]+\|\s*$", lines[idx + 1])
        ):
            active_table_header = [line, lines[idx + 1]]
        elif not line.lstrip().startswith("|") and line.strip() != "":
            active_table_header = []

        projected = buf_len + len(line) + 1
        if buf and projected > max_chars:
            _flush(curr_line_no - 1)
            piece_start = curr_line_no
            if active_table_header and line.lstrip().startswith("|") and line not in active_table_header:
                buf.extend(active_table_header)
                buf_len = sum(len(x) + 1 for x in buf)

        if len(line) > max_chars and not buf:
            for offset in range(0, len(line), max_chars):
                pieces.append((line[offset : offset + max_chars], curr_line_no, curr_line_no))
            piece_start = curr_line_no + 1
            continue

        buf.append(line)
        buf_len += len(line) + 1

    _flush(base_line + len(lines) - 1)
    return pieces or [(text[:max_chars], base_line, base_line)]


def _chunk_markdown(
    body: str,
    body_start_line: int,
    title: str,
    scope: str,
    doc_type: str,
    date_iso: str,
    max_chunk_chars: int,
) -> tuple[ParsedChunk, ...]:
    lines = body.splitlines()
    sections: list[tuple[str, str, int, list[str]]] = []

    current_h1 = title
    current_h2 = ""
    current_heading = "Overview / Preamble"
    current_path = "Overview / Preamble"
    current_start = body_start_line
    current_lines: list[str] = []
    in_fence = False

    def _emit_section() -> None:
        text = "\n".join(current_lines).strip()
        if text:
            sections.append((current_heading, current_path, current_start, list(current_lines)))

    for i, line in enumerate(lines):
        line_no = body_start_line + i
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            current_lines.append(line)
            continue

        if not in_fence:
            h_match = _HEADING_RE.match(line)
            if h_match:
                level = len(h_match.group(1))
                heading_text = h_match.group(2).strip()
                if level == 1:
                    current_h1 = heading_text
                    if current_lines and any(l.strip() for l in current_lines):
                        _emit_section()
                        current_lines = []
                        current_start = line_no
                    current_heading = "Overview / Preamble"
                    current_path = heading_text
                    current_lines.append(line)
                    continue
                if level == 2:
                    _emit_section()
                    current_h2 = heading_text
                    current_heading = heading_text
                    current_path = heading_text
                    current_start = line_no
                    current_lines = [line]
                    continue
                if level == 3:
                    _emit_section()
                    current_heading = heading_text
                    current_path = f"{current_h2} > {heading_text}" if current_h2 else heading_text
                    current_start = line_no
                    current_lines = [line]
                    continue

        current_lines.append(line)

    _emit_section()

    if not sections and body.strip():
        sections.append(("Overview / Preamble", current_h1 or "Overview / Preamble", body_start_line, lines))

    chunks: list[ParsedChunk] = []
    breadcrumb_prefix = f"[{title} | scope:{scope} | type:{doc_type} | date:{date_iso}"

    for heading, heading_path, start_line, sec_lines in sections:
        sec_text = "\n".join(sec_lines).strip()
        if not sec_text:
            continue
        header_line = f"{breadcrumb_prefix} | {heading_path}]"
        budget_for_body = max(400, max_chunk_chars - len(header_line) - 2)
        sub_pieces = _split_large_section(sec_text, budget_for_body, start_line)
        total_parts = len(sub_pieces)

        for part_idx, (piece_text, p_start, p_end) in enumerate(sub_pieces, start=1):
            part_label = f" (part {part_idx}/{total_parts})" if total_parts > 1 else ""
            full_path = f"{heading_path}{part_label}"
            full_content = f"{breadcrumb_prefix} | {full_path}]\n{piece_text}"
            content_hash = hashlib.sha256(full_content.encode("utf-8")).hexdigest()
            chunks.append(
                ParsedChunk(
                    chunk_index=len(chunks),
                    heading=heading,
                    heading_path=full_path,
                    section_slug=slugify(heading),
                    line_start=p_start,
                    line_end=p_end,
                    content=full_content,
                    content_hash=content_hash,
                )
            )

    return tuple(chunks)


def parse_markdown_file(
    root: RootConfig,
    file_path: Path,
    max_chunk_chars: int = 2600,
) -> ParsedDocument:
    stat = file_path.stat()
    raw_bytes = file_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    raw_text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")

    rel_path = file_path.resolve().relative_to(root.path.resolve())
    stem = file_path.stem

    fm: dict[str, Any] = {}
    has_frontmatter = False
    body = raw_text
    body_start_line = 1

    fm_match = _FRONTMATTER_RE.match(raw_text)
    if fm_match:
        fm_text = fm_match.group(1)
        try:
            loaded = yaml.safe_load(fm_text)
            if isinstance(loaded, dict):
                fm = loaded
                has_frontmatter = True
                body = raw_text[fm_match.end() :]
                body_start_line = raw_text[: fm_match.end()].count("\n") + 1
        except yaml.YAMLError:
            has_frontmatter = False

    title = str(fm.get("title", "") or "").strip()
    if not title:
        for line in body.splitlines()[:25]:
            if line.startswith("# "):
                title = line[2:].strip()
                break
    if not title:
        title = stem

    project = slugify(str(fm.get("project", "") or root.default_project))
    scope = _infer_scope(root, rel_path, fm)
    doc_type = _infer_doc_type(root, stem, fm, body_preview=body)
    status = str(fm.get("status", "") or ("frozen" if doc_type == "handoff" else "active")).strip().lower()
    date_iso, updated_iso, sort_ts = _extract_timestamps(stem, fm, stat.st_mtime_ns)

    parent_index = normalize_wikilink_stem(str(fm.get("parent_index", "") or ""))
    task_slug = normalize_wikilink_stem(str(fm.get("task", "") or ""))
    supersedes = normalize_wikilink_stem(str(fm.get("supersedes", "") or ""))
    repos = tuple(_coerce_str_list(fm.get("repos")))
    tags = tuple(t.lower() for t in _coerce_str_list(fm.get("tags")))

    links = _extract_wikilinks(body)

    if not task_slug and doc_type == "handoff":
        for link in links[:5]:
            if link.target_stem.endswith("-task") or link.target_stem.endswith(" task"):
                task_slug = link.target_stem
                break

    chunks = _chunk_markdown(
        body=body,
        body_start_line=body_start_line,
        title=title,
        scope=scope,
        doc_type=doc_type,
        date_iso=date_iso,
        max_chunk_chars=max_chunk_chars,
    )

    return ParsedDocument(
        root_id=root.id,
        rel_path=rel_path.as_posix(),
        abs_path=str(file_path.resolve()),
        stem=stem,
        stem_lower=stem.lower(),
        title=title,
        project=project,
        scope=scope,
        doc_type=doc_type,
        status=status,
        date_iso=date_iso,
        updated_iso=updated_iso,
        sort_ts=sort_ts,
        parent_index=parent_index,
        task_slug=task_slug,
        supersedes=supersedes,
        repos=repos,
        tags=tags,
        has_frontmatter=has_frontmatter,
        mtime_ns=stat.st_mtime_ns,
        size_bytes=stat.st_size,
        sha256=sha256,
        chunks=chunks,
        links=links,
    )
