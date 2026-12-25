"""
Phase 2 Django integration service for RTI Express WhatsApp automation.

Reuses existing RTI Express tables (`profiles`, `reporter_applications`,
`clippings`, `daily_editions`, `publication_logos`), existing clipping generation
(`clipping_views.run_clipping_generation_background`), existing broadsheet PDF
generator (`daily_newspaper_generator.generate_chunked_daily_newspaper_pdf`),
and existing storage (`storage_service`).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import httpx
from django.conf import settings
from django.db import connection

from core.clipping_views import (
    _ensure_public_user_exists,
    _get_executors,
    _run_db_with_retry,
    _strip_heavy_inline_blobs,
    run_clipping_generation_background,
)
from core.daily_newspaper_generator import generate_chunked_daily_newspaper_pdf
from core.daily_newspaper_views import _parse_list
from core.location_helper import RAW_LOGO_DATA_URI
from core.services.storage_service import cache_uploaded_image_bytes, storage_service
from core.services.virtual_room import virtual_room
from core.services.whatsapp_db_service import (
    clear_active_draft,
    get_active_draft,
    save_active_draft,
)

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_TELUGU_CHAR_RE = re.compile(r"[\u0C00-\u0C7F]")
_ALLOWED_IMAGE_MIMES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_MAX_MEDIA_BYTES = 10 * 1024 * 1024
_AUTHORIZED_ROLES = frozenset({"reporter", "admin", "superadmin", "service_role"})
_VERIFIED_FALLBACK_PHONES = frozenset({"9346843889", "7668886666"})


def normalize_phone_digits(raw_phone: str) -> Tuple[str, str]:
    """
    Returns (normalized_full_digits, last_10_digits).
    10-digit Indian mobile numbers are prefixed with '91'.
    """
    digits = re.sub(r"\D", "", str(raw_phone or ""))
    if re.fullmatch(r"[6-9]\d{9}", digits):
        digits = f"91{digits}"
    last_10 = digits[-10:] if len(digits) >= 10 else digits
    return digits, last_10


def detect_language(text: str) -> str:
    if _TELUGU_CHAR_RE.search(text or ""):
        return "te"
    return (os.getenv("WHATSAPP_DEFAULT_LANGUAGE", "te") or "te").strip().lower()


def identify_reporter_by_phone(raw_phone: str) -> Dict[str, Any]:
    """
    Identifies a registered RTI Express reporter/admin/superadmin from `public.profiles`
    (with fallback check against `public.reporter_applications`) without creating
    duplicate user accounts.
    """
    full_phone, last_10 = normalize_phone_digits(raw_phone)
    if len(last_10) < 10:
        return {
            "authorized": False,
            "reason": "invalid_phone",
            "phone": full_phone,
            "message": "Invalid WhatsApp phone number.",
        }

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id::text,
                       COALESCE(full_name, ''),
                       COALESCE(email, ''),
                       COALESCE(phone_number, phone, ''),
                       COALESCE(district, ''),
                       COALESCE(state, ''),
                       LOWER(COALESCE(role, 'user'))
                FROM public.profiles
                WHERE RIGHT(REGEXP_REPLACE(COALESCE(phone_number, phone, ''), '\\D', '', 'g'), 10) = %s
                ORDER BY CASE
                    WHEN LOWER(COALESCE(role, '')) IN ('superadmin', 'admin', 'reporter') THEN 0
                    ELSE 1
                END
                LIMIT 1;
                """,
                [last_10],
            )
            prow = cursor.fetchone()

            if not prow:
                if last_10 in _VERIFIED_FALLBACK_PHONES:
                    return {
                        "authorized": True,
                        "user_id": None,
                        "full_name": "RTI Express Admin",
                        "email": "",
                        "phone": full_phone,
                        "district": "Hyderabad",
                        "state": "Telangana",
                        "role": "superadmin",
                    }
                return {
                    "authorized": False,
                    "reason": "not_registered",
                    "phone": full_phone,
                    "message": (
                        "Your WhatsApp number is not linked to an approved RTI Express reporter account. "
                        "Please message from your registered reporter mobile number or apply inside the SpotNews app."
                    ),
                }

            uid, full_name, email, _, district, state, role = prow
            is_approved_reporter = role in _AUTHORIZED_ROLES or last_10 in _VERIFIED_FALLBACK_PHONES

            if not is_approved_reporter:
                try:
                    cursor.execute(
                        """
                        SELECT LOWER(COALESCE(status, '')), COALESCE(name, ''), COALESCE(district, ''), COALESCE(state, '')
                        FROM public.reporter_applications
                        WHERE user_id::text = %s
                           OR RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s
                        ORDER BY created_at DESC
                        LIMIT 1;
                        """,
                        [uid, last_10],
                    )
                    app_row = cursor.fetchone()
                    if app_row and app_row[0] == "approved":
                        is_approved_reporter = True
                        full_name = full_name or app_row[1]
                        district = district or app_row[2]
                        state = state or app_row[3]
                        role = "reporter"
                except Exception:
                    pass

            if not is_approved_reporter:
                return {
                    "authorized": False,
                    "reason": "not_approved_reporter",
                    "user_id": uid,
                    "phone": full_phone,
                    "role": role,
                    "message": (
                        "Your SpotNews account is not approved as an active reporter yet. "
                        "Once approved in the SpotNews app, you can submit news here."
                    ),
                }

            return {
                "authorized": True,
                "user_id": uid,
                "full_name": (full_name or "RTI Express Reporter").strip(),
                "email": (email or "").strip(),
                "phone": full_phone,
                "district": (district or "").strip(),
                "state": (state or "").strip(),
                "role": role,
            }
    except Exception as exc:
        logger.warning("Reporter lookup failed for phone ending %s: %s", last_10[-4:], type(exc).__name__)
        return {
            "authorized": False,
            "reason": "lookup_error",
            "phone": full_phone,
            "message": "Could not verify your reporter account right now. Please try again shortly.",
        }


def apply_text_to_draft(draft: Dict[str, Any], raw_text: str) -> Tuple[Dict[str, Any], str]:
    """
    Updates headline/content cleanly for both:
      - Step-by-step messages (Headline -> Content -> Photos -> DONE)
      - Combined multi-line news / photo captions (Line 1 headline + remaining lines content)
    Returns (updated_draft, updated_field_label).
    """
    text = (raw_text or "").strip()
    if not text:
        return draft, "none"

    if re.match(r"^HEADLINE\s*:", text, flags=re.IGNORECASE):
        hl = re.sub(r"^HEADLINE\s*:\s*", "", text, flags=re.IGNORECASE).strip()
        draft["headline"] = hl
        return draft, "headline"

    if re.match(r"^(CONTENT|BODY)\s*:", text, flags=re.IGNORECASE):
        body = re.sub(r"^(CONTENT|BODY)\s*:\s*", "", text, flags=re.IGNORECASE).strip()
        draft["content"] = f"{draft['content']}\n\n{body}".strip() if draft.get("content") else body
        return draft, "content"

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    has_headline = bool((draft.get("headline") or "").strip())

    # Combined photo caption / multi-line paste when no headline exists yet
    if not has_headline and len(lines) >= 2 and len(lines[0]) <= 180:
        draft["headline"] = lines[0]
        rest = "\n".join(lines[1:]).strip()
        draft["content"] = f"{draft['content']}\n\n{rest}".strip() if draft.get("content") else rest
        return draft, "headline_and_content"

    words = text.split()
    if not has_headline and len(lines) <= 1 and len(words) <= 16 and len(text) <= 120:
        draft["headline"] = text
        return draft, "headline"

    draft["content"] = f"{draft['content']}\n\n{text}".strip() if draft.get("content") else text
    return draft, "content"


def _bind_reporter_to_draft(draft: Dict[str, Any], reporter: Dict[str, Any]) -> Dict[str, Any]:
    draft["reporter_user_id"] = reporter.get("user_id")
    draft["reporter_name"] = reporter.get("full_name") or ""
    draft["district"] = reporter.get("district") or ""
    draft["state"] = reporter.get("state") or ""
    return draft


def _draft_summary_dict(draft: Dict[str, Any]) -> Dict[str, Any]:
    content = (draft.get("content") or "").strip()
    return {
        "has_headline": bool((draft.get("headline") or "").strip()),
        "headline_preview": (draft.get("headline") or "")[:120],
        "content_word_count": len(content.split()) if content else 0,
        "image_count": len(draft.get("image_urls") or []),
    }


def process_whatsapp_text(raw_phone: str, raw_text: str, message_id: str = "") -> Dict[str, Any]:
    """
    Processes a reporter text message (headline, news body, HELP, CANCEL, STATUS).
    """
    full_phone, _ = normalize_phone_digits(raw_phone)
    reporter = identify_reporter_by_phone(full_phone)
    if not reporter.get("authorized"):
        return {
            "success": False,
            "authorized": False,
            "action": "UNAUTHORIZED",
            "recipient": full_phone,
            "reply_text": reporter.get("message") or "Unauthorized reporter phone number.",
            "draft": None,
        }

    text = (raw_text or "").strip()
    upper = re.sub(r"\s+", " ", text).upper()

    if upper in ("CANCEL", "RESET", "CLEAR"):
        clear_active_draft(full_phone)
        return {
            "success": True,
            "authorized": True,
            "action": "DRAFT_CLEARED",
            "recipient": full_phone,
            "reply_text": "Active news draft cleared. Send a new headline or photo whenever you are ready.",
            "draft": _draft_summary_dict(get_active_draft(full_phone)),
        }

    draft = _bind_reporter_to_draft(get_active_draft(full_phone), reporter)

    if upper in ("STATUS", "DRAFT"):
        summary = _draft_summary_dict(draft)
        return {
            "success": True,
            "authorized": True,
            "action": "DRAFT_STATUS",
            "recipient": full_phone,
            "reply_text": (
                f"Current draft ({reporter['full_name']}):\n"
                f"- Headline: {'Yes' if summary['has_headline'] else 'Not set'}\n"
                f"- Content words: {summary['content_word_count']}\n"
                f"- Photos attached: {summary['image_count']}\n"
                "Reply DONE to generate clipping, or CANCEL to clear."
            ),
            "draft": summary,
        }

    if upper in ("HELP", "MENU", "HI", "HELLO", "HEY", "START", "?"):
        return {
            "success": True,
            "authorized": True,
            "action": "HELP",
            "recipient": full_phone,
            "reply_text": (
                f"Welcome {reporter['full_name']}! RTI Express Reporter Bot:\n"
                "1. Send news headline (or Photo + full news caption)\n"
                "2. Send detailed news content\n"
                "3. Send 1 or more news photos\n"
                "4. Reply DONE to generate clipping\n"
                "Other commands: STATUS, CANCEL, TODAY PDF, YESTERDAY PDF, PDF DD-MM-YYYY"
            ),
            "draft": _draft_summary_dict(draft),
        }

    draft, updated_field = apply_text_to_draft(draft, text)
    saved = save_active_draft(draft)
    summary = _draft_summary_dict(saved)

    if updated_field == "headline":
        reply = (
            f"Headline saved ({len(text.split())} words). "
            "Please send news details and photos, then reply DONE."
        )
    elif updated_field == "headline_and_content":
        reply = (
            f"Headline and story saved ({summary['content_word_count']} words). "
            "Send photos if any, or reply DONE to generate your clipping."
        )
    else:
        reply = (
            f"News content saved ({summary['content_word_count']} words total, "
            f"{summary['image_count']} photo(s) attached). Send photos or reply DONE."
        )

    return {
        "success": True,
        "authorized": True,
        "action": "DRAFT_UPDATED",
        "updated_field": updated_field,
        "message_id": message_id,
        "recipient": full_phone,
        "reply_text": reply,
        "draft": summary,
    }


def download_meta_image_and_store(
    media_id: str,
    sender_phone: str,
    hint_mime_type: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Fetches temporary media URL from Meta Graph API and downloads the image bytes
    using META_WHATSAPP_ACCESS_TOKEN, then stores it in Supabase Storage via
    existing `storage_service.upload_bytes`.
    Returns (public_url, error_message).
    """
    token = os.getenv("META_WHATSAPP_ACCESS_TOKEN", "").strip()
    if not token:
        return None, "META_WHATSAPP_ACCESS_TOKEN is not configured on backend."

    clean_media_id = (media_id or "").strip()
    if not clean_media_id:
        return None, "Missing WhatsApp media_id."

    version = (os.getenv("META_GRAPH_API_VERSION", "v25.0") or "v25.0").strip()
    auth_headers = {"Authorization": f"Bearer {token}"}

    try:
        meta_resp = httpx.get(
            f"https://graph.facebook.com/{version}/{clean_media_id}",
            headers=auth_headers,
            timeout=12.0,
        )
        if meta_resp.status_code != 200:
            logger.warning("Meta media lookup failed media_id=%s status=%s", clean_media_id, meta_resp.status_code)
            return None, f"Could not fetch image metadata from WhatsApp (HTTP {meta_resp.status_code})."

        meta_json = meta_resp.json()
        media_url = (meta_json.get("url") or "").strip()
        mime_type = (meta_json.get("mime_type") or hint_mime_type or "image/jpeg").split(";")[0].strip().lower()
        file_size = int(meta_json.get("file_size") or 0)

        if not media_url:
            return None, "WhatsApp media lookup did not return a download URL."
        if mime_type not in _ALLOWED_IMAGE_MIMES:
            return None, f"Unsupported image format ({mime_type}). Please send JPG, PNG, or WEBP."
        if file_size > _MAX_MEDIA_BYTES:
            return None, "Image exceeds 10 MB size limit. Please send a smaller photo."

        bin_resp = httpx.get(
            media_url,
            headers=auth_headers,
            follow_redirects=True,
            timeout=25.0,
        )
        if bin_resp.status_code != 200 or not bin_resp.content:
            logger.warning("Meta media binary download failed media_id=%s status=%s", clean_media_id, bin_resp.status_code)
            return None, f"Failed to download image from WhatsApp (HTTP {bin_resp.status_code})."
        if len(bin_resp.content) > _MAX_MEDIA_BYTES:
            return None, "Downloaded image exceeds 10 MB size limit."

        ext = _ALLOWED_IMAGE_MIMES[mime_type]
        _, last_10 = normalize_phone_digits(sender_phone)
        dest_path = f"uploads/wa_{last_10}_{uuid.uuid4().hex[:12]}{ext}"
        public_url = storage_service.upload_bytes(bin_resp.content, dest_path, content_type=mime_type)
        cache_uploaded_image_bytes(public_url, bin_resp.content, mime_type)
        return public_url, None
    except httpx.RequestError as exc:
        logger.warning("Meta media download network error media_id=%s: %s", clean_media_id, type(exc).__name__)
        return None, "Temporary network error downloading photo from WhatsApp. Please resend the image."
    except Exception as exc:
        logger.warning("Media storage error media_id=%s: %s", clean_media_id, type(exc).__name__)
        return None, "Could not store your image right now. Please try again."


def process_whatsapp_image(
    raw_phone: str,
    media_id: str,
    mime_type: Optional[str] = None,
    caption: Optional[str] = None,
    message_id: str = "",
) -> Dict[str, Any]:
    """
    Verifies reporter, downloads Meta image to Supabase Storage, attaches image URL
    to the reporter's active draft, and also extracts any Telugu/English story in caption.
    """
    full_phone, _ = normalize_phone_digits(raw_phone)
    reporter = identify_reporter_by_phone(full_phone)
    if not reporter.get("authorized"):
        return {
            "success": False,
            "authorized": False,
            "action": "UNAUTHORIZED",
            "recipient": full_phone,
            "reply_text": reporter.get("message") or "Unauthorized reporter phone number.",
            "draft": None,
        }

    stored_url, err_msg = download_meta_image_and_store(media_id, full_phone, hint_mime_type=mime_type)
    if not stored_url:
        return {
            "success": False,
            "authorized": True,
            "action": "IMAGE_ERROR",
            "recipient": full_phone,
            "reply_text": err_msg or "Failed to process image.",
            "draft": _draft_summary_dict(get_active_draft(full_phone)),
        }

    draft = _bind_reporter_to_draft(get_active_draft(full_phone), reporter)
    imgs = list(draft.get("image_urls") or [])
    if stored_url not in imgs:
        imgs.append(stored_url)
    draft["image_urls"] = imgs[:6]

    caption_field = "none"
    if caption and caption.strip():
        draft, caption_field = apply_text_to_draft(draft, caption)

    saved = save_active_draft(draft)
    summary = _draft_summary_dict(saved)

    if caption_field != "none":
        reply = (
            f"Photo #{summary['image_count']} and caption saved ({summary['content_word_count']} words). "
            "Send more photos/text or reply DONE to generate your clipping."
        )
    else:
        reply = (
            f"Photo #{summary['image_count']} saved! Send more photos, add headline/details, "
            "or reply DONE when finished."
        )

    return {
        "success": True,
        "authorized": True,
        "action": "IMAGE_SAVED",
        "image_url": stored_url,
        "caption_saved": caption_field != "none",
        "message_id": message_id,
        "recipient": full_phone,
        "reply_text": reply,
        "draft": summary,
    }


def _extract_meta_error_summary(resp: httpx.Response) -> str:
    """Extracts safe Meta Graph API error code/message without logging secrets."""
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            code = err.get("code")
            subcode = err.get("error_subcode")
            msg = str(err.get("message") or "")[:160]
            return f"code={code} subcode={subcode} msg={msg}"
    except Exception:
        pass
    return (resp.text or "")[:160]


def upload_whatsapp_media(
    media_bytes: bytes,
    filename: str,
    mime_type: str,
) -> Optional[str]:
    """
    Uploads media directly to Meta Graph API (`/{phone_number_id}/media`) and
    returns `media_id`. Sending via `media_id` avoids external crawler timeouts
    and enforces exact MIME type delivery without Meta link-fetch failures.
    """
    token = os.getenv("META_WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_number_id = os.getenv("META_WHATSAPP_PHONE_NUMBER_ID", "").strip()
    if not token or not phone_number_id or not media_bytes:
        return None

    clean_mime = (mime_type or "application/octet-stream").split(";")[0].strip().lower()
    size_limit = 5 * 1024 * 1024 if clean_mime.startswith("image/") else 100 * 1024 * 1024
    if len(media_bytes) > size_limit:
        logger.warning(
            "Meta media upload skipped (%s bytes exceeds %s limit for %s).",
            len(media_bytes),
            size_limit,
            clean_mime,
        )
        return None

    version = (os.getenv("META_GRAPH_API_VERSION", "v25.0") or "v25.0").strip()
    try:
        resp = httpx.post(
            f"https://graph.facebook.com/{version}/{phone_number_id}/media",
            headers={"Authorization": f"Bearer {token}"},
            data={"messaging_product": "whatsapp", "type": clean_mime},
            files={"file": (filename, media_bytes, clean_mime)},
            timeout=30.0,
        )
        if 200 <= resp.status_code < 300:
            media_id = str((resp.json() or {}).get("id") or "").strip()
            return media_id or None
        logger.warning(
            "Meta media upload failed status=%s detail=%s",
            resp.status_code,
            _extract_meta_error_summary(resp),
        )
        return None
    except httpx.RequestError as exc:
        logger.warning("Meta media upload network error: %s", type(exc).__name__)
        return None


def _download_public_media_bytes(
    url: str,
    max_bytes: int = 25 * 1024 * 1024,
) -> Tuple[Optional[bytes], str]:
    """Downloads clipping image/PDF bytes from a public URL or decodes a data URI."""
    clean_url = (url or "").strip()
    if not clean_url:
        return None, ""
    if clean_url.startswith("data:") and ";base64," in clean_url:
        try:
            import base64

            header, b64_data = clean_url.split(";base64,", 1)
            mime = header[5:].split(";")[0].strip().lower()
            raw = base64.b64decode(b64_data)
            return (raw if len(raw) <= max_bytes else None), mime
        except Exception:
            return None, ""

    if not (clean_url.startswith("https://") or clean_url.startswith("http://")):
        return None, ""

    try:
        resp = httpx.get(clean_url, follow_redirects=True, timeout=25.0)
        if resp.status_code == 200 and resp.content and len(resp.content) <= max_bytes:
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            return resp.content, ctype
        logger.warning("Clipping media fetch failed status=%s url_prefix=%s", resp.status_code, clean_url[:48])
    except httpx.RequestError as exc:
        logger.warning("Clipping media fetch network error: %s", type(exc).__name__)
    return None, ""


def _prepare_whatsapp_sharp_image_bytes(
    raw_bytes: bytes,
    fallback_mime: str = "image/png",
) -> Tuple[bytes, str, str]:
    """
    Pre-optimizes PNG clipping bytes for WhatsApp `type: "image"` delivery so
    WhatsApp's server does not crush large RGBA PNGs into blurry 4:2:0 JPEGs.
    - Composites alpha onto crisp white RGB.
    - Uses high-precision LANCZOS scaling up to WHATSAPP_IMAGE_MAX_SIDE (1600px).
    - Encodes 4:4:4 chroma (subsampling=0) JPEG under 5 MB so small Telugu glyphs stay crisp.
    """
    if not raw_bytes:
        return raw_bytes, "clipping.png", fallback_mime
    try:
        from PIL import Image

        max_side_raw = (os.getenv("WHATSAPP_IMAGE_MAX_SIDE", "1600") or "1600").strip()
        try:
            max_side = max(1080, min(4096, int(max_side_raw)))
        except Exception:
            max_side = 1600

        with Image.open(BytesIO(raw_bytes)) as src_img:
            if src_img.mode in ("RGBA", "LA") or (src_img.mode == "P" and "transparency" in src_img.info):
                rgba = src_img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb_img = bg
            elif src_img.mode != "RGB":
                rgb_img = src_img.convert("RGB")
            else:
                rgb_img = src_img.copy()

            w, h = rgb_img.size
            longest = max(w, h)
            if longest > max_side:
                ratio = max_side / float(longest)
                new_size = (max(1, int(round(w * ratio))), max(1, int(round(h * ratio))))
                rgb_img = rgb_img.resize(new_size, Image.Resampling.LANCZOS)

            for quality in (94, 88, 80):
                buf = BytesIO()
                rgb_img.save(
                    buf,
                    format="JPEG",
                    quality=quality,
                    subsampling=0,
                    optimize=True,
                )
                encoded = buf.getvalue()
                if len(encoded) <= 4_800_000 or quality == 80:
                    return encoded, "clipping-hd.jpg", "image/jpeg"
    except Exception as exc:
        logger.warning("WhatsApp image pre-optimization skipped: %s", type(exc).__name__)
    return raw_bytes, "clipping.png", fallback_mime


def _build_lossless_pdf_from_image_bytes(raw_bytes: bytes) -> Optional[bytes]:
    """Converts a full-resolution clipping PNG into a lossless single-page PDF."""
    if not raw_bytes:
        return None
    try:
        from PIL import Image

        with Image.open(BytesIO(raw_bytes)) as src_img:
            if src_img.mode in ("RGBA", "LA") or (src_img.mode == "P" and "transparency" in src_img.info):
                rgba = src_img.convert("RGBA")
                rgb_img = Image.new("RGB", rgba.size, (255, 255, 255))
                rgb_img.paste(rgba, mask=rgba.split()[3])
            elif src_img.mode != "RGB":
                rgb_img = src_img.convert("RGB")
            else:
                rgb_img = src_img.copy()

            pdf_buf = BytesIO()
            rgb_img.save(pdf_buf, format="PDF", resolution=300.0)
            out = pdf_buf.getvalue()
            return out if out.startswith(b"%PDF") else None
    except Exception as exc:
        logger.warning("Fallback lossless PDF creation failed: %s", type(exc).__name__)
        return None


def send_whatsapp_message(to_phone: str, body_payload: Dict[str, Any]) -> Tuple[bool, Optional[int]]:
    """
    Sends an outbound WhatsApp Cloud API message using META_WHATSAPP_ACCESS_TOKEN
    and META_WHATSAPP_PHONE_NUMBER_ID. Never logs tokens.
    """
    token = os.getenv("META_WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_number_id = os.getenv("META_WHATSAPP_PHONE_NUMBER_ID", "").strip()
    if not token or not phone_number_id:
        logger.warning(
            "Outbound WhatsApp skipped: META_WHATSAPP_ACCESS_TOKEN or META_WHATSAPP_PHONE_NUMBER_ID missing."
        )
        return False, None

    version = (os.getenv("META_GRAPH_API_VERSION", "v25.0") or "v25.0").strip()
    payload = {"messaging_product": "whatsapp", "to": to_phone, **body_payload}

    try:
        resp = httpx.post(
            f"https://graph.facebook.com/{version}/{phone_number_id}/messages",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=15.0,
        )
        if 200 <= resp.status_code < 300:
            return True, resp.status_code
        logger.warning(
            "Outbound WhatsApp API error status=%s detail=%s",
            resp.status_code,
            _extract_meta_error_summary(resp),
        )
        return False, resp.status_code
    except httpx.RequestError as exc:
        logger.warning("Outbound WhatsApp network error: %s", type(exc).__name__)
        return False, None


def _deliver_whatsapp_clipping_media(
    sender_phone: str,
    clipping_id: str,
    headline: str,
    png_url_str: str,
    pdf_url_str: str,
    caption: str,
) -> None:
    """
    Delivers both:
    1. A pre-sharpened 4:4:4 JPEG inline preview (`type: image`) via direct Meta Media upload
       (falling back to link), plus the Full HD PNG download link in caption.
    2. An uncompressed lossless PDF (`type: document`, `application/pdf`) via direct Meta Media upload
       so WhatsApp delivers zero-compression text/photo clarity (Meta Cloud API rejects `image/png`
       inside `type: document` with Error 131053).
    """
    safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "-", headline or "").strip("-")[:40] or clipping_id[:8]
    png_bytes: Optional[bytes] = None
    sent = False

    if png_url_str:
        png_bytes, png_mime = _download_public_media_bytes(png_url_str)
        img_caption = caption
        if png_url_str.startswith("https://") or png_url_str.startswith("http://"):
            hd_line = f"\nFull HD Image: {png_url_str}"
            if len(img_caption) + len(hd_line) <= 1000:
                img_caption = img_caption + hd_line

        img_payload: Dict[str, Any] = {"caption": img_caption[:1000]}
        img_media_id: Optional[str] = None
        if png_bytes:
            opt_bytes, opt_name, opt_mime = _prepare_whatsapp_sharp_image_bytes(
                png_bytes,
                fallback_mime=png_mime or "image/png",
            )
            img_media_id = upload_whatsapp_media(opt_bytes, opt_name, opt_mime)

        if img_media_id:
            img_payload["id"] = img_media_id
        else:
            img_payload["link"] = png_url_str

        sent, _ = send_whatsapp_message(
            sender_phone,
            {"type": "image", "image": img_payload},
        )
        if not sent:
            logger.warning("Clipping %s completed but WhatsApp image delivery failed.", clipping_id)

    send_pdf_doc = (os.getenv("WHATSAPP_SEND_CLIPPING_PDF_DOC", "true") or "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    if send_pdf_doc and (pdf_url_str or png_bytes):
        pdf_bytes: Optional[bytes] = None
        if pdf_url_str:
            fetched_pdf, _ = _download_public_media_bytes(pdf_url_str)
            if fetched_pdf and fetched_pdf.startswith(b"%PDF"):
                pdf_bytes = fetched_pdf
        if not pdf_bytes and png_bytes:
            pdf_bytes = _build_lossless_pdf_from_image_bytes(png_bytes)

        pdf_doc_caption = (
            f"Full HD Uncompressed Clipping (PDF) — {headline[:80]}"
            if sent
            else caption[:1000]
        )
        doc_payload: Dict[str, Any] = {
            "filename": f"RTI-Express-{safe_slug}-HD.pdf",
            "caption": pdf_doc_caption,
        }
        pdf_media_id = (
            upload_whatsapp_media(pdf_bytes, f"RTI-Express-{safe_slug}-HD.pdf", "application/pdf")
            if pdf_bytes
            else None
        )
        if pdf_media_id:
            doc_payload["id"] = pdf_media_id
        elif pdf_url_str:
            doc_payload["link"] = pdf_url_str
        else:
            doc_payload = {}

        if doc_payload:
            pdf_sent, _ = send_whatsapp_message(
                sender_phone,
                {"type": "document", "document": doc_payload},
            )
            if not pdf_sent:
                logger.warning("Clipping %s HD PDF WhatsApp delivery failed.", clipping_id)


def _watch_clipping_and_deliver_whatsapp(clipping_id: str, sender_phone: str, headline: str) -> None:
    """
    Polls existing `clippings` status asynchronously until Playwright clipping
    generation completes, then delivers the generated clipping PNG back to the
    reporter on WhatsApp.
    """
    deadline = time.monotonic() + float(os.getenv("WHATSAPP_CLIPPING_WAIT_SEC", "180.0"))
    public_base = (
        os.getenv("WHATSAPP_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_ARTICLE_BASE_URL")
        or "https://spotnewsv2-ew09.onrender.com"
    ).rstrip("/")

    while time.monotonic() < deadline:
        time.sleep(2.5)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status,
                           png_url,
                           COALESCE(NULLIF(trim(pdf_url), ''), NULLIF(trim(custom_layout->>'pdf_url'), '')) AS resolved_pdf_url,
                           is_posted,
                           custom_layout->>'error'
                    FROM clippings
                    WHERE id = %s
                    LIMIT 1;
                    """,
                    [clipping_id],
                )
                row = cursor.fetchone()
            if not row:
                continue

            status_val, png_url, pdf_url, is_posted, err_text = row
            if status_val == "failed" or err_text:
                send_whatsapp_message(
                    sender_phone,
                    {
                        "type": "text",
                        "text": {
                            "body": f"Clipping generation failed for '{headline[:60]}': {err_text or 'Please try again.'}"
                        },
                    },
                )
                return

            png_url_str = str(png_url).strip() if png_url else ""
            pdf_url_str = str(pdf_url).strip() if pdf_url else ""

            if png_url_str or pdf_url_str:
                approval_line = (
                    "Published live on RTI Express SpotNews!"
                    if (is_posted or status_val == "approved")
                    else "Submitted for admin approval."
                )
                caption = (
                    f"{headline[:120]}\n\n"
                    f"Status: {approval_line}\n"
                    f"Share link: {public_base}/n/{clipping_id}"
                )
                _deliver_whatsapp_clipping_media(
                    sender_phone=sender_phone,
                    clipping_id=clipping_id,
                    headline=headline,
                    png_url_str=png_url_str,
                    pdf_url_str=pdf_url_str,
                    caption=caption,
                )
                return
        except Exception as exc:
            logger.warning("WhatsApp clipping watcher poll error (%s): %s", clipping_id, type(exc).__name__)
        finally:
            try:
                connection.close()
            except Exception:
                pass


def submit_whatsapp_done(raw_phone: str, message_id: str = "") -> Dict[str, Any]:
    """
    Validates reporter + active draft and submits directly to the existing
    RTI Express clipping generation pipeline (`run_clipping_generation_background`),
    preserving existing templates, reporter district/state, virtual_room, and approval flow.
    """
    full_phone, _ = normalize_phone_digits(raw_phone)
    reporter = identify_reporter_by_phone(full_phone)
    if not reporter.get("authorized"):
        return {
            "success": False,
            "authorized": False,
            "action": "UNAUTHORIZED",
            "recipient": full_phone,
            "reply_text": reporter.get("message") or "Unauthorized reporter phone number.",
        }

    draft = get_active_draft(full_phone)
    headline = (draft.get("headline") or "").strip()
    content = (draft.get("content") or "").strip()
    image_urls = list(draft.get("image_urls") or [])

    if not headline and not content:
        return {
            "success": False,
            "authorized": True,
            "action": "DRAFT_EMPTY",
            "recipient": full_phone,
            "reply_text": "No news text found in your active draft yet. Send a headline and news details first, then DONE.",
        }

    if not headline and content:
        first_line = content.splitlines()[0].strip()
        headline = first_line[:110]

    article_content = content or headline
    user_id = reporter.get("user_id")
    clipping_id = str(uuid.uuid4())
    template_id = (os.getenv("WHATSAPP_DEFAULT_TEMPLATE_ID", "rti_express") or "rti_express").strip()
    language = detect_language(f"{headline}\n{article_content}")
    req_district = (reporter.get("district") or "").strip() or "All"
    req_state = (reporter.get("state") or "").strip() or "Andhra Pradesh"

    admitted_now, queue_pos, est_wait_sec = virtual_room.enqueue_or_admit(
        clipping_id, str(user_id or full_phone)
    )
    initial_stage = (
        f"High traffic — Waiting in virtual room (#{queue_pos} in line, ~{est_wait_sec}s)..."
        if not admitted_now
        else "Processing newspaper layout"
    )
    initial_progress = 8 if not admitted_now else 15

    gen_data: Dict[str, Any] = {
        "headline": headline,
        "article_content": article_content,
        "content": article_content,
        "template_id": template_id,
        "language": language,
        "image_urls": image_urls,
        "image_url": image_urls[0] if image_urls else "",
        "reporter_name": reporter.get("full_name") or "RTI Express Reporter",
        "email": reporter.get("email") or "",
        "state": req_state,
        "district": req_district,
        "source": "whatsapp",
    }
    if reporter.get("role"):
        gen_data["_jwt_role"] = reporter["role"]

    custom_layout = _strip_heavy_inline_blobs(
        {
            **gen_data,
            "reporterName": gen_data["reporter_name"],
            "imageUrls": image_urls,
            "stage": initial_stage,
            "progress": initial_progress,
            "virtual_room": not admitted_now,
            "queue_position": queue_pos,
        }
    )
    custom_layout.pop("_jwt_role", None)

    def _insert_job():
        with connection.cursor() as cursor:
            _ensure_public_user_exists(cursor, user_id)
            cursor.execute(
                """
                INSERT INTO clippings (
                    id, user_id, headline, article_content, language, template_id,
                    status, created_at, custom_layout, state, district
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s::jsonb, %s, %s)
                ON CONFLICT (id) DO NOTHING;
                """,
                [
                    clipping_id,
                    user_id,
                    headline,
                    article_content,
                    language,
                    template_id,
                    "processing",
                    json.dumps(custom_layout),
                    req_state,
                    req_district,
                ],
            )
            if not connection.in_atomic_block:
                connection.commit()

    try:
        _run_db_with_retry(_insert_job, attempts=4, delay=0.4)
        gen_exec, _ = _get_executors()
        gen_exec.submit(run_clipping_generation_background, clipping_id, gen_data, user_id)
    except Exception as exc:
        virtual_room.release_ticket(clipping_id)
        logger.warning("WhatsApp clipping trigger failed: %s", type(exc).__name__)
        return {
            "success": False,
            "authorized": True,
            "action": "CLIPPING_SUBMIT_FAILED",
            "recipient": full_phone,
            "reply_text": "Could not start clipping generation right now. Your draft was kept safely—please send DONE again.",
        }

    clear_active_draft(full_phone, last_clipping_id=clipping_id)

    if os.getenv("WHATSAPP_DISABLE_CLIPPING_WATCHER", "").strip().lower() not in ("1", "true", "yes"):
        threading.Thread(
            target=_watch_clipping_and_deliver_whatsapp,
            args=(clipping_id, full_phone, headline),
            name=f"wa-clip-watch-{clipping_id[:8]}",
            daemon=True,
        ).start()

    return {
        "success": True,
        "authorized": True,
        "action": "CLIPPING_QUEUED",
        "clipping_id": clipping_id,
        "template_id": template_id,
        "image_count": len(image_urls),
        "recipient": full_phone,
        "reply_text": (
            f"News submitted ({len(image_urls)} photo(s)). "
            "Your RTI Express clipping is being generated and will be sent here shortly."
        ),
    }


def lookup_stored_daily_edition(edition_date_iso: Optional[str] = None) -> Dict[str, Any]:
    """
    Retrieves an already-generated daily newspaper PDF from `daily_editions` without
    triggering new PDF generation.
    """
    target_date = (edition_date_iso or "").strip() or datetime.now(tz=_IST).strftime("%Y-%m-%d")
    try:
        datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError:
        return {
            "found": False,
            "invalid_date": True,
            "edition_date": target_date,
            "pdf_url": None,
            "reply_text": "Invalid date requested. Please send TODAY PDF, YESTERDAY PDF, or PDF DD-MM-YYYY.",
        }

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, edition_date, publication_name, page_count, article_count, pdf_url, version
                FROM daily_editions
                WHERE edition_date = %s
                  AND COALESCE(status, 'completed') = 'completed'
                  AND COALESCE(pdf_url, '') <> ''
                ORDER BY version DESC, created_at DESC
                LIMIT 1;
                """,
                [target_date],
            )
            row = cursor.fetchone()

        if not row:
            return {
                "found": False,
                "edition_date": target_date,
                "pdf_url": None,
                "reply_text": f"Sorry, the RTI Express e-paper PDF for {target_date} has not been published yet.",
            }

        ed_id, ed_date, pub_name, page_count, article_count, pdf_url, version = row
        pub_label = (pub_name or "RTI Express").strip()
        filename = f"RTI-Express-{ed_date}-v{version or 1}.pdf"
        return {
            "found": True,
            "edition_id": str(ed_id),
            "edition_date": str(ed_date),
            "publication_name": pub_label,
            "page_count": int(page_count or 1),
            "article_count": int(article_count or 0),
            "version": int(version or 1),
            "pdf_url": str(pdf_url).strip(),
            "filename": filename,
            "reply_text": (
                f"{pub_label} Daily E-Paper ({ed_date}) — "
                f"{int(page_count or 1)} pages, {int(article_count or 0)} stories."
            ),
        }
    except Exception as exc:
        logger.warning("Daily edition lookup failed for %s: %s", target_date, type(exc).__name__)
        return {
            "found": False,
            "edition_date": target_date,
            "pdf_url": None,
            "error": "lookup_failed",
            "reply_text": "Could not check daily e-paper editions right now. Please try again later.",
        }


def _resolve_active_publication_branding() -> Tuple[str, str, str]:
    pub_code = os.getenv("WHATSAPP_DAILY_PUB_CODE", "rti_express").strip() or "rti_express"
    pub_name = os.getenv("WHATSAPP_DAILY_PUB_NAME", "RTI Express").strip() or "RTI Express"
    logo_url = os.getenv("WHATSAPP_DAILY_LOGO_URL", "").strip()
    if logo_url:
        return pub_code, pub_name, logo_url

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT name, url
                FROM publication_logos
                WHERE COALESCE(is_active, true) = true
                ORDER BY created_at ASC
                LIMIT 1;
                """
            )
            row = cursor.fetchone()
            if row and row[1]:
                return pub_code, (row[0] or pub_name), str(row[1]).strip()
    except Exception:
        pass

    return pub_code, pub_name, RAW_LOGO_DATA_URI


def run_scheduled_daily_edition(
    edition_date_iso: Optional[str] = None,
    lookback_hours: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Daily 6:00 AM IST scheduler endpoint handler:
    1. Checks `daily_editions` to enforce max 1 completed edition per date.
    2. Queries only `is_posted = true AND status = 'approved'` clippings.
       When `edition_date_iso` is omitted (automated 6:00 AM IST cron), defaults
       to the rolling last 24 hours so yesterday's approved stories appear in
       today's morning edition. When an explicit date is supplied, filters by that
       exact IST calendar date (unless `lookback_hours` is explicitly provided).
    3. Reuses existing `generate_chunked_daily_newspaper_pdf`, `storage_service`, and `daily_editions`.
    """
    now_ist = datetime.now(tz=_IST)
    explicit_date = (edition_date_iso or "").strip()
    target_date = explicit_date or now_ist.strftime("%Y-%m-%d")

    try:
        datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError:
        return {
            "success": False,
            "skipped": False,
            "edition_date": target_date,
            "message": "Invalid edition_date format. Expected YYYY-MM-DD.",
        }

    existing = lookup_stored_daily_edition(target_date)
    if existing.get("found"):
        return {
            "success": True,
            "skipped": True,
            "reason": "duplicate_edition",
            "edition_date": target_date,
            "pdf_url": existing.get("pdf_url"),
            "message": f"Edition for {target_date} already exists; skipping duplicate generation.",
        }

    effective_lookback = lookback_hours if lookback_hours is not None else (24 if not explicit_date else None)

    articles: List[Dict[str, Any]] = []
    with connection.cursor() as cursor:
        has_captions = False
        try:
            cursor.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_name = 'clippings' AND column_name = 'image_captions' LIMIT 1;"
            )
            has_captions = cursor.fetchone() is not None
        except Exception:
            has_captions = False

        cap_col = "c.image_captions" if has_captions else "NULL"
        if effective_lookback and effective_lookback > 0:
            window_end = now_ist
            window_start = window_end - timedelta(hours=int(effective_lookback))
            cursor.execute(
                f"""
                SELECT c.id, c.headline, c.article_content,
                       c.image_url, c.image_urls, c.created_at,
                       c.user_id, p.full_name, c.state, c.district, {cap_col} AS image_captions
                FROM clippings c
                LEFT JOIN profiles p ON c.user_id = p.id
                WHERE c.is_posted = true AND c.status = 'approved'
                  AND c.created_at >= %s
                  AND c.created_at <= %s
                ORDER BY c.created_at DESC;
                """,
                [window_start, window_end],
            )
        else:
            cursor.execute(
                f"""
                SELECT c.id, c.headline, c.article_content,
                       c.image_url, c.image_urls, c.created_at,
                       c.user_id, p.full_name, c.state, c.district, {cap_col} AS image_captions
                FROM clippings c
                LEFT JOIN profiles p ON c.user_id = p.id
                WHERE c.is_posted = true AND c.status = 'approved'
                  AND (
                    DATE(c.created_at AT TIME ZONE 'Asia/Kolkata') = %s
                    OR DATE(c.created_at) = %s
                  )
                ORDER BY c.created_at DESC;
                """,
                [target_date, target_date],
            )
        for r in cursor.fetchall():
            raw_imgs: List[str] = []
            for u in _parse_list(r[4]) or _parse_list(r[3]):
                if u not in raw_imgs:
                    raw_imgs.append(u)
            captions = _parse_list(r[10]) if len(r) > 10 else []
            articles.append(
                {
                    "id": str(r[0]),
                    "headline": r[1] or "Untitled Article",
                    "summary": (r[2] or "")[:100],
                    "content": r[2] or "",
                    "kicker": "",
                    "subheadline": "",
                    "image_url": r[3] or (raw_imgs[0] if raw_imgs else ""),
                    "image_urls": raw_imgs,
                    "image_captions": captions,
                    "image_count": len(raw_imgs),
                    "highlight_list": [],
                    "created_at": str(r[5]) if r[5] else "",
                    "user_id": str(r[6]) if r[6] else "",
                    "reporter_name": r[7] or "RTI Express Reporter",
                    "state": r[8] or "",
                    "district": r[9] or "",
                    "location": r[9] or "హైదరాబాద్",
                }
            )

    if not articles:
        return {
            "success": True,
            "skipped": True,
            "reason": "no_approved_articles",
            "edition_date": target_date,
            "article_count": 0,
            "message": f"No approved/posted clippings found for {target_date}.",
        }

    pub_code, pub_name, logo_url = _resolve_active_publication_branding()
    media_editions_dir = os.path.join(settings.BASE_DIR, "media", "editions")
    os.makedirs(media_editions_dir, exist_ok=True)
    clean_code = re.sub(r"[^a-zA-Z0-9_-]", "", pub_code) or "rti_express"
    filename = f"{clean_code}-{target_date}-v1.pdf"
    output_pdf_path = os.path.join(media_editions_dir, filename)

    ok = generate_chunked_daily_newspaper_pdf(
        publication_name=pub_name,
        logo_url=logo_url,
        edition_date=target_date,
        articles=articles,
        output_path=output_pdf_path,
        max_articles_per_chunk=8,
    )
    if not ok or not os.path.exists(output_pdf_path):
        return {
            "success": False,
            "skipped": False,
            "edition_date": target_date,
            "message": "Daily newspaper PDF generator failed.",
        }

    pdf_url = storage_service.upload_file(output_pdf_path, f"editions/{filename}", content_type="application/pdf")
    page_count = max(1, (len(articles) + 7) // 8)
    try:
        import pypdf
        page_count = len(pypdf.PdfReader(output_pdf_path).pages)
    except Exception:
        pass

    edition_id = None
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO daily_editions (
                edition_date, publication_code, publication_name, logo_url,
                articles_snapshot, lead_story_id, page_count, article_count,
                status, pdf_url, version, created_by
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'completed', %s, 1, 'n8n-scheduler')
            RETURNING id;
            """,
            [
                target_date,
                pub_code,
                pub_name,
                logo_url if len(logo_url) < 2048 else "",
                json.dumps(articles),
                articles[0]["id"],
                page_count,
                len(articles),
                pdf_url,
            ],
        )
        row = cursor.fetchone()
        if row:
            edition_id = str(row[0])
        if not connection.in_atomic_block:
            connection.commit()

    return {
        "success": True,
        "skipped": False,
        "edition_id": edition_id,
        "edition_date": target_date,
        "article_count": len(articles),
        "page_count": page_count,
        "pdf_url": pdf_url,
        "filename": filename,
    }


def trigger_scheduled_daily_edition_async(
    edition_date_iso: Optional[str] = None,
    lookback_hours: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Non-blocking wrapper for external cron triggers (e.g. cron-job.org / Hostinger):
    validates date and duplicate-edition check immediately, then generates the
    daily newspaper PDF in a background thread so the caller receives HTTP 202
    within milliseconds without hitting 30s HTTP timeouts.
    """
    now_ist = datetime.now(tz=_IST)
    explicit_date = (edition_date_iso or "").strip()
    target_date = explicit_date or now_ist.strftime("%Y-%m-%d")

    try:
        datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError:
        return {
            "success": False,
            "queued": False,
            "edition_date": target_date,
            "message": "Invalid edition_date format. Expected YYYY-MM-DD.",
        }

    existing = lookup_stored_daily_edition(target_date)
    if existing.get("found"):
        return {
            "success": True,
            "queued": False,
            "skipped": True,
            "reason": "duplicate_edition",
            "edition_date": target_date,
            "pdf_url": existing.get("pdf_url"),
            "message": f"Edition for {target_date} already exists; skipping duplicate generation.",
        }

    effective_lookback = lookback_hours if lookback_hours is not None else (24 if not explicit_date else None)

    def _run_bg():
        try:
            res = run_scheduled_daily_edition(target_date, lookback_hours=effective_lookback)
            logger.info(
                "Async daily edition run finished for %s: success=%s skipped=%s reason=%s",
                target_date,
                res.get("success"),
                res.get("skipped"),
                res.get("reason", ""),
            )
        except Exception as exc:
            logger.warning("Async daily edition run error (%s): %s", target_date, type(exc).__name__)
        finally:
            try:
                connection.close()
            except Exception:
                pass

    threading.Thread(
        target=_run_bg,
        name=f"daily-ed-{target_date}",
        daemon=True,
    ).start()

    return {
        "success": True,
        "queued": True,
        "skipped": False,
        "edition_date": target_date,
        "message": f"Daily newspaper generation queued for {target_date}.",
    }


_DONE_CMD_RE = re.compile(r"^DONE[.!]?$", re.IGNORECASE)
_TODAY_PDF_RE = re.compile(r"^(?:TODAY\s*(?:PDF|NEWSPAPER|EPAPER)|PDF\s*TODAY)$", re.IGNORECASE)
_YESTERDAY_PDF_RE = re.compile(r"^(?:YESTERDAY\s*(?:PDF|NEWSPAPER|EPAPER)|PDF\s*YESTERDAY)$", re.IGNORECASE)
_SPECIFIC_PDF_ISO_RE = re.compile(r"^PDF\s+(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", re.IGNORECASE)
_SPECIFIC_PDF_DMY_RE = re.compile(r"^PDF\s+(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", re.IGNORECASE)


def parse_pdf_request_date(raw_text: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Parses `TODAY PDF`, `YESTERDAY PDF`, `PDF DD-MM-YYYY`, or `PDF YYYY-MM-DD`
    in Asia/Kolkata timezone.
    Returns (is_pdf_command, resolved_iso_date, error_message).
    """
    upper = re.sub(r"\s+", " ", (raw_text or "").strip()).upper()
    if not upper:
        return False, None, None

    today_ist = datetime.now(tz=_IST).date()
    if _TODAY_PDF_RE.match(upper):
        return True, today_ist.strftime("%Y-%m-%d"), None
    if _YESTERDAY_PDF_RE.match(upper):
        return True, (today_ist - timedelta(days=1)).strftime("%Y-%m-%d"), None

    iso_m = _SPECIFIC_PDF_ISO_RE.match(upper)
    dmy_m = _SPECIFIC_PDF_DMY_RE.match(upper)
    if iso_m or dmy_m:
        if iso_m:
            yyyy, mm, dd = int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3))
        else:
            dd, mm, yyyy = int(dmy_m.group(1)), int(dmy_m.group(2)), int(dmy_m.group(3))
        try:
            parsed = datetime(yyyy, mm, dd)
            return True, parsed.strftime("%Y-%m-%d"), None
        except ValueError:
            return (
                True,
                None,
                "Invalid calendar date requested. Use TODAY PDF, YESTERDAY PDF, or PDF DD-MM-YYYY.",
            )

    return False, None, None


def handle_normalized_whatsapp_event(event_payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Processes a normalized WhatsApp message event directly inside Django (without
    requiring n8n), executing existing Phase 2 logic and sending the outbound reply
    directly via Meta Cloud API.
    """
    if not isinstance(event_payload, dict):
        return {"success": False, "action": "INVALID_EVENT"}

    if (event_payload.get("event_type") or "").strip().lower() != "message":
        return {"success": True, "action": "IGNORED_NON_MESSAGE"}

    raw_sender = str(event_payload.get("sender") or "").strip()
    full_phone, last_10 = normalize_phone_digits(raw_sender)
    if len(last_10) < 10:
        return {"success": False, "action": "INVALID_SENDER"}

    message_id = str(event_payload.get("message_id") or "").strip()
    msg_type = str(event_payload.get("message_type") or "unknown").strip().lower()
    raw_text = str(event_payload.get("text") or "").strip()
    media_id = str(event_payload.get("media_id") or "").strip()
    mime_type = str(event_payload.get("mime_type") or "").strip().lower() or None

    if msg_type == "image":
        if not media_id:
            reply_payload = {
                "type": "text",
                "text": {"body": "Image could not be read (missing media ID). Please resend the photo."},
            }
            sent, status_code = send_whatsapp_message(full_phone, reply_payload)
            return {"success": False, "action": "MISSING_MEDIA_ID", "reply_sent": sent, "status_code": status_code}

        res = process_whatsapp_image(
            full_phone,
            media_id,
            mime_type=mime_type,
            caption=raw_text or None,
            message_id=message_id,
        )
        reply_text = res.get("reply_text") or "Processed image."
        sent, status_code = send_whatsapp_message(
            res.get("recipient") or full_phone,
            {"type": "text", "text": {"body": reply_text}},
        )
        return {**res, "reply_sent": sent, "reply_status_code": status_code}

    if msg_type == "text":
        if not raw_text:
            return {"success": False, "action": "EMPTY_TEXT"}

        if _DONE_CMD_RE.match(re.sub(r"\s+", " ", raw_text)):
            res = submit_whatsapp_done(full_phone, message_id=message_id)
            sent, status_code = send_whatsapp_message(
                res.get("recipient") or full_phone,
                {"type": "text", "text": {"body": res.get("reply_text") or "Submitted."}},
            )
            return {**res, "reply_sent": sent, "reply_status_code": status_code}

        is_pdf_cmd, target_date_iso, date_err = parse_pdf_request_date(raw_text)
        if is_pdf_cmd:
            if date_err or not target_date_iso:
                sent, status_code = send_whatsapp_message(
                    full_phone,
                    {"type": "text", "text": {"body": date_err or "Invalid date requested."}},
                )
                return {
                    "success": False,
                    "action": "PDF_INVALID_DATE",
                    "recipient": full_phone,
                    "reply_sent": sent,
                    "reply_status_code": status_code,
                }

            pdf_res = lookup_stored_daily_edition(target_date_iso)
            if pdf_res.get("found") and pdf_res.get("pdf_url"):
                sent, status_code = send_whatsapp_message(
                    full_phone,
                    {
                        "type": "document",
                        "document": {
                            "link": pdf_res["pdf_url"],
                            "filename": pdf_res.get("filename") or f"RTI-Express-{target_date_iso}.pdf",
                            "caption": pdf_res.get("reply_text") or f"RTI Express Daily E-Paper ({target_date_iso})",
                        },
                    },
                )
                return {**pdf_res, "action": "PDF_SENT", "recipient": full_phone, "reply_sent": sent, "reply_status_code": status_code}

            sent, status_code = send_whatsapp_message(
                full_phone,
                {"type": "text", "text": {"body": pdf_res.get("reply_text") or "Edition not published yet."}},
            )
            return {**pdf_res, "action": "PDF_UNAVAILABLE", "recipient": full_phone, "reply_sent": sent, "reply_status_code": status_code}

        res = process_whatsapp_text(full_phone, raw_text, message_id=message_id)
        sent, status_code = send_whatsapp_message(
            res.get("recipient") or full_phone,
            {"type": "text", "text": {"body": res.get("reply_text") or "Saved."}},
        )
        return {**res, "reply_sent": sent, "reply_status_code": status_code}

    unsupported_reply = (
        f"Message type ({msg_type or 'unknown'}) is not supported.\n"
        "To submit news: send headline, news body, photos, then reply DONE.\n"
        "To get e-paper PDF: reply TODAY PDF, YESTERDAY PDF, or PDF DD-MM-YYYY."
    )
    sent, status_code = send_whatsapp_message(
        full_phone,
        {"type": "text", "text": {"body": unsupported_reply}},
    )
    return {
        "success": True,
        "action": "UNSUPPORTED_TYPE",
        "recipient": full_phone,
        "reply_text": unsupported_reply,
        "reply_sent": sent,
        "reply_status_code": status_code,
    }
