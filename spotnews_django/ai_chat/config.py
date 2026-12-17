import os
from dataclasses import dataclass


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default)).strip()))
    except Exception:
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)).strip())
    except Exception:
        return default


@dataclass(frozen=True)
class RagConfig:
    """Centralized configuration for the RTI Express RAG chatbot."""

    groq_api_key: str
    groq_model: str
    groq_temperature: float
    groq_timeout: float
    embedding_model: str
    embedding_dimension: int
    chunk_size: int
    chunk_overlap: int
    top_k: int
    relevance_threshold: float
    max_history_messages: int
    max_input_chars: int
    max_context_chars: int
    rate_limit_per_minute: int
    embed_batch_size: int
    public_article_base_url: str
    default_response_language: str


def get_rag_config() -> RagConfig:
    """Load current RAG configuration from environment variables with safe defaults."""
    return RagConfig(
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b",
        groq_temperature=_float_env("GROQ_TEMPERATURE", 0.1),
        groq_timeout=_float_env("GROQ_TIMEOUT", 30.0),
        embedding_model=os.getenv("EMBEDDING_MODEL", "intfloat/multilingual-e5-small").strip()
        or "intfloat/multilingual-e5-small",
        embedding_dimension=384,
        chunk_size=_int_env("RAG_CHUNK_SIZE", 800, minimum=100),
        chunk_overlap=_int_env("RAG_CHUNK_OVERLAP", 120, minimum=0),
        top_k=_int_env("RAG_TOP_K", 5, minimum=1),
        relevance_threshold=_float_env("RAG_RELEVANCE_THRESHOLD", 0.79),
        max_history_messages=_int_env("RAG_MAX_HISTORY_MESSAGES", 8, minimum=0),
        max_input_chars=_int_env("RAG_MAX_INPUT_CHARS", 1500, minimum=50),
        max_context_chars=_int_env("RAG_MAX_CONTEXT_CHARS", 12000, minimum=1000),
        rate_limit_per_minute=_int_env("RAG_RATE_LIMIT_PER_MINUTE", 20, minimum=1),
        embed_batch_size=_int_env("RAG_EMBED_BATCH_SIZE", 32, minimum=1),
        public_article_base_url=(
            os.getenv("PUBLIC_ARTICLE_BASE_URL", "").strip()
            or os.getenv("FRONTEND_PUBLIC_URL", "").strip()
            or "https://spotnewsv2-ew09.onrender.com"
        ).rstrip("/"),
        default_response_language=(
            os.getenv("RAG_DEFAULT_LANGUAGE", "te").strip().lower() or "te"
        ),
    )
