import hashlib
import html
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from django.db import connection

from ai_chat.config import get_rag_config


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_TELUGU_RE = re.compile(r"[\u0C00-\u0C7F]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


@dataclass
class PublishedArticle:
    """Normalized representation of a published news clipping from `public.clippings`."""

    article_id: str
    headline: str
    summary: str
    body: str
    category: str
    language: str
    district: str
    state: str
    author: str
    image_url: str
    article_url: str
    published_at: Optional[datetime]
    content_hash: str
    publication_name: str = "RTI EXPRESS"


def clean_article_text(raw: Any) -> str:
    """Strip HTML tags and normalize whitespace while preserving multilingual scripts."""
    if raw is None:
        return ""
    text = str(raw)
    if not text.strip():
        return ""
    text = html.unescape(text)
    text = re.sub(r"</?(?:p|div|br|li|h[1-6]|tr)[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = _HTML_TAG_RE.sub(" ", text)
    lines = [_WHITESPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def detect_script_language(text: str, declared_language: Optional[str] = None) -> str:
    """Infer effective language (`te`, `hi`, `en`) using Unicode script counts before falling back."""
    sample = text or ""
    te_count = len(_TELUGU_RE.findall(sample))
    hi_count = len(_DEVANAGARI_RE.findall(sample))
    if te_count >= 4 and te_count >= hi_count:
        return "te"
    if hi_count >= 4 and hi_count > te_count:
        return "hi"

    decl = (declared_language or "").strip().lower()
    if decl in ("te", "telugu"):
        return "te"
    if decl in ("hi", "hindi"):
        return "hi"
    return "en"


def _parse_json_obj(val: Any) -> Dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _parse_image_url(image_url: Any, image_urls: Any, custom_layout: Dict[str, Any]) -> str:
    if isinstance(image_url, str) and image_url.strip().startswith("http"):
        return image_url.strip()
    imgs = image_urls
    if isinstance(imgs, str) and imgs.strip():
        try:
            imgs = json.loads(imgs)
        except Exception:
            imgs = [imgs]
    if isinstance(imgs, list):
        for item in imgs:
            if isinstance(item, str) and item.strip().startswith("http"):
                return item.strip()
            if isinstance(item, dict) and str(item.get("url", "")).startswith("http"):
                return str(item["url"]).strip()
    cl_img = custom_layout.get("image_url") or custom_layout.get("photo_url") or ""
    if isinstance(cl_img, str) and cl_img.strip().startswith("http"):
        return cl_img.strip()
    return ""


def _extract_body(article_content: Any, content_formatted: Any, custom_layout: Dict[str, Any]) -> str:
    parts: List[str] = []
    primary = clean_article_text(article_content)
    if primary:
        parts.append(primary)

    cl_body = clean_article_text(
        custom_layout.get("article_content")
        or custom_layout.get("articleContent")
        or custom_layout.get("body")
    )
    if cl_body and cl_body != primary:
        parts.append(cl_body)

    sections = custom_layout.get("sections")
    if isinstance(sections, list):
        for sec in sections:
            if isinstance(sec, dict):
                sec_title = clean_article_text(sec.get("heading") or sec.get("title") or "")
                sec_body = clean_article_text(sec.get("content") or sec.get("text") or "")
                combined = "\n".join(p for p in [sec_title, sec_body] if p)
                if combined and combined not in parts:
                    parts.append(combined)

    if isinstance(content_formatted, str) and content_formatted.strip():
        try:
            content_formatted = json.loads(content_formatted)
        except Exception:
            content_formatted = None
    if isinstance(content_formatted, dict):
        cf_text = clean_article_text(
            content_formatted.get("text")
            or content_formatted.get("body")
            or content_formatted.get("content")
        )
        if cf_text and cf_text not in parts:
            parts.append(cf_text)
    elif isinstance(content_formatted, list):
        for block in content_formatted:
            block_txt = clean_article_text(block.get("text") if isinstance(block, dict) else block)
            if block_txt and block_txt not in parts:
                parts.append(block_txt)

    return "\n\n".join(parts).strip()


def build_public_article_url(article_id: str) -> str:
    cfg = get_rag_config()
    return f"{cfg.public_article_base_url}/n/{article_id}"


def compute_content_hash(
    headline: str,
    summary: str,
    body: str,
    category: str,
    district: str,
    state: str,
    language: str,
    author: str,
    published_at: Optional[datetime],
) -> str:
    payload = "|".join(
        [
            headline,
            summary,
            body,
            category,
            district,
            state,
            language,
            author,
            published_at.isoformat() if published_at else "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _row_to_published_article(row: Sequence[Any]) -> PublishedArticle:
    (
        raw_id,
        raw_headline,
        raw_body,
        raw_content_formatted,
        raw_language,
        raw_pub_name,
        raw_pub_date,
        raw_image_url,
        raw_image_urls,
        raw_custom_layout,
        raw_state,
        raw_district,
        raw_published_at,
        raw_created_at,
        raw_profile_name,
    ) = row

    article_id = str(raw_id)
    cl = _parse_json_obj(raw_custom_layout)
    headline = clean_article_text(raw_headline or cl.get("headline") or cl.get("title") or "")
    summary = clean_article_text(cl.get("summary") or cl.get("subheadline") or "")
    body = _extract_body(raw_body, raw_content_formatted, cl)
    category = clean_article_text(cl.get("category") or cl.get("topic") or "")[:120]

    district = clean_article_text(
        cl.get("pinpoint")
        or cl.get("exact_location")
        or (raw_district if raw_district and str(raw_district).strip().lower() != "all" else "")
    )[:120]
    state = clean_article_text(
        raw_state if raw_state and str(raw_state).strip().lower() not in ("all", "both states") else ""
    )[:120]
    author = clean_article_text(
        cl.get("reporter_name") or cl.get("author") or raw_profile_name or ""
    )[:160]

    effective_lang = detect_script_language(f"{headline}\n{summary}\n{body}", raw_language)
    published_dt = raw_published_at or raw_created_at
    image_url = _parse_image_url(raw_image_url, raw_image_urls, cl)
    article_url = build_public_article_url(article_id)
    pub_name = clean_article_text(raw_pub_name) or "RTI EXPRESS"

    content_hash = compute_content_hash(
        headline=headline,
        summary=summary,
        body=body,
        category=category,
        district=district,
        state=state,
        language=effective_lang,
        author=author,
        published_at=published_dt,
    )

    return PublishedArticle(
        article_id=article_id,
        headline=headline,
        summary=summary,
        body=body,
        category=category,
        language=effective_lang,
        district=district,
        state=state,
        author=author,
        image_url=image_url,
        article_url=article_url,
        published_at=published_dt,
        content_hash=content_hash,
        publication_name=pub_name,
    )


_PUBLISHED_SELECT = """
    SELECT
        c.id,
        c.headline,
        c.article_content,
        c.content_formatted,
        c.language,
        c.publication_name,
        c.publication_date,
        c.image_url,
        c.image_urls,
        c.custom_layout,
        c.state,
        c.district,
        c.published_at,
        c.created_at,
        p.full_name
    FROM public.clippings c
    LEFT JOIN public.profiles p ON c.user_id = p.id
    WHERE c.status = 'approved'
      AND COALESCE(c.is_posted, false) = true
"""


def fetch_published_articles(
    limit: Optional[int] = None,
    offset: int = 0,
    article_ids: Optional[Iterable[str]] = None,
) -> List[PublishedArticle]:
    """Fetch only publicly published articles (`status='approved'` AND `is_posted=true`)."""
    sql = _PUBLISHED_SELECT
    params: List[Any] = []

    if article_ids is not None:
        ids = [str(aid).strip() for aid in article_ids if str(aid).strip()]
        if not ids:
            return []
        sql += " AND c.id::text = ANY(%s)"
        params.append(ids)

    sql += " ORDER BY COALESCE(c.published_at, c.created_at) DESC"

    if limit is not None:
        sql += " LIMIT %s OFFSET %s"
        params.extend([int(limit), int(offset)])

    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()

    return [_row_to_published_article(row) for row in rows]


def count_published_articles() -> int:
    """Count total eligible publicly published clippings."""
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM public.clippings c
            WHERE c.status = 'approved'
              AND COALESCE(c.is_posted, false) = true
            """
        )
        row = cursor.fetchone()
    return int(row[0]) if row else 0


def filter_accessible_article_ids(article_ids: Iterable[str]) -> Set[str]:
    """
    Verify against `public.clippings` which article IDs remain published and publicly accessible.
    On SQLite test databases without `public.clippings`, returns the input IDs untouched.
    """
    ids = [str(aid).strip() for aid in article_ids if str(aid).strip()]
    if not ids:
        return set()
    if connection.vendor != "postgresql":
        return set(ids)

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.id::text
            FROM public.clippings c
            WHERE c.id::text = ANY(%s)
              AND c.status = 'approved'
              AND COALESCE(c.is_posted, false) = true
            """,
            [ids],
        )
        return {str(r[0]) for r in cursor.fetchall()}
