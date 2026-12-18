import hashlib
import hmac
import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import httpx
from django.test import SimpleTestCase
from django.test.client import Client

from core.services.whatsapp_webhook_service import (
    clear_dedup_cache,
    forward_event_to_n8n,
    parse_meta_webhook_payload,
    verify_meta_signature,
)


def _sign_body(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class WhatsAppWebhookTests(SimpleTestCase):
    def setUp(self):
        self.client = Client()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.dedup_path = os.path.join(self.tmp_dir.name, "wa_dedup_test.json")
        self.env_patcher = patch.dict(
            os.environ,
            {
                "META_WHATSAPP_VERIFY_TOKEN": "test_verify_token_123",
                "META_APP_SECRET": "test_meta_app_secret_xyz",
                "N8N_WHATSAPP_WEBHOOK_URL": "https://n8n.example.com/webhook/rti-express-whatsapp-events",
                "N8N_SHARED_SECRET": "test_n8n_shared_secret_abc",
                "WHATSAPP_DEDUP_STATE_PATH": self.dedup_path,
                "WHATSAPP_FORWARD_STATUS_EVENTS": "false",
            },
            clear=False,
        )
        self.env_patcher.start()
        clear_dedup_cache(self.dedup_path)

    def tearDown(self):
        clear_dedup_cache(self.dedup_path)
        self.env_patcher.stop()
        self.tmp_dir.cleanup()

    def test_valid_get_verification_returns_challenge(self):
        resp = self.client.get(
            "/api/whatsapp/webhook/",
            {
                "hub.mode": "subscribe",
                "hub.verify_token": "test_verify_token_123",
                "hub.challenge": "9876543210",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content.decode("utf-8"), "9876543210")

    def test_invalid_get_verification_token_returns_403(self):
        resp = self.client.get(
            "/api/whatsapp/webhook/",
            {
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong_token",
                "hub.challenge": "9876543210",
            },
        )
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn("test_verify_token_123", resp.content.decode("utf-8"))

    def test_invalid_post_signature_returns_403(self):
        payload = {"object": "whatsapp_business_account", "entry": []}
        raw = json.dumps(payload).encode("utf-8")
        resp = self.client.post(
            "/api/whatsapp/webhook/",
            data=raw,
            content_type="application/json",
            HTTP_X_HUB_SIGNATURE_256="sha256=" + ("0" * 64),
        )
        self.assertEqual(resp.status_code, 403)

    def test_valid_post_payload_verifies_signature_and_forwards_once(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "WABA_123",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "contacts": [{"profile": {"name": "Ramesh"}, "wa_id": "919876543210"}],
                                "messages": [
                                    {
                                        "from": "919876543210",
                                        "id": "wamid.TEXT001",
                                        "timestamp": "1766032200",
                                        "type": "text",
                                        "text": {"body": "Road repair started in Warangal"},
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        raw = json.dumps(payload).encode("utf-8")
        sig = _sign_body(raw, "test_meta_app_secret_xyz")

        with patch("core.whatsapp_views.dispatch_events_async") as mock_dispatch:
            resp = self.client.post(
                "/api/whatsapp/webhook/",
                data=raw,
                content_type="application/json",
                HTTP_X_HUB_SIGNATURE_256=sig,
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["messages_received"], 1)
        self.assertEqual(data["messages_queued"], 1)
        self.assertEqual(data["duplicates_skipped"], 0)
        mock_dispatch.assert_called_once()
        forwarded = mock_dispatch.call_args[0][0]
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(forwarded[0]["message_id"], "wamid.TEXT001")
        self.assertEqual(forwarded[0]["sender"], "919876543210")
        self.assertEqual(forwarded[0]["sender_name"], "Ramesh")
        self.assertEqual(forwarded[0]["message_type"], "text")
        self.assertEqual(forwarded[0]["text"], "Road repair started in Warangal")

    def test_duplicate_message_id_is_skipped_safely(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": "919876543210",
                                        "id": "wamid.DUP999",
                                        "timestamp": "1766032200",
                                        "type": "text",
                                        "text": {"body": "DONE"},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
        }
        raw = json.dumps(payload).encode("utf-8")
        sig = _sign_body(raw, "test_meta_app_secret_xyz")

        with patch("core.whatsapp_views.dispatch_events_async") as mock_dispatch:
            first_resp = self.client.post(
                "/api/whatsapp/webhook/",
                data=raw,
                content_type="application/json",
                HTTP_X_HUB_SIGNATURE_256=sig,
            )
            second_resp = self.client.post(
                "/api/whatsapp/webhook/",
                data=raw,
                content_type="application/json",
                HTTP_X_HUB_SIGNATURE_256=sig,
            )

        self.assertEqual(first_resp.status_code, 200)
        self.assertEqual(first_resp.json()["messages_queued"], 1)
        self.assertEqual(second_resp.status_code, 200)
        self.assertEqual(second_resp.json()["messages_queued"], 0)
        self.assertEqual(second_resp.json()["duplicates_skipped"], 1)
        mock_dispatch.assert_called_once()

    def test_text_image_unsupported_and_status_event_parsing(self):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "contacts": [{"profile": {"name": "Anita"}, "wa_id": "919111122222"}],
                                "messages": [
                                    {
                                        "from": "919111122222",
                                        "id": "wamid.TXT1",
                                        "timestamp": "1766032200",
                                        "type": "text",
                                        "text": {"body": "TODAY PDF"},
                                    },
                                    {
                                        "from": "919111122222",
                                        "id": "wamid.IMG1",
                                        "timestamp": "1766032260",
                                        "type": "image",
                                        "image": {
                                            "id": "MEDIA_7788",
                                            "mime_type": "image/jpeg",
                                            "caption": "Event photo",
                                        },
                                    },
                                    {
                                        "from": "919111122222",
                                        "id": "wamid.STK1",
                                        "timestamp": "1766032300",
                                        "type": "sticker",
                                        "sticker": {"id": "STICKER_55", "mime_type": "image/webp"},
                                    },
                                ],
                                "statuses": [
                                    {
                                        "id": "wamid.OUT1",
                                        "status": "failed",
                                        "timestamp": "1766032320",
                                        "recipient_id": "919111122222",
                                        "errors": [{"code": 131047, "title": "Re-engagement message"}],
                                    }
                                ],
                            }
                        }
                    ]
                }
            ],
        }
        messages, statuses = parse_meta_webhook_payload(payload)
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0]["message_type"], "text")
        self.assertEqual(messages[0]["text"], "TODAY PDF")
        self.assertEqual(messages[0]["sender_name"], "Anita")

        self.assertEqual(messages[1]["message_type"], "image")
        self.assertEqual(messages[1]["media_id"], "MEDIA_7788")
        self.assertEqual(messages[1]["mime_type"], "image/jpeg")
        self.assertEqual(messages[1]["text"], "Event photo")

        self.assertEqual(messages[2]["message_type"], "sticker")
        self.assertEqual(messages[2]["media_id"], "STICKER_55")

        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0]["status"], "failed")
        self.assertEqual(statuses[0]["recipient_id"], "919111122222")
        self.assertEqual(statuses[0]["errors"][0]["code"], 131047)

    def test_n8n_forwarding_retries_transient_error_and_sends_secret_header(self):
        err_resp = MagicMock()
        err_resp.status_code = 502
        ok_resp = MagicMock()
        ok_resp.status_code = 200

        sample_event = {"event_type": "message", "message_id": "wamid.RETRY1", "sender": "919876543210"}

        with patch(
            "core.services.whatsapp_webhook_service.httpx.post",
            side_effect=[httpx.ConnectTimeout("timeout"), err_resp, ok_resp],
        ) as mock_post:
            ok, status_code = forward_event_to_n8n(sample_event, retry_delays=(0.0, 0.0))

        self.assertTrue(ok)
        self.assertEqual(status_code, 200)
        self.assertEqual(mock_post.call_count, 3)
        sent_headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(sent_headers["X-N8N-Webhook-Secret"], "test_n8n_shared_secret_abc")
        self.assertEqual(sent_headers["X-Idempotency-Key"], "wa_message:wamid.RETRY1")

    def test_verify_meta_signature_helper_direct(self):
        raw = b'{"hello":"world"}'
        valid = _sign_body(raw, "sec123")
        self.assertTrue(verify_meta_signature(raw, valid, "sec123"))
        self.assertFalse(verify_meta_signature(raw, "sha256=bad", "sec123"))
        self.assertFalse(verify_meta_signature(raw, valid, ""))
