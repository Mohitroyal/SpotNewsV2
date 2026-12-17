import logging
import os
import threading
from typing import Iterable, List, Optional

from ai_chat.config import get_rag_config

logger = logging.getLogger(__name__)


class EmbeddingService:
    """Lazy, thread-safe embedding wrapper around `intfloat/multilingual-e5-small`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._model_name: Optional[str] = None

    def _get_model(self):
        cfg = get_rag_config()
        if self._model is not None and self._model_name == cfg.embedding_model:
            return self._model

        with self._lock:
            if self._model is not None and self._model_name == cfg.embedding_model:
                return self._model

            try:
                import torch
                threads = int(os.getenv("RAG_TORCH_THREADS", "2"))
                torch.set_num_threads(max(1, threads))
            except Exception:
                pass

            from sentence_transformers import SentenceTransformer

            logger.info("Loading embedding model: %s", cfg.embedding_model)
            self._model = SentenceTransformer(cfg.embedding_model, device="cpu")
            self._model_name = cfg.embedding_model
            return self._model

    def _format_texts(self, texts: Iterable[str], prefix: str) -> List[str]:
        cfg = get_rag_config()
        use_e5_prefix = "e5" in cfg.embedding_model.lower()
        formatted: List[str] = []
        for raw in texts:
            clean = (raw or "").strip()
            if use_e5_prefix and clean and not clean.startswith(("passage:", "query:")):
                formatted.append(f"{prefix}{clean}")
            else:
                formatted.append(clean or f"{prefix}empty")
        return formatted

    def embed_passages(self, texts: List[str]) -> List[List[float]]:
        """Generate normalized document/passage embeddings for storage in pgvector."""
        if not texts:
            return []
        cfg = get_rag_config()
        model = self._get_model()
        prepared = self._format_texts(texts, prefix="passage: ")
        vectors = model.encode(
            prepared,
            batch_size=cfg.embed_batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return [vec.tolist() for vec in vectors]

    def embed_query(self, query: str) -> List[float]:
        """Generate a normalized query embedding for pgvector similarity search."""
        model = self._get_model()
        prepared = self._format_texts([query], prefix="query: ")
        vector = model.encode(
            prepared,
            batch_size=1,
            normalize_embeddings=True,
            show_progress_bar=False,
        )[0]
        return vector.tolist()


embedding_service = EmbeddingService()
