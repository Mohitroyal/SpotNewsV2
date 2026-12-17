import threading
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, Optional, Tuple

from django.http import JsonResponse

from ai_chat.config import get_rag_config
from core.jwt_auth import authenticate_jwt


_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: Dict[str, Deque[float]] = defaultdict(deque)


def check_user_rate_limit(user_id: str, limit_per_minute: Optional[int] = None) -> Tuple[bool, int]:
    """Sliding 60-second per-user rate limiter for AI chat and search endpoints."""
    cfg = get_rag_config()
    limit = limit_per_minute or cfg.rate_limit_per_minute
    now = time.monotonic()
    cutoff = now - 60.0

    with _RATE_LOCK:
        bucket = _RATE_BUCKETS[str(user_id)]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(60 - (now - bucket[0])) + 1)
            return False, retry_after
        bucket.append(now)
        return True, 0


def authenticate_rag_user(
    request,
    require_admin: bool = False,
) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]], Optional[JsonResponse]]:
    """
    Authenticate caller using SpotNews `authenticate_jwt`.
    Rejects missing/invalid tokens and placeholder guest identities.
    """
    is_valid, payload, err_resp = authenticate_jwt(request, require_admin=require_admin)
    if not is_valid:
        if err_resp is not None:
            return False, None, None, err_resp
        return (
            False,
            None,
            None,
            JsonResponse(
                {"success": False, "error": "Authentication required.", "code": "unauthorized"},
                status=401,
            ),
        )

    user_id = str((payload or {}).get("sub") or (payload or {}).get("user_id") or "").strip()
    if not user_id or user_id.startswith("guest_"):
        return (
            False,
            None,
            None,
            JsonResponse(
                {
                    "success": False,
                    "error": "Please sign in with a valid account to use the AI News Assistant.",
                    "code": "unauthorized",
                },
                status=401,
            ),
        )

    return True, user_id, payload, None
