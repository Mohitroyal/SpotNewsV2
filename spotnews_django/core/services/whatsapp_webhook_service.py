"""
Service helpers for Meta WhatsApp Cloud API webhook verification, parsing,
duplicate protection, and secure forwarding to n8n.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from .whatsapp_db_service import acquire_durable_event, update_event_forward_status

try:
    import fcntl
except ImportError:  # Windows local dev fallback
    fcntl = None

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_DEDUP_LOCK = threading.Lock()
_IN_MEMORY_DEDUP: Dict[str, float] = {}
_DEFAULT_DEDUP_TTL_SECONDS = 72 * 3600
_MAX_DEDUP_ENTRIES = 10000
_RETRY_BACKOFF_SECONDS = (0.5, 1.5)


def _default_dedup_path() -> str:
    return os.getenv(
        "WHATSAPP_DEDUP_STATE_PATH",
        os.path.join(tempfile.gettempdir(), "spotnews_wa_dedup_v1.json"),
    )


def clear_dedup_cache(state_path: Optional[str] = None) -> None:
    """Clears in-memory and on-disk deduplication records (primarily for tests)."""
    target_path = state_path or _default_dedup_path()
    with _DEDUP_LOCK:
        _IN_MEMORY_DEDUP.clear()
        if os.path.exists(target_path):
            try:
                os.remove(target_path)
            except OSError:
                pass


def verify_meta_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    """
    Validates Meta's X-Hub-Signature-256 header against the raw request body
    using constant-time HMAC-SHA256 comparison.
    """
    if not app_secret or not signature_header:
        return False

    header = signature_header.strip()
    if not header.lower().startswith("sha256="):
        return False

    supplied_digest = header[7:].strip().lower()
    if len(supplied_digest) != 64:
        return False

    expected_digest = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest().lower()

    return hmac.compare_digest(supplied_digest, expected_digest)


def _format_meta_timestamp(raw_timestamp: Any) -> str:
    try:
        epoch = int(str(raw_timestamp).strip())
        return datetime.fromtimestamp(epoch, tz=_IST).isoformat()
    except (TypeError, ValueError, OSError):
        return datetime.now(tz=_IST).isoformat()


def _prune_dedup_map(store: Dict[str, float], now: float) -> Dict[str, float]:
    cutoff = now - float(os.getenv("WHATSAPP_DEDUP_TTL_SECONDS", str(_DEFAULT_DEDUP_TTL_SECONDS)))
    cleaned = {k: float(ts) for k, ts in store.items() if float(ts) >= cutoff}
    if len(cleaned) > _MAX_DEDUP_ENTRIES:
        sorted_items = sorted(cleaned.items(), key=lambda item: item[1], reverse=True)
        cleaned = dict(sorted_items[:_MAX_DEDUP_ENTRIES])
    return cleaned


def is_duplicate_and_mark(
    dedup_key: str,
    state_path: Optional[str] = None,
    *,
    event_type: str = "message",
    message_id: str = "",
    sender: str = "",
    payload: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Atomically checks whether a Meta message/status key has already been processed
    and records it if new. Uses PostgreSQL (`whatsapp_webhook_events`) when available
    for cross-worker / restart durability, falling back to file-lock / memory.
    Returns True when duplicate, False when new.
    """
    key = (dedup_key or "").strip()
    if not key:
        return False

    pg_result = acquire_durable_event(
        key,
        event_type=event_type,
        message_id=message_id,
        sender=sender,
        payload=payload,
    )
    if pg_result is not None:
        return pg_result

    now = time.time()
    target_path = state_path or _default_dedup_path()

    with _DEDUP_LOCK:
        if fcntl is not None:
            lock_path = f"{target_path}.lock"
            os.makedirs(os.path.dirname(target_path) or ".", exist_ok=True)
            with open(lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    data: Dict[str, float] = {}
                    if os.path.exists(target_path):
                        try:
                            with open(target_path, "r", encoding="utf-8") as state_fh:
                                loaded = json.load(state_fh)
                                if isinstance(loaded, dict):
                                    data = loaded
                        except (OSError, ValueError):
                            data = {}

                    data = _prune_dedup_map(data, now)
                    if key in data:
                        return True

                    data[key] = now
                    tmp_path = f"{target_path}.{os.getpid()}.tmp"
                    with open(tmp_path, "w", encoding="utf-8") as tmp_fh:
                        json.dump(data, tmp_fh)
                    os.replace(tmp_path, target_path)
                    return False
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

        # Fallback for environments without fcntl (e.g. Windows local dev/tests)
        pruned = _prune_dedup_map(_IN_MEMORY_DEDUP, now)
        _IN_MEMORY_DEDUP.clear()
        _IN_MEMORY_DEDUP.update(pruned)
        if key in _IN_MEMORY_DEDUP:
            return True
        _IN_MEMORY_DEDUP[key] = now
        return False


def _extract_contact_names(value: Dict[str, Any]) -> Dict[str, str]:
    contacts_map: Dict[str, str] = {}
    for contact in value.get("contacts") or []:
        if not isinstance(contact, dict):
            continue
        wa_id = str(contact.get("wa_id") or "").strip()
        profile = contact.get("profile") if isinstance(contact.get("profile"), dict) else {}
        name = str(profile.get("name") or "").strip()
        if wa_id and name:
            contacts_map[wa_id] = name
    return contacts_map


def _normalize_message_event(msg: Dict[str, Any], contacts_map: Dict[str, str]) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return None

    message_id = str(msg.get("id") or "").strip()
    sender = str(msg.get("from") or "").strip()
    msg_type = str(msg.get("type") or "unknown").strip().lower() or "unknown"
    timestamp_iso = _format_meta_timestamp(msg.get("timestamp"))
    sender_name = contacts_map.get(sender) or "Reporter"

    text_body: Optional[str] = None
    media_id: Optional[str] = None
    mime_type: Optional[str] = None

    if msg_type == "text":
        text_obj = msg.get("text") if isinstance(msg.get("text"), dict) else {}
        raw_text = text_obj.get("body")
        text_body = str(raw_text) if raw_text is not None else None
    elif msg_type == "image":
        img_obj = msg.get("image") if isinstance(msg.get("image"), dict) else {}
        raw_media_id = img_obj.get("id")
        raw_mime = img_obj.get("mime_type")
        raw_caption = img_obj.get("caption")
        media_id = str(raw_media_id).strip() if raw_media_id else None
        mime_type = str(raw_mime).strip().lower() if raw_mime else None
        text_body = str(raw_caption) if raw_caption is not None else None
    elif msg_type == "interactive":
        inter_obj = msg.get("interactive") if isinstance(msg.get("interactive"), dict) else {}
        inter_type = str(inter_obj.get("type") or "").strip().lower()
        if inter_type == "button_reply" and isinstance(inter_obj.get("button_reply"), dict):
            btn = inter_obj["button_reply"]
            media_id = str(btn.get("id") or "").strip() or None
            text_body = str(btn.get("title") or btn.get("id") or "").strip() or None
        elif inter_type == "list_reply" and isinstance(inter_obj.get("list_reply"), dict):
            lst = inter_obj["list_reply"]
            media_id = str(lst.get("id") or "").strip() or None
            text_body = str(lst.get("title") or lst.get("id") or "").strip() or None
    else:
        # Unsupported or other media types (audio, video, sticker, document, location, etc.)
        type_payload = msg.get(msg_type)
        if isinstance(type_payload, dict):
            raw_media_id = type_payload.get("id")
            raw_mime = type_payload.get("mime_type")
            raw_caption = type_payload.get("caption") or type_payload.get("filename")
            media_id = str(raw_media_id).strip() if raw_media_id else None
            mime_type = str(raw_mime).strip().lower() if raw_mime else None
            text_body = str(raw_caption) if raw_caption is not None else None

    return {
        "event_type": "message",
        "message_id": message_id,
        "sender": sender,
        "sender_name": sender_name,
        "message_type": msg_type,
        "text": text_body,
        "media_id": media_id,
        "mime_type": mime_type,
        "timestamp": timestamp_iso,
    }


def _normalize_status_event(status_obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(status_obj, dict):
        return None

    message_id = str(status_obj.get("id") or "").strip()
    recipient_id = str(status_obj.get("recipient_id") or "").strip()
    status_val = str(status_obj.get("status") or "").strip().lower()
    timestamp_iso = _format_meta_timestamp(status_obj.get("timestamp"))

    raw_errors = status_obj.get("errors")
    errors_summary: List[Dict[str, Any]] = []
    if isinstance(raw_errors, list):
        for err in raw_errors:
            if isinstance(err, dict):
                errors_summary.append(
                    {
                        "code": err.get("code"),
                        "title": err.get("title"),
                    }
                )

    return {
        "event_type": "status",
        "message_id": message_id,
        "recipient_id": recipient_id,
        "status": status_val,
        "timestamp": timestamp_iso,
        "errors": errors_summary,
    }


def parse_meta_webhook_payload(payload: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Extracts normalized incoming messages and status updates from a Meta
    WhatsApp Cloud API webhook payload.
    """
    messages: List[Dict[str, Any]] = []
    statuses: List[Dict[str, Any]] = []

    if not isinstance(payload, dict):
        return messages, statuses

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                continue

            contacts_map = _extract_contact_names(value)

            for msg in value.get("messages") or []:
                normalized = _normalize_message_event(msg, contacts_map)
                if normalized:
                    messages.append(normalized)

            for status_obj in value.get("statuses") or []:
                normalized_status = _normalize_status_event(status_obj)
                if normalized_status:
                    statuses.append(normalized_status)

    return messages, statuses


def _safe_url_host(url: str) -> str:
    try:
        parsed = urlparse(url)
        return parsed.netloc or "unconfigured-host"
    except Exception:
        return "unconfigured-host"


def forward_event_to_n8n(
    event_payload: Dict[str, Any],
    *,
    webhook_url: Optional[str] = None,
    shared_secret: Optional[str] = None,
    timeout: float = 10.0,
    retry_delays: Tuple[float, ...] = _RETRY_BACKOFF_SECONDS,
) -> Tuple[bool, Optional[int]]:
    """
    Forwards a single normalized event to the n8n production webhook URL using
    header authentication and bounded retries on transient failures.
    Never logs credentials or secret headers.
    """
    target_url = (webhook_url if webhook_url is not None else os.getenv("N8N_WHATSAPP_WEBHOOK_URL", "")).strip()
    secret = (shared_secret if shared_secret is not None else os.getenv("N8N_SHARED_SECRET", "")).strip()

    msg_id = event_payload.get("message_id") or "unknown"
    event_type = event_payload.get("event_type") or "unknown"
    dedup_key = (
        f"status:{msg_id}:{event_payload.get('status') or ''}"
        if event_type == "status"
        else f"msg:{msg_id}"
    )

    if not target_url:
        logger.warning(
            "WhatsApp webhook forward skipped: N8N_WHATSAPP_WEBHOOK_URL is not configured "
            "(event_type=%s, message_id=%s).",
            event_type,
            msg_id,
        )
        update_event_forward_status(dedup_key, "failed", "N8N_WHATSAPP_WEBHOOK_URL not configured")
        return False, None

    headers = {
        "Content-Type": "application/json",
        "X-Idempotency-Key": f"wa_{event_type}:{msg_id}",
    }
    if secret:
        headers["X-N8N-Webhook-Secret"] = secret

    host = _safe_url_host(target_url)
    max_attempts = 1 + len(retry_delays)
    last_err_text = ""

    for attempt in range(1, max_attempts + 1):
        try:
            response = httpx.post(
                target_url,
                json=event_payload,
                headers=headers,
                timeout=timeout,
            )
            if 200 <= response.status_code < 300:
                logger.info(
                    "Forwarded WhatsApp event to n8n host=%s event_type=%s message_id=%s status=%s",
                    host,
                    event_type,
                    msg_id,
                    response.status_code,
                )
                update_event_forward_status(dedup_key, "forwarded")
                return True, response.status_code

            if response.status_code in (429,) or response.status_code >= 500:
                last_err_text = f"HTTP {response.status_code}"
                logger.warning(
                    "Transient n8n response host=%s event_type=%s message_id=%s status=%s attempt=%s/%s",
                    host,
                    event_type,
                    msg_id,
                    response.status_code,
                    attempt,
                    max_attempts,
                )
            else:
                logger.error(
                    "Non-retryable n8n response host=%s event_type=%s message_id=%s status=%s",
                    host,
                    event_type,
                    msg_id,
                    response.status_code,
                )
                update_event_forward_status(dedup_key, "failed", f"HTTP {response.status_code}")
                return False, response.status_code
        except httpx.RequestError as exc:
            last_err_text = type(exc).__name__
            logger.warning(
                "Network error forwarding WhatsApp event host=%s event_type=%s message_id=%s attempt=%s/%s error=%s",
                host,
                event_type,
                msg_id,
                attempt,
                max_attempts,
                type(exc).__name__,
            )

        if attempt <= len(retry_delays):
            delay = retry_delays[attempt - 1]
            if delay > 0:
                time.sleep(delay)

    logger.error(
        "Exhausted retries forwarding WhatsApp event host=%s event_type=%s message_id=%s",
        host,
        event_type,
        msg_id,
    )
    update_event_forward_status(dedup_key, "failed", last_err_text or "Exhausted retries")
    return False, None


def _is_direct_mode_enabled() -> bool:
    raw = os.getenv("WHATSAPP_DIRECT_MODE", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def forward_events_batch(events: Iterable[Dict[str, Any]]) -> None:
    """
    Processes normalized WhatsApp events in a background worker:
    - When `WHATSAPP_DIRECT_MODE` is enabled (default), routes messages directly
      in Django (`handle_normalized_whatsapp_event`) and replies straight to Meta
      Cloud API without requiring n8n.
    - When `WHATSAPP_DIRECT_MODE=false` (legacy) or `WHATSAPP_ALSO_FORWARD_TO_N8N=true`,
      forwards events to `N8N_WHATSAPP_WEBHOOK_URL`.
    """
    direct_mode = _is_direct_mode_enabled()
    also_forward_n8n = os.getenv("WHATSAPP_ALSO_FORWARD_TO_N8N", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    try:
        for event in events:
            msg_id = event.get("message_id") or "unknown"
            event_type = event.get("event_type") or "unknown"
            dedup_key = (
                f"status:{msg_id}:{event.get('status') or ''}"
                if event_type == "status"
                else f"msg:{msg_id}"
            )
            try:
                if direct_mode:
                    if event_type == "message":
                        from .whatsapp_phase2_service import handle_normalized_whatsapp_event

                        res = handle_normalized_whatsapp_event(event)
                        update_event_forward_status(
                            dedup_key,
                            "processed" if res.get("reply_sent", True) else "failed",
                            "" if res.get("reply_sent", True) else f"reply_status={res.get('reply_status_code')}",
                        )
                    else:
                        update_event_forward_status(dedup_key, "processed")

                    if also_forward_n8n and os.getenv("N8N_WHATSAPP_WEBHOOK_URL", "").strip():
                        forward_event_to_n8n(event)
                else:
                    forward_event_to_n8n(event)
            except Exception as exc:
                logger.exception(
                    "Unexpected error handling WhatsApp event message_id=%s: %s",
                    msg_id,
                    type(exc).__name__,
                )
                update_event_forward_status(dedup_key, "failed", type(exc).__name__)
    finally:
        try:
            from django.db import connection

            connection.close()
        except Exception:
            pass


def dispatch_events_async(events: List[Dict[str, Any]]) -> None:
    """
    Launches background event processing/forwarding so the Meta webhook returns HTTP 200 immediately.
    """
    if not events:
        return
    worker = threading.Thread(
        target=forward_events_batch,
        args=(list(events),),
        name="wa-event-worker",
        daemon=True,
    )
    worker.start()
