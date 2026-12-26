import json
import os
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.test.client import Client

from core.services.whatsapp_db_service import clear_phase2_memory_state, get_active_draft, save_active_draft
from core.services.whatsapp_phase2_service import (
    _watch_clipping_and_deliver_whatsapp,
    handle_normalized_whatsapp_event,
    identify_reporter_by_phone,
    lookup_stored_daily_edition,
    parse_pdf_request_date,
    process_whatsapp_image,
    process_whatsapp_text,
    run_scheduled_daily_edition,
    submit_whatsapp_done,
)
from core.services.whatsapp_webhook_service import forward_events_batch


def _sample_reporter(**overrides):
    base = {
        "authorized": True,
        "user_id": "11111111-1111-4111-8111-111111111111",
        "full_name": "Ramesh Reporter",
        "email": "ramesh@rtiexpress.in",
        "phone": "919876543210",
        "district": "Hyderabad",
        "state": "Telangana",
        "avatar_url": "https://example.supabase.co/storage/v1/object/public/newscraft/avatars/ramesh.jpg",
        "role": "reporter",
    }
    base.update(overrides)
    return base


class WhatsAppPhase2Tests(SimpleTestCase):
    def setUp(self):
        self.client = Client()
        clear_phase2_memory_state()
        self.env_patcher = patch.dict(
            os.environ,
            {
                "N8N_SHARED_SECRET": "phase2_secret_xyz",
                "META_WHATSAPP_ACCESS_TOKEN": "meta_test_token_123",
                "META_WHATSAPP_PHONE_NUMBER_ID": "1588218307699650",
                "WHATSAPP_DEFAULT_TEMPLATE_ID": "rti_express",
                "WHATSAPP_DISABLE_CLIPPING_WATCHER": "1",
            },
            clear=False,
        )
        self.env_patcher.start()

    def tearDown(self):
        clear_phase2_memory_state()
        self.env_patcher.stop()

    def test_internal_endpoints_reject_invalid_n8n_secret(self):
        resp = self.client.post(
            "/api/whatsapp/internal/process-text/",
            data=json.dumps({"sender": "919876543210", "text": "Hello"}),
            content_type="application/json",
            HTTP_X_N8N_WEBHOOK_SECRET="wrong_secret",
        )
        self.assertEqual(resp.status_code, 403)

        pdf_resp = self.client.get(
            "/api/whatsapp/internal/daily-pdf/",
            {"edition_date": "2026-12-18"},
        )
        self.assertEqual(pdf_resp.status_code, 403)

    def test_unregistered_phone_is_rejected_without_creating_user(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with patch("core.services.whatsapp_phase2_service.connection", mock_conn):
            res = identify_reporter_by_phone("919000011111")

        self.assertFalse(res["authorized"])
        self.assertEqual(res["reason"], "not_registered")

    def test_text_draft_flow_headline_content_status_and_cancel(self):
        with patch("core.services.whatsapp_phase2_service.identify_reporter_by_phone", return_value=_sample_reporter()):
            r1 = process_whatsapp_text("919876543210", "మైనర్ బాలిక అంగీకరించినా పోక్సో కేసు తప్పదు")
            self.assertTrue(r1["success"])
            self.assertEqual(r1["updated_field"], "headline")
            self.assertTrue(r1["draft"]["has_headline"])

            r2 = process_whatsapp_text(
                "919876543210",
                "న్యూఢిల్లీ: మైనర్ బాలిక ఇష్టపూర్వకంగా వివాహానికి అంగీకరించినప్పటికీ పోక్సో చట్టం నుంచి తప్పించుకోలేరని ఢిల్లీ హైకోర్టు స్పష్టం చేసింది.",
            )
            self.assertTrue(r2["success"])
            self.assertEqual(r2["updated_field"], "content")
            self.assertGreater(r2["draft"]["content_word_count"], 5)

            r_status = process_whatsapp_text("919876543210", "STATUS")
            self.assertEqual(r_status["action"], "DRAFT_STATUS")

            r_cancel = process_whatsapp_text("919876543210", "CANCEL")
            self.assertEqual(r_cancel["action"], "DRAFT_CLEARED")
            self.assertFalse(r_cancel["draft"]["has_headline"])

    def test_image_with_full_telugu_caption_stores_media_and_parses_story(self):
        meta_info = MagicMock()
        meta_info.status_code = 200
        meta_info.json.return_value = {
            "url": "https://lookaside.fbsbx.com/mock-img",
            "mime_type": "image/jpeg",
            "file_size": 1024,
        }
        img_bin = MagicMock()
        img_bin.status_code = 200
        img_bin.content = b"\xff\xd8\xff\xe0MOCKJPEG"

        caption = (
            "గత ఏడాదితో పోలిస్తే నేరాలు 8.7 శాతం తగ్గాయి\n"
            "సైబరాబాద్: వార్షిక నేర నివేదికను సీపీ గురువారం మీడియా సమావేశంలో విడుదల చేశారు."
        )

        with patch("core.services.whatsapp_phase2_service.identify_reporter_by_phone", return_value=_sample_reporter()):
            with patch("core.services.whatsapp_phase2_service.httpx.get", side_effect=[meta_info, img_bin]):
                with patch(
                    "core.services.whatsapp_phase2_service.storage_service.upload_bytes",
                    return_value="https://example.supabase.co/storage/v1/object/public/newscraft/uploads/wa_test.jpg",
                ):
                    res = process_whatsapp_image("919876543210", "MEDIA_555", mime_type="image/jpeg", caption=caption)

        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "IMAGE_SAVED")
        self.assertTrue(res["caption_saved"])
        self.assertEqual(res["draft"]["image_count"], 1)
        self.assertTrue(res["draft"]["has_headline"])
        self.assertGreater(res["draft"]["content_word_count"], 3)

    def test_submit_done_triggers_existing_clipping_generator_and_clears_draft(self):
        save_active_draft(
            {
                "sender_phone": "919876543210",
                "headline": "వరంగల్‌లో రోడ్డు మరమ్మతులు ప్రారంభం",
                "content": "వరంగల్ నగరంలోని ప్రధాన రహదారి మరమ్మతు పనులు శుక్రవారం ప్రారంభమయ్యాయి.",
                "image_urls": ["https://example.supabase.co/storage/v1/object/public/newscraft/uploads/img1.jpg"],
            }
        )

        mock_executor = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (1,)
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with patch("core.services.whatsapp_phase2_service.identify_reporter_by_phone", return_value=_sample_reporter()):
            with patch("core.services.whatsapp_phase2_service.connection", mock_conn):
                with patch("core.services.whatsapp_phase2_service._get_executors", return_value=(mock_executor, mock_executor)):
                    with patch("core.services.whatsapp_phase2_service.virtual_room.enqueue_or_admit", return_value=(True, 0, 0)):
                        res = submit_whatsapp_done("919876543210", message_id="wamid.DONE1")

        self.assertTrue(res["success"])
        self.assertEqual(res["action"], "CLIPPING_QUEUED")
        self.assertEqual(res["template_id"], "rti_express")
        self.assertEqual(res["image_count"], 1)
        mock_executor.submit.assert_called_once()
        submitted_gen_data = mock_executor.submit.call_args[0][2]
        self.assertEqual(
            submitted_gen_data["reporter_image"],
            "https://example.supabase.co/storage/v1/object/public/newscraft/avatars/ramesh.jpg",
        )
        # Draft cleared after queuing clipping
        post_draft = get_active_draft("919876543210")
        self.assertEqual(post_draft["headline"], "")
        self.assertEqual(post_draft["image_urls"], [])

    def test_daily_pdf_lookup_returns_stored_edition_without_regenerating(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (
            "ed-101",
            "2026-12-18",
            "RTI Express",
            8,
            24,
            "https://example.supabase.co/storage/v1/object/public/newscraft/editions/rti_express-2026-12-18-v1.pdf",
            1,
        )
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with patch("core.services.whatsapp_phase2_service.connection", mock_conn):
            resp = self.client.get(
                "/api/whatsapp/internal/daily-pdf/",
                {"edition_date": "2026-12-18"},
                HTTP_X_N8N_WEBHOOK_SECRET="phase2_secret_xyz",
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["found"])
        self.assertIn("rti_express-2026-12-18-v1.pdf", data["pdf_url"])
        self.assertEqual(data["page_count"], 8)

    def test_daily_scheduler_blocks_duplicate_edition_for_same_date(self):
        with patch(
            "core.services.whatsapp_phase2_service.lookup_stored_daily_edition",
            return_value={"found": True, "pdf_url": "https://example.com/ed.pdf"},
        ):
            with patch("core.services.whatsapp_phase2_service.generate_chunked_daily_newspaper_pdf") as mock_gen:
                res = run_scheduled_daily_edition("2026-12-18")

        self.assertTrue(res["success"])
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "duplicate_edition")
        mock_gen.assert_not_called()

    def test_daily_scheduler_skips_when_no_approved_articles(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = []
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with patch("core.services.whatsapp_phase2_service.lookup_stored_daily_edition", return_value={"found": False}):
            with patch("core.services.whatsapp_phase2_service.connection", mock_conn):
                res = run_scheduled_daily_edition("2026-12-18")

        self.assertTrue(res["success"])
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "no_approved_articles")

    def test_clipping_watcher_sends_image_preview_and_hd_pdf_document(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (
            "approved",
            "https://example.supabase.co/storage/v1/object/public/newscraft/clippings/clip123.png",
            "https://example.supabase.co/storage/v1/object/public/newscraft/clippings/clip123.pdf",
            True,
            None,
        )
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        from io import BytesIO
        from PIL import Image

        img_buf = BytesIO()
        Image.new("RGBA", (1080, 2000), (255, 255, 255, 255)).save(img_buf, format="PNG")
        sample_png = img_buf.getvalue()

        with (
            patch("core.services.whatsapp_phase2_service.connection", mock_conn),
            patch("core.services.whatsapp_phase2_service.time.sleep", return_value=None),
            patch(
                "core.services.whatsapp_phase2_service._download_public_media_bytes",
                side_effect=[(sample_png, "image/png"), (None, "")],
            ),
            patch(
                "core.services.whatsapp_phase2_service.upload_whatsapp_media",
                side_effect=["media_img_hd_1", "media_pdf_hd_2"],
            ) as mock_upload,
            patch(
                "core.services.whatsapp_phase2_service.send_whatsapp_message",
                return_value=(True, 200),
            ) as mock_send,
        ):
            _watch_clipping_and_deliver_whatsapp(
                "c4979ca2-2d5c-4f24-bd0f-00939adc55f9",
                "919876543210",
                "తెలుగు వార్తా శీర్షిక",
            )

        self.assertEqual(mock_upload.call_count, 2)
        self.assertEqual(mock_upload.call_args_list[0][0][2], "image/jpeg")
        self.assertEqual(mock_upload.call_args_list[1][0][2], "application/pdf")
        self.assertTrue(mock_upload.call_args_list[1][0][0].startswith(b"%PDF"))

        self.assertEqual(mock_send.call_count, 2)
        first_payload = mock_send.call_args_list[0][0][1]
        second_payload = mock_send.call_args_list[1][0][1]
        self.assertEqual(first_payload["type"], "image")
        self.assertEqual(first_payload["image"]["id"], "media_img_hd_1")
        self.assertIn("/n/c4979ca2-2d5c-4f24-bd0f-00939adc55f9", first_payload["image"]["caption"])
        self.assertIn("clip123.png", first_payload["image"]["caption"])
        self.assertEqual(second_payload["type"], "document")
        self.assertEqual(second_payload["document"]["id"], "media_pdf_hd_2")
        self.assertEqual(second_payload["document"]["filename"], "RTI-Express-c4979ca2-HD.pdf")

    def test_clipping_watcher_falls_back_to_links_if_media_upload_unavailable(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (
            "approved",
            "https://example.supabase.co/storage/v1/object/public/newscraft/clippings/clip123.png",
            "https://example.supabase.co/storage/v1/object/public/newscraft/clippings/clip123.pdf",
            True,
            None,
        )
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with (
            patch("core.services.whatsapp_phase2_service.connection", mock_conn),
            patch("core.services.whatsapp_phase2_service.time.sleep", return_value=None),
            patch(
                "core.services.whatsapp_phase2_service._download_public_media_bytes",
                return_value=(None, ""),
            ),
            patch(
                "core.services.whatsapp_phase2_service.send_whatsapp_message",
                return_value=(True, 200),
            ) as mock_send,
        ):
            _watch_clipping_and_deliver_whatsapp(
                "c4979ca2-2d5c-4f24-bd0f-00939adc55f9",
                "919876543210",
                "తెలుగు వార్తా శీర్షిక",
            )

        self.assertEqual(mock_send.call_count, 2)
        self.assertIn("clip123.png", mock_send.call_args_list[0][0][1]["image"]["link"])
        self.assertIn("clip123.pdf", mock_send.call_args_list[1][0][1]["document"]["link"])

    def test_prepare_whatsapp_sharp_image_bytes_optimizes_rgba_to_crisp_rgb_jpeg(self):
        from io import BytesIO
        from PIL import Image
        from core.services.whatsapp_phase2_service import _prepare_whatsapp_sharp_image_bytes

        buf = BytesIO()
        Image.new("RGBA", (1080, 2000), (20, 60, 140, 255)).save(buf, format="PNG")
        out_bytes, out_name, out_mime = _prepare_whatsapp_sharp_image_bytes(buf.getvalue())
        self.assertEqual(out_mime, "image/jpeg")
        self.assertTrue(out_name.endswith(".jpg"))
        with Image.open(BytesIO(out_bytes)) as res_img:
            self.assertEqual(res_img.mode, "RGB")
            self.assertLessEqual(max(res_img.size), 1600)

    def test_render_service_uses_retina_scale_for_compact_540px_clipping(self):
        from core.services.render_service import _resolve_device_scale_factor, _scale_render_box

        compact_html = "<style>.newspaper-container { width: 540px !important; }</style>"
        wide_html = "<style>.newspaper-container { width: 1060px !important; }</style>"
        self.assertEqual(_resolve_device_scale_factor(compact_html), 2.0)
        self.assertEqual(_resolve_device_scale_factor(wide_html), 1.5)
        scaled = _scale_render_box({"x": 10, "y": 20, "width": 540, "height": 480}, 2.0)
        self.assertEqual(scaled, {"x": 20, "y": 40, "width": 1080, "height": 960})

    def test_daily_scheduler_async_endpoint_queues_202_for_free_cron(self):
        with patch(
            "core.services.whatsapp_phase2_service.lookup_stored_daily_edition",
            return_value={"found": False},
        ):
            with patch("core.services.whatsapp_phase2_service.threading.Thread") as mock_thread:
                resp = self.client.post(
                    "/api/whatsapp/internal/daily-scheduler/run/?async=1",
                    data=json.dumps({}),
                    content_type="application/json",
                    HTTP_X_N8N_WEBHOOK_SECRET="phase2_secret_xyz",
                )

        self.assertEqual(resp.status_code, 202)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["queued"])
        mock_thread.return_value.start.assert_called_once()

    def test_daily_scheduler_default_omitted_date_uses_24h_lookback_window(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_cursor.fetchall.return_value = []
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor

        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with patch("core.services.whatsapp_phase2_service.lookup_stored_daily_edition", return_value={"found": False}):
            with patch("core.services.whatsapp_phase2_service.connection", mock_conn):
                res = run_scheduled_daily_edition()

        self.assertTrue(res["success"])
        self.assertTrue(res["skipped"])
        executed_sql = mock_cursor.execute.call_args_list[-1][0][0]
        self.assertIn("c.created_at >=", executed_sql)

    def test_direct_mode_pdf_command_parsing_and_document_reply(self):
        is_cmd, iso_date, err = parse_pdf_request_date("PDF 18-12-2026")
        self.assertTrue(is_cmd)
        self.assertEqual(iso_date, "2026-12-18")
        self.assertIsNone(err)

        is_cmd_bad, iso_bad, err_bad = parse_pdf_request_date("PDF 31-02-2026")
        self.assertTrue(is_cmd_bad)
        self.assertIsNone(iso_bad)
        self.assertIn("Invalid calendar date", err_bad)

        pdf_event = {
            "event_type": "message",
            "message_id": "wamid.DIRECT_PDF1",
            "sender": "919876543210",
            "message_type": "text",
            "text": "PDF 18-12-2026",
        }
        with (
            patch(
                "core.services.whatsapp_phase2_service.identify_reporter_by_phone",
                return_value=_sample_reporter(),
            ),
            patch(
                "core.services.whatsapp_phase2_service.lookup_stored_daily_edition",
                return_value={
                    "found": True,
                    "edition_date": "2026-12-18",
                    "pdf_url": "https://example.supabase.co/storage/v1/object/public/newscraft/editions/epaper.pdf",
                    "filename": "RTI-Express-2026-12-18-v1.pdf",
                    "reply_text": "RTI Express Daily E-Paper (2026-12-18) — 8 pages.",
                },
            ),
            patch("core.services.whatsapp_phase2_service.send_whatsapp_message", return_value=(True, 200)) as mock_send,
        ):
            res = handle_normalized_whatsapp_event(pdf_event)

        self.assertEqual(res["action"], "PDF_SENT")
        self.assertTrue(res["reply_sent"])
        sent_payload = mock_send.call_args[0][1]
        self.assertEqual(sent_payload["type"], "document")
        self.assertEqual(sent_payload["document"]["filename"], "RTI-Express-2026-12-18-v1.pdf")

    def test_direct_mode_handles_text_end_image_and_unsupported_without_n8n(self):
        events = [
            {
                "event_type": "message",
                "message_id": "wamid.D1",
                "sender": "919876543210",
                "message_type": "text",
                "text": "Road work started",
            },
            {
                "event_type": "message",
                "message_id": "wamid.D2",
                "sender": "919876543210",
                "message_type": "text",
                "text": "END",
            },
            {
                "event_type": "message",
                "message_id": "wamid.D3",
                "sender": "919876543210",
                "message_type": "sticker",
                "text": None,
            },
        ]

        with (
            patch.dict("os.environ", {"WHATSAPP_DIRECT_MODE": "true", "N8N_WHATSAPP_WEBHOOK_URL": ""}),
            patch("core.services.whatsapp_phase2_service.identify_reporter_by_phone", return_value=_sample_reporter()),
            patch("core.services.whatsapp_phase2_service.submit_whatsapp_done", return_value={"success": True, "recipient": "919876543210", "reply_text": "News submitted."}) as mock_done,
            patch("core.services.whatsapp_phase2_service.send_whatsapp_message", return_value=(True, 200)) as mock_send,
            patch("core.services.whatsapp_webhook_service.forward_event_to_n8n") as mock_n8n,
            patch("core.services.whatsapp_webhook_service.update_event_forward_status") as mock_status,
        ):
            forward_events_batch(events)

        mock_n8n.assert_not_called()
        mock_done.assert_called_once()
        self.assertEqual(mock_send.call_count, 3)
        self.assertIn("END", mock_send.call_args_list[2][0][1]["text"]["body"])
        self.assertNotIn("DONE", mock_send.call_args_list[2][0][1]["text"]["body"])
        self.assertEqual(mock_status.call_count, 3)

    def test_language_prompt_numbered_selection_and_localized_end_flow(self):
        with (
            patch("core.services.whatsapp_phase2_service.identify_reporter_by_phone", return_value=_sample_reporter()),
            patch("core.services.whatsapp_phase2_service.send_whatsapp_message", return_value=(True, 200)) as mock_send,
        ):
            hi_res = handle_normalized_whatsapp_event(
                {
                    "event_type": "message",
                    "message_id": "wamid.L1",
                    "sender": "919876543210",
                    "message_type": "text",
                    "text": "HI",
                }
            )
            self.assertEqual(hi_res["action"], "LANGUAGE_PROMPT")
            prompt_payload = mock_send.call_args_list[0][0][1]
            self.assertEqual(prompt_payload["type"], "interactive")
            buttons = prompt_payload["interactive"]["action"]["buttons"]
            self.assertEqual([b["reply"]["title"] for b in buttons], ["1. తెలుగు", "2. हिंदी", "3. English"])

            # Reporter clicks/replies "1" -> Telugu selected and chats only in Telugu with END command
            sel_te = handle_normalized_whatsapp_event(
                {
                    "event_type": "message",
                    "message_id": "wamid.L2",
                    "sender": "919876543210",
                    "message_type": "text",
                    "text": "1",
                }
            )
            self.assertEqual(sel_te["action"], "LANGUAGE_SELECTED")
            self.assertEqual(sel_te["language"], "te")
            self.assertIn("తెలుగు భాష", sel_te["reply_text"])
            self.assertIn("END", sel_te["reply_text"])
            self.assertNotIn("DONE", sel_te["reply_text"])

            hl_te = process_whatsapp_text("919876543210", "వరంగల్‌లో వర్షం")
            self.assertIn("శీర్షిక సేవ్ చేయబడింది", hl_te["reply_text"])
            self.assertIn("END", hl_te["reply_text"])
            self.assertNotIn("DONE", hl_te["reply_text"])

            # Reporter switches to Hindi using interactive button tap
            lang_cmd = handle_normalized_whatsapp_event(
                {
                    "event_type": "message",
                    "message_id": "wamid.L3",
                    "sender": "919876543210",
                    "message_type": "text",
                    "text": "LANGUAGE",
                }
            )
            self.assertEqual(lang_cmd["action"], "LANGUAGE_PROMPT")

            sel_hi = handle_normalized_whatsapp_event(
                {
                    "event_type": "message",
                    "message_id": "wamid.L4",
                    "sender": "919876543210",
                    "message_type": "interactive",
                    "media_id": "lang_hi",
                    "text": "2. हिंदी",
                }
            )
            self.assertEqual(sel_hi["action"], "LANGUAGE_SELECTED")
            self.assertEqual(sel_hi["language"], "hi")
            self.assertIn("हिंदी भाषा", sel_hi["reply_text"])
            self.assertIn("END", sel_hi["reply_text"])
            self.assertNotIn("DONE", sel_hi["reply_text"])

            status_hi = process_whatsapp_text("919876543210", "STATUS")
            self.assertIn("वर्तमान ड्राफ्ट", status_hi["reply_text"])
            self.assertIn("END", status_hi["reply_text"])

            # Switch to English by replying "LANGUAGE" then "3"
            process_whatsapp_text("919876543210", "LANGUAGE")
            sel_en = process_whatsapp_text("919876543210", "3")
            self.assertEqual(sel_en["language"], "en")
            self.assertIn("English selected!", sel_en["reply_text"])
            self.assertIn("END", sel_en["reply_text"])

    def test_webhook_parser_normalizes_interactive_button_reply(self):
        from core.services.whatsapp_webhook_service import parse_meta_webhook_payload

        msgs, _ = parse_meta_webhook_payload(
            {
                "entry": [
                    {
                        "changes": [
                            {
                                "value": {
                                    "messages": [
                                        {
                                            "from": "919876543210",
                                            "id": "wamid.BTN1",
                                            "timestamp": "1766032200",
                                            "type": "interactive",
                                            "interactive": {
                                                "type": "button_reply",
                                                "button_reply": {"id": "lang_te", "title": "1. తెలుగు"},
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            }
        )
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["message_type"], "interactive")
        self.assertEqual(msgs[0]["media_id"], "lang_te")
        self.assertEqual(msgs[0]["text"], "1. తెలుగు")

    def test_non_reporter_is_blocked_everywhere_and_receives_app_registration_link(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = None
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with (
            patch("core.services.whatsapp_phase2_service.connection", mock_conn),
            patch("core.services.whatsapp_phase2_service.send_whatsapp_message", return_value=(True, 200)) as mock_send,
            patch("core.services.whatsapp_phase2_service.lookup_stored_daily_edition") as mock_pdf,
        ):
            # First unknown contact asks for registered Email ID (with SpotNews app registration link)
            r1 = handle_normalized_whatsapp_event(
                {"event_type": "message", "message_id": "w1", "sender": "919000011111", "message_type": "text", "text": "HI"}
            )
            self.assertFalse(r1["success"])
            self.assertEqual(r1["action"], "EMAIL_PROMPT")
            self.assertIn("play.google.com/store/apps/details?id=com.newscraft.mobile", r1["reply_text"])

            # Invalid email or subsequent unauthorized attempts are strictly blocked with registration link
            for evt in (
                {"event_type": "message", "message_id": "w1b", "sender": "919000011111", "message_type": "text", "text": "notregistered@example.com"},
                {"event_type": "message", "message_id": "w2", "sender": "919000011111", "message_type": "text", "text": "TODAY PDF"},
                {"event_type": "message", "message_id": "w3", "sender": "919000011111", "message_type": "image", "media_id": "m1"},
                {"event_type": "message", "message_id": "w4", "sender": "919000011111", "message_type": "sticker"},
            ):
                res = handle_normalized_whatsapp_event(evt)
                self.assertFalse(res["success"])
                self.assertIn(res["action"], ("UNAUTHORIZED", "EMAIL_PROMPT"))
                self.assertIn("play.google.com/store/apps/details?id=com.newscraft.mobile", res["reply_text"])

            # Explicitly verify unregistered email returns UNAUTHORIZED + register instructions
            r_bad_email = handle_normalized_whatsapp_event(
                {"event_type": "message", "message_id": "w5", "sender": "919000011111", "message_type": "text", "text": "unknown@example.com"}
            )
            self.assertEqual(r_bad_email["action"], "UNAUTHORIZED")
            self.assertIn("register as a reporter", r_bad_email["reply_text"].lower())

        mock_pdf.assert_not_called()
        self.assertEqual(mock_send.call_count, 6)

    def test_first_time_email_reporter_verifies_email_chooses_language_and_remembers_access(self):
        mock_cursor = MagicMock()
        # Call order:
        # 1. profiles by phone -> None
        # 2. profiles by email -> verified reporter row
        # 3. saved verified_email check on subsequent messages -> profiles by phone -> None, profiles by email -> row
        reporter_profile_row = (
            "22222222-2222-4222-8222-222222222222",
            "Sita Reporter",
            "sita@rtiexpress.in",
            "Warangal",
            "Telangana",
            "reporter",
        )
        mock_cursor.fetchone.side_effect = [
            None,                  # msg1 ("HI"): phone lookup -> None -> EMAIL_PROMPT
            None,                  # msg2 (email): phone lookup -> None
            reporter_profile_row,  # msg2 (email): email lookup -> approved reporter
            None,                  # msg3 ("1"): phone lookup -> None
            reporter_profile_row,  # msg3 ("1"): saved verified_email lookup -> approved reporter
            None,                  # msg3 (process_whatsapp_text): phone lookup -> None
            reporter_profile_row,  # msg3 (process_whatsapp_text): saved verified_email lookup -> approved reporter
        ]
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with (
            patch("core.services.whatsapp_phase2_service.connection", mock_conn),
            patch("core.services.whatsapp_phase2_service.send_whatsapp_message", return_value=(True, 200)) as mock_send,
        ):
            r1 = handle_normalized_whatsapp_event(
                {"event_type": "message", "message_id": "m1", "sender": "919111122222", "message_type": "text", "text": "HI"}
            )
            self.assertEqual(r1["action"], "EMAIL_PROMPT")

            r2 = handle_normalized_whatsapp_event(
                {"event_type": "message", "message_id": "m2", "sender": "919111122222", "message_type": "text", "text": "sita@rtiexpress.in"}
            )
            self.assertTrue(r2["authorized"])
            self.assertEqual(r2["action"], "EMAIL_VERIFIED")
            self.assertEqual(mock_send.call_args_list[1][0][1]["type"], "interactive")

            # Subsequent message remembers verified email and picks Telugu ("1")
            r3 = handle_normalized_whatsapp_event(
                {"event_type": "message", "message_id": "m3", "sender": "919111122222", "message_type": "text", "text": "1"}
            )
            self.assertEqual(r3["action"], "LANGUAGE_SELECTED")
            self.assertEqual(r3["language"], "te")
            self.assertIn("తెలుగు భాష", r3["reply_text"])
            self.assertEqual(get_active_draft("919111122222")["verified_email"], "sita@rtiexpress.in")

    def test_reporter_report_command_returns_full_stats_in_chosen_language(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.side_effect = [
            # English run: clippings summary, top story, followers, redeemed, reporter_applications
            (25, 21, 3, 1, 2, 12, 18500, 950, 120, 310, 230),
            ("Warangal Road Repair", 4200),
            (64,),
            (100,),
            ("RTI-HYD-102", "paid", "31-12-2027", "Hyderabad", "Telangana"),
            # Telugu run: same reporter stats formatted in Telugu
            (25, 21, 3, 1, 2, 12, 18500, 950, 120, 310, 230),
            ("వరంగల్ రహదారి", 4200),
            (64,),
            (100,),
            ("RTI-HYD-102", "paid", "31-12-2027", "Hyderabad", "Telangana"),
        ]
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_cursor
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cm

        with (
            patch("core.services.whatsapp_phase2_service.identify_reporter_by_phone", return_value=_sample_reporter()),
            patch("core.services.whatsapp_phase2_service.connection", mock_conn),
        ):
            res_en = process_whatsapp_text("919876543210", "REPORT")
            self.assertTrue(res_en["success"])
            self.assertEqual(res_en["action"], "REPORTER_REPORT")
            self.assertEqual(res_en["report"]["total_clippings"], 25)
            self.assertEqual(res_en["report"]["total_views"], 18500)
            self.assertEqual(res_en["report"]["followers_count"], 64)
            self.assertEqual(res_en["report"]["available_coins"], 142)
            self.assertEqual(res_en["report"]["rupees_value"], 14)
            self.assertIn("Total Clippings: 25", res_en["reply_text"])
            self.assertIn("18,500", res_en["reply_text"])
            self.assertIn("RTI-HYD-102", res_en["reply_text"])
            self.assertIn("Warangal Road Repair", res_en["reply_text"])

            save_active_draft({"sender_phone": "919876543210", "preferred_language": "te"})
            res_te = process_whatsapp_text("919876543210", "REPORT")
            self.assertEqual(res_te["action"], "REPORTER_REPORT")
            self.assertIn("మొత్తం క్లిప్పింగ్స్: 25", res_te["reply_text"])
            self.assertIn("మొత్తం వ్యూస్ (Views): 18,500", res_te["reply_text"])
