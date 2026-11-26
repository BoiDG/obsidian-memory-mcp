"""Offline local ONNX text embeddings via fastembed with graceful BM25 fallback."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Iterable

import numpy as np

logger = logging.getLogger(__name__)


class LocalEmbedder:
    """Lazy wrapper around fastembed.TextEmbedding producing L2-normalized float32 vectors."""

    def __init__(
        self,
        model_name: str = "BAAI/bge-small-en-v1.5",
        enabled: bool = True,
        cache_dir: Path | None = None,
    ) -> None:
        self.model_name = model_name
        self.enabled = enabled
        self.cache_dir = cache_dir
        self._model = None
        self._failed_reason: str | None = None

    @property
    def available(self) -> bool:
        if not self.enabled or self._failed_reason is not None:
            return False
        return self._ensure_loaded()

    @property
    def failure_reason(self) -> str | None:
        return self._failed_reason

    def _ensure_loaded(self) -> bool:
        if self._model is not None:
            return True
        if not self.enabled or self._failed_reason is not None:
            return False
        try:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from fastembed import TextEmbedding

            logger.info("Loading local ONNX embedding model %s", self.model_name)
            kwargs: dict[str, str] = {}
            if self.cache_dir is not None:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                kwargs["cache_dir"] = str(self.cache_dir)
            self._model = TextEmbedding(model_name=self.model_name, **kwargs)
            return True
        except Exception as exc:  # noqa: BLE001
            self._failed_reason = f"{type(exc).__name__}: {exc}"
            print(
                f"[obsidian-memory] Embedding model unavailable ({self._failed_reason}); "
                "falling back to FTS5 BM25.",
                file=sys.stderr,
            )
            return False

    def embed_texts(self, texts: Iterable[str]) -> list[bytes]:
        items = list(texts)
        if not items or not self._ensure_loaded():
            return []
        try:
            blobs: list[bytes] = []
            for vec in self._model.embed(items):
                arr = np.asarray(vec, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                if norm > 0.0:
                    arr = arr / norm
                blobs.append(arr.tobytes())
            return blobs
        except Exception as exc:  # noqa: BLE001
            self._failed_reason = f"{type(exc).__name__}: {exc}"
            print(
                f"[obsidian-memory] Embedding batch failed ({self._failed_reason}); "
                "continuing with BM25.",
                file=sys.stderr,
            )
            return []

    def embed_query(self, query: str) -> np.ndarray | None:
        if not query.strip() or not self._ensure_loaded():
            return None
        try:
            prefixed = (
                f"Represent this sentence for searching relevant passages: {query}"
                if "bge-" in self.model_name.lower()
                else query
            )
            vec = next(iter(self._model.embed([prefixed])))
            arr = np.asarray(vec, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm > 0.0:
                arr = arr / norm
            return arr
        except Exception as exc:  # noqa: BLE001
            self._failed_reason = f"{type(exc).__name__}: {exc}"
            return None
