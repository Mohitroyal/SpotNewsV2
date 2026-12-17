import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from django.db import connection

from ai_chat.config import get_rag_config
from ai_chat.models import ArticleChunk
from ai_chat.services.article_service import filter_accessible_article_ids
from ai_chat.services.embedding_service import embedding_service


_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def _keyword_overlap_score(query: str, title: str, chunk_text: str) -> float:
    q_terms = {t.lower() for t in _TOKEN_RE.findall(query or "") if len(t) > 1}
    if not q_terms:
        return 0.0
    doc_terms = {t.lower() for t in _TOKEN_RE.findall(f"{title} {chunk_text}")}
    matches = q_terms.intersection(doc_terms)
    return len(matches) / len(q_terms)


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(v):.8f}" for v in vector) + "]"


def _build_filter_sql(filters: Optional[Dict[str, Any]], alias: str = "ch") -> Tuple[str, List[Any]]:
    if not filters:
        return "", []

    clauses: List[str] = []
    params: List[Any] = []

    if filters.get("category"):
        clauses.append(f"LOWER(TRIM({alias}.category)) = LOWER(TRIM(%s))")
        params.append(str(filters["category"]))

    if filters.get("language") and str(filters["language"]).lower() != "all":
        clauses.append(f"LOWER(TRIM({alias}.language)) = LOWER(TRIM(%s))")
        params.append(str(filters["language"]))

    if filters.get("district"):
        clauses.append(f"LOWER({alias}.district) LIKE LOWER(%s)")
        params.append(f"%{str(filters['district']).strip()}%")

    if filters.get("state"):
        clauses.append(f"LOWER({alias}.state) LIKE LOWER(%s)")
        params.append(f"%{str(filters['state']).strip()}%")

    if filters.get("article_id"):
        clauses.append(f"{alias}.article_id::text = %s")
        params.append(str(filters["article_id"]).strip())

    if filters.get("date_from"):
        clauses.append(f"{alias}.published_at >= %s")
        params.append(str(filters["date_from"]))

    if filters.get("date_to"):
        clauses.append(f"{alias}.published_at <= %s")
        params.append(str(filters["date_to"]))

    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


def _retrieve_postgres(
    query: str,
    query_vector: Sequence[float],
    top_k: int,
    filters: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    vec_str = _vector_literal(query_vector)
    filter_sql, filter_params = _build_filter_sql(filters, alias="ch")
    candidate_limit = max(top_k * 4, 24)

    semantic_sql = f"""
        SELECT
            ch.id::text,
            ch.article_id::text,
            ch.chunk_index,
            ch.chunk_text,
            ch.title,
            ch.category,
            ch.language,
            ch.district,
            ch.state,
            ch.author,
            ch.image_url,
            ch.published_at,
            ch.article_url,
            GREATEST(0.0, 1.0 - (ch.embedding <=> %s::vector)) AS semantic_score,
            ts_rank_cd(
                to_tsvector('simple', COALESCE(ch.title, '') || ' ' || ch.chunk_text),
                plainto_tsquery('simple', %s)
            ) AS fts_score
        FROM ai_chat_article_chunk ch
        INNER JOIN public.clippings c ON c.id = ch.article_id
        WHERE c.status = 'approved'
          AND COALESCE(c.is_posted, false) = true
          {filter_sql}
        ORDER BY ch.embedding <=> %s::vector ASC
        LIMIT %s
    """
    semantic_params = [vec_str, query] + filter_params + [vec_str, candidate_limit]

    fts_sql = f"""
        SELECT
            ch.id::text,
            ch.article_id::text,
            ch.chunk_index,
            ch.chunk_text,
            ch.title,
            ch.category,
            ch.language,
            ch.district,
            ch.state,
            ch.author,
            ch.image_url,
            ch.published_at,
            ch.article_url,
            GREATEST(0.0, 1.0 - (ch.embedding <=> %s::vector)) AS semantic_score,
            ts_rank_cd(
                to_tsvector('simple', COALESCE(ch.title, '') || ' ' || ch.chunk_text),
                plainto_tsquery('simple', %s)
            ) AS fts_score
        FROM ai_chat_article_chunk ch
        INNER JOIN public.clippings c ON c.id = ch.article_id
        WHERE c.status = 'approved'
          AND COALESCE(c.is_posted, false) = true
          AND to_tsvector('simple', COALESCE(ch.title, '') || ' ' || ch.chunk_text)
              @@ plainto_tsquery('simple', %s)
          {filter_sql}
        ORDER BY fts_score DESC, ch.published_at DESC NULLS LAST
        LIMIT %s
    """
    fts_params = [vec_str, query, query] + filter_params + [max(top_k * 2, 10)]

    merged: Dict[str, Dict[str, Any]] = {}
    with connection.cursor() as cursor:
        cursor.execute(semantic_sql, semantic_params)
        for r in cursor.fetchall():
            _merge_pg_row(merged, r)

        if len((query or "").strip()) >= 2:
            cursor.execute(fts_sql, fts_params)
            for r in cursor.fetchall():
                _merge_pg_row(merged, r)

    ranked = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
    return ranked


def _merge_pg_row(merged: Dict[str, Dict[str, Any]], r: Sequence[Any]) -> None:
    chunk_id = str(r[0])
    sem_score = float(r[13] or 0.0)
    fts_raw = float(r[14] or 0.0)
    fts_norm = min(1.0, fts_raw * 2.0) if fts_raw > 0 else 0.0
    # Semantic similarity remains primary; exact lexical matches receive a bounded hybrid boost.
    hybrid_score = sem_score + (0.08 * fts_norm if fts_raw > 0 else 0.0)

    if chunk_id in merged and merged[chunk_id]["score"] >= hybrid_score:
        return

    merged[chunk_id] = {
        "chunk_id": chunk_id,
        "article_id": str(r[1]),
        "chunk_index": int(r[2]),
        "chunk_text": r[3] or "",
        "title": r[4] or "",
        "category": r[5] or "",
        "language": r[6] or "en",
        "district": r[7] or "",
        "state": r[8] or "",
        "author": r[9] or "",
        "image_url": r[10] or "",
        "published_at": r[11],
        "article_url": r[12] or "",
        "semantic_score": round(sem_score, 4),
        "fts_score": round(fts_raw, 4),
        "score": round(hybrid_score, 4),
    }


def _retrieve_orm_fallback(
    query: str,
    query_vector: Sequence[float],
    filters: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Deterministic Python vector + keyword retrieval for SQLite unit tests."""
    qs = ArticleChunk.objects.all()
    if filters:
        if filters.get("category"):
            qs = qs.filter(category__iexact=str(filters["category"]).strip())
        if filters.get("language") and str(filters["language"]).lower() != "all":
            qs = qs.filter(language__iexact=str(filters["language"]).strip())
        if filters.get("district"):
            qs = qs.filter(district__icontains=str(filters["district"]).strip())
        if filters.get("state"):
            qs = qs.filter(state__icontains=str(filters["state"]).strip())
        if filters.get("article_id"):
            qs = qs.filter(article_id=str(filters["article_id"]).strip())
        if filters.get("date_from"):
            qs = qs.filter(published_at__gte=filters["date_from"])
        if filters.get("date_to"):
            qs = qs.filter(published_at__lte=filters["date_to"])

    candidates = list(qs)
    if not candidates:
        return []

    accessible = filter_accessible_article_ids([str(c.article_id) for c in candidates])
    results: List[Dict[str, Any]] = []
    for ch in candidates:
        if str(ch.article_id) not in accessible:
            continue
        sem_score = max(0.0, _cosine_similarity(query_vector, ch.embedding))
        kw_score = _keyword_overlap_score(query, ch.title, ch.chunk_text)
        hybrid_score = sem_score + 0.08 * kw_score
        results.append(
            {
                "chunk_id": str(ch.id),
                "article_id": str(ch.article_id),
                "chunk_index": ch.chunk_index,
                "chunk_text": ch.chunk_text,
                "title": ch.title,
                "category": ch.category,
                "language": ch.language,
                "district": ch.district,
                "state": ch.state,
                "author": ch.author,
                "image_url": ch.image_url,
                "published_at": ch.published_at,
                "article_url": ch.article_url,
                "semantic_score": round(sem_score, 4),
                "fts_score": round(kw_score, 4),
                "score": round(hybrid_score, 4),
            }
        )

    results.sort(key=lambda x: x["score"], reverse=True)
    return results


def retrieve_relevant_chunks(
    query: str,
    top_k: Optional[int] = None,
    filters: Optional[Dict[str, Any]] = None,
    relevance_threshold: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Retrieve top-k relevant published article chunks using pgvector semantic search + FTS hybrid ranking.
    Applies `relevance_threshold` and restricts strictly to published clippings.
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return []

    cfg = get_rag_config()
    k = max(1, int(top_k or cfg.top_k))
    threshold = cfg.relevance_threshold if relevance_threshold is None else float(relevance_threshold)

    query_vector = embedding_service.embed_query(clean_query)
    if connection.vendor == "postgresql":
        candidates = _retrieve_postgres(clean_query, query_vector, top_k=k, filters=filters)
    else:
        candidates = _retrieve_orm_fallback(clean_query, query_vector, filters=filters)

    filtered = [item for item in candidates if item["semantic_score"] >= threshold or item["fts_score"] > 0.05]
    return filtered[:k]


def extract_unique_sources(chunks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate chunk records into article-level citation cards preserving ranking order."""
    seen = set()
    sources: List[Dict[str, Any]] = []
    for ch in chunks:
        aid = str(ch.get("article_id") or "")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        pub = ch.get("published_at")
        pub_str = pub.strftime("%Y-%m-%d") if hasattr(pub, "strftime") else (str(pub)[:10] if pub else "")
        sources.append(
            {
                "article_id": aid,
                "title": ch.get("title") or "Untitled Article",
                "url": ch.get("article_url") or "",
                "published_at": pub_str,
                "category": ch.get("category") or "",
                "language": ch.get("language") or "en",
                "district": ch.get("district") or "",
                "state": ch.get("state") or "",
                "author": ch.get("author") or "",
                "image_url": ch.get("image_url") or "",
                "relevance_score": ch.get("score", 0.0),
            }
        )
    return sources
