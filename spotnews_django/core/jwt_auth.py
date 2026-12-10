import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

import httpx
import jwt
from django.conf import settings
from django.db import connection
from django.http import JsonResponse

logger = logging.getLogger(__name__)

_ADMIN_EMAILS = frozenset({
    "mohithroyal16450@gmail.com",
    "baba.journilist@gmail.com",
    "mohitroyal116@gmail.com",
    "mohithroyal116@gmail.com",
})

_SECRET_CACHE_LOCK = threading.Lock()
_CACHED_DB_JWT_SECRET: Optional[str] = None
_CACHED_DB_JWT_SECRET_TS: float = 0.0

_JWKS_CLIENTS_LOCK = threading.Lock()
_JWKS_CLIENTS: Dict[str, jwt.PyJWKClient] = {}

_DEFAULT_INSECURE_DJANGO_KEY = "django-insecure-reference-key"


def _get_supabase_url() -> str:
    return (getattr(settings, "SUPABASE_URL", "") or os.getenv("SUPABASE_URL") or "").rstrip("/")


def _get_supabase_jwt_secret() -> str:
    """Return configured Supabase HS256 JWT secret from env/settings (or app_config)."""
    global _CACHED_DB_JWT_SECRET, _CACHED_DB_JWT_SECRET_TS

    env_secret = (
        os.getenv("SUPABASE_JWT_SECRET")
        or getattr(settings, "SUPABASE_JWT_SECRET", "")
        or os.getenv("JWT_SECRET")
        or ""
    ).strip()
    if env_secret:
        return env_secret

    now = time.time()
    with _SECRET_CACHE_LOCK:
        if _CACHED_DB_JWT_SECRET is not None and (now - _CACHED_DB_JWT_SECRET_TS) < 300:
            return _CACHED_DB_JWT_SECRET

    found = ""
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT config_value FROM public.app_config WHERE config_key = 'supabase_jwt_secret' LIMIT 1"
            )
            row = cursor.fetchone()
            if row and row[0]:
                found = str(row[0]).strip()
    except Exception:
        found = ""

    with _SECRET_CACHE_LOCK:
        _CACHED_DB_JWT_SECRET = found
        _CACHED_DB_JWT_SECRET_TS = now
    return found


def _get_jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    with _JWKS_CLIENTS_LOCK:
        client = _JWKS_CLIENTS.get(jwks_url)
        if client is None:
            client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300, timeout=5)
            _JWKS_CLIENTS[jwks_url] = client
        return client


def _verify_with_supabase_auth_api(token: str, unverified_claims: Dict[str, Any]) -> Dict[str, Any]:
    """
    Verify a Supabase Auth user access token directly with GoTrue /auth/v1/user
    when local JWKS or HS256 secret is unavailable (fail closed on any non-200).
    """
    supabase_url = _get_supabase_url()
    if not supabase_url:
        raise jwt.InvalidTokenError("SUPABASE_URL not configured")

    apikey = (
        os.getenv("SUPABASE_ANON_KEY")
        or getattr(settings, "SUPABASE_SERVICE_ROLE_KEY", "")
        or ""
    ).strip()
    headers = {"Authorization": f"Bearer {token}"}
    if apikey:
        headers["apikey"] = apikey

    resp = httpx.get(f"{supabase_url}/auth/v1/user", headers=headers, timeout=5.0)
    if resp.status_code != 200:
        raise jwt.InvalidTokenError(f"Supabase token rejected ({resp.status_code})")

    user_obj = resp.json() or {}
    sub = str(unverified_claims.get("sub") or "")
    if sub and str(user_obj.get("id") or "") != sub:
        raise jwt.InvalidTokenError("Token subject mismatch")

    exp = unverified_claims.get("exp")
    if not isinstance(exp, (int, float)) or exp < (time.time() - 30):
        raise jwt.ExpiredSignatureError("Token has expired")
    return unverified_claims


def _is_supabase_issued_claims(claims: Dict[str, Any]) -> bool:
    iss = str(claims.get("iss") or "").lower()
    aud = str(claims.get("aud") or "").lower()
    return ("supabase" in iss) or (aud == "authenticated") or ("ref" in claims)


def decode_and_verify_jwt(token: str) -> Dict[str, Any]:
    """
    Cryptographically verify a Bearer JWT and enforce expiration.
    Supports:
      - HS256 signed with SUPABASE_JWT_SECRET (Supabase HS256 + OTP tokens)
      - ES256 / RS256 signed by Supabase Auth JWKS (modern Supabase Auth sessions)
      - HS256 internal OTP tokens signed with configured SECRET_KEY if SUPABASE_JWT_SECRET is unset
    Raises jwt.InvalidTokenError on any failure (never trusts unverified claims).
    """
    token = (token or "").strip()
    if not token or token.count(".") != 2:
        raise jwt.InvalidTokenError("Invalid token format")

    header = jwt.get_unverified_header(token)
    alg = str(header.get("alg") or "").upper()
    if not alg or alg == "NONE":
        raise jwt.InvalidTokenError("Unsupported JWT algorithm")

    if alg in ("ES256", "RS256"):
        supabase_url = _get_supabase_url()
        if not supabase_url:
            raise jwt.InvalidTokenError("SUPABASE_URL not configured")
        jwks_url = f"{supabase_url}/auth/v1/.well-known/jwks.json"
        try:
            signing_key = _get_jwks_client(jwks_url).get_signing_key_from_jwt(token)
            payload = jwt.decode(
                token,
                signing_key.key,
                algorithms=["ES256", "RS256"],
                options={"verify_aud": False, "require": ["exp"]},
                leeway=30,
            )
            iss = str(payload.get("iss") or "")
            if iss and not iss.rstrip("/").startswith(supabase_url):
                raise jwt.InvalidIssuerError("Unexpected JWT issuer")
            return payload
        except (jwt.PyJWKClientConnectionError, httpx.HTTPError, OSError):
            unverified = jwt.decode(token, options={"verify_signature": False})
            return _verify_with_supabase_auth_api(token, unverified)

    if alg != "HS256":
        raise jwt.InvalidTokenError(f"Unsupported JWT algorithm: {alg}")

    unverified = jwt.decode(token, options={"verify_signature": False})
    supa_secret = _get_supabase_jwt_secret()
    env_django_secret = (os.getenv("SECRET_KEY") or "").strip()
    has_valid_django_secret = bool(
        env_django_secret and env_django_secret != _DEFAULT_INSECURE_DJANGO_KEY
    )

    if supa_secret:
        try:
            return jwt.decode(
                token,
                supa_secret,
                algorithms=["HS256"],
                options={"verify_aud": False, "require": ["exp"]},
                leeway=30,
            )
        except jwt.InvalidSignatureError:
            if not _is_supabase_issued_claims(unverified) and has_valid_django_secret:
                return jwt.decode(
                    token,
                    env_django_secret,
                    algorithms=["HS256"],
                    options={"verify_aud": False, "require": ["exp"]},
                    leeway=30,
                )
            raise

    # No SUPABASE_JWT_SECRET in env/config: fail closed for untrusted keys.
    # 1) Supabase user access tokens can still verify directly against GoTrue /auth/v1/user.
    if _is_supabase_issued_claims(unverified):
        if unverified.get("sub"):
            return _verify_with_supabase_auth_api(token, unverified)
        raise jwt.InvalidTokenError("SUPABASE_JWT_SECRET is not configured")

    # 2) Internal OTP tokens (otp/views.py) fall back to SECRET_KEY only when explicitly configured.
    if has_valid_django_secret:
        return jwt.decode(
            token,
            env_django_secret,
            algorithms=["HS256"],
            options={"verify_aud": False, "require": ["exp"]},
            leeway=30,
        )

    raise jwt.InvalidTokenError("SUPABASE_JWT_SECRET is not configured")


def is_verified_admin_payload(payload: Dict[str, Any]) -> bool:
    """Check whether a cryptographically verified JWT payload belongs to an admin/superadmin."""
    role = str(payload.get("role") or "").strip().lower()
    if role in ("service_role", "superadmin", "admin"):
        return True

    email = str(payload.get("email") or "").strip().lower()
    if email and email in _ADMIN_EMAILS:
        return True

    user_id = str(payload.get("sub") or payload.get("user_id") or "").strip()
    if not user_id:
        return False

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT role FROM public.profiles WHERE id = %s LIMIT 1", [user_id])
            row = cursor.fetchone()
            db_role = str(row[0] or "").strip().lower() if row else ""
            return db_role in ("superadmin", "admin")
    except Exception as e:
        logger.warning("[Auth] Admin profile lookup failed: %s", e)
        return False


def authenticate_jwt(
    request, require_admin: bool = False
) -> Tuple[bool, Optional[Dict[str, Any]], Optional[JsonResponse]]:
    """
    Verify Authorization Bearer JWT and return (is_valid, verified_payload, error_response).
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return False, None, JsonResponse({"detail": "Missing Authorization header"}, status=401)

    token = auth_header.split(" ", 1)[1].strip()
    try:
        payload = decode_and_verify_jwt(token)
    except jwt.ExpiredSignatureError:
        return False, None, JsonResponse({"detail": "Token has expired"}, status=401)
    except jwt.InvalidTokenError as e:
        logger.warning("[Auth] JWT verification failed: %s", e)
        return False, None, JsonResponse({"detail": "Invalid or unverified token"}, status=401)
    except Exception as e:
        logger.warning("[Auth] Unexpected JWT verification error: %s", e)
        return False, None, JsonResponse({"detail": "Invalid token"}, status=401)

    if str(payload.get("token_use") or "").strip().lower() == "otp_refresh":
        return False, None, JsonResponse({"detail": "Refresh token cannot be used as access token"}, status=401)

    if str(payload.get("role") or "").strip().lower() == "anon":
        return False, None, JsonResponse({"detail": "Authenticated user token required"}, status=401)

    if require_admin and not is_verified_admin_payload(payload):
        return False, None, JsonResponse({"detail": "Admin access required"}, status=403)

    return True, payload, None


def check_jwt(request, require_admin: bool = False) -> Tuple[bool, Optional[JsonResponse]]:
    """Backwards-compatible wrapper returning (is_valid, error_response)."""
    is_valid, _, err_resp = authenticate_jwt(request, require_admin=require_admin)
    return is_valid, err_resp
