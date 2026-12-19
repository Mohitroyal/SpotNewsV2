"""
Authenticated internal Django REST endpoints called by n8n in Phase 2.

Every endpoint requires `X-N8N-Webhook-Secret` matching `N8N_SHARED_SECRET`.
"""

from __future__ import annotations

import hmac
import json
import os
from typing import Any, Dict, Optional, Tuple

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .services.whatsapp_phase2_service import (
    lookup_stored_daily_edition,
    process_whatsapp_image,
    process_whatsapp_text,
    run_scheduled_daily_edition,
    submit_whatsapp_done,
    trigger_scheduled_daily_edition_async,
)


def _verify_n8n_secret(request) -> Optional[JsonResponse]:
    expected = os.getenv("N8N_SHARED_SECRET", "").strip()
    if not expected:
        return JsonResponse({"success": False, "error": "N8N_SHARED_SECRET not configured"}, status=500)

    supplied = (
        request.headers.get("X-N8N-Webhook-Secret")
        or request.META.get("HTTP_X_N8N_WEBHOOK_SECRET")
        or ""
    ).strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        return JsonResponse({"success": False, "error": "Forbidden"}, status=403)
    return None


def _read_json_body(request) -> Tuple[Optional[Dict[str, Any]], Optional[JsonResponse]]:
    try:
        raw = (request.body or b"{}").decode("utf-8")
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, JsonResponse({"success": False, "error": "Invalid JSON body"}, status=400)
    if not isinstance(data, dict):
        return None, JsonResponse({"success": False, "error": "JSON body must be an object"}, status=400)
    return data, None


@csrf_exempt
@require_http_methods(["POST"])
def whatsapp_internal_process_text(request):
    auth_err = _verify_n8n_secret(request)
    if auth_err:
        return auth_err
    data, body_err = _read_json_body(request)
    if body_err:
        return body_err

    sender = str(data.get("sender") or "").strip()
    text = str(data.get("text") or "").strip()
    message_id = str(data.get("message_id") or "").strip()
    if not sender or not text:
        return JsonResponse({"success": False, "error": "sender and text are required"}, status=400)

    result = process_whatsapp_text(sender, text, message_id=message_id)
    return JsonResponse(result, status=200)


@csrf_exempt
@require_http_methods(["POST"])
def whatsapp_internal_process_image(request):
    auth_err = _verify_n8n_secret(request)
    if auth_err:
        return auth_err
    data, body_err = _read_json_body(request)
    if body_err:
        return body_err

    sender = str(data.get("sender") or "").strip()
    media_id = str(data.get("media_id") or "").strip()
    mime_type = str(data.get("mime_type") or "").strip() or None
    caption = str(data.get("caption") or data.get("text") or "").strip() or None
    message_id = str(data.get("message_id") or "").strip()
    if not sender or not media_id:
        return JsonResponse({"success": False, "error": "sender and media_id are required"}, status=400)

    result = process_whatsapp_image(
        sender,
        media_id,
        mime_type=mime_type,
        caption=caption,
        message_id=message_id,
    )
    return JsonResponse(result, status=200)


@csrf_exempt
@require_http_methods(["POST"])
def whatsapp_internal_submit_done(request):
    auth_err = _verify_n8n_secret(request)
    if auth_err:
        return auth_err
    data, body_err = _read_json_body(request)
    if body_err:
        return body_err

    sender = str(data.get("sender") or "").strip()
    message_id = str(data.get("message_id") or "").strip()
    if not sender:
        return JsonResponse({"success": False, "error": "sender is required"}, status=400)

    result = submit_whatsapp_done(sender, message_id=message_id)
    return JsonResponse(result, status=200)


@csrf_exempt
@require_http_methods(["GET"])
def whatsapp_internal_daily_pdf(request):
    auth_err = _verify_n8n_secret(request)
    if auth_err:
        return auth_err

    edition_date = (request.GET.get("edition_date") or "").strip() or None
    result = lookup_stored_daily_edition(edition_date)
    return JsonResponse(result, status=200)


@csrf_exempt
@require_http_methods(["POST"])
def whatsapp_internal_daily_scheduler_run(request):
    auth_err = _verify_n8n_secret(request)
    if auth_err:
        return auth_err
    data, body_err = _read_json_body(request)
    if body_err:
        return body_err

    edition_date = (data.get("edition_date") or request.GET.get("edition_date") or "").strip() or None
    raw_lookback = data.get("lookback_hours") or request.GET.get("lookback_hours")
    lookback_hours = None
    if raw_lookback is not None and str(raw_lookback).strip() != "":
        try:
            lookback_hours = int(raw_lookback)
        except (TypeError, ValueError):
            return JsonResponse({"success": False, "error": "lookback_hours must be an integer"}, status=400)

    async_flag_raw = data.get("async") if "async" in data else request.GET.get("async")
    is_async = str(async_flag_raw or "").strip().lower() in ("1", "true", "yes")

    if is_async:
        result = trigger_scheduled_daily_edition_async(edition_date, lookback_hours=lookback_hours)
        if not result.get("success"):
            return JsonResponse(result, status=400)
        status_code = 202 if result.get("queued") else 200
        return JsonResponse(result, status=status_code)

    result = run_scheduled_daily_edition(edition_date, lookback_hours=lookback_hours)
    status_code = 200 if result.get("success") else 500
    return JsonResponse(result, status=status_code)
