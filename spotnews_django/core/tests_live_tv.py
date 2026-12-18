import json
import os
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.test.client import RequestFactory

from core.live_tv_views import (
    _clear_active_room_cache,
    live_tv_cohost_landing,
    live_tv_studio_end,
    live_tv_studio_status,
    live_tv_whip_offer,
)


class LiveTvStudioViewsTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        _clear_active_room_cache()

    def test_non_superadmin_rejected(self):
        req = self.factory.get("/api/v1/live-tv/studio/status", HTTP_AUTHORIZATION="Bearer dummy")
        with patch("core.live_tv_views.authenticate_jwt", return_value=(True, {"sub": "u1", "role": "admin"}, None)):
            with patch("core.live_tv_views._is_verified_superadmin_payload", return_value=False):
                resp = live_tv_studio_status(req)
        self.assertEqual(resp.status_code, 403)

    def test_status_unconfigured_returns_configured_false(self):
        req = self.factory.get("/api/v1/live-tv/studio/status", HTTP_AUTHORIZATION="Bearer dummy")
        with patch.dict(os.environ, {"VIDEOSDK_API_KEY": "", "VIDEOSDK_SECRET_KEY": ""}, clear=False):
            with patch(
                "core.live_tv_views.authenticate_jwt",
                return_value=(True, {"sub": "sa1", "role": "superadmin"}, None),
            ):
                resp = live_tv_studio_status(req)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertFalse(data["configured"])

    def test_whip_offer_creates_room_proxies_whip_and_starts_hls(self):
        req = self.factory.post(
            "/api/v1/live-tv/studio/whip-offer",
            data=json.dumps({"sdp": "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\n"}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer dummy",
        )
        mock_room = MagicMock()
        mock_room.json.return_value = {"roomId": "abcd-efgh-ijkl"}

        mock_whip = MagicMock()
        mock_whip.status_code = 201
        mock_whip.text = "v=0\r\ns=VideoSdkAnswer\r\n"

        mock_hls = MagicMock()
        mock_hls.json.return_value = {
            "playbackHlsUrl": "https://cdn.videosdk.live/hls/abcd-efgh-ijkl/master.m3u8"
        }

        with patch.dict(
            os.environ,
            {"VIDEOSDK_API_KEY": "sdk-api-key", "VIDEOSDK_SECRET_KEY": "sdk-secret-key-very-long"},
            clear=False,
        ):
            with patch(
                "core.live_tv_views.authenticate_jwt",
                return_value=(True, {"sub": "sa1", "role": "superadmin"}, None),
            ):
                with patch(
                    "core.live_tv_views.httpx.post",
                    side_effect=[mock_room, mock_whip, mock_hls],
                ) as mock_post:
                    resp = live_tv_whip_offer(req)

        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["success"])
        self.assertEqual(data["room_id"], "abcd-efgh-ijkl")
        self.assertEqual(data["sdp_answer"], "v=0\r\ns=VideoSdkAnswer\r\n")
        self.assertEqual(data["playback_url"], "https://cdn.videosdk.live/hls/abcd-efgh-ijkl/master.m3u8")
        self.assertNotIn("sdk-secret-key-very-long", resp.content.decode("utf-8"))
        self.assertEqual(mock_post.call_count, 3)

    def test_studio_end_stops_hls(self):
        req = self.factory.post(
            "/api/v1/live-tv/studio/end",
            data=json.dumps({"room_id": "abcd-efgh-ijkl"}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer dummy",
        )
        mock_end = MagicMock()
        mock_end.status_code = 200
        with patch.dict(
            os.environ,
            {"VIDEOSDK_API_KEY": "sdk-api-key", "VIDEOSDK_SECRET_KEY": "sdk-secret-key-very-long"},
            clear=False,
        ):
            with patch(
                "core.live_tv_views.authenticate_jwt",
                return_value=(True, {"sub": "sa1", "role": "superadmin"}, None),
            ):
                with patch("core.live_tv_views.httpx.post", return_value=mock_end) as mock_post:
                    resp = live_tv_studio_end(req)

        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["stopped"])
        self.assertEqual(mock_post.call_count, 1)

    def test_cohost_landing_renders_safe_html_with_code(self):
        req = self.factory.get("/live/cohost?code=9KQQB6")
        resp = live_tv_cohost_landing(req)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        self.assertIn("9KQQB6", body)
        self.assertIn("spotnews://live/cohost?code=9KQQB6", body)
