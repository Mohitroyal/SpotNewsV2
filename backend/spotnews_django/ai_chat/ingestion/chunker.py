import re
from typing import List, Optional

from langchain_text_splitters import RecursiveCharacterTextSplitter

from ai_chat.config import get_rag_config
from ai_chat.services.article_service import PublishedArticle


_WORD_RE = re.compile(r"\S+")


def approx_token_length(text: str) -> int:
    """
    Estimate token count robustly across English, Telugu, and Hindi scripts.
    Indic scripts tokenize more densely per whitespace-separated word (~2 chars/token heuristic),
    while English averages ~1.3 tokens/word; max(words, chars/3) keeps chunks safely bounded.
    """
    if not text:
        return 0
    words = len(_WORD_RE.findall(text))
    char_est = max(1, len(text) // 3)
    return max(words, char_est)


def build_article_header(article: PublishedArticle) -> str:
    """Construct compact metadata header prepended to article chunks for context retention."""
    parts = [f"Headline: {article.headline}"]
    if article.category:
        parts.append(f"Category: {article.category}")
    location = ", ".join(p for p in [article.district, article.state] if p)
    if location:
        parts.append(f"Location: {location}")
    if article.published_at:
        parts.append(f"Published: {article.published_at.strftime('%Y-%m-%d')}")
    return " | ".join(parts)


def chunk_article(
    article: PublishedArticle,
    chunk_size: Optional[int] = None,
    chunk_overlap: Optional[int] = None,
) -> List[str]:
    """Split a published article into overlapping LangChain text chunks preserving article metadata."""
    cfg = get_rag_config()
    size = chunk_size if chunk_size is not None else cfg.chunk_size
    overlap = chunk_overlap if chunk_overlap is not None else cfg.chunk_overlap
    if overlap >= size:
        overlap = max(0, size // 5)

    sections = [s for s in [article.summary, article.body] if s and s != article.headline]
    full_body = "\n\n".join(sections).strip()
    if not full_body:
        full_body = article.headline or ""

    if not full_body.strip():
        return []

    header = build_article_header(article)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=size,
        chunk_overlap=overlap,
        length_function=approx_token_length,
        separators=["\n\n", "\n", "। ", ". ", "? ", "! ", ", ", " ", ""],
    )

    body_chunks = splitter.split_text(full_body)
    if not body_chunks:
        body_chunks = [full_body]

    return [f"{header}\n\n{chunk.strip()}" for chunk in body_chunks if chunk.strip()]
