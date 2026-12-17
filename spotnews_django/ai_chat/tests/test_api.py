import uuid
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from ai_chat.models import ChatMessage, ChatSession
from ai_chat.permissions import _RATE_BUCKETS


class AiChatApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user_a = str(uuid.uuid4())
        self.user_b = str(uuid.uuid4())
        _RATE_BUCKETS.clear()

    def test_unauthenticated_and_guest_users_rejected(self):
        with patch("ai_chat.permissions.authenticate_jwt", return_value=(False, None, None)):
            res = self.client.post("/api/ai/chat/", {"message": "Latest news"}, format="json")
            self.assertEqual(res.status_code, 401)

        with patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": "guest_abc123"}, None)):
            res = self.client.post("/api/ai/chat/", {"message": "Latest news"}, format="json")
            self.assertEqual(res.status_code, 401)

    def test_chat_lifecycle_and_session_ownership(self):
        mocked_rag = {
            "answer": "Farmers in Nalgonda received MSP bonus support.",
            "sources": [
                {
                    "article_id": "22222222-2222-2222-2222-222222222222",
                    "title": "Nalgonda Paddy MSP Bonus",
                    "url": "https://spotnewsv2-ew09.onrender.com/n/22222222-2222-2222-2222-222222222222",
                    "published_at": "2026-12-16",
                    "category": "Agriculture",
                    "language": "en",
                    "district": "Nalgonda",
                    "state": "Telangana",
                    "author": "Reporter",
                    "image_url": "",
                }
            ],
            "grounded": True,
            "retrieval_count": 1,
            "language": "en",
            "search_query": "agriculture updates",
            "model": "llama-3.3-70b-versatile",
        }

        with (
            patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_a}, None)),
            patch("ai_chat.services.chat_service.answer_question", return_value=mocked_rag),
        ):
            res = self.client.post("/api/ai/chat/", {"message": "Any agriculture updates?"}, format="json")

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["success"])
        sid = data["session_id"]
        self.assertEqual(len(data["sources"]), 1)
        self.assertEqual(ChatMessage.objects.filter(session_id=sid).count(), 2)

        # User B must NOT be allowed to read or delete User A's session
        with patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_b}, None)):
            res_read_other = self.client.get(f"/api/ai/sessions/{sid}/messages/")
            self.assertEqual(res_read_other.status_code, 403)
            res_del_other = self.client.delete(f"/api/ai/sessions/{sid}/")
            self.assertEqual(res_del_other.status_code, 403)

        # User A can list, read messages, and delete session
        with patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_a}, None)):
            res_list = self.client.get("/api/ai/sessions/")
            self.assertEqual(res_list.status_code, 200)
            self.assertEqual(res_list.json()["count"], 1)

            res_msgs = self.client.get(f"/api/ai/sessions/{sid}/messages/")
            self.assertEqual(res_msgs.status_code, 200)
            self.assertEqual(len(res_msgs.json()["messages"]), 2)

            res_del = self.client.delete(f"/api/ai/sessions/{sid}/")
            self.assertEqual(res_del.status_code, 200)
            self.assertFalse(ChatSession.objects.get(id=sid).is_active)

    def test_empty_message_and_rate_limit(self):
        with patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_a}, None)):
            res_empty = self.client.post("/api/ai/chat/", {"message": "   "}, format="json")
            self.assertEqual(res_empty.status_code, 400)

        with (
            patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_a}, None)),
            patch("ai_chat.views.check_user_rate_limit", return_value=(False, 15)),
        ):
            res_rl = self.client.post("/api/ai/chat/", {"message": "Latest news"}, format="json")
            self.assertEqual(res_rl.status_code, 429)

    def test_search_and_admin_index_status(self):
        with (
            patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_a}, None)),
            patch("ai_chat.views.retrieve_relevant_chunks", return_value=[]),
        ):
            res_search = self.client.post("/api/ai/search/", {"query": "education", "top_k": 5}, format="json")
            self.assertEqual(res_search.status_code, 200)
            self.assertEqual(res_search.json()["count"], 0)

        with (
            patch("ai_chat.permissions.authenticate_jwt", return_value=(True, {"sub": self.user_a, "role": "superadmin"}, None)),
            patch("ai_chat.views.get_index_summary", return_value={"indexed": 10, "published_articles_total": 10}),
        ):
            res_status = self.client.get("/api/ai/index-status/")
            self.assertEqual(res_status.status_code, 200)
            self.assertEqual(res_status.json()["indexed"], 10)
