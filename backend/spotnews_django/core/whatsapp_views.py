"""
Meta WhatsApp Cloud API Webhook endpoint (/api/whatsapp/webhook/).

- GET:  Handles Meta webhook subscription challenge verification.
- POST: Verifies X-Hub-Signature-256 using META_APP_SECRET, parses text,
        image, unsupported messages, and status updates, deduplicates message IDs,
        and dispatches normalized events asynchronously to n8n.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from typing import Any, Dict, List

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .services.whatsapp_webhook_service import (
    dispatch_events_async,
    is_duplicate_and_mark,
    parse_meta_webhook_payload,
    verify_meta_signature,
)

logger = logging.getLogger(__name__)


def _handle_verification_challenge(request) -> HttpResponse:
    hub_mode = (request.GET.get("hub.mode") or "").strip()
    hub_token = request.GET.get("hub.verify_token") or ""
    hub_challenge = request.GET.get("hub.challenge") or ""

    expected_token = os.getenv("META_WHATSAPP_VERIFY_TOKEN", "").strip()
    if not expected_token:
        logger.warning("WhatsApp webhook GET rejected: META_WHATSAPP_VERIFY_TOKEN is not set.")
        return JsonResponse({"success": False, "error": "Webhook verification not configured"}, status=403)

    if hub_mode == "subscribe" and hub_challenge and hmac.compare_digest(hub_token, expected_token):
        logger.info("WhatsApp webhook GET verification succeeded.")
        return HttpResponse(hub_challenge, content_type="text/plain", status=200)

    logger.warning("WhatsApp webhook GET verification failed (mode=%s).", hub_mode or "missing")
    return JsonResponse({"success": False, "error": "Invalid verification token"}, status=403)


def _handle_webhook_event(request) -> JsonResponse:
    raw_body = request.body or b""
    app_secret = os.getenv("META_APP_SECRET", "").strip()
    if not app_secret:
        logger.error("WhatsApp webhook POST rejected: META_APP_SECRET is not configured.")
        return JsonResponse({"success": False, "error": "Webhook signature secret not configured"}, status=500)

    signature_header = (
        request.headers.get("X-Hub-Signature-256")
        or request.META.get("HTTP_X_HUB_SIGNATURE_256")
        or ""
    )
    if not verify_meta_signature(raw_body, signature_header, app_secret):
        logger.warning("WhatsApp webhook POST rejected: invalid X-Hub-Signature-256.")
        return JsonResponse({"success": False, "error": "Invalid signature"}, status=403)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"success": False, "error": "Invalid JSON payload"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"success": False, "error": "JSON payload must be an object"}, status=400)

    messages, statuses = parse_meta_webhook_payload(payload)

    unique_messages: List[Dict[str, Any]] = []
    duplicate_messages = 0

    for msg in messages:
        msg_id = msg.get("message_id") or ""
        if msg_id and is_duplicate_and_mark(
            f"msg:{msg_id}",
            event_type="message",
            message_id=msg_id,
            sender=msg.get("sender") or "",
            payload=msg,
        ):
            duplicate_messages += 1
            logger.info("Skipped duplicate WhatsApp message_id=%s", msg_id)
            continue
        unique_messages.append(msg)

    unique_statuses: List[Dict[str, Any]] = []
    duplicate_statuses = 0
    for st in statuses:
        st_id = st.get("message_id") or ""
        st_name = st.get("status") or ""
        if st_id and st_name and is_duplicate_and_mark(
            f"status:{st_id}:{st_name}",
            event_type="status",
            message_id=st_id,
            sender=st.get("recipient_id") or "",
            payload=st,
        ):
            duplicate_statuses += 1
            continue
        unique_statuses.append(st)
        if st_name == "failed":
            logger.warning(
                "WhatsApp delivery failed message_id=%s errors=%s",
                st_id,
                st.get("errors"),
            )
        else:
            logger.info(
                "WhatsApp delivery status=%s message_id=%s",
                st_name,
                st_id,
            )

    events_to_forward: List[Dict[str, Any]] = list(unique_messages)
    forward_statuses = os.getenv("WHATSAPP_FORWARD_STATUS_EVENTS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if forward_statuses and unique_statuses:
        events_to_forward.extend(unique_statuses)

    if events_to_forward:
        dispatch_events_async(events_to_forward)

    return JsonResponse(
        {
            "success": True,
            "messages_received": len(messages),
            "messages_queued": len(unique_messages),
            "duplicates_skipped": duplicate_messages + duplicate_statuses,
            "statuses_received": len(statuses),
        },
        status=200,
    )


@csrf_exempt
@require_http_methods(["GET", "POST"])
def whatsapp_webhook_view(request):
    """
    Meta WhatsApp Cloud API webhook entrypoint mounted at /api/whatsapp/webhook/.
    """
    if request.method == "GET":
        return _handle_verification_challenge(request)
    return _handle_webhook_event(request)
