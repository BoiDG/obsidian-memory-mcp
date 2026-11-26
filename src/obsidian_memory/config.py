"""Cross-platform configuration loading and strict vault allowlist/privacy guard."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG_PATH = PACKAGE_ROOT / "config.toml"
EXAMPLE_CONFIG_PATH = PACKAGE_ROOT / "config.example.toml"

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def default_data_dir() -> Path:
    """Return an OS-appropriate local data directory outside cloud-synced vaults."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "obsidian-memory-mcp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "obsidian-memory-mcp"
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "obsidian-memory-mcp"


def default_user_config_path() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "obsidian-memory-mcp" / "config.toml"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "obsidian-memory-mcp" / "config.toml"


def _expand_env(raw: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        val = os.environ.get(name)
        if val:
            return val
        if name.upper() == "LOCALAPPDATA":
            return str(Path.home() / "AppData" / "Local")
        return match.group(0)

    return os.path.expanduser(os.path.expandvars(_ENV_VAR_RE.sub(_replace, raw)))


def _resolve_root_path(raw: str, config_dir: Path) -> Path:
    expanded = Path(_expand_env(raw))
    if not expanded.is_absolute():
        return (config_dir / expanded).resolve()
    return expanded


@dataclass(frozen=True)
class RootConfig:
    id: str
    path: Path
    default_project: str = "general"
    scope_prefix: str = ""
    default_doc_type: str = ""


@dataclass(frozen=True)
class AppConfig:
    db_path: Path
    model_cache_dir: Path | None = None
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    enable_embeddings: bool = True
    max_chunk_chars: int = 2600
    min_chunk_chars: int = 80
    default_limit: int = 8
    default_max_chars: int = 6000
    brief_max_chars: int = 8000
    rrf_k: int = 60
    bm25_weight: float = 1.0
    vector_weight: float = 1.0
    recency_half_life_days: float = 45.0
    roots: tuple[RootConfig, ...] = ()
    deny_segments: frozenset[str] = field(
        default_factory=lambda: frozenset(
            {"private", ".git", ".obsidian", ".trash", "node_modules", ".venv", "__pycache__"}
        )
    )

    def match_root(self, candidate: Path) -> RootConfig | None:
        """Return the allowlisted RootConfig containing candidate, or None if denied."""
        try:
            resolved = candidate.resolve()
        except OSError:
            return None

        if resolved.suffix.lower() != ".md":
            return None

        for part in resolved.parts:
            if part.lower() in self.deny_segments:
                return None

        for root in self.roots:
            try:
                root_resolved = root.path.resolve()
            except OSError:
                continue
            try:
                resolved.relative_to(root_resolved)
                return root
            except ValueError:
                continue
        return None

    def is_allowed_path(self, candidate: Path) -> bool:
        return self.match_root(candidate) is not None

    def iter_markdown_files(self, root_filter: str | None = None) -> list[tuple[RootConfig, Path]]:
        """Walk allowlisted roots, pruning denied directories before descending."""
        results: list[tuple[RootConfig, Path]] = []
        seen: set[Path] = set()

        for root in self.roots:
            if root_filter and root.id != root_filter:
                continue
            if not root.path.exists():
                continue
            root_resolved = root.path.resolve()

            for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
                dirnames[:] = [
                    d for d in sorted(dirnames) if d.lower() not in self.deny_segments
                ]
                current_dir = Path(dirpath)
                for fname in sorted(filenames):
                    if not fname.lower().endswith(".md"):
                        continue
                    fpath = (current_dir / fname).resolve()
                    if fpath in seen:
                        continue
                    if self.match_root(fpath) is None:
                        continue
                    seen.add(fpath)
                    results.append((root, fpath))

        return results


def resolve_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve config.toml priority: explicit arg -> env var -> repo config.toml -> user config -> example."""
    if config_path:
        return Path(config_path)
    env_override = os.environ.get("OBSIDIAN_MEMORY_CONFIG")
    if env_override:
        return Path(_expand_env(env_override))
    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH
    user_cfg = default_user_config_path()
    if user_cfg.exists():
        return user_cfg
    return EXAMPLE_CONFIG_PATH


def load_config(config_path: str | Path | None = None) -> AppConfig:
    path = resolve_config_path(config_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found at {path}. Run `obsidian-memory init --vault <path>` first."
        )

    with path.open("rb") as fh:
        data = tomllib.load(fh)

    config_dir = path.resolve().parent
    raw_db = str(data.get("db_path", "") or "").strip()
    db_path = Path(_expand_env(raw_db)) if raw_db else default_data_dir() / "index.db"

    raw_cache = str(data.get("model_cache_dir", "") or "").strip()
    model_cache_dir = Path(_expand_env(raw_cache)) if raw_cache else db_path.parent / "models"

    chunking = data.get("chunking", {})
    retrieval = data.get("retrieval", {})
    security = data.get("security", {})

    roots = tuple(
        RootConfig(
            id=str(r["id"]),
            path=_resolve_root_path(str(r["path"]), config_dir),
            default_project=str(r.get("default_project", "general")),
            scope_prefix=str(r.get("scope_prefix", "") or ""),
            default_doc_type=str(r.get("default_doc_type", "") or ""),
        )
        for r in data.get("roots", [])
    )

    deny_raw = security.get(
        "deny_segments",
        ["Private", ".git", ".obsidian", ".trash", "node_modules", ".venv", "__pycache__"],
    )
    mandatory_denies = {"private", ".git", ".obsidian", ".trash"}
    deny_segments = frozenset({str(seg).lower() for seg in deny_raw} | mandatory_denies)

    return AppConfig(
        db_path=db_path,
        model_cache_dir=model_cache_dir,
        embedding_model=str(data.get("embedding_model", "BAAI/bge-small-en-v1.5")),
        enable_embeddings=bool(data.get("enable_embeddings", True)),
        max_chunk_chars=int(chunking.get("max_chunk_chars", 2600)),
        min_chunk_chars=int(chunking.get("min_chunk_chars", 80)),
        default_limit=int(retrieval.get("default_limit", 8)),
        default_max_chars=int(retrieval.get("default_max_chars", 6000)),
        brief_max_chars=int(retrieval.get("brief_max_chars", 8000)),
        rrf_k=int(retrieval.get("rrf_k", 60)),
        bm25_weight=float(retrieval.get("bm25_weight", 1.0)),
        vector_weight=float(retrieval.get("vector_weight", 1.0)),
        recency_half_life_days=float(retrieval.get("recency_half_life_days", 45.0)),
        roots=roots,
        deny_segments=deny_segments,
    )
