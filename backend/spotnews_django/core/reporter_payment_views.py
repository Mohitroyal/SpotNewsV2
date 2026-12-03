import json
import os
import hmac
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.db import connection
import psycopg2
import httpx

# Configuration
DEFAULT_PRICE_INR = int(os.getenv("REPORTER_MEMBERSHIP_PRICE_INR", "499"))
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "rzp_live_TpNZ0nDgvTDXOU")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "")
DATABASE_POOLER_URL = os.getenv(
    "DATABASE_URL", 
    "postgresql://postgres.rffrqokpnqoycpozrjuc:9346843889v@aws-1-ap-northeast-2.pooler.supabase.com:5432/postgres"
)

def get_db_cursor():
    """
    Returns (conn, cursor). If django connection is postgresql, uses it.
    Otherwise connects directly to the Supabase postgresql pooler.
    """
    if connection.vendor == 'postgresql':
        return connection, connection.cursor()
    conn = psycopg2.connect(DATABASE_POOLER_URL)
    return conn, conn.cursor()

def is_test_dummy_key():
    return not RAZORPAY_KEY_ID or "dummy" in RAZORPAY_KEY_ID or RAZORPAY_KEY_ID == "rzp_test_spotnews_dummy"

def has_live_razorpay_credentials():
    return bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET and not is_test_dummy_key())

def capture_razorpay_payment_if_authorized(payment_id: str, fallback_amount_paise: int = 49900):
    """
    Fetches payment status from Razorpay API and explicitly captures it if still
    in 'authorized' state (prevents 3-5 day auto-refund on uncaptured payments).
    Returns (is_valid_or_captured, payment_payload_or_error).
    """
    if not payment_id or not payment_id.startswith("pay_") or not has_live_razorpay_credentials():
        return True, {}

    auth = (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
    try:
        res = httpx.get(f"https://api.razorpay.com/v1/payments/{payment_id}", auth=auth, timeout=10.0)
        if res.status_code != 200:
            print(f"Razorpay payment fetch warning ({res.status_code}): {res.text}")
            return True, {}

        pay_data = res.json()
        pay_status = (pay_data.get("status") or "").lower()
        pay_amount = int(pay_data.get("amount") or fallback_amount_paise or 49900)
        pay_currency = pay_data.get("currency") or "INR"

        if pay_status == "captured":
            return True, pay_data

        if pay_status == "authorized":
            cap_res = httpx.post(
                f"https://api.razorpay.com/v1/payments/{payment_id}/capture",
                json={"amount": pay_amount, "currency": pay_currency},
                auth=auth,
                timeout=10.0,
            )
            if cap_res.status_code in (200, 201):
                return True, cap_res.json()
            print(f"Razorpay capture error ({cap_res.status_code}): {cap_res.text}")
            return False, {"error": f"Payment capture failed: {cap_res.text}"}

        if pay_status in ("failed", "refunded"):
            err_desc = pay_data.get("error_description") or f"Payment status is {pay_status}"
            return False, {"error": err_desc, "razorpay_status": pay_status}

        return True, pay_data
    except Exception as e:
        print(f"Razorpay fetch/capture exception: {e}")
        return True, {}

@csrf_exempt
def get_payment_config(request):
    """
    Returns public payment gateway configuration (Key ID, amount, currency, mode)
    """
    return JsonResponse({
        "success": True,
        "key_id": RAZORPAY_KEY_ID,
        "amount_inr": DEFAULT_PRICE_INR,
        "amount_paise": DEFAULT_PRICE_INR * 100,
        "currency": "INR",
        "is_test_mode": not has_live_razorpay_credentials() or RAZORPAY_KEY_ID.startswith("rzp_test_"),
        "has_key_secret": bool(RAZORPAY_KEY_SECRET),
        "membership_duration_days": 365
    })

@csrf_exempt
def create_payment_order(request):
    """
    POST /api/v1/reporter/payment/create-order
    Creates a Razorpay order on the backend using server-configured pricing.
    """
    if request.method != 'POST':
        return JsonResponse({"error": "Method not allowed"}, status=405)
    
    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = {}

    identifier = (data.get('email') or data.get('ref_no') or data.get('user_id') or data.get('phone') or '').strip()
    ref_no = (data.get('ref_no') or data.get('user_id') or '').strip()
    purpose = (data.get('purpose') or 'reporter_membership').strip()
    ad_id = (data.get('ad_id') or '').strip()
    try:
        requested_amount_paise = int(data.get('amount') or 0)
    except Exception:
        requested_amount_paise = 0
    
    if not identifier and not ref_no:
        identifier = f"user_{int(datetime.now().timestamp())}"

    # Handle Local Ad order creation cleanly without requiring reporter_applications DB rows
    if purpose == 'local_ad':
        amount_paise = requested_amount_paise if requested_amount_paise >= 100 else 100
        currency = "INR"
        receipt_id = f"ad_{(ad_id or ref_no or 'local')[:8]}_{int(datetime.now().timestamp())}"
        razorpay_order_id = None
        order_mode = "fallback"

        if has_live_razorpay_credentials():
            try:
                auth = (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
                order_payload = {
                    "amount": amount_paise,
                    "currency": currency,
                    "receipt": receipt_id,
                    "payment_capture": 1,
                    "notes": {
                        "ad_id": ad_id,
                        "user_id": identifier,
                        "purpose": "Spot News Local Ad Placement"
                    }
                }
                res = httpx.post("https://api.razorpay.com/v1/orders", json=order_payload, auth=auth, timeout=10.0)
                if res.status_code in (200, 201):
                    razorpay_order_id = res.json().get("id")
                    order_mode = "razorpay_test" if RAZORPAY_KEY_ID.startswith("rzp_test_") else "razorpay_live"
                else:
                    print(f"Razorpay local_ad order creation failed ({res.status_code}): {res.text}")
                    order_mode = "fallback_api_error"
                    razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"
            except Exception as e:
                print(f"Error calling Razorpay API for local_ad: {e}")
                order_mode = "fallback_exception"
                razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"
        else:
            order_mode = "fallback_missing_secret" if not RAZORPAY_KEY_SECRET else "fallback_dummy_key"
            razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"

        return JsonResponse({
            "success": True,
            "order_id": razorpay_order_id,
            "order_mode": order_mode,
            "amount": amount_paise,
            "amount_inr": round(amount_paise / 100, 2),
            "currency": currency,
            "key_id": RAZORPAY_KEY_ID,
            "ad_id": ad_id,
            "description": "Spot News Local Ad Placement"
        })

    conn, cur = get_db_cursor()
    try:
        # 1. Fetch application details
        row = None
        if ref_no:
            cur.execute("""
                SELECT id, name, email, phone, status, state, district, payment_id, reporter_id, valid_until
                FROM public.reporter_applications
                WHERE id::text = %s OR email = %s
                LIMIT 1
            """, (ref_no, identifier))
            row = cur.fetchone()
        
        if not row and identifier:
            cur.execute("""
                SELECT id, name, email, phone, status, state, district, payment_id, reporter_id, valid_until
                FROM public.reporter_applications
                WHERE email = %s OR phone = %s
                ORDER BY created_at DESC
                LIMIT 1
            """, (identifier, identifier))
            row = cur.fetchone()

        if row:
            app_id = str(row[0])
            app_name = row[1] or "Reporter Candidate"
            app_email = row[2] or ""
            app_phone = row[3] or ""
            app_status = (row[4] or "").lower()
            app_state = row[5] or "Telangana"
            app_district = row[6] or "Hyderabad"
            existing_payment_id = row[7]
            existing_reporter_id = row[8]
            existing_valid_until = row[9]
        else:
            app_id = ref_no or str(uuid.uuid4())
            app_name = data.get('name') or "Reporter Candidate"
            app_email = identifier if '@' in identifier else ""
            app_phone = identifier if identifier.isdigit() else ""
            app_status = "approved"
            app_state = "Telangana"
            app_district = "Hyderabad"
            existing_payment_id = None
            existing_reporter_id = None
            existing_valid_until = None

        # 4. Create Razorpay order
        effective_price_inr = DEFAULT_PRICE_INR if DEFAULT_PRICE_INR > 0 else (
            int(requested_amount_paise // 100) if requested_amount_paise >= 100 else 499
        )
        amount_paise = requested_amount_paise if (DEFAULT_PRICE_INR <= 0 and requested_amount_paise >= 100) else (effective_price_inr * 100)
        currency = "INR"
        receipt_id = f"rcpt_{app_id[:8]}_{int(datetime.now().timestamp())}"

        razorpay_order_id = None
        order_mode = "fallback"

        if has_live_razorpay_credentials():
            # Real Razorpay API call
            try:
                auth = (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
                order_payload = {
                    "amount": amount_paise,
                    "currency": currency,
                    "receipt": receipt_id,
                    "payment_capture": 1,
                    "notes": {
                        "application_id": app_id,
                        "email": app_email,
                        "name": app_name,
                        "purpose": "Spot News Reporter Annual Membership"
                    }
                }
                res = httpx.post("https://api.razorpay.com/v1/orders", json=order_payload, auth=auth, timeout=10.0)
                if res.status_code in (200, 201):
                    razorpay_order_id = res.json().get("id")
                    order_mode = "razorpay_test" if RAZORPAY_KEY_ID.startswith("rzp_test_") else "razorpay_live"
                else:
                    print(f"Razorpay order creation failed ({res.status_code}): {res.text}")
                    order_mode = "fallback_api_error"
                    # Fallback to test mode order
                    razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"
            except Exception as e:
                print(f"Error calling Razorpay API: {e}")
                order_mode = "fallback_exception"
                razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"
        else:
            # Missing RAZORPAY_KEY_SECRET or dummy key
            order_mode = "fallback_missing_secret" if not RAZORPAY_KEY_SECRET else "fallback_dummy_key"
            razorpay_order_id = f"order_test_{uuid.uuid4().hex[:14]}"

        # 5. Record order in payments table
        payment_record_id = str(uuid.uuid4())
        cur.execute("""
            INSERT INTO public.payments (
                id, application_id, amount, currency, payment_status, 
                payment_method, razorpay_order_id, receipt, notes, created_at, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)
        """, (
            payment_record_id, app_id, effective_price_inr, currency, 
            "created", "razorpay", razorpay_order_id, receipt_id,
            json.dumps({"name": app_name, "email": app_email, "order_mode": order_mode}), "pending"
        ))

        # 6. Update order_id and payment_status on reporter_applications
        cur.execute("""
            UPDATE public.reporter_applications
            SET order_id = %s, payment_status = 'pending', updated_at = NOW()
            WHERE id = %s
        """, (razorpay_order_id, app_id))

        conn.commit()

        return JsonResponse({
            "success": True,
            "order_id": razorpay_order_id,
            "order_mode": order_mode,
            "amount": amount_paise,
            "amount_inr": effective_price_inr,
            "currency": currency,
            "key_id": RAZORPAY_KEY_ID,
            "ref_no": app_id,
            "name": app_name,
            "email": app_email,
            "phone": app_phone,
            "state": app_state,
            "district": app_district,
            "description": f"Spot News Annual Reporter Membership (₹{effective_price_inr})"
        })

    except Exception as e:
        if conn: conn.rollback()
        print(f"Error in create_payment_order: {e}")
        return JsonResponse({"error": str(e)}, status=500)
    finally:
        if cur: cur.close()
        if conn and connection.vendor != 'postgresql': conn.close()

@csrf_exempt
def verify_payment(request):
    """
    POST /api/v1/reporter/payment/verify
    Verifies Razorpay HMAC-SHA256 signature, validates payment capture,
    and idempotently activates reporter role, membership, and unique ID card.
    """
    if request.method != 'POST':
        return JsonResponse({"error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = {}

    razorpay_order_id = (data.get('razorpay_order_id') or '').strip()
    razorpay_payment_id = (data.get('razorpay_payment_id') or '').strip()
    razorpay_signature = (data.get('razorpay_signature') or '').strip()
    application_id = (data.get('application_id') or data.get('ref_no') or '').strip()
    purpose = (data.get('purpose') or 'reporter_membership').strip()

    if not razorpay_payment_id:
        return JsonResponse({"error": "Payment ID or UPI UTR number is required"}, status=400)

    if not razorpay_order_id:
        razorpay_order_id = f"upi_order_{uuid.uuid4().hex[:12]}"

    is_gateway_payment = razorpay_payment_id.startswith('pay_')
    is_upi = (
        razorpay_payment_id.startswith('upi_')
        or razorpay_payment_id.startswith('utr_')
        or ('upi' in razorpay_payment_id.lower() and not is_gateway_payment)
    )

    # 1. Signature Verification (Only for Razorpay gateway with signature & real order)
    if is_gateway_payment and has_live_razorpay_credentials() and razorpay_signature and not razorpay_order_id.startswith(('upi_order_', 'order_test_')):
        generated_signature = hmac.new(
            RAZORPAY_KEY_SECRET.encode('utf-8'),
            f"{razorpay_order_id}|{razorpay_payment_id}".encode('utf-8'),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(generated_signature, razorpay_signature):
            return JsonResponse({"error": "Invalid payment signature verification failed"}, status=400)

    # 1b. Explicitly verify & auto-capture 'authorized' Razorpay payments so they never auto-refund in 3-5 days
    captured_amount_inr = float(DEFAULT_PRICE_INR) if DEFAULT_PRICE_INR > 0 else 0.0
    if is_gateway_payment and has_live_razorpay_credentials():
        fallback_paise = (DEFAULT_PRICE_INR * 100) if DEFAULT_PRICE_INR > 0 else 49900
        cap_ok, cap_info = capture_razorpay_payment_if_authorized(razorpay_payment_id, fallback_paise)
        if not cap_ok:
            return JsonResponse({"error": cap_info.get("error", "Payment was not captured or was rejected by bank")}, status=400)
        if isinstance(cap_info, dict) and cap_info.get("amount"):
            captured_amount_inr = round(float(cap_info["amount"]) / 100.0, 2)

    if purpose == 'local_ad':
        return JsonResponse({
            "success": True,
            "captured": True,
            "payment_id": razorpay_payment_id,
            "message": "Local ad payment verified and captured."
        })

    conn, cur = get_db_cursor()
    try:
        # 2. Check application and payment ownership
        if application_id:
            cur.execute("""
                SELECT id, name, email, phone, status, state, district, reporter_id, valid_until
                FROM public.reporter_applications
                WHERE id::text = %s OR email = %s OR phone = %s OR order_id = %s
                LIMIT 1
            """, (application_id, application_id, application_id, razorpay_order_id))
        else:
            cur.execute("""
                SELECT id, name, email, phone, status, state, district, reporter_id, valid_until
                FROM public.reporter_applications
                WHERE order_id = %s
                LIMIT 1
            """, (razorpay_order_id,))

        app_row = cur.fetchone()
        if not app_row:
            app_id = application_id or str(uuid.uuid4())
            app_name = "Reporter"
            app_email = application_id if '@' in application_id else ""
            app_phone = application_id if application_id.isdigit() else ""
            app_status = "approved"
            app_state = "Telangana"
            app_district = "Hyderabad"
            existing_reporter_id = None
            existing_valid_until = None
        else:
            app_id = str(app_row[0])
            app_name = app_row[1] or "Reporter Candidate"
            app_email = app_row[2] or ""
            app_phone = app_row[3] or ""
            app_status = (app_row[4] or "").lower()
            app_state = app_row[5] or "Telangana"
            app_district = app_row[6] or "Hyderabad"
            existing_reporter_id = app_row[7]
            existing_valid_until = app_row[8]

        # Idempotency check: If already active, return the existing active details immediately
        if app_status == 'active' and existing_reporter_id:
            return JsonResponse({
                "success": True,
                "status": "active",
                "reporter_id": existing_reporter_id,
                "valid_until": str(existing_valid_until) if existing_valid_until else "",
                "message": "Payment verified. Reporter account is already active."
            })

        # Generate unique Reporter ID if not exists
        current_year = datetime.now().year
        # Format: SNP-TS-YYYY-XXXXXX
        state_prefix = "TS"
        if app_state and len(app_state) >= 2:
            state_prefix = app_state[:2].upper()
        
        reporter_id = existing_reporter_id or f"SNP-{state_prefix}-{current_year}-{uuid.uuid4().hex[:6].upper()}"
        valid_until = datetime.now(timezone.utc) + timedelta(days=365)

        # 3. Update payments record or insert for direct UPI payments
        cur.execute("""
            UPDATE public.payments
            SET payment_status = 'captured',
                status = 'success',
                amount = CASE WHEN COALESCE(amount, 0) = 0 AND %s > 0 THEN %s ELSE amount END,
                razorpay_payment_id = %s,
                razorpay_signature = %s
            WHERE razorpay_order_id = %s OR application_id::text = %s
        """, (captured_amount_inr, captured_amount_inr, razorpay_payment_id, razorpay_signature, razorpay_order_id, app_id))

        if cur.rowcount == 0:
            try:
                cur.execute("""
                    INSERT INTO public.payments (
                        application_id, amount, currency, payment_status, status, payment_method,
                        razorpay_payment_id, razorpay_order_id, razorpay_signature, created_at
                    ) VALUES (
                        %s, %s, 'INR', 'captured', 'success', %s,
                        %s, %s, %s, NOW()
                    )
                """, (
                    app_id, captured_amount_inr,
                    'upi_qr' if is_upi else 'razorpay',
                    razorpay_payment_id, razorpay_order_id, razorpay_signature
                ))
            except Exception as e_pay:
                print(f"Non-critical payments insert notice: {e_pay}")

        # 4. Activate reporter_applications
        cur.execute("""
            UPDATE public.reporter_applications
            SET status = 'active',
                payment_id = %s,
                payment_status = 'paid',
                id_card_status = 'paid',
                reporter_id = %s,
                valid_until = %s,
                updated_at = NOW()
            WHERE id = %s
        """, (razorpay_payment_id, reporter_id, valid_until, app_id))

        # 5. Activate user profile role to 'reporter'
        if app_email:
            cur.execute("""
                UPDATE public.profiles
                SET role = 'reporter',
                    plan = 'pro'
                WHERE email = %s
            """, (app_email,))

        conn.commit()

        return JsonResponse({
            "success": True,
            "status": "active",
            "reporter_id": reporter_id,
            "valid_until": valid_until.strftime("%d %b %Y"),
            "payment_id": razorpay_payment_id,
            "message": "Payment verified successfully. Reporter membership activated."
        })

    except Exception as e:
        if conn: conn.rollback()
        print(f"Error in verify_payment: {e}")
        return JsonResponse({"error": str(e)}, status=500)
    finally:
        if cur: cur.close()
        if conn and connection.vendor != 'postgresql': conn.close()

@csrf_exempt
def check_payment_status(request):
    """
    GET/POST /api/v1/reporter/payment/status
    Retrieves the current payment and application status, enabling recovery
    if the app was closed or network was dropped during checkout.
    """
    identifier = request.GET.get('identifier') or request.GET.get('ref_no') or request.GET.get('user_id') or ''
    order_id = request.GET.get('order_id') or ''

    if request.method == 'POST':
        try:
            data = json.loads(request.body.decode('utf-8'))
            identifier = identifier or data.get('identifier') or data.get('ref_no') or data.get('user_id') or data.get('email') or ''
            order_id = order_id or data.get('order_id') or ''
        except Exception:
            pass

    if not identifier and not order_id:
        return JsonResponse({"error": "Identifier, ref_no or order_id is required"}, status=400)

    conn, cur = get_db_cursor()
    try:
        if order_id:
            cur.execute("""
                SELECT id, name, email, phone, status, payment_id, payment_status, reporter_id, valid_until, order_id, id_card_status
                FROM public.reporter_applications
                WHERE order_id = %s
                LIMIT 1
            """, (order_id,))
        else:
            digits_10 = ''.join(filter(str.isdigit, str(identifier)))[-10:]
            lookup_emails = [identifier]
            # If identifier is a profile UUID (e.g. from Google/Email login), also resolve its email & phone
            if '@' not in identifier and len(identifier) >= 30:
                try:
                    cur.execute("SELECT email, phone_number, phone FROM public.profiles WHERE id::text = %s LIMIT 1", (identifier,))
                    prow = cur.fetchone()
                    if prow:
                        if prow[0]:
                            lookup_emails.append(prow[0])
                        if not digits_10:
                            digits_10 = ''.join(filter(str.isdigit, str(prow[1] or prow[2] or '')))[-10:]
                except Exception:
                    pass

            clean_emails = [e.lower().strip() for e in lookup_emails if e]
            cur.execute("""
                SELECT id, name, email, phone, status, payment_id, payment_status, reporter_id, valid_until, order_id, id_card_status
                FROM public.reporter_applications
                WHERE id::text = %s
                   OR user_id::text = %s
                   OR LOWER(COALESCE(email, '')) = ANY(%s)
                   OR (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s)
                ORDER BY
                  CASE WHEN id::text = %s OR user_id::text = %s OR LOWER(COALESCE(email, '')) = ANY(%s) THEN 0 ELSE 1 END,
                  CASE WHEN LOWER(COALESCE(payment_status, '')) = 'paid' OR LOWER(COALESCE(id_card_status, '')) IN ('paid', 'issued') THEN 0 ELSE 1 END,
                  COALESCE(updated_at, created_at) DESC
                LIMIT 1
            """, (identifier, identifier, clean_emails, digits_10, digits_10, identifier, identifier, clean_emails))

        row = cur.fetchone()
        if not row:
            return JsonResponse({"error": "Application not found"}, status=404)

        app_id = str(row[0])
        app_name = row[1]
        app_email = row[2]
        app_phone = row[3]
        app_status = (row[4] or "pending").lower()
        payment_id = row[5]
        payment_status = row[6] or "unpaid"
        reporter_id = row[7]
        valid_until = row[8]
        current_order_id = row[9]
        id_card_status = row[10] or ("paid" if payment_status == "paid" else "none")
        is_verified = (payment_status.lower() == "paid") or (id_card_status.lower() in ("paid", "issued"))

        # Map to standard status string
        ui_status = "PENDING"
        if app_status == 'active':
            ui_status = "ACTIVE"
        elif app_status == 'approved':
            if payment_status == 'paid':
                ui_status = "ACTIVE"
            else:
                ui_status = "APPROVED_PAYMENT_PENDING"
        elif app_status == 'rejected':
            ui_status = "REJECTED"

        return JsonResponse({
            "success": True,
            "verified": is_verified,
            "ref_no": app_id,
            "name": app_name,
            "email": app_email,
            "phone": app_phone,
            "app_status": app_status,
            "status": ui_status,
            "payment_id": payment_id,
            "payment_status": payment_status,
            "id_card_status": id_card_status,
            "reporter_id": reporter_id,
            "valid_until": valid_until.strftime("%d %b %Y") if valid_until else None,
            "order_id": current_order_id
        })

    except Exception as e:
        print(f"Error in check_payment_status: {e}")
        return JsonResponse({"error": str(e)}, status=500)
    finally:
        if cur: cur.close()
        if conn and connection.vendor != 'postgresql': conn.close()

@csrf_exempt
def razorpay_webhook(request):
    """
    POST /api/v1/reporter/payment/webhook
    Idempotent webhook handler for Razorpay payment.captured and order.paid events.
    """
    if request.method != 'POST':
        return JsonResponse({"error": "Method not allowed"}, status=405)

    webhook_body = request.body.decode('utf-8')
    webhook_signature = request.headers.get('X-Razorpay-Signature', '')

    # Webhook signature verification if secret is configured
    if RAZORPAY_WEBHOOK_SECRET and webhook_signature:
        expected = hmac.new(
            RAZORPAY_WEBHOOK_SECRET.encode('utf-8'),
            webhook_body.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, webhook_signature):
            return JsonResponse({"error": "Invalid webhook signature"}, status=400)

    try:
        event_data = json.loads(webhook_body)
    except Exception:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    event_type = event_data.get('event')
    if event_type in ('payment.captured', 'order.paid'):
        payment_entity = event_data.get('payload', {}).get('payment', {}).get('entity', {})
        order_id = payment_entity.get('order_id')
        payment_id = payment_entity.get('id')
        notes = payment_entity.get('notes', {})
        app_id = notes.get('application_id')

        if order_id or app_id:
            conn, cur = get_db_cursor()
            try:
                # Find application
                cur.execute("""
                    SELECT id, email, status, reporter_id, state
                    FROM public.reporter_applications
                    WHERE order_id = %s OR id::text = %s
                    LIMIT 1
                """, (order_id, app_id))
                row = cur.fetchone()
                if row:
                    found_app_id = str(row[0])
                    found_email = row[1]
                    found_status = (row[2] or "").lower()
                    existing_reporter_id = row[3]
                    state = row[4] or "TS"

                    if found_status != 'active':
                        state_prefix = state[:2].upper() if len(state) >= 2 else "TS"
                        reporter_id = existing_reporter_id or f"SNP-{state_prefix}-{datetime.now().year}-{uuid.uuid4().hex[:6].upper()}"
                        valid_until = datetime.now(timezone.utc) + timedelta(days=365)

                        cur.execute("""
                            UPDATE public.payments
                            SET payment_status = 'captured',
                                status = 'success',
                                razorpay_payment_id = %s
                            WHERE razorpay_order_id = %s OR application_id::text = %s
                        """, (payment_id, order_id, found_app_id))

                        cur.execute("""
                            UPDATE public.reporter_applications
                            SET status = 'active',
                                payment_id = %s,
                                payment_status = 'paid',
                                reporter_id = %s,
                                valid_until = %s,
                                updated_at = NOW()
                            WHERE id = %s
                        """, (payment_id, reporter_id, valid_until, found_app_id))

                        if found_email:
                            cur.execute("""
                                UPDATE public.profiles
                                SET role = 'reporter', plan = 'pro'
                                WHERE email = %s
                            """, (found_email,))

                        conn.commit()
            except Exception as e:
                if conn: conn.rollback()
                print(f"Error handling webhook: {e}")
            finally:
                if cur: cur.close()
                if conn and connection.vendor != 'postgresql': conn.close()

    return JsonResponse({"status": "received"})


@csrf_exempt
def submit_upi_utr(request):
    """
    POST /api/v1/reporter/payment/submit-utr
    Records a reporter's manual PhonePe/UPI UTR submission for Superadmin verification.
    """
    if request.method != 'POST':
        return JsonResponse({"error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except Exception:
        data = {}

    identifier = (data.get('identifier') or data.get('email') or data.get('phone') or '').strip()
    ref_no = (data.get('ref_no') or data.get('application_id') or '').strip()
    utr = (data.get('utr_number') or data.get('utr') or '').strip()
    try:
        amount_inr = float(data.get('amount_inr') or 499)
    except Exception:
        amount_inr = 499.0

    if not utr:
        return JsonResponse({"error": "UTR number is required"}, status=400)

    pay_ref = utr if utr.lower().startswith(('upi_utr_', 'utr_')) else f"upi_utr_{utr}"
    digits_10 = ''.join(filter(str.isdigit, str(identifier)))[-10:]

    conn, cur = get_db_cursor()
    try:
        cur.execute("""
            SELECT id::text, name, email, phone
            FROM public.reporter_applications
            WHERE (%s != '' AND id::text = %s)
               OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
               OR (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s)
            ORDER BY created_at DESC
            LIMIT 1
        """, (ref_no, ref_no, identifier, identifier, digits_10, digits_10))
        app_row = cur.fetchone()
        app_id = app_row[0] if app_row else None
        app_name = app_row[1] if app_row else (data.get('name') or 'Reporter')
        app_email = app_row[2] if app_row else (identifier if '@' in identifier else '')
        app_phone = app_row[3] if app_row else (identifier if digits_10 else '')

        if app_id:
            cur.execute("""
                UPDATE public.reporter_applications
                SET id_card_status = 'pending_verification',
                    payment_id = %s,
                    updated_at = NOW()
                WHERE id::text = %s
            """, (pay_ref, app_id))

        cur.execute("""
            INSERT INTO public.payments (
                id, application_id, amount, currency, payment_status, status, payment_method,
                razorpay_payment_id, notes, created_at
            ) VALUES (
                gen_random_uuid(), %s, %s, 'INR', 'pending_verification', 'pending', 'upi_qr',
                %s, %s::jsonb, NOW()
            )
        """, (
            app_id,
            amount_inr,
            pay_ref,
            json.dumps({"name": app_name, "email": app_email, "phone": app_phone, "utr": utr}),
        ))
        conn.commit()
        return JsonResponse({"success": True, "status": "pending_verification", "payment_id": pay_ref})
    except Exception as e:
        if conn: conn.rollback()
        return JsonResponse({"error": str(e)}, status=500)
    finally:
        if cur: cur.close()
        if conn and connection.vendor != 'postgresql': conn.close()
