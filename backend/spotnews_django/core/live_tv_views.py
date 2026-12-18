import html
import json
import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

import httpx
import jwt
from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .jwt_auth import authenticate_jwt

logger = logging.getLogger(__name__)

_SUPERADMIN_EMAILS = frozenset(
    {
        "mohithroyal16450@gmail.com",
        "baba.journlist@gmail.com",
        "baba.journilist@gmail.com",
    }
)

_VIDEOSDK_API_BASE = "https://api.videosdk.live/v2"

_STUDIO_LOCK = threading.Lock()
_ACTIVE_ROOM_ID: Optional[str] = None
_ACTIVE_PLAYBACK_URL: Optional[str] = None


def _is_verified_superadmin_payload(payload: Optional[Dict[str, Any]]) -> bool:
    if not payload:
        return False

    role = str(payload.get("role") or "").strip().lower()
    if role in ("service_role", "superadmin"):
        return True

    email = str(payload.get("email") or "").strip().lower()
    if email and email in _SUPERADMIN_EMAILS:
        return True

    user_id = str(payload.get("sub") or payload.get("user_id") or "").strip()
    if not user_id or user_id.startswith("guest_"):
        return False

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT role, email FROM public.profiles WHERE id = %s LIMIT 1",
                [user_id],
            )
            row = cursor.fetchone()
            if row:
                db_role = str(row[0] or "").strip().lower()
                db_email = str(row[1] or "").strip().lower()
                if db_role == "superadmin" or db_email in _SUPERADMIN_EMAILS:
                    return True
    except Exception as exc:
        logger.warning("[LiveTV] Superadmin DB check failed: %s", exc)
    return False


def _authenticate_superadmin(
    request,
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[JsonResponse]]:
    is_valid, payload, err_resp = authenticate_jwt(request, require_admin=False)
    if not is_valid:
        if err_resp is not None:
            return False, None, err_resp
        return (
            False,
            None,
            JsonResponse({"success": False, "error": "Authentication required."}, status=401),
        )

    if not _is_verified_superadmin_payload(payload):
        return (
            False,
            None,
            JsonResponse(
                {"success": False, "error": "Super Admin access required for Live TV studio."},
                status=403,
            ),
        )
    return True, payload, None


def _get_videosdk_credentials() -> Tuple[str, str]:
    api_key = (os.getenv("VIDEOSDK_API_KEY") or "").strip()
    secret_key = (os.getenv("VIDEOSDK_SECRET_KEY") or "").strip()
    return api_key, secret_key


def _mint_videosdk_jwt(api_key: str, secret_key: str) -> str:
    now = int(time.time())
    payload = {
        "apikey": api_key,
        "permissions": ["allow_join", "allow_mod"],
        "version": 2,
        "iat": now,
        "exp": now + 7200,
    }
    token = jwt.encode(payload, secret_key, algorithm="HS256")
    return token.decode("utf-8") if isinstance(token, bytes) else str(token)


def _clear_active_room_cache() -> None:
    global _ACTIVE_ROOM_ID, _ACTIVE_PLAYBACK_URL
    with _STUDIO_LOCK:
        _ACTIVE_ROOM_ID = None
        _ACTIVE_PLAYBACK_URL = None


def _create_videosdk_room(sdk_token: str) -> str:
    resp = httpx.post(
        f"{_VIDEOSDK_API_BASE}/rooms",
        headers={
            "Authorization": sdk_token,
            "Content-Type": "application/json",
        },
        json={},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    room_id = str(data.get("roomId") or "").strip()
    if not room_id:
        raise RuntimeError("VideoSDK room creation did not return roomId")
    return room_id


def _start_videosdk_hls(sdk_token: str, room_id: str) -> str:
    body = {
        "roomId": room_id,
        "config": {
            "layout": {
                "type": "GRID",
                "priority": "SPEAKER",
                "gridSize": 1,
            },
            "orientation": "landscape",
            "theme": "DARK",
            "mode": "video-and-audio",
            "quality": "high",
        },
    }
    resp = httpx.post(
        f"{_VIDEOSDK_API_BASE}/hls/start",
        headers={
            "Authorization": sdk_token,
            "Content-Type": "application/json",
        },
        json=body,
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json() or {}
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    playback_url = str(
        data.get("playbackHlsUrl")
        or data.get("downstreamUrl")
        or nested.get("playbackHlsUrl")
        or nested.get("downstreamUrl")
        or ""
    ).strip()
    if not playback_url:
        raise RuntimeError("VideoSDK HLS start did not return playbackHlsUrl")
    return playback_url


@csrf_exempt
@require_http_methods(["GET"])
def live_tv_studio_status(request):
    """Return VideoSDK studio readiness and current room status for Super Admin."""
    ok, _, err_resp = _authenticate_superadmin(request)
    if not ok:
        return err_resp

    api_key, secret_key = _get_videosdk_credentials()
    if not api_key or not secret_key:
        return JsonResponse(
            {
                "success": True,
                "configured": False,
                "provider": "videosdk",
                "message": "Add VIDEOSDK_API_KEY and VIDEOSDK_SECRET_KEY in Render environment variables.",
            }
        )

    with _STUDIO_LOCK:
        active_room = _ACTIVE_ROOM_ID
        active_url = _ACTIVE_PLAYBACK_URL

    return JsonResponse(
        {
            "success": True,
            "configured": True,
            "provider": "videosdk",
            "room_id": active_room,
            "is_active": bool(active_room and active_url),
            "playback_url": active_url or "",
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
def live_tv_whip_offer(request):
    """
    Create a VideoSDK room, proxy the Super Admin's WebRTC WHIP SDP offer to VideoSDK,
    and start adaptive HLS packaging for all viewers. Zero media packets traverse Django,
    and VIDEOSDK_API_KEY / VIDEOSDK_SECRET_KEY stay strictly on the server.
    """
    global _ACTIVE_ROOM_ID, _ACTIVE_PLAYBACK_URL

    ok, _, err_resp = _authenticate_superadmin(request)
    if not ok:
        return err_resp

    api_key, secret_key = _get_videosdk_credentials()
    if not api_key or not secret_key:
        return JsonResponse(
            {
                "success": False,
                "error": "VIDEOSDK_API_KEY and VIDEOSDK_SECRET_KEY are not configured on Render yet.",
            },
            status=503,
        )

    content_type = (request.content_type or "").lower()
    sdp_offer = ""
    if "application/sdp" in content_type or content_type.startswith("text/"):
        sdp_offer = request.body.decode("utf-8", errors="ignore").strip()
    else:
        try:
            body = json.loads(request.body.decode("utf-8") or "{}")
            sdp_offer = str(body.get("sdp") or "").strip()
        except Exception:
            return JsonResponse({"success": False, "error": "Invalid JSON payload."}, status=400)

    if not sdp_offer or "v=0" not in sdp_offer:
        return JsonResponse({"success": False, "error": "Valid WebRTC SDP offer is required."}, status=400)

    try:
        sdk_token = _mint_videosdk_jwt(api_key, secret_key)
        room_id = _create_videosdk_room(sdk_token)

        whip_resp = httpx.post(
            f"{_VIDEOSDK_API_BASE}/whip",
            params={"roomId": room_id, "participantId": "spotnews_superadmin"},
            content=sdp_offer.encode("utf-8"),
            headers={
                "Authorization": sdk_token,
                "Content-Type": "application/sdp",
            },
            follow_redirects=True,
            timeout=15.0,
        )

        if whip_resp.status_code not in (200, 201):
            logger.warning("[LiveTV] VideoSDK WHIP rejected (%s): %s", whip_resp.status_code, whip_resp.text[:250])
            return JsonResponse(
                {
                    "success": False,
                    "error": f"VideoSDK WHIP ingest rejected the offer ({whip_resp.status_code}).",
                },
                status=502,
            )

        # Trigger HLS packaging for the active room
        try:
            playback_url = _start_videosdk_hls(sdk_token, room_id)
        except httpx.HTTPStatusError as hls_exc:
            # Brief retry in case WHIP session registration takes a moment
            if hls_exc.response.status_code in (400, 404, 409):
                time.sleep(1.2)
                playback_url = _start_videosdk_hls(sdk_token, room_id)
            else:
                raise

        with _STUDIO_LOCK:
            _ACTIVE_ROOM_ID = room_id
            _ACTIVE_PLAYBACK_URL = playback_url

        return JsonResponse(
            {
                "success": True,
                "provider": "videosdk",
                "room_id": room_id,
                "stream_id": room_id,
                "playback_url": playback_url,
                "sdp_answer": whip_resp.text,
            }
        )
    except httpx.TimeoutException:
        return JsonResponse(
            {"success": False, "error": "Timed out connecting to VideoSDK streaming servers."},
            status=504,
        )
    except httpx.HTTPStatusError as exc:
        logger.warning("[LiveTV] VideoSDK API HTTP error %s: %s", exc.response.status_code, exc.response.text[:200])
        return JsonResponse(
            {
                "success": False,
                "error": f"VideoSDK API error ({exc.response.status_code}). Check VIDEOSDK_API_KEY and VIDEOSDK_SECRET_KEY.",
            },
            status=502,
        )
    except Exception as exc:
        logger.exception("[LiveTV] VideoSDK WHIP/HLS error: %s", exc)
        return JsonResponse(
            {"success": False, "error": "Failed to start Live TV WebRTC broadcast."},
            status=502,
        )


@csrf_exempt
@require_http_methods(["POST"])
def live_tv_studio_end(request):
    """Stop active VideoSDK HLS packaging cleanly when Super Admin ends broadcast."""
    global _ACTIVE_ROOM_ID, _ACTIVE_PLAYBACK_URL

    ok, _, err_resp = _authenticate_superadmin(request)
    if not ok:
        return err_resp

    api_key, secret_key = _get_videosdk_credentials()
    room_id = ""
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
        room_id = str(body.get("room_id") or "").strip()
    except Exception:
        room_id = ""

    with _STUDIO_LOCK:
        target_room = room_id or _ACTIVE_ROOM_ID or ""
        _ACTIVE_ROOM_ID = None
        _ACTIVE_PLAYBACK_URL = None

    if not api_key or not secret_key or not target_room:
        return JsonResponse({"success": True, "stopped": False})

    try:
        sdk_token = _mint_videosdk_jwt(api_key, secret_key)
        httpx.post(
            f"{_VIDEOSDK_API_BASE}/hls/end",
            headers={
                "Authorization": sdk_token,
                "Content-Type": "application/json",
            },
            json={"roomId": target_room},
            timeout=10.0,
        )
        return JsonResponse({"success": True, "stopped": True, "room_id": target_room})
    except Exception as exc:
        logger.warning("[LiveTV] VideoSDK HLS end warning: %s", exc)
        return JsonResponse({"success": True, "stopped": False, "room_id": target_room})


@require_http_methods(["GET"])
def live_tv_cohost_landing(request):
    """
    Fallback HTML invite landing page for https://spotnewsv2-ew09.onrender.com/live/cohost?code=XXXXXX
    so opening the link in a mobile browser launches SpotNews Co-Host Studio cleanly instead of 404.
    """
    raw_code = str(request.GET.get("code") or "").strip().upper()
    clean_code = "".join(ch for ch in raw_code if ch.isalnum())[:12]
    safe_code = html.escape(clean_code)
    intent_url = (
        f"intent://live/cohost?code={safe_code}#Intent;scheme=spotnews;package=com.newscraft.mobile;end"
        if safe_code
        else "intent://live/cohost#Intent;scheme=spotnews;package=com.newscraft.mobile;end"
    )
    scheme_url = f"spotnews://live/cohost?code={safe_code}" if safe_code else "spotnews://live/cohost"
    play_url = "https://play.google.com/store/apps/details?id=com.newscraft.mobile"

    body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>RTI Express Live Studio — Join as Co-Host</title>
  <meta property="og:title" content="Join RTI Express Live TV Studio" />
  <meta property="og:description" content="Co-Host Studio Code: {safe_code or 'Open SpotNews'}" />
  <style>
    body {{ font-family: system-ui,-apple-system,sans-serif; margin:0; background:#EEF3F8; color:#0F172A; display:flex; align-items:center; justify-content:center; min-height:100vh; padding:20px; box-sizing:border-box; }}
    .card {{ max-width:420px; width:100%; background:#fff; border-radius:24px; padding:28px 22px; box-shadow:0 12px 32px rgba(11,78,162,0.14); text-align:center; border:1px solid #D9E5F2; }}
    .badge {{ display:inline-block; background:#E11D2E; color:#fff; font-weight:800; font-size:12px; padding:5px 12px; border-radius:999px; letter-spacing:0.6px; text-transform:uppercase; }}
    h1 {{ font-size:21px; margin:14px 0 6px; color:#0B4EA2; }}
    p {{ font-size:14px; color:#475569; margin:0 0 18px; line-height:1.5; }}
    .code {{ font-size:28px; font-weight:900; letter-spacing:4px; color:#0B4EA2; background:#EFF6FF; border:2px dashed #93C5FD; border-radius:16px; padding:12px 16px; margin-bottom:18px; }}
    .btn {{ display:block; width:100%; box-sizing:border-box; text-decoration:none; background:#E11D2E; color:#fff; font-weight:800; font-size:15px; padding:14px; border-radius:14px; margin-bottom:10px; }}
    .btn2 {{ display:block; width:100%; box-sizing:border-box; text-decoration:none; background:#0B4EA2; color:#fff; font-weight:700; font-size:13px; padding:11px; border-radius:12px; }}
  </style>
</head>
<body>
  <div class="card">
    <span class="badge">RTI Express Live TV</span>
    <h1>Join Live Debate as Co-Host</h1>
    <p>Tap below to open SpotNews directly into the Live Studio screen.</p>
    {f'<div class="code">{safe_code}</div>' if safe_code else ''}
    <a class="btn" href="{intent_url}">Open SpotNews Co-Host Studio</a>
    <a class="btn2" href="{play_url}">Download SpotNews on Play Store</a>
  </div>
  <script>
    setTimeout(function() {{
      window.location.href = {json.dumps(scheme_url)};
    }}, 250);
  </script>
</body>
</html>"""
    return HttpResponse(body, content_type="text/html; charset=utf-8")
