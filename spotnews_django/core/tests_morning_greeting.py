import os
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.test.client import Client

from core.services.notification_service import (
    _build_telugu_morning_greeting,
    send_morning_reporter_greetings,
)


class MorningGreetingTests(SimpleTestCase):
    def setUp(self):
        self.client = Client()

    def test_build_telugu_morning_greeting_polite_with_name(self):
        title, body = _build_telugu_morning_greeting("రమేష్")
        self.assertIn("రమేష్ గారు", title)
        self.assertIn("హాయ్ రమేష్ గారు", body)
        self.assertIn("ఎలా ఉన్నారు", body)
        self.assertIn("పనికి సమయం అయింది", body)

        title2, _ = _build_telugu_morning_greeting("సురేష్ గారు")
        self.assertNotIn("గారు గారు", title2)

    def test_send_morning_reporter_greetings_personalizes_and_deduplicates(self):
        fetch_conn = MagicMock()
        fetch_cur = MagicMock()
        fetch_cur.fetchall.return_value = [
            ("uid-1", "Ramesh", "ramesh@rti.in", ["tok-r1", "tok-r2"]),
            ("uid-2", "Lakshmi", "lakshmi@rti.in", ["tok-l1"]),
        ]
        fetch_conn.cursor.return_value.__enter__.return_value = fetch_cur

        # Claim conn 1 succeeds (uid-1), Claim conn 2 already sent today (None -> skipped)
        claim_conn_1 = MagicMock()
        claim_cur_1 = MagicMock()
        claim_cur_1.fetchone.return_value = ("uid-1",)
        claim_conn_1.cursor.return_value.__enter__.return_value = claim_cur_1

        claim_conn_2 = MagicMock()
        claim_cur_2 = MagicMock()
        claim_cur_2.fetchone.return_value = None
        claim_conn_2.cursor.return_value.__enter__.return_value = claim_cur_2

        notif_conn = MagicMock()
        notif_cur = MagicMock()
        notif_conn.cursor.return_value.__enter__.return_value = notif_cur

        with (
            patch("core.services.notification_service.get_firebase_app", return_value=MagicMock()),
            patch(
                "core.services.notification_service.get_pg_conn",
                side_effect=[fetch_conn, claim_conn_1, notif_conn, claim_conn_2],
            ),
            patch(
                "core.services.notification_service.send_token_notification",
                return_value={"success": True, "message_id": "fcm-1"},
            ) as mock_send,
        ):
            res = send_morning_reporter_greetings("2026-12-26")

        self.assertTrue(res["success"])
        self.assertEqual(res["eligible_users"], 2)
        self.assertEqual(res["sent_users"], 1)
        self.assertEqual(res["sent_tokens"], 2)
        self.assertEqual(res["skipped_already_sent"], 1)

        first_call = mock_send.call_args_list[0].kwargs
        self.assertIn("Ramesh గారు", first_call["title"])
        self.assertIn("హాయ్ Ramesh గారు", first_call["body"])
        self.assertEqual(first_call["url"], "/generate")
        self.assertEqual(first_call["channel_id"], "reporter")

        executed_sql = fetch_cur.execute.call_args_list[1][0][0]
        self.assertIn("('reporter', 'admin', 'superadmin')", executed_sql)

    def test_morning_greeting_endpoint_auth_and_async_202(self):
        with patch.dict(os.environ, {"N8N_SHARED_SECRET": "secret_123"}):
            forbidden = self.client.post("/api/v1/notifications/morning-greeting/run")
            self.assertEqual(forbidden.status_code, 403)

            with patch(
                "core.services.notification_service.trigger_morning_reporter_greetings_async",
                return_value={"success": True, "queued": True, "date": "2026-12-26"},
            ) as mock_trigger:
                ok_resp = self.client.get(
                    "/api/v1/notifications/morning-greeting/run",
                    {"secret": "secret_123", "async": "1"},
                )

        self.assertEqual(ok_resp.status_code, 202)
        self.assertTrue(ok_resp.json()["queued"])
        mock_trigger.assert_called_once()
