import uuid
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.test import TestCase

from ai_chat.models import ArticleChunk
from ai_chat.services.embedding_service import EmbeddingService
from ai_chat.services.retrieval_service import extract_unique_sources, retrieve_relevant_chunks


def _unit_vec(primary_idx: int, weight: float = 1.0) -> list[float]:
    vec = [0.0] * 384
    vec[primary_idx] = weight
    return vec


class RetrievalTests(TestCase):
    def setUp(self):
        self.art_agri = uuid.uuid4()
        self.art_accident = uuid.uuid4()
        self.art_unpub = uuid.uuid4()

        ArticleChunk.objects.create(
            article_id=self.art_agri,
            chunk_index=0,
            chunk_text="Headline: Paddy MSP Hike | Farmers in Telangana welcomed the new paddy bonus scheme.",
            embedding=_unit_vec(0),
            title="Paddy MSP Hike",
            category="Agriculture",
            language="en",
            district="Nalgonda",
            state="Telangana",
            author="Suresh",
            published_at=datetime(2026, 12, 15, 10, 0, tzinfo=dt_timezone.utc),
            article_url=f"https://spotnewsv2-ew09.onrender.com/n/{self.art_agri}",
        )
        ArticleChunk.objects.create(
            article_id=self.art_accident,
            chunk_index=0,
            chunk_text="Headline: Bengaluru Highway Accident | Two trucks collided on NH-44 near Devanahalli.",
            embedding=_unit_vec(1),
            title="Bengaluru Highway Accident",
            category="Crime & Safety",
            language="en",
            district="Bengaluru",
            state="Karnataka",
            author="Anitha",
            published_at=datetime(2026, 12, 16, 7, 0, tzinfo=dt_timezone.utc),
            article_url=f"https://spotnewsv2-ew09.onrender.com/n/{self.art_accident}",
        )
        ArticleChunk.objects.create(
            article_id=self.art_unpub,
            chunk_index=0,
            chunk_text="Draft report about Bengaluru road maintenance.",
            embedding=_unit_vec(1),
            title="Unpublished Draft",
            category="Civic",
            language="en",
            district="Bengaluru",
            state="Karnataka",
            published_at=datetime(2026, 12, 16, 9, 0, tzinfo=dt_timezone.utc),
            article_url=f"https://spotnewsv2-ew09.onrender.com/n/{self.art_unpub}",
        )

    def test_e5_prefix_formatting(self):
        svc = EmbeddingService()
        passages = svc._format_texts(["Hello news"], prefix="passage: ")
        queries = svc._format_texts(["Latest news?"], prefix="query: ")
        self.assertEqual(passages, ["passage: Hello news"])
        self.assertEqual(queries, ["query: Latest news?"])

    def test_retrieval_ranks_relevant_and_filters_unpublished(self):
        with (
            patch("ai_chat.services.retrieval_service.embedding_service.embed_query", return_value=_unit_vec(1)),
            patch(
                "ai_chat.services.retrieval_service.filter_accessible_article_ids",
                return_value={str(self.art_agri), str(self.art_accident)},
            ),
        ):
            results = retrieve_relevant_chunks("road accident Bengaluru", top_k=5, relevance_threshold=0.35)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["article_id"], str(self.art_accident))
        self.assertGreaterEqual(results[0]["semantic_score"], 0.99)

        sources = extract_unique_sources(results)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["url"], f"https://spotnewsv2-ew09.onrender.com/n/{self.art_accident}")

    def test_retrieval_respects_category_and_threshold(self):
        with (
            patch("ai_chat.services.retrieval_service.embedding_service.embed_query", return_value=_unit_vec(10)),
            patch(
                "ai_chat.services.retrieval_service.filter_accessible_article_ids",
                return_value={str(self.art_agri), str(self.art_accident)},
            ),
        ):
            no_match = retrieve_relevant_chunks("quantum rocket launch mars", top_k=5, relevance_threshold=0.45)
        self.assertEqual(no_match, [])

        with (
            patch("ai_chat.services.retrieval_service.embedding_service.embed_query", return_value=_unit_vec(0)),
            patch(
                "ai_chat.services.retrieval_service.filter_accessible_article_ids",
                return_value={str(self.art_agri), str(self.art_accident)},
            ),
        ):
            filtered = retrieve_relevant_chunks(
                "farming bonus",
                top_k=5,
                filters={"category": "Agriculture"},
                relevance_threshold=0.35,
            )
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["article_id"], str(self.art_agri))
