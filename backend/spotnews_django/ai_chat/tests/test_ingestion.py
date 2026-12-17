import uuid
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.test import TestCase

from ai_chat.ingestion.chunker import approx_token_length, chunk_article
from ai_chat.ingestion.indexer import index_article, index_news_batches, remove_article_index
from ai_chat.models import ArticleChunk, ArticleIndexStatus
from ai_chat.services.article_service import (
    PublishedArticle,
    clean_article_text,
    detect_script_language,
)


def _make_article(
    article_id: str | None = None,
    headline: str = "Bengaluru Metro Phase 3 Approved",
    body: str = "The state cabinet approved the new Bengaluru Metro corridor connecting outer ring road hubs.",
    category: str = "Infrastructure",
    language: str = "en",
    district: str = "Bengaluru",
) -> PublishedArticle:
    aid = article_id or str(uuid.uuid4())
    return PublishedArticle(
        article_id=aid,
        headline=headline,
        summary="Cabinet approves major metro expansion.",
        body=body,
        category=category,
        language=language,
        district=district,
        state="Karnataka",
        author="Ravi Kumar",
        image_url="https://example.com/photo.jpg",
        article_url=f"https://spotnewsv2-ew09.onrender.com/n/{aid}",
        published_at=datetime(2026, 12, 16, 8, 30, tzinfo=dt_timezone.utc),
        content_hash=f"hash-{aid}-{len(body)}",
    )


class IngestionTests(TestCase):
    def test_clean_article_text_strips_html_preserving_unicode(self):
        raw = "<p>హైదరాబాద్ <b>వార్తలు</b>: రోడ్డు పనులు &amp; అభివృద్ధి.</p><script>alert(1)</script>"
        cleaned = clean_article_text(raw)
        self.assertIn("హైదరాబాద్ వార్తలు", cleaned)
        self.assertIn("రోడ్డు పనులు & అభివృద్ధి.", cleaned)
        self.assertNotIn("<p>", cleaned)
        self.assertNotIn("<b>", cleaned)

    def test_detect_script_language_handles_telugu_hindi_english(self):
        self.assertEqual(detect_script_language("హైదరాబాద్‌లో భారీ వర్షాలు కురిశాయి", "en"), "te")
        self.assertEqual(detect_script_language("बेंगलुरु में नई शिक्षा नीति लागू", "en"), "hi")
        self.assertEqual(detect_script_language("Heavy rains lash coastal districts.", "en"), "en")

    def test_chunk_article_splits_long_content_with_overlap(self):
        long_body = "\n\n".join(
            [f"Paragraph {i}: Government announced new education scholarships for rural students in Karnataka." for i in range(45)]
        )
        article = _make_article(body=long_body)
        chunks = chunk_article(article, chunk_size=120, chunk_overlap=25)
        self.assertGreater(len(chunks), 2)
        for ch in chunks:
            self.assertIn("Headline: Bengaluru Metro Phase 3 Approved", ch)
            self.assertLessEqual(approx_token_length(ch), 220)

    def test_index_article_skips_unchanged_and_reindexes_on_change(self):
        article = _make_article()
        fake_vec = [0.1] * 384

        with patch("ai_chat.ingestion.indexer.embedding_service.embed_passages", return_value=[fake_vec]) as mock_embed:
            res1 = index_article(article)
            self.assertEqual(res1, "indexed")
            self.assertEqual(mock_embed.call_count, 1)
            self.assertEqual(ArticleChunk.objects.filter(article_id=article.article_id).count(), 1)
            status = ArticleIndexStatus.objects.get(article_id=article.article_id)
            self.assertEqual(status.status, ArticleIndexStatus.STATUS_INDEXED)

            # Unchanged hash -> skipped without calling embedder
            res2 = index_article(article)
            self.assertEqual(res2, "skipped")
            self.assertEqual(mock_embed.call_count, 1)

            # Updated content hash -> re-indexed cleanly
            updated = _make_article(
                article_id=article.article_id,
                body="Updated corridor alignment finalized by transport officials.",
            )
            res3 = index_article(updated)
            self.assertEqual(res3, "indexed")
            self.assertEqual(mock_embed.call_count, 2)

    def test_index_news_batches_removes_missing_unpublished_articles(self):
        published_art = _make_article()
        unpublished_id = str(uuid.uuid4())
        fake_vec = [0.2] * 384

        with patch("ai_chat.ingestion.indexer.embedding_service.embed_passages", return_value=[fake_vec]):
            index_article(_make_article(article_id=unpublished_id))
            self.assertEqual(ArticleChunk.objects.filter(article_id=unpublished_id).count(), 1)

        with (
            patch("ai_chat.ingestion.indexer.fetch_published_articles", return_value=[published_art]),
            patch("ai_chat.ingestion.indexer.embedding_service.embed_passages", return_value=[fake_vec]),
        ):
            stats = index_news_batches(article_ids=[published_art.article_id, unpublished_id])

        self.assertEqual(stats["indexed"], 1)
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(ArticleChunk.objects.filter(article_id=unpublished_id).count(), 0)
        self.assertEqual(ArticleChunk.objects.filter(article_id=published_art.article_id).count(), 1)

        deleted = remove_article_index(published_art.article_id)
        self.assertEqual(deleted, 1)
