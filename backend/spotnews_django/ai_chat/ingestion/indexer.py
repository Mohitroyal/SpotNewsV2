import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional

from django.db import close_old_connections, transaction
from django.utils import timezone

from ai_chat.config import get_rag_config
from ai_chat.ingestion.chunker import chunk_article
from ai_chat.models import ArticleChunk, ArticleIndexStatus
from ai_chat.services.article_service import (
    PublishedArticle,
    count_published_articles,
    fetch_published_articles,
    filter_accessible_article_ids,
)
from ai_chat.services.embedding_service import embedding_service

logger = logging.getLogger(__name__)

_SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rag-sync")


def remove_article_index(article_id: str) -> int:
    """Remove vector chunks and mark index status removed/pending when an article is unpublished or deleted."""
    aid = uuid.UUID(str(article_id))
    with transaction.atomic():
        deleted_count, _ = ArticleChunk.objects.filter(article_id=aid).delete()
        ArticleIndexStatus.objects.filter(article_id=aid).delete()
    return int(deleted_count)


def index_article(article: PublishedArticle, force: bool = False) -> str:
    """
    Index or update a single published article inside `ArticleChunk` and `ArticleIndexStatus`.
    Returns one of: 'indexed', 'skipped', 'failed'.
    """
    aid = uuid.UUID(article.article_id)
    existing = ArticleIndexStatus.objects.filter(article_id=aid).first()

    if (
        not force
        and existing is not None
        and existing.status == ArticleIndexStatus.STATUS_INDEXED
        and existing.content_hash == article.content_hash
        and ArticleChunk.objects.filter(article_id=aid).exists()
    ):
        return "skipped"

    chunks = chunk_article(article)
    if not chunks:
        ArticleChunk.objects.filter(article_id=aid).delete()
        ArticleIndexStatus.objects.update_or_create(
            article_id=aid,
            defaults={
                "content_hash": article.content_hash,
                "status": ArticleIndexStatus.STATUS_SKIPPED,
                "chunk_count": 0,
                "last_error": "No indexable text content",
                "source_updated_at": article.published_at,
                "indexed_at": timezone.now(),
            },
        )
        return "skipped"

    try:
        vectors = embedding_service.embed_passages(chunks)
        with transaction.atomic():
            ArticleChunk.objects.filter(article_id=aid).delete()
            chunk_objs = [
                ArticleChunk(
                    article_id=aid,
                    chunk_index=idx,
                    chunk_text=text,
                    embedding=vectors[idx],
                    title=article.headline[:1000],
                    category=article.category[:120],
                    language=article.language[:16],
                    district=article.district[:120],
                    state=article.state[:120],
                    author=article.author[:160],
                    image_url=article.image_url,
                    published_at=article.published_at,
                    article_url=article.article_url,
                    content_hash=article.content_hash,
                )
                for idx, text in enumerate(chunks)
            ]
            ArticleChunk.objects.bulk_create(chunk_objs, batch_size=50)
            ArticleIndexStatus.objects.update_or_create(
                article_id=aid,
                defaults={
                    "content_hash": article.content_hash,
                    "status": ArticleIndexStatus.STATUS_INDEXED,
                    "chunk_count": len(chunk_objs),
                    "last_error": "",
                    "source_updated_at": article.published_at,
                    "indexed_at": timezone.now(),
                },
            )
        return "indexed"
    except Exception as exc:
        logger.exception("Failed indexing article %s: %s", article.article_id, exc)
        ArticleIndexStatus.objects.update_or_create(
            article_id=aid,
            defaults={
                "content_hash": article.content_hash,
                "status": ArticleIndexStatus.STATUS_FAILED,
                "chunk_count": 0,
                "last_error": str(exc)[:1000],
                "source_updated_at": article.published_at,
            },
        )
        return "failed"


def index_news_batches(
    batch_size: Optional[int] = None,
    limit: Optional[int] = None,
    force: bool = False,
    article_ids: Optional[Iterable[str]] = None,
    progress_callback=None,
) -> Dict[str, Any]:
    """Incrementally index eligible published clippings in batches without duplicating unchanged content."""
    cfg = get_rag_config()
    eff_batch = max(1, int(batch_size or cfg.embed_batch_size))

    stats = {
        "total_scanned": 0,
        "indexed": 0,
        "skipped": 0,
        "failed": 0,
        "removed": 0,
    }

    if article_ids is not None:
        id_list = [str(aid).strip() for aid in article_ids if str(aid).strip()]
        articles = fetch_published_articles(article_ids=id_list)
        found_ids = {a.article_id for a in articles}
        for missing_id in set(id_list) - found_ids:
            remove_article_index(missing_id)
            stats["removed"] += 1

        for article in articles:
            stats["total_scanned"] += 1
            res = index_article(article, force=force)
            stats[res] += 1
            if progress_callback:
                progress_callback(stats, article)
        return stats

    offset = 0
    while True:
        fetch_count = eff_batch if limit is None else min(eff_batch, max(0, limit - stats["total_scanned"]))
        if fetch_count <= 0:
            break

        batch = fetch_published_articles(limit=fetch_count, offset=offset)
        if not batch:
            break

        if not force:
            batch_uuids = [uuid.UUID(a.article_id) for a in batch]
            existing_hashes = {
                str(row["article_id"]): row["content_hash"]
                for row in ArticleIndexStatus.objects.filter(
                    article_id__in=batch_uuids,
                    status=ArticleIndexStatus.STATUS_INDEXED,
                ).values("article_id", "content_hash")
            }
        else:
            existing_hashes = {}

        for article in batch:
            stats["total_scanned"] += 1
            if existing_hashes.get(article.article_id) == article.content_hash:
                stats["skipped"] += 1
            else:
                res = index_article(article, force=force)
                stats[res] += 1
            if progress_callback:
                progress_callback(stats, article)

        offset += len(batch)
        if len(batch) < fetch_count:
            break

    return stats


def purge_unpublished_chunks() -> int:
    """Delete indexed chunks whose underlying clippings are no longer approved and posted."""
    indexed_ids = [str(aid) for aid in ArticleIndexStatus.objects.values_list("article_id", flat=True)]
    if not indexed_ids:
        return 0
    accessible = filter_accessible_article_ids(indexed_ids)
    stale_ids = [aid for aid in indexed_ids if aid not in accessible]
    removed = 0
    for aid in stale_ids:
        remove_article_index(aid)
        removed += 1
    return removed


def sync_single_article(article_id: str, force: bool = True) -> str:
    """Synchronize one article's index with its current publication state in `public.clippings`."""
    articles = fetch_published_articles(article_ids=[article_id])
    if not articles:
        remove_article_index(article_id)
        return "removed"
    return index_article(articles[0], force=force)


def schedule_article_sync(article_id: str, force: bool = True) -> None:
    """
    Non-blocking background sync hook for clipping publish/update/unpublish/delete events.
    Runs outside the request thread so HTTP responses never wait on embeddings.
    """
    clean_id = str(article_id or "").strip()
    if not clean_id:
        return

    def _run():
        close_old_connections()
        try:
            sync_single_article(clean_id, force=force)
        except Exception as exc:
            logger.warning("Background RAG sync failed for %s: %s", clean_id, exc)
        finally:
            close_old_connections()

    try:
        _SYNC_EXECUTOR.submit(_run)
    except Exception as exc:
        logger.warning("Failed to queue background RAG sync for %s: %s", clean_id, exc)


def get_index_summary() -> Dict[str, Any]:
    """Return indexing observability counts for admins/operators."""
    from django.db.models import Count

    status_counts = {
        row["status"]: row["total"]
        for row in ArticleIndexStatus.objects.values("status").annotate(total=Count("article_id"))
    }
    try:
        published_total = count_published_articles()
    except Exception:
        published_total = 0

    return {
        "published_articles_total": published_total,
        "indexed": status_counts.get(ArticleIndexStatus.STATUS_INDEXED, 0),
        "failed": status_counts.get(ArticleIndexStatus.STATUS_FAILED, 0),
        "pending": status_counts.get(ArticleIndexStatus.STATUS_PENDING, 0),
        "skipped": status_counts.get(ArticleIndexStatus.STATUS_SKIPPED, 0),
        "total_chunks": ArticleChunk.objects.count(),
    }
