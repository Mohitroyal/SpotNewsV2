import re
from typing import Any, Dict, List, Optional

from django.db import connection

from ai_chat.services.article_service import build_public_article_url, clean_article_text


_PERSONAL_QUERY_RE = re.compile(
    r"(?:"
    r"\b(?:about me|tell about me|know me|who am i|tell me about myself|myself|my profile|my account|my details|my info|"
    r"my role|my name|my district|my state|my plan|my status|my reporter|my id card|my press id|"
    r"my articles|my news|my clippings|my stories|my posts|my views|my likes|my shares|my stats)\b"
    r"|నన్ను గురించి|నా గురించి|నేను ఎవరు|నా వివరాలు|నా ప్రొఫైల్|నా వార్తలు|నా అకౌంట్|నా జిల్లా|నా స్టేటస్"
    r"|मेरे बारे में|मैं कौन हूँ|मेरी प्रोफाइल|मेरे समाचार|मेरी खबरें|मेरा खाता|मेरी जानकारी"
    r")",
    re.IGNORECASE,
)


def is_personal_query(question: str) -> bool:
    """Return True when the authenticated user asks about their own profile, status, or articles."""
    return bool(_PERSONAL_QUERY_RE.search(question or ""))


def get_authenticated_user_context(user_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Fetch safe, non-sensitive account context strictly for the authenticated `user_id`
    from `public.profiles`, `public.reporter_applications`, and `public.clippings`.
    Never exposes KYC document paths, Aadhaar numbers, passwords, or payment gateway IDs.
    """
    uid = str(user_id or "").strip()
    if not uid or uid.startswith("guest_") or connection.vendor != "postgresql":
        return None

    profile_data: Dict[str, Any] = {"user_id": uid}

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT full_name, email, role, plan, district, state,
                   COALESCE(NULLIF(TRIM(phone_number), ''), NULLIF(TRIM(phone), ''), '') AS phone,
                   created_at
            FROM public.profiles
            WHERE id::text = %s
            LIMIT 1
            """,
            [uid],
        )
        p_row = cursor.fetchone()
        if p_row:
            profile_data.update(
                {
                    "full_name": clean_article_text(p_row[0]),
                    "email": clean_article_text(p_row[1]),
                    "role": clean_article_text(p_row[2]) or "user",
                    "plan": clean_article_text(p_row[3]) or "free",
                    "district": clean_article_text(p_row[4]),
                    "state": clean_article_text(p_row[5]),
                    "phone": clean_article_text(p_row[6]),
                    "joined_at": p_row[7].strftime("%Y-%m-%d") if hasattr(p_row[7], "strftime") else "",
                }
            )

        cursor.execute(
            """
            SELECT name, status, reporter_id, press_id, id_card_status,
                   payment_status, district, state, valid_until
            FROM public.reporter_applications
            WHERE user_id::text = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            [uid],
        )
        r_row = cursor.fetchone()
        if r_row:
            if not profile_data.get("full_name") and r_row[0]:
                profile_data["full_name"] = clean_article_text(r_row[0])
            if not profile_data.get("district") and r_row[6]:
                profile_data["district"] = clean_article_text(r_row[6])
            if not profile_data.get("state") and r_row[7]:
                profile_data["state"] = clean_article_text(r_row[7])
            profile_data["reporter_application_status"] = clean_article_text(r_row[1])
            profile_data["reporter_id"] = clean_article_text(r_row[2])
            profile_data["press_id"] = clean_article_text(r_row[3])
            profile_data["id_card_status"] = clean_article_text(r_row[4])
            profile_data["id_card_payment_status"] = clean_article_text(r_row[5])
            if hasattr(r_row[8], "strftime"):
                profile_data["valid_until"] = r_row[8].strftime("%Y-%m-%d")

        cursor.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'approved' AND COALESCE(is_posted, false) = true) AS published_count,
                COUNT(*) FILTER (WHERE status = 'pending_approval') AS pending_count,
                COALESCE(SUM(COALESCE(views_count, 0)) FILTER (WHERE status = 'approved' AND COALESCE(is_posted, false) = true), 0) AS total_views,
                COALESCE(SUM(COALESCE(likes_count, 0)) FILTER (WHERE status = 'approved' AND COALESCE(is_posted, false) = true), 0) AS total_likes,
                COALESCE(SUM(COALESCE(shares_count, 0)) FILTER (WHERE status = 'approved' AND COALESCE(is_posted, false) = true), 0) AS total_shares
            FROM public.clippings
            WHERE user_id::text = %s
            """,
            [uid],
        )
        agg = cursor.fetchone()
        if agg:
            profile_data["published_articles_count"] = int(agg[0] or 0)
            profile_data["pending_articles_count"] = int(agg[1] or 0)
            profile_data["total_views"] = int(agg[2] or 0)
            profile_data["total_likes"] = int(agg[3] or 0)
            profile_data["total_shares"] = int(agg[4] or 0)

        cursor.execute(
            """
            SELECT id, headline, article_content, district, state, language, image_url,
                   COALESCE(published_at, created_at) AS pub_dt
            FROM public.clippings
            WHERE user_id::text = %s
              AND status = 'approved'
              AND COALESCE(is_posted, false) = true
            ORDER BY COALESCE(published_at, created_at) DESC
            LIMIT 5
            """,
            [uid],
        )
        recent_rows = cursor.fetchall()

    recent_articles: List[Dict[str, Any]] = []
    for row in recent_rows:
        aid = str(row[0])
        title = clean_article_text(row[1]) or "Untitled Article"
        snippet = clean_article_text(row[2])[:320]
        pub_dt = row[7]
        pub_str = pub_dt.strftime("%Y-%m-%d") if hasattr(pub_dt, "strftime") else ""
        recent_articles.append(
            {
                "article_id": aid,
                "title": title,
                "chunk_text": snippet or title,
                "district": clean_article_text(row[3]),
                "state": clean_article_text(row[4]),
                "language": clean_article_text(row[5]) or "en",
                "image_url": str(row[6] or ""),
                "published_at": pub_str,
                "article_url": build_public_article_url(aid),
                "author": profile_data.get("full_name", ""),
                "category": "",
                "score": 1.0,
            }
        )

    if len(profile_data) <= 1 and not recent_articles:
        return None

    return {
        "profile": profile_data,
        "recent_articles": recent_articles,
    }
