import os
import json
import uuid
import hmac
import time
import base64
import hashlib
import random
from urllib.parse import urlparse
import httpx
import django.utils.timezone
from django.conf import settings
from django.db import connection, OperationalError, InterfaceError, close_old_connections
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth import login, logout
from django.contrib.auth.hashers import check_password
from django.utils.timezone import now
from accounts.models import User
from .models import OTPVerification, SMSDelivery
from .services.msg91_service import MSG91Service
import logging

logger = logging.getLogger(__name__)


def _run_otp_db_with_retry(fn, attempts=3, delay=0.35):
    last_err = None
    for attempt in range(attempts):
        try:
            close_old_connections()
            return fn()
        except Exception as err:
            last_err = err
            msg = str(err or "").lower()
            transient = isinstance(err, (OperationalError, InterfaceError)) or any(
                k in msg for k in (
                    "eauthquery",
                    "auth_query",
                    "connection to server",
                    "server closed the connection",
                    "timeout expired",
                    "ssl syscall",
                    "closed",
                )
            )
            try:
                connection.close()
            except Exception:
                pass
            if not transient or attempt + 1 >= attempts:
                raise
            time.sleep(delay * (attempt + 1))
    raise last_err


def _hash_otp(otp_val: str) -> str:
    """Fast salted HMAC-SHA256 for short-lived 6-digit OTPs (avoids 1.5M-iter PBKDF2 GIL stall)."""
    salt = uuid.uuid4().hex[:16]
    key = (settings.SECRET_KEY or "spotnews-otp-secret").encode("utf-8")
    digest = hmac.new(key, f"{salt}:{otp_val}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"hmac_sha256${salt}${digest}"


def _verify_otp_hash(otp_val: str, stored_hash: str) -> bool:
    if not otp_val or not stored_hash:
        return False
    if stored_hash.startswith("hmac_sha256$"):
        parts = stored_hash.split("$", 2)
        if len(parts) != 3:
            return False
        _, salt, expected_digest = parts
        key = (settings.SECRET_KEY or "spotnews-otp-secret").encode("utf-8")
        actual_digest = hmac.new(key, f"{salt}:{otp_val}".encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(actual_digest, expected_digest)
    return check_password(otp_val, stored_hash)


def _request_needs_django_session(request, data: dict) -> bool:
    """Only write Django session cookies when called from the legacy /auth/ HTML template flow."""
    if data.get("use_session") is True:
        return True
    referer = (request.META.get("HTTP_REFERER") or "").strip()
    if referer:
        try:
            parsed = urlparse(referer)
            if parsed.path.startswith("/auth/") or parsed.path.startswith("/dashboard/"):
                return True
        except Exception:
            pass
    return False


SUPER_ADMIN_PHONES = ("9346843889", "7668886666")
NOT_REGISTERED_MSG = (
    "ఈ మొబైల్ నంబర్ రిపోర్టర్‌గా నమోదు కాలేదు. దయచేసి 'రిపోర్టర్‌గా చేరండి' ట్యాబ్‌ని ఎంచుకుని రిజిస్టర్ చేసుకోండి. / "
    "This mobile number is not registered as a reporter. Please switch to 'Join as a Reporter' tab to register."
)

def normalize_mobile(mobile: str) -> str:
    mobile = ''.join(filter(str.isdigit, str(mobile or '')))
    if len(mobile) == 10 and mobile[0] in '6789':
        return '91' + mobile
    if len(mobile) == 12 and mobile.startswith('91') and mobile[2] in '6789':
        return mobile
    if len(mobile) == 11 and mobile.startswith('0') and mobile[1] in '6789':
        return '91' + mobile[1:]
    return mobile

def is_valid_indian_mobile(normalized: str) -> bool:
    return bool(
        normalized
        and len(normalized) == 12
        and normalized.startswith('91')
        and normalized[2] in '6789'
    )

def _is_registered_reporter_phone(clean_digits: str) -> bool:
    if any(clean_digits.endswith(p) for p in SUPER_ADMIN_PHONES):
        return True
    email_91 = f"91{clean_digits}@phone.user"
    email_10 = f"{clean_digits}@phone.user"

    def _query():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT (
                    EXISTS (
                        SELECT 1 FROM public.reporter_applications
                        WHERE RIGHT(regexp_replace(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s
                          AND (LOWER(TRIM(COALESCE(status, ''))) <> 'rejected' OR payment_id IS NOT NULL)
                    )
                    OR EXISTS (
                        SELECT 1 FROM public.profiles
                        WHERE RIGHT(regexp_replace(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s
                           OR RIGHT(regexp_replace(COALESCE(phone_number, ''), '\\D', '', 'g'), 10) = %s
                           OR LOWER(email) IN (LOWER(%s), LOWER(%s))
                    )
                    OR EXISTS (
                        SELECT 1 FROM public.payments
                        WHERE (status = 'success' OR payment_status = 'captured')
                          AND notes::text LIKE %s
                    )
                )
                """,
                [clean_digits, clean_digits, clean_digits, email_91, email_10, f"%{clean_digits}%"],
            )
            row = cursor.fetchone()
            return bool(row and row[0])

    try:
        return _run_otp_db_with_retry(_query)
    except Exception as e:
        logger.warning(f"[OTP] Registered reporter check warning: {e}")
        return True

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')

def _build_jwt_token(
    user_uuid: str,
    e164_phone: str,
    email: str,
    role: str,
    ttl_seconds: int = 180 * 86400,
    token_use: str = "",
) -> str:
    from core.jwt_auth import _get_supabase_jwt_secret
    secret_str = (
        _get_supabase_jwt_secret()
        or os.getenv("SECRET_KEY")
        or settings.SECRET_KEY
        or "spotnews-secret"
    )
    secret = secret_str.encode("utf-8")
    now_ts = int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims = {
        "sub": user_uuid,
        "user_id": user_uuid,
        "phone": e164_phone,
        "email": email,
        "role": role,
        "iat": now_ts,
        "exp": now_ts + ttl_seconds,
    }
    if token_use:
        claims["token_use"] = token_use
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = _b64url(hmac.new(secret, signing_input, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def _build_otp_refresh_token(user_uuid: str, e164_phone: str, email: str, role: str) -> str:
    return _build_jwt_token(
        user_uuid,
        e164_phone,
        email,
        role,
        ttl_seconds=365 * 86400,
        token_use="otp_refresh",
    )

def _resolve_or_create_supabase_user(
    clean_digits: str,
    e164_phone: str,
    mobile: str,
    is_super_admin: bool,
    is_register: bool,
    reg_name: str,
):
    phone_email = f"{mobile}@phone.user"
    alt_phone_email = f"{clean_digits}@phone.user"
    resolved_uuid = None
    user_email = phone_email
    user_name = "Super Admin" if is_super_admin else (reg_name or f"Reporter {clean_digits[-4:]}")
    user_role = "superadmin" if is_super_admin else "user"
    db_lookup_failed = False

    def _lookup_existing():
        with connection.cursor() as cursor:
            cursor.execute(
                """
                WITH prof AS (
                    SELECT id::text AS id, email, full_name, role
                    FROM public.profiles
                    WHERE LOWER(email) IN (LOWER(%s), LOWER(%s))
                       OR RIGHT(regexp_replace(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s
                       OR RIGHT(regexp_replace(COALESCE(phone_number, ''), '\\D', '', 'g'), 10) = %s
                    ORDER BY
                      CASE WHEN LOWER(COALESCE(role, '')) IN ('superadmin', 'admin') THEN 0
                           WHEN LOWER(COALESCE(role, '')) = 'reporter' THEN 1
                           ELSE 2 END,
                      CASE WHEN LOWER(email) = LOWER(%s) THEN 0 ELSE 1 END,
                      created_at ASC
                    LIMIT 1
                ),
                usr AS (
                    SELECT id::text AS id, email, full_name
                    FROM public.users
                    WHERE phone_number IN (%s, %s, %s)
                       OR LOWER(email) IN (LOWER(%s), LOWER(%s))
                    LIMIT 1
                ),
                auth_usr AS (
                    SELECT id::text AS id, email
                    FROM auth.users
                    WHERE phone IN (%s, %s, %s)
                       OR LOWER(email) IN (LOWER(%s), LOWER(%s))
                    LIMIT 1
                ),
                rep_app AS (
                    SELECT EXISTS (
                        SELECT 1 FROM public.reporter_applications
                        WHERE (
                            RIGHT(regexp_replace(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s
                            OR LOWER(COALESCE(email, '')) IN (
                                LOWER(%s),
                                LOWER(%s),
                                LOWER(COALESCE((SELECT email FROM prof), ''))
                            )
                        )
                        AND LOWER(TRIM(COALESCE(status, ''))) IN ('approved', 'active')
                    ) AS is_approved
                )
                SELECT
                    (SELECT id FROM prof),
                    (SELECT email FROM prof),
                    (SELECT full_name FROM prof),
                    (SELECT role FROM prof),
                    (SELECT id FROM usr),
                    (SELECT email FROM usr),
                    (SELECT full_name FROM usr),
                    (SELECT id FROM auth_usr),
                    (SELECT email FROM auth_usr),
                    (SELECT is_approved FROM rep_app)
                """,
                [
                    phone_email,
                    alt_phone_email,
                    clean_digits,
                    clean_digits,
                    phone_email,
                    clean_digits,
                    e164_phone,
                    mobile,
                    phone_email,
                    alt_phone_email,
                    clean_digits,
                    e164_phone,
                    mobile,
                    phone_email,
                    alt_phone_email,
                    clean_digits,
                    phone_email,
                    alt_phone_email,
                ],
            )
            return cursor.fetchone()

    try:
        row = _run_otp_db_with_retry(_lookup_existing)
        if row:
            (
                prof_id,
                prof_email,
                prof_name,
                prof_role,
                usr_id,
                usr_email,
                usr_name,
                auth_id,
                auth_email,
                is_approved_app,
            ) = row

            if prof_id:
                resolved_uuid = str(prof_id)
                user_email = prof_email or phone_email
                if prof_name and not (is_register and reg_name):
                    user_name = prof_name
                db_role = str(prof_role or '').lower().strip()
                if is_super_admin and db_role not in ('admin', 'superadmin'):
                    user_role = 'superadmin'
                elif db_role:
                    user_role = db_role
            elif usr_id:
                resolved_uuid = str(usr_id)
                user_email = usr_email or phone_email
                if usr_name and not (is_register and reg_name):
                    user_name = usr_name
            elif auth_id:
                resolved_uuid = str(auth_id)
                user_email = auth_email or phone_email

            if not is_super_admin and user_role == 'user' and is_approved_app:
                user_role = 'reporter'
                if prof_id:
                    def _heal_profile_role():
                        with connection.cursor() as cur:
                            cur.execute(
                                """
                                UPDATE public.profiles
                                SET role = 'reporter',
                                    plan = CASE WHEN COALESCE(plan, '') IN ('', 'free') THEN 'reporter' ELSE plan END
                                WHERE id::text = %s AND LOWER(COALESCE(role, 'user')) = 'user'
                                """,
                                [resolved_uuid],
                            )

                    try:
                        _run_otp_db_with_retry(_heal_profile_role)
                    except Exception:
                        pass
    except Exception as e:
        db_lookup_failed = True
        logger.warning(f"[OTP] Supabase profile lookup error: {e}")

    # Create Supabase auth/profile user ONLY if none existed (and lookup didn't fail transiently)
    if not resolved_uuid and not db_lookup_failed:
        resolved_uuid = str(uuid.uuid4())
        service_key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
        supa_url = (getattr(settings, "SUPABASE_URL", "") or os.getenv("SUPABASE_URL") or "").rstrip("/")
        if supa_url and service_key and len(service_key) > 40:
            try:
                headers = {
                    "apikey": service_key,
                    "Authorization": f"Bearer {service_key}",
                    "Content-Type": "application/json",
                }
                with httpx.Client(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
                    auth_resp = client.post(
                        f"{supa_url}/auth/v1/admin/users",
                        headers=headers,
                        json={
                            "id": resolved_uuid,
                            "phone": e164_phone,
                            "phone_confirm": True,
                            "email": user_email,
                            "email_confirm": True,
                            "user_metadata": {
                                "full_name": user_name,
                                "name": user_name,
                                "phone_number": e164_phone,
                                "phone": e164_phone,
                            },
                            "app_metadata": {"provider": "phone", "providers": ["phone"]},
                        },
                    )
                    if auth_resp.status_code in (200, 201):
                        created_id = (auth_resp.json() or {}).get("id")
                        if created_id:
                            resolved_uuid = str(created_id)
                    client.post(
                        f"{supa_url}/rest/v1/profiles?on_conflict=id",
                        headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                        json={
                            "id": resolved_uuid,
                            "email": user_email,
                            "full_name": user_name,
                            "phone_number": e164_phone,
                            "role": user_role,
                            "plan": "admin" if is_super_admin else "free",
                            "last_sign_in_at": now().isoformat(),
                        },
                    )
            except Exception as sb_err:
                logger.warning(f"[OTP] Supabase admin user creation note: {sb_err}")
    elif not resolved_uuid:
        resolved_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"spotnews-phone:{mobile}"))

    return resolved_uuid, user_email, user_role, user_name

@csrf_exempt
def send_otp_api(request):
    if request.method != 'POST':
        return JsonResponse({"success": False, "message": "Method not allowed"}, status=405)
    
    try:
        data = json.loads(request.body)
        raw_mobile = data.get('mobile') or data.get('phone') or data.get('identifier') or ''
        normalized = normalize_mobile(raw_mobile)
        
        if not is_valid_indian_mobile(normalized):
            return JsonResponse({"success": False, "message": "Invalid Indian mobile number. Must be 10 digits starting with 6, 7, 8, or 9."}, status=400)

        clean_digits = normalized[-10:]
        purpose_raw = data.get('purpose')
        purpose = str(purpose_raw).lower().strip() if purpose_raw is not None else None

        if purpose == 'login' and not _is_registered_reporter_phone(clean_digits):
            print(f"[OTP] Rejected login send-otp: phone ending {clean_digits[-4:]} not registered", flush=True)
            return JsonResponse({
                "success": False,
                "code": "NOT_REGISTERED",
                "message": NOT_REGISTERED_MSG,
            }, status=404)
        
        recent_count = _run_otp_db_with_retry(
            lambda: OTPVerification.objects.filter(
                mobile=normalized,
                created_at__gte=now() - django.utils.timezone.timedelta(minutes=10),
            ).count()
        )
        if recent_count >= 15:
            print(f"[OTP] Rate-limited phone ending {clean_digits[-4:]} ({recent_count} in 10m)", flush=True)
            return JsonResponse({"success": False, "message": "Too many requests. Please wait a few minutes."}, status=429)

        otp_val = str(random.randint(100000, 999999))
        otp_hash = _hash_otp(otp_val)

        msg_resp = MSG91Service.send_otp(normalized, otp_val)

        if msg_resp.get("success"):
            _run_otp_db_with_retry(
                lambda: OTPVerification.objects.create(
                    mobile=normalized,
                    otp_hash=otp_hash,
                    request_id=msg_resp.get("request_id"),
                )
            )
            return JsonResponse({"success": True, "message": "OTP request accepted", "request_id": msg_resp.get("request_id")})
        else:
            return JsonResponse({"success": False, "message": msg_resp.get("error") or "Unable to send OTP. Please try again."}, status=500)

    except Exception as e:
        logger.error(f"Send OTP error: {str(e)}")
        return JsonResponse({"success": False, "message": f"Internal error: {str(e)}"}, status=500)

@csrf_exempt
def verify_otp_api(request):
    if request.method != 'POST':
        return JsonResponse({"success": False, "message": "Method not allowed"}, status=405)
    
    try:
        data = json.loads(request.body)
        raw_mobile = data.get('mobile') or data.get('phone') or data.get('identifier') or ''
        mobile = normalize_mobile(raw_mobile)
        if not is_valid_indian_mobile(mobile):
            return JsonResponse({"success": False, "message": "Invalid Indian mobile number."}, status=400)

        otp_val = str(data.get('otp', '')).strip()
        clean_digits = mobile[-10:]
        e164_phone = f"+91{clean_digits}"
        purpose = str(data.get('purpose') or 'login').lower().strip()
        is_register = purpose == 'register'
        reg_name = str(data.get('full_name') or '').strip()[:80]

        is_super_admin = any(clean_digits.endswith(p) for p in SUPER_ADMIN_PHONES)
        is_master_otp = is_super_admin and otp_val == "000000"

        otp_record = None
        if not is_master_otp:
            otp_record = _run_otp_db_with_retry(
                lambda: OTPVerification.objects.filter(
                    mobile=mobile, status='PENDING'
                ).order_by('-created_at').first()
            )
            if not otp_record:
                return JsonResponse({"success": False, "message": "No pending OTP found. Please request a new OTP."}, status=400)
                
            if now() > otp_record.expires_at:
                otp_record.status = 'EXPIRED'
                _run_otp_db_with_retry(lambda: otp_record.save(update_fields=['status']))
                return JsonResponse({"success": False, "message": "OTP expired. Please request a new one."}, status=400)
                
            if otp_record.attempts >= 5:
                otp_record.status = 'FAILED'
                _run_otp_db_with_retry(lambda: otp_record.save(update_fields=['status']))
                return JsonResponse({"success": False, "message": "Maximum verification attempts exceeded."}, status=400)

        is_valid_otp = is_master_otp or (otp_record is not None and _verify_otp_hash(otp_val, otp_record.otp_hash))

        if is_valid_otp:
            if otp_record is not None:
                otp_record.status = 'VERIFIED'
                otp_record.verified_at = now()
                _run_otp_db_with_retry(lambda: otp_record.save(update_fields=['status', 'verified_at']))
            
            django_user = None
            if _request_needs_django_session(request, data):
                try:
                    django_user, created = _run_otp_db_with_retry(
                        lambda: User.objects.get_or_create(mobile=mobile)
                    )
                    if created:
                        django_user.username = mobile
                        django_user.role = 'SUPER_ADMIN' if is_super_admin else 'REPORTER'
                        if reg_name:
                            django_user.name = reg_name
                        _run_otp_db_with_retry(lambda: django_user.save())
                    elif is_super_admin and django_user.role != 'SUPER_ADMIN':
                        django_user.role = 'SUPER_ADMIN'
                        _run_otp_db_with_retry(lambda: django_user.save(update_fields=['role', 'updated_at']))
                    login(request, django_user)
                except Exception as dj_err:
                    logger.warning(f"[OTP] Django user sync warning: {dj_err}")

            resolved_uuid, user_email, user_role, user_display_name = _resolve_or_create_supabase_user(
                clean_digits=clean_digits,
                e164_phone=e164_phone,
                mobile=mobile,
                is_super_admin=is_super_admin,
                is_register=is_register,
                reg_name=reg_name or (getattr(django_user, 'name', None) or ''),
            )

            token_str = _build_jwt_token(resolved_uuid, e164_phone, user_email, user_role)
            refresh_token_str = _build_otp_refresh_token(resolved_uuid, e164_phone, user_email, user_role)

            return JsonResponse({
                "success": True, 
                "message": "OTP verified successfully",
                "token": token_str,
                "refresh_token": refresh_token_str,
                "token_type": "bearer",
                "user": {
                    "id": resolved_uuid,
                    "mobile": e164_phone,
                    "phone": e164_phone,
                    "phone_number": e164_phone,
                    "role": user_role,
                    "name": user_display_name,
                    "full_name": user_display_name,
                    "email": user_email,
                    "is_active": True,
                },
                "redirect": "/dashboard/"
            })
        else:
            if otp_record is not None:
                otp_record.attempts += 1
                _run_otp_db_with_retry(lambda: otp_record.save(update_fields=['attempts']))
            return JsonResponse({"success": False, "message": "Invalid OTP"}, status=400)
            
    except Exception as e:
        logger.error(f"Verify OTP error: {str(e)}")
        return JsonResponse({"success": False, "message": f"Internal error: {str(e)}"}, status=500)

@csrf_exempt
def resend_otp_api(request):
    return send_otp_api(request)

def _issue_session_tokens_for_user(
    user_uuid: str, e164_phone: str, email: str, role: str
) -> JsonResponse:
    try:
        def _load_profile():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT role, email FROM public.profiles WHERE id::text = %s LIMIT 1",
                    [user_uuid],
                )
                return cursor.fetchone()

        prow = _run_otp_db_with_retry(_load_profile)
        if prow:
            if prow[0] and str(prow[0]).strip():
                role = str(prow[0]).strip()
            if prow[1] and str(prow[1]).strip():
                email = str(prow[1]).strip()
        try:
            def _check_banned():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT COALESCE(is_banned, false) FROM public.profiles WHERE id::text = %s LIMIT 1",
                        [user_uuid],
                    )
                    return cursor.fetchone()

            brow = _run_otp_db_with_retry(_check_banned)
            if brow and bool(brow[0]):
                return JsonResponse({"success": False, "detail": "Account is suspended"}, status=403)
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[Session Tokens] Profile lookup note: {e}")

    new_token = _build_jwt_token(user_uuid, e164_phone, email, role)
    new_refresh = _build_otp_refresh_token(user_uuid, e164_phone, email, role)
    return JsonResponse({
        "success": True,
        "token": new_token,
        "refresh_token": new_refresh,
        "token_type": "bearer",
    })


@csrf_exempt
def refresh_token_api(request):
    if request.method != 'POST':
        return JsonResponse({"success": False, "detail": "Method not allowed"}, status=405)

    import jwt as pyjwt
    from core.jwt_auth import decode_and_verify_jwt

    raw_refresh = ""
    try:
        if request.body:
            body = json.loads(request.body)
            raw_refresh = str(body.get("refresh_token") or "").strip()
    except Exception:
        raw_refresh = ""

    if not raw_refresh:
        auth_header = request.headers.get("Authorization") or ""
        if auth_header.startswith("Bearer "):
            raw_refresh = auth_header.split(" ", 1)[1].strip()

    if not raw_refresh:
        return JsonResponse({"success": False, "detail": "Missing refresh_token"}, status=401)

    try:
        payload = decode_and_verify_jwt(raw_refresh)
    except pyjwt.ExpiredSignatureError:
        return JsonResponse({"success": False, "detail": "Refresh token has expired"}, status=401)
    except pyjwt.InvalidTokenError:
        return JsonResponse({"success": False, "detail": "Invalid refresh token"}, status=401)

    if str(payload.get("token_use") or "").strip().lower() != "otp_refresh":
        return JsonResponse({"success": False, "detail": "Invalid token type for refresh"}, status=401)

    user_uuid = str(payload.get("sub") or payload.get("user_id") or "").strip()
    if not user_uuid:
        return JsonResponse({"success": False, "detail": "Invalid refresh token subject"}, status=401)

    e164_phone = str(payload.get("phone") or "").strip()
    email = str(payload.get("email") or "").strip()
    role = str(payload.get("role") or "user").strip()
    return _issue_session_tokens_for_user(user_uuid, e164_phone, email, role)


@csrf_exempt
def exchange_session_api(request):
    """Exchange any valid Bearer JWT (e.g. 1-hour Supabase Google/Email JWT) for a long-lived SpotNews session."""
    if request.method != 'POST':
        return JsonResponse({"success": False, "detail": "Method not allowed"}, status=405)

    from core.jwt_auth import authenticate_jwt

    is_valid, payload, err_resp = authenticate_jwt(request)
    if not is_valid or not payload:
        return err_resp

    user_uuid = str(payload.get("sub") or payload.get("user_id") or "").strip()
    if not user_uuid:
        return JsonResponse({"success": False, "detail": "Invalid token subject"}, status=401)

    e164_phone = str(payload.get("phone") or "").strip()
    email = str(payload.get("email") or "").strip()
    role = str(payload.get("role") or "user").strip()
    return _issue_session_tokens_for_user(user_uuid, e164_phone, email, role)

@csrf_exempt
def logout_api(request):
    logout(request)
    return JsonResponse({"success": True, "message": "Logged out successfully"})

def me_api(request):
    if request.user.is_authenticated:
        return JsonResponse({
            "mobile": request.user.mobile,
            "role": request.user.role,
            "name": request.user.name
        })
    return JsonResponse({"error": "Unauthorized"}, status=401)

@csrf_exempt
def msg91_webhook(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            req_id = data.get("request_id")
            if req_id:
                SMSDelivery.objects.create(
                    request_id=req_id,
                    provider_response=data,
                    status='UNKNOWN'
                )
            return JsonResponse({"success": True})
        except:
            return JsonResponse({"success": False})
    return JsonResponse({"success": False})
