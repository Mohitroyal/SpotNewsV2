"""
Durable PostgreSQL state & deduplication helpers for the RTI Express
WhatsApp integration.

- Stores webhook idempotency keys and forwarding status in `whatsapp_webhook_events`
  so Render restarts or multiple Gunicorn workers do not lose or double-process events.
- Stores per-reporter active news submission drafts in `whatsapp_submission_drafts`
  so multiple reporters never mix headlines, body text, or photos.
- Falls back cleanly to in-memory / local state when running unit tests on SQLite.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

from django.db import connection

logger = logging.getLogger(__name__)

_INIT_LOCK = threading.Lock()
_TABLES_INITIALIZED = False

_MEM_LOCK = threading.Lock()
_MEM_DRAFTS: Dict[str, Dict[str, Any]] = {}
_MEM_EVENTS: Dict[str, Dict[str, Any]] = {}


def clear_phase2_memory_state() -> None:
    """Clears in-memory fallback state (for unit tests)."""
    with _MEM_LOCK:
        _MEM_DRAFTS.clear()
        _MEM_EVENTS.clear()


def _is_postgres() -> bool:
    return getattr(connection, "vendor", "") == "postgresql"


def ensure_whatsapp_tables() -> bool:
    """
    Ensures auxiliary WhatsApp integration tables exist in PostgreSQL.
    Never modifies existing `profiles`, `clippings`, or `daily_editions` tables.
    Returns True if PostgreSQL tables are ready, False on non-Postgres / DB errors.
    """
    global _TABLES_INITIALIZED
    if not _is_postgres():
        return False
    if _TABLES_INITIALIZED:
        return True

    with _INIT_LOCK:
        if _TABLES_INITIALIZED:
            return True
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS whatsapp_webhook_events (
                        event_key TEXT PRIMARY KEY,
                        event_type TEXT NOT NULL,
                        message_id TEXT,
                        sender TEXT,
                        payload JSONB,
                        forward_status TEXT NOT NULL DEFAULT 'pending',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        last_error TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS whatsapp_submission_drafts (
                        sender_phone TEXT PRIMARY KEY,
                        reporter_user_id TEXT,
                        reporter_name TEXT,
                        district TEXT,
                        state TEXT,
                        headline TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL DEFAULT '',
                        image_urls JSONB NOT NULL DEFAULT '[]'::jsonb,
                        last_clipping_id TEXT,
                        preferred_language TEXT NOT NULL DEFAULT '',
                        language_prompt_pending BOOLEAN NOT NULL DEFAULT FALSE,
                        verified_email TEXT NOT NULL DEFAULT '',
                        email_prompt_pending BOOLEAN NOT NULL DEFAULT FALSE,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE whatsapp_submission_drafts
                    ADD COLUMN IF NOT EXISTS preferred_language TEXT NOT NULL DEFAULT '';
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE whatsapp_submission_drafts
                    ADD COLUMN IF NOT EXISTS language_prompt_pending BOOLEAN NOT NULL DEFAULT FALSE;
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE whatsapp_submission_drafts
                    ADD COLUMN IF NOT EXISTS verified_email TEXT NOT NULL DEFAULT '';
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE whatsapp_submission_drafts
                    ADD COLUMN IF NOT EXISTS email_prompt_pending BOOLEAN NOT NULL DEFAULT FALSE;
                    """
                )
                if not connection.in_atomic_block:
                    connection.commit()
            _TABLES_INITIALIZED = True
            return True
        except Exception as exc:
            logger.warning("Could not initialize WhatsApp Postgres tables: %s", type(exc).__name__)
            try:
                connection.rollback()
            except Exception:
                pass
            return False


def acquire_durable_event(
    event_key: str,
    *,
    event_type: str = "message",
    message_id: str = "",
    sender: str = "",
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[bool]:
    """
    Atomically checks & inserts an idempotency key in PostgreSQL.
    Returns:
      - True  -> duplicate (already existed)
      - False -> newly recorded (safe to process)
      - None  -> PostgreSQL not used/unavailable (caller should use fallback store)
    """
    key = (event_key or "").strip()
    if not key or not ensure_whatsapp_tables():
        return None

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO whatsapp_webhook_events (
                    event_key, event_type, message_id, sender, payload, forward_status
                )
                VALUES (%s, %s, %s, %s, %s::jsonb, 'pending')
                ON CONFLICT (event_key) DO NOTHING
                RETURNING event_key;
                """,
                [key, event_type, message_id, sender, json.dumps(payload or {})],
            )
            inserted = cursor.fetchone()
            if not connection.in_atomic_block:
                connection.commit()
            return inserted is None
    except Exception as exc:
        logger.warning("Durable webhook event insert failed (%s); falling back.", type(exc).__name__)
        try:
            connection.rollback()
        except Exception:
            pass
        return None


def update_event_forward_status(event_key: str, status: str, last_error: str = "") -> None:
    """Updates forwarding progress in `whatsapp_webhook_events` without raising."""
    key = (event_key or "").strip()
    if not key or not ensure_whatsapp_tables():
        return
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE whatsapp_webhook_events
                SET forward_status = %s,
                    attempts = attempts + 1,
                    last_error = NULLIF(%s, ''),
                    updated_at = NOW()
                WHERE event_key = %s;
                """,
                [status, (last_error or "")[:500], key],
            )
            if not connection.in_atomic_block:
                connection.commit()
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass


def _blank_draft(sender_phone: str) -> Dict[str, Any]:
    return {
        "sender_phone": sender_phone,
        "reporter_user_id": None,
        "reporter_name": "",
        "district": "",
        "state": "",
        "headline": "",
        "content": "",
        "image_urls": [],
        "last_clipping_id": None,
        "preferred_language": "",
        "language_prompt_pending": False,
        "verified_email": "",
        "email_prompt_pending": False,
    }


def get_active_draft(sender_phone: str) -> Dict[str, Any]:
    phone = (sender_phone or "").strip()
    if not phone:
        return _blank_draft("")

    if ensure_whatsapp_tables():
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT sender_phone, reporter_user_id, reporter_name, district, state,
                           headline, content, image_urls, last_clipping_id,
                           COALESCE(preferred_language, ''),
                           COALESCE(language_prompt_pending, FALSE),
                           COALESCE(verified_email, ''),
                           COALESCE(email_prompt_pending, FALSE)
                    FROM whatsapp_submission_drafts
                    WHERE sender_phone = %s
                    LIMIT 1;
                    """,
                    [phone],
                )
                row = cursor.fetchone()
                if row:
                    imgs = row[7] if isinstance(row[7], list) else (json.loads(row[7]) if row[7] else [])
                    return {
                        "sender_phone": row[0],
                        "reporter_user_id": row[1],
                        "reporter_name": row[2] or "",
                        "district": row[3] or "",
                        "state": row[4] or "",
                        "headline": row[5] or "",
                        "content": row[6] or "",
                        "image_urls": [str(u) for u in imgs if u],
                        "last_clipping_id": row[8],
                        "preferred_language": (row[9] or "").strip().lower(),
                        "language_prompt_pending": bool(row[10]),
                        "verified_email": (row[11] or "").strip().lower(),
                        "email_prompt_pending": bool(row[12]),
                    }
        except Exception as exc:
            logger.warning("Failed reading whatsapp_submission_drafts: %s", type(exc).__name__)

    with _MEM_LOCK:
        existing = _MEM_DRAFTS.get(phone)
        if existing:
            return {**existing, "image_urls": list(existing.get("image_urls") or [])}
    return _blank_draft(phone)


def save_active_draft(draft: Dict[str, Any]) -> Dict[str, Any]:
    phone = (draft.get("sender_phone") or "").strip()
    if not phone:
        return draft

    clean_imgs: List[str] = [str(u).strip() for u in (draft.get("image_urls") or []) if str(u).strip()]
    pref_lang = (draft.get("preferred_language") or "").strip().lower()
    if pref_lang not in ("te", "hi", "en"):
        pref_lang = ""
    normalized = {
        "sender_phone": phone,
        "reporter_user_id": draft.get("reporter_user_id"),
        "reporter_name": (draft.get("reporter_name") or "").strip(),
        "district": (draft.get("district") or "").strip(),
        "state": (draft.get("state") or "").strip(),
        "headline": (draft.get("headline") or "").strip(),
        "content": (draft.get("content") or "").strip(),
        "image_urls": clean_imgs,
        "last_clipping_id": draft.get("last_clipping_id"),
        "preferred_language": pref_lang,
        "language_prompt_pending": bool(draft.get("language_prompt_pending", False)),
        "verified_email": (draft.get("verified_email") or "").strip().lower(),
        "email_prompt_pending": bool(draft.get("email_prompt_pending", False)),
    }

    if ensure_whatsapp_tables():
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO whatsapp_submission_drafts (
                        sender_phone, reporter_user_id, reporter_name, district, state,
                        headline, content, image_urls, last_clipping_id,
                        preferred_language, language_prompt_pending,
                        verified_email, email_prompt_pending, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (sender_phone) DO UPDATE SET
                        reporter_user_id = EXCLUDED.reporter_user_id,
                        reporter_name = EXCLUDED.reporter_name,
                        district = EXCLUDED.district,
                        state = EXCLUDED.state,
                        headline = EXCLUDED.headline,
                        content = EXCLUDED.content,
                        image_urls = EXCLUDED.image_urls,
                        last_clipping_id = EXCLUDED.last_clipping_id,
                        preferred_language = EXCLUDED.preferred_language,
                        language_prompt_pending = EXCLUDED.language_prompt_pending,
                        verified_email = EXCLUDED.verified_email,
                        email_prompt_pending = EXCLUDED.email_prompt_pending,
                        updated_at = NOW();
                    """,
                    [
                        normalized["sender_phone"],
                        normalized["reporter_user_id"],
                        normalized["reporter_name"],
                        normalized["district"],
                        normalized["state"],
                        normalized["headline"],
                        normalized["content"],
                        json.dumps(normalized["image_urls"]),
                        normalized["last_clipping_id"],
                        normalized["preferred_language"],
                        normalized["language_prompt_pending"],
                        normalized["verified_email"],
                        normalized["email_prompt_pending"],
                    ],
                )
                if not connection.in_atomic_block:
                    connection.commit()
            return normalized
        except Exception as exc:
            logger.warning("Failed saving whatsapp_submission_drafts: %s", type(exc).__name__)
            try:
                connection.rollback()
            except Exception:
                pass

    with _MEM_LOCK:
        _MEM_DRAFTS[phone] = {**normalized, "image_urls": list(clean_imgs), "_ts": time.time()}
    return normalized


def clear_active_draft(sender_phone: str, *, last_clipping_id: Optional[str] = None) -> None:
    phone = (sender_phone or "").strip()
    if not phone:
        return

    if ensure_whatsapp_tables():
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE whatsapp_submission_drafts
                    SET headline = '',
                        content = '',
                        image_urls = '[]'::jsonb,
                        last_clipping_id = COALESCE(%s, last_clipping_id),
                        updated_at = NOW()
                    WHERE sender_phone = %s;
                    """,
                    [last_clipping_id, phone],
                )
                if not connection.in_atomic_block:
                    connection.commit()
            return
        except Exception as exc:
            logger.warning("Failed clearing whatsapp_submission_drafts: %s", type(exc).__name__)
            try:
                connection.rollback()
            except Exception:
                pass

    with _MEM_LOCK:
        prev = _MEM_DRAFTS.get(phone) or _blank_draft(phone)
        prev["headline"] = ""
        prev["content"] = ""
        prev["image_urls"] = []
        if last_clipping_id:
            prev["last_clipping_id"] = last_clipping_id
        _MEM_DRAFTS[phone] = prev
