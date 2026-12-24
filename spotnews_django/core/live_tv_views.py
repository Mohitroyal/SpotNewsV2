import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
import jwt
from django.db import connection, transaction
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


_LIVE_CONFIG_KEY = "live_tv_config"
_LIVE_CONFIG_LOCK_ID = 918273645
_WEBRTC_URL_RE = re.compile(r"^webrtc://[A-Za-z0-9._-]+$")


def _channel_num(ch_id: Optional[str]) -> int:
    m = re.match(r"^ch(\d+)$", str(ch_id or "").strip(), re.IGNORECASE)
    return int(m.group(1)) if m else 10**9


def _has_playable_stream_dict(ch: Dict[str, Any]) -> bool:
    st = str(ch.get("stream_type") or "hls").strip().lower()
    url = str(ch.get("stream_url") or "").strip()
    fb = str(ch.get("fallback_youtube_url") or "").strip()
    if st == "webrtc":
        return bool(_WEBRTC_URL_RE.match(url) or fb.startswith("https://"))
    if st == "youtube":
        return url.startswith("https://")
    return url.startswith("https://") or fb.startswith("https://")


def _load_live_tv_config_locked(cursor) -> Dict[str, Any]:
    if connection.vendor == "postgresql":
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_LIVE_CONFIG_LOCK_ID])
    cursor.execute(
        "SELECT config_value FROM public.app_config WHERE config_key = %s LIMIT 1",
        [_LIVE_CONFIG_KEY],
    )
    row = cursor.fetchone()
    raw: Any = {}
    if row and row[0]:
        try:
            raw = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return raw


def _save_live_tv_config_locked(cursor, cfg: Dict[str, Any]) -> None:
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cfg["updated_at"] = now_iso
    payload_str = json.dumps(cfg, ensure_ascii=False)
    cursor.execute(
        """
        INSERT INTO public.app_config (config_key, config_value, updated_at)
        VALUES (%s, %s, %s)
        ON CONFLICT (config_key) DO UPDATE
          SET config_value = EXCLUDED.config_value,
              updated_at = EXCLUDED.updated_at
        """,
        [_LIVE_CONFIG_KEY, payload_str, now_iso],
    )


def _broadcast_live_tv_config(cfg: Dict[str, Any]) -> None:
    sb_url = (os.getenv("SUPABASE_URL") or "https://rffrqokpnqoycpozrjuc.supabase.co").strip().rstrip("/")
    sb_key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_ANON_KEY")
        or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InJmZnJxb2twbnFveWNwb3pyanVjIiwicm9sZSI6ImFub24iLCJpYXQiOjE3Nzg5NDE4MjUsImV4cCI6MjA5NDUxNzgyNX0.9BcRAPuhoK1C6SMeUvexABXp5HW2dfEJbdcRT_2FiL4"
    ).strip()
    if not sb_url or not sb_key:
        return
    try:
        httpx.post(
            f"{sb_url}/realtime/v1/api/broadcast",
            headers={
                "apikey": sb_key,
                "Authorization": f"Bearer {sb_key}",
                "Content-Type": "application/json",
            },
            json={
                "messages": [
                    {
                        "topic": "spotnews-live-tv-global",
                        "event": "config-changed",
                        "payload": cfg,
                        "private": False,
                    }
                ]
            },
            timeout=3.5,
        )
    except Exception:
        pass


def _resolve_host_display_name(payload: Dict[str, Any], user_id: str, requested_name: str) -> str:
    if requested_name:
        return requested_name[:80]
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT full_name, first_name, email FROM public.profiles WHERE id = %s LIMIT 1",
                [user_id],
            )
            row = cursor.fetchone()
            if row:
                name = str(row[0] or row[1] or "").strip()
                if name:
                    return name[:80]
                if row[2]:
                    return str(row[2]).split("@")[0][:80]
    except Exception:
        pass
    email = str(payload.get("email") or "").strip()
    if email:
        return email.split("@")[0][:80]
    return "SpotNews Player"


def _apply_channel_to_root(root: Dict[str, Any], ch: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(root)
    out.update(
        {
            "is_live": bool(ch.get("is_live")),
            "stream_type": str(ch.get("stream_type") or "webrtc"),
            "stream_url": str(ch.get("stream_url") or ""),
            "fallback_youtube_url": str(ch.get("fallback_youtube_url") or ""),
            "title_te": str(ch.get("title_te") or "RTI Express లైవ్ టీవీ"),
            "title_en": str(ch.get("title_en") or "RTI Express Live TV"),
            "ticker_te": str(ch.get("ticker_te") or ""),
            "ticker_en": str(ch.get("ticker_en") or ""),
            "poster_url": str(ch.get("poster_url") or ""),
            "category": str(ch.get("category") or "news"),
            "game_name": str(ch.get("game_name") or ""),
            "host_user_id": ch.get("host_user_id"),
            "host_name": ch.get("host_name"),
            "started_at": ch.get("started_at"),
        }
    )
    return out


def _is_verified_live_admin_payload(payload: Optional[Dict[str, Any]]) -> bool:
    if not payload:
        return False
    if _is_verified_superadmin_payload(payload):
        return True

    role = str(payload.get("role") or "").strip().lower()
    if role == "admin":
        return True

    user_id = str(payload.get("sub") or payload.get("user_id") or "").strip()
    if not user_id or user_id.startswith("guest_"):
        return False

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT role FROM public.profiles WHERE id = %s LIMIT 1", [user_id])
            row = cursor.fetchone()
            db_role = str(row[0] or "").strip().lower() if row else ""
            return db_role in ("admin", "superadmin")
    except Exception as exc:
        logger.warning("[LiveTV] Admin DB check failed: %s", exc)
    return False


@csrf_exempt
@require_http_methods(["POST"])
def public_live_start(request):
    """
    Allow only authenticated Admins or Super Admins to publish a live stream (News or Gaming)
    onto an automatically assigned free channel in app_config.
    """
    is_valid, payload, err_resp = authenticate_jwt(request, require_admin=False)
    if not is_valid:
        if err_resp is not None:
            return err_resp
        return JsonResponse({"success": False, "error": "Only Admins and Super Admins can go live."}, status=403)
    if not _is_verified_live_admin_payload(payload):
        return JsonResponse({"success": False, "error": "Only Admins and Super Admins can go live."}, status=403)

    user_id = str((payload or {}).get("sub") or (payload or {}).get("user_id") or "").strip()
    if not user_id or user_id.startswith("guest_"):
        return JsonResponse({"success": False, "error": "Admin account required to go live."}, status=403)

    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        return JsonResponse({"success": False, "error": "Invalid JSON body."}, status=400)

    stream_type = str(body.get("stream_type") or "webrtc").strip().lower()
    if stream_type not in ("webrtc", "hls", "youtube"):
        return JsonResponse({"success": False, "error": "Unsupported stream_type."}, status=400)

    stream_url = str(body.get("stream_url") or "").strip()
    if stream_type == "webrtc":
        if not _WEBRTC_URL_RE.match(stream_url):
            return JsonResponse({"success": False, "error": "Invalid WebRTC room URL."}, status=400)
    elif not stream_url.startswith("https://"):
        return JsonResponse({"success": False, "error": "Stream URL must use HTTPS."}, status=400)

    category = "gaming" if str(body.get("category") or "gaming").strip().lower() == "gaming" else "news"

    game_name = str(body.get("game_name") or "").strip()[:48]
    default_title_en = f"{game_name} Live" if (category == "gaming" and game_name) else ("Gaming Live" if category == "gaming" else "RTI Express Live TV")
    default_title_te = f"{game_name} గేమింగ్ లైవ్" if (category == "gaming" and game_name) else ("గేమింగ్ లైవ్" if category == "gaming" else "RTI Express లైవ్ టీవీ")

    title_en = str(body.get("title_en") or "").strip()[:120] or default_title_en
    title_te = str(body.get("title_te") or "").strip()[:120] or title_en or default_title_te
    ticker_en = str(body.get("ticker_en") or "").strip()[:180]
    ticker_te = str(body.get("ticker_te") or "").strip()[:180]
    host_name = _resolve_host_display_name(payload or {}, user_id, str(body.get("host_name") or "").strip())
    requested_channel_id = str(body.get("channel_id") or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                root = _load_live_tv_config_locked(cursor)
                raw_extras = root.get("channels") if isinstance(root.get("channels"), list) else []

                by_id: Dict[str, Dict[str, Any]] = {}
                for idx, entry in enumerate(raw_extras):
                    if not isinstance(entry, dict):
                        continue
                    cid = str(entry.get("id") or f"ch{idx + 2}").strip()
                    if cid == "ch1":
                        continue
                    by_id[cid] = dict(entry, id=cid)

                ch1_live = bool(root.get("is_live")) and _has_playable_stream_dict(root)
                live_nums = set()
                if ch1_live:
                    live_nums.add(1)
                for cid, entry in by_id.items():
                    if bool(entry.get("is_live")) and _has_playable_stream_dict(entry):
                        live_nums.add(_channel_num(cid))

                target_num: Optional[int] = None
                if requested_channel_id and requested_channel_id != "auto":
                    req_num = _channel_num(requested_channel_id)
                    if req_num == 1:
                        if not ch1_live or str(root.get("host_user_id") or "") == user_id:
                            target_num = 1
                    elif req_num < 10**9:
                        existing = by_id.get(f"ch{req_num}")
                        if not existing or not bool(existing.get("is_live")) or str(existing.get("host_user_id") or "") == user_id:
                            target_num = req_num

                if target_num is None:
                    candidate = 1
                    while candidate in live_nums:
                        candidate += 1
                    target_num = candidate

                assigned_id = f"ch{target_num}"
                new_channel: Dict[str, Any] = {
                    "id": assigned_id,
                    "label_te": f"ఛానల్ {target_num}",
                    "label_en": f"Channel {target_num}",
                    "is_live": True,
                    "stream_type": stream_type,
                    "stream_url": stream_url,
                    "fallback_youtube_url": str(body.get("fallback_youtube_url") or "").strip(),
                    "title_te": title_te,
                    "title_en": title_en,
                    "ticker_te": ticker_te,
                    "ticker_en": ticker_en,
                    "poster_url": "",
                    "category": category,
                    "game_name": game_name,
                    "host_user_id": user_id,
                    "host_name": host_name,
                    "started_at": now_iso,
                }

                if assigned_id == "ch1":
                    next_extras = [
                        c for c in sorted(by_id.values(), key=lambda x: _channel_num(x.get("id")))
                        if bool(c.get("is_live")) and _has_playable_stream_dict(c)
                    ]
                    root = _apply_channel_to_root(root, new_channel)
                    root["channels"] = next_extras
                else:
                    by_id[assigned_id] = new_channel
                    next_extras = [
                        c for c in sorted(by_id.values(), key=lambda x: _channel_num(x.get("id")))
                        if bool(c.get("is_live")) and _has_playable_stream_dict(c)
                    ]
                    if "is_live" not in root:
                        root = _apply_channel_to_root(root, {"is_live": False})
                    root["channels"] = next_extras

                _save_live_tv_config_locked(cursor, root)

        _broadcast_live_tv_config(root)
        return JsonResponse(
            {
                "success": True,
                "assigned_channel_id": assigned_id,
                "config": root,
            }
        )
    except Exception as exc:
        logger.exception("[LiveTV] public_live_start failed: %s", exc)
        return JsonResponse({"success": False, "error": "Could not publish live stream."}, status=500)


@csrf_exempt
@require_http_methods(["POST"])
def public_live_stop(request):
    """Stop an Admin/Super Admin's active live channel (Super Admin can stop any channel)."""
    is_valid, payload, err_resp = authenticate_jwt(request, require_admin=False)
    if not is_valid:
        if err_resp is not None:
            return err_resp
        return JsonResponse({"success": False, "error": "Admin access required."}, status=403)
    if not _is_verified_live_admin_payload(payload):
        return JsonResponse({"success": False, "error": "Admin access required."}, status=403)

    user_id = str((payload or {}).get("sub") or (payload or {}).get("user_id") or "").strip()
    is_super = _is_verified_superadmin_payload(payload)
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        body = {}

    target_channel_id = str(body.get("channel_id") or "").strip()
    target_room_id = str(body.get("room_id") or "").strip()
    target_stream_url = f"webrtc://{target_room_id}" if target_room_id else ""

    def _matches_target(ch_obj: Dict[str, Any], cid: str) -> bool:
        owner = str(ch_obj.get("host_user_id") or "").strip()
        if not is_super and owner != user_id:
            return False
        if target_stream_url:
            return str(ch_obj.get("stream_url") or "").strip() == target_stream_url
        if target_channel_id:
            return cid == target_channel_id
        return owner == user_id

    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                root = _load_live_tv_config_locked(cursor)
                raw_extras = root.get("channels") if isinstance(root.get("channels"), list) else []

                if bool(root.get("is_live")) and _matches_target(root, "ch1"):
                    root["is_live"] = False
                    root["host_user_id"] = None
                    root["host_name"] = None
                    root["started_at"] = None

                kept_extras: List[Dict[str, Any]] = []
                for idx, entry in enumerate(raw_extras):
                    if not isinstance(entry, dict):
                        continue
                    cid = str(entry.get("id") or f"ch{idx + 2}").strip()
                    if cid == "ch1":
                        continue
                    if _matches_target(entry, cid):
                        continue
                    if bool(entry.get("is_live")) and _has_playable_stream_dict(entry):
                        kept_extras.append(dict(entry, id=cid))

                kept_extras.sort(key=lambda x: _channel_num(x.get("id")))
                root["channels"] = kept_extras
                _save_live_tv_config_locked(cursor, root)

        _broadcast_live_tv_config(root)
        return JsonResponse({"success": True, "config": root})
    except Exception as exc:
        logger.exception("[LiveTV] public_live_stop failed: %s", exc)
        return JsonResponse({"success": False, "error": "Could not stop live stream."}, status=500)


_ENGAGE_INIT_LOCK = threading.Lock()
_ENGAGE_TABLES_READY = False
_SAFE_STREAM_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{3,64}$")


def _ensure_live_engagement_tables() -> None:
    global _ENGAGE_TABLES_READY
    if _ENGAGE_TABLES_READY:
        return
    with _ENGAGE_INIT_LOCK:
        if _ENGAGE_TABLES_READY:
            return
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.live_tv_comments (
                        id BIGSERIAL PRIMARY KEY,
                        stream_key TEXT NOT NULL,
                        user_id TEXT,
                        user_name TEXT NOT NULL,
                        avatar_url TEXT,
                        message TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_live_tv_comments_stream ON public.live_tv_comments (stream_key, id DESC)"
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.live_tv_likes (
                        stream_key TEXT PRIMARY KEY,
                        like_count BIGINT NOT NULL DEFAULT 0,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
            else:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS live_tv_comments (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        stream_key TEXT NOT NULL,
                        user_id TEXT,
                        user_name TEXT NOT NULL,
                        avatar_url TEXT,
                        message TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS live_tv_likes (
                        stream_key TEXT PRIMARY KEY,
                        like_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
        _ENGAGE_TABLES_READY = True


def _clean_stream_key(raw: Any) -> str:
    s = str(raw or "").strip()
    return s if _SAFE_STREAM_KEY_RE.match(s) else ""


def _comments_table() -> str:
    return "public.live_tv_comments" if connection.vendor == "postgresql" else "live_tv_comments"


def _likes_table() -> str:
    return "public.live_tv_likes" if connection.vendor == "postgresql" else "live_tv_likes"


@require_http_methods(["GET"])
def live_tv_interactions_state(request):
    """Fetch recent live comments and current like count for a live stream."""
    stream_key = _clean_stream_key(request.GET.get("stream_key"))
    if not stream_key:
        return JsonResponse({"success": False, "error": "Invalid stream_key."}, status=400)

    try:
        _ensure_live_engagement_tables()
        c_table = _comments_table()
        l_table = _likes_table()
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT like_count FROM {l_table} WHERE stream_key = %s LIMIT 1",
                [stream_key],
            )
            like_row = cursor.fetchone()
            like_count = int(like_row[0]) if like_row and like_row[0] is not None else 0

            cursor.execute(
                f"""
                SELECT id, stream_key, user_id, user_name, avatar_url, message, created_at
                FROM {c_table}
                WHERE stream_key = %s
                ORDER BY id DESC
                LIMIT 60
                """,
                [stream_key],
            )
            rows = cursor.fetchall() or []

        comments: List[Dict[str, Any]] = []
        for row in reversed(rows):
            created = row[6]
            created_iso = (
                created.isoformat()
                if hasattr(created, "isoformat")
                else str(created or datetime.now(timezone.utc).isoformat())
            )
            comments.append(
                {
                    "id": str(row[0]),
                    "stream_key": str(row[1]),
                    "user_id": str(row[2] or ""),
                    "user_name": str(row[3] or "Reader"),
                    "avatar_url": str(row[4] or ""),
                    "message": str(row[5] or ""),
                    "created_at": created_iso,
                }
            )

        return JsonResponse(
            {
                "success": True,
                "stream_key": stream_key,
                "like_count": like_count,
                "comments": comments,
            }
        )
    except Exception as exc:
        logger.exception("[LiveTV] interactions_state failed: %s", exc)
        return JsonResponse({"success": False, "error": "Could not load live interactions."}, status=500)


@csrf_exempt
@require_http_methods(["POST"])
def live_tv_post_comment(request):
    """Save a live comment for a live stream and return the persisted comment record."""
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        return JsonResponse({"success": False, "error": "Invalid JSON body."}, status=400)

    stream_key = _clean_stream_key(body.get("stream_key"))
    if not stream_key:
        return JsonResponse({"success": False, "error": "Invalid stream_key."}, status=400)

    message = str(body.get("message") or "").strip()[:300]
    if not message:
        return JsonResponse({"success": False, "error": "Comment cannot be empty."}, status=400)

    user_name = str(body.get("user_name") or "").strip()[:60] or "Viewer"
    user_id = str(body.get("user_id") or "").strip()[:80]
    avatar_url = str(body.get("avatar_url") or "").strip()[:500]
    if avatar_url and not avatar_url.startswith("https://"):
        avatar_url = ""

    # Prefer authenticated user identity when Bearer token is present
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.startswith("Bearer "):
        ok, payload, _ = authenticate_jwt(request, require_admin=False)
        if ok and payload:
            jwt_uid = str(payload.get("sub") or payload.get("user_id") or "").strip()
            if jwt_uid:
                user_id = jwt_uid

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    try:
        _ensure_live_engagement_tables()
        c_table = _comments_table()
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute(
                    f"""
                    INSERT INTO {c_table} (stream_key, user_id, user_name, avatar_url, message, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id, created_at
                    """,
                    [stream_key, user_id, user_name, avatar_url, message, now_iso],
                )
                ins = cursor.fetchone()
                comment_id = str(ins[0])
                created_iso = ins[1].isoformat() if hasattr(ins[1], "isoformat") else now_iso
            else:
                cursor.execute(
                    f"""
                    INSERT INTO {c_table} (stream_key, user_id, user_name, avatar_url, message, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    [stream_key, user_id, user_name, avatar_url, message, now_iso],
                )
                comment_id = str(cursor.lastrowid or int(time.time() * 1000))
                created_iso = now_iso

        return JsonResponse(
            {
                "success": True,
                "comment": {
                    "id": comment_id,
                    "stream_key": stream_key,
                    "user_id": user_id,
                    "user_name": user_name,
                    "avatar_url": avatar_url,
                    "message": message,
                    "created_at": created_iso,
                },
            }
        )
    except Exception as exc:
        logger.exception("[LiveTV] post_comment failed: %s", exc)
        return JsonResponse({"success": False, "error": "Could not post live comment."}, status=500)


@csrf_exempt
@require_http_methods(["POST"])
def live_tv_send_like(request):
    """Atomically increment like count for a live stream."""
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        return JsonResponse({"success": False, "error": "Invalid JSON body."}, status=400)

    stream_key = _clean_stream_key(body.get("stream_key"))
    if not stream_key:
        return JsonResponse({"success": False, "error": "Invalid stream_key."}, status=400)

    try:
        delta = int(body.get("count") or 1)
    except Exception:
        delta = 1
    delta = max(1, min(delta, 25))
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    try:
        _ensure_live_engagement_tables()
        l_table = _likes_table()
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute(
                    f"""
                    INSERT INTO {l_table} (stream_key, like_count, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (stream_key) DO UPDATE
                      SET like_count = {l_table}.like_count + EXCLUDED.like_count,
                          updated_at = EXCLUDED.updated_at
                    RETURNING like_count
                    """,
                    [stream_key, delta, now_iso],
                )
                like_count = int(cursor.fetchone()[0])
            else:
                cursor.execute(
                    f"SELECT like_count FROM {l_table} WHERE stream_key = %s LIMIT 1",
                    [stream_key],
                )
                row = cursor.fetchone()
                new_val = (int(row[0]) if row else 0) + delta
                cursor.execute(
                    f"""
                    INSERT INTO {l_table} (stream_key, like_count, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT(stream_key) DO UPDATE SET like_count = excluded.like_count, updated_at = excluded.updated_at
                    """,
                    [stream_key, new_val, now_iso],
                )
                like_count = new_val

        return JsonResponse({"success": True, "stream_key": stream_key, "like_count": like_count})
    except Exception as exc:
        logger.exception("[LiveTV] send_like failed: %s", exc)
        return JsonResponse({"success": False, "error": "Could not record live like."}, status=500)
