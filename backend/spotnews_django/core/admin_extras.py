import json
from django.http import JsonResponse
from django.db import connection
from django.views.decorators.csrf import csrf_exempt

@csrf_exempt
def admin_generations(request):
    try:
        page = int(request.GET.get('page', 1))
        page_size = int(request.GET.get('page_size', 50))
        offset = (page - 1) * page_size
        
        user_id = request.GET.get('user_id')
        district = request.GET.get('district')
        status = request.GET.get('status')
        from_date = request.GET.get('from_date')
        to_date = request.GET.get('to_date')
        
        query = (
            "SELECT c.id, c.status, c.created_at, c.user_id, c.headline, c.template_id, "
            "c.language, c.tone, c.publication_name, c.publication_date, c.layout_columns, "
            "c.font_family, c.png_url, c.pdf_url, p.email, p.full_name, p.plan, "
            "c.district, c.state, c.is_posted "
            "FROM clippings c LEFT JOIN profiles p ON c.user_id = p.id"
        )
        count_query = "SELECT COUNT(*) FROM clippings c"
        
        where_clauses = []
        params = []
        
        if user_id:
            where_clauses.append("c.user_id = %s")
            params.append(user_id)
            
        if district and district.strip().lower() != 'all':
            where_clauses.append("LOWER(TRIM(COALESCE(c.district, ''))) = LOWER(TRIM(%s))")
            params.append(district.strip())
            
        if status and status.strip().lower() != 'all':
            st = status.strip().lower()
            if st == 'pending':
                where_clauses.append("(c.status = 'pending_approval' OR (COALESCE(c.is_posted, false) = false AND c.status != 'rejected'))")
            elif st == 'approved':
                where_clauses.append("(c.is_posted = true OR c.status = 'approved')")
            elif st == 'rejected':
                where_clauses.append("c.status = 'rejected'")

        if from_date:
            where_clauses.append("c.created_at >= %s")
            params.append(f"{from_date} 00:00:00+05:30")
        if to_date:
            where_clauses.append("c.created_at <= %s")
            params.append(f"{to_date} 23:59:59+05:30")
            
        if where_clauses:
            where_sql = " WHERE " + " AND ".join(where_clauses)
            query += where_sql
            count_query += where_sql
            
        query_params = list(params)
        query += " ORDER BY c.created_at DESC LIMIT %s OFFSET %s"
        query_params.extend([page_size, offset])
        
        with connection.cursor() as cursor:
            cursor.execute(count_query, params)
            total = cursor.fetchone()[0]
            
            cursor.execute(query, query_params)
            rows = cursor.fetchall()
            
            results = []
            for r in rows:
                results.append({
                    "id": str(r[0]),
                    "status": r[1] or "completed",
                    "created_at": str(r[2]) if r[2] else "",
                    "user_id": str(r[3]),
                    "headline": r[4] or "Untitled",
                    "template_id": r[5] or "default",
                    "language": r[6] or "en",
                    "tone": r[7] or "formal",
                    "publication_name": r[8] or "",
                    "publication_date": str(r[9]) if r[9] else "",
                    "layout_columns": r[10] or 3,
                    "font_family": r[11] or "playfair",
                    "image_count": 0,
                    "png_url": r[12] or "",
                    "pdf_url": r[13] or "",
                    "user_email": r[14] or "",
                    "user_name": r[15] or "",
                    "user_plan": r[16] or "free",
                    "district": r[17] or "",
                    "state": r[18] or "",
                    "is_posted": bool(r[19]) if r[19] is not None else False
                })
                
        return JsonResponse({"total": total, "results": results})
    except Exception as e:
        print(f"Error fetching generations: {e}")
        return JsonResponse({"total": 0, "results": []})

@csrf_exempt
def admin_user_role(request, user_id):
    if request.method in ('PUT', 'POST'):
        try:
            data = json.loads(request.body)
            role = data.get('role', 'user')
            plan = data.get('plan')
            district = data.get('district')
            phone_number = data.get('phone_number')
            email = (data.get('email') or '').strip().lower()
            
            if role not in ('superadmin', 'admin', 'reporter', 'user'):
                return JsonResponse({"detail": f"Invalid role: {role}"}, status=400)
                
            with connection.cursor() as cursor:
                target_user_id = str(user_id).strip()
                target_email = email

                # 1. Resolve actual target_user_id and target_email
                if target_email:
                    try:
                        cursor.execute("SELECT id FROM auth.users WHERE LOWER(email) = LOWER(%s) LIMIT 1", [target_email])
                        row = cursor.fetchone()
                        if row and row[0]:
                            target_user_id = str(row[0])
                        else:
                            cursor.execute("SELECT id FROM profiles WHERE LOWER(email) = LOWER(%s) LIMIT 1", [target_email])
                            row2 = cursor.fetchone()
                            if row2 and row2[0]:
                                target_user_id = str(row2[0])
                    except Exception:
                        pass

                if not target_email and target_user_id:
                    try:
                        cursor.execute("SELECT email FROM auth.users WHERE id::text = %s LIMIT 1", [target_user_id])
                        row = cursor.fetchone()
                        if row and row[0]:
                            target_email = str(row[0]).strip().lower()
                        else:
                            cursor.execute("SELECT email FROM profiles WHERE id::text = %s LIMIT 1", [target_user_id])
                            row2 = cursor.fetchone()
                            if row2 and row2[0]:
                                target_email = str(row2[0]).strip().lower()
                    except Exception:
                        pass

                cleaned_district = str(district).strip() if district else None

                # 2. Role specific plan assignment & admin single-district rule
                if role == 'admin':
                    if not cleaned_district:
                        try:
                            cursor.execute("SELECT district FROM profiles WHERE id::text = %s OR LOWER(COALESCE(email, '')) = LOWER(%s)", [target_user_id, target_email or ''])
                            row = cursor.fetchone()
                            if row and row[0] and str(row[0]).strip():
                                cleaned_district = str(row[0]).strip()
                        except Exception:
                            pass

                    if not cleaned_district:
                        return JsonResponse({
                            "detail": "An admin must be assigned to a specific district. Every district will get one admin only."
                        }, status=400)
                    
                    try:
                        cursor.execute("""
                            SELECT email, full_name, district 
                            FROM profiles 
                            WHERE role = 'admin' 
                              AND LOWER(TRIM(COALESCE(district, ''))) = LOWER(TRIM(%s)) 
                              AND id::text != %s
                              AND LOWER(COALESCE(email, '')) != LOWER(%s)
                        """, [cleaned_district, target_user_id, target_email or ''])
                        existing = cursor.fetchone()
                        if existing:
                            admin_name = existing[0] or existing[1] or "another administrator"
                            return JsonResponse({
                                "detail": f"District '{cleaned_district}' already has an assigned admin ({admin_name}). Every district will get one admin only."
                            }, status=400)
                    except Exception:
                        pass
                    
                    target_plan = plan or 'admin'
                else:
                    if role == 'superadmin':
                        target_plan = plan or 'superadmin'
                    elif role == 'reporter':
                        target_plan = plan or 'reporter'
                    else:
                        target_plan = plan or 'free'

                # 3. Update using central database function
                try:
                    cursor.execute("""
                        SELECT public.admin_set_user_permissions(
                            target_user_id => %s,
                            new_role => %s,
                            new_plan => %s,
                            new_phone => %s,
                            new_district => %s,
                            target_email => %s
                        )
                    """, [target_user_id, role, target_plan, phone_number, cleaned_district, target_email])
                except Exception as pe:
                    print("admin_set_user_permissions RPC notice in Django:", pe)
                    # Fallback direct updates
                    cursor.execute("""
                        UPDATE profiles 
                        SET role = %s, 
                            plan = %s, 
                            district = COALESCE(%s, district),
                            phone = COALESCE(%s, phone),
                            phone_number = COALESCE(%s, phone_number)
                        WHERE id::text = %s OR (LOWER(COALESCE(email, '')) = LOWER(%s) AND %s != '')
                    """, [role, target_plan, cleaned_district, phone_number, phone_number, target_user_id, target_email or '', target_email or ''])

                # 4. If role is reporter, mark reporter_applications active immediately so login never stalls on onboarding screen
                if role == 'reporter':
                    try:
                        digits_10 = ''.join(filter(str.isdigit, str(phone_number or '')))[-10:]
                        cursor.execute("""
                            UPDATE reporter_applications 
                            SET status = 'active',
                                district = COALESCE(NULLIF(%s, ''), district),
                                updated_at = NOW()
                            WHERE user_id::text = %s
                               OR id::text = %s
                               OR (LOWER(COALESCE(email, '')) = LOWER(%s) AND %s != '')
                               OR (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s)
                        """, [cleaned_district or '', target_user_id, target_user_id, target_email or '', target_email or '', digits_10, digits_10])
                    except Exception as re:
                        print("Reporter application activation notice:", re)

                # 5. Synchronize auth.users raw metadata
                try:
                    auth_meta = json.dumps({
                        "role": role,
                        "plan": target_plan,
                        "district": cleaned_district or ""
                    })
                    cursor.execute("""
                        UPDATE auth.users 
                        SET raw_app_meta_data = COALESCE(raw_app_meta_data, '{}'::jsonb) || %s::jsonb,
                            raw_user_meta_data = COALESCE(raw_user_meta_data, '{}'::jsonb) || %s::jsonb
                        WHERE id::text = %s OR (LOWER(COALESCE(email, '')) = LOWER(%s) AND %s != '')
                    """, [auth_meta, auth_meta, target_user_id, target_email or '', target_email or ''])
                except Exception:
                    pass

                # 6. Synchronize public.users if table exists
                try:
                    is_admin_val = (role in ('admin', 'superadmin'))
                    is_super_val = (role == 'superadmin')
                    cursor.execute("""
                        UPDATE users 
                        SET is_admin = %s, is_superuser = %s, subscription_plan = %s
                        WHERE id::text = %s OR (LOWER(COALESCE(email, '')) = LOWER(%s) AND %s != '')
                    """, [is_admin_val, is_super_val, target_plan, target_user_id, target_email or '', target_email or ''])
                except Exception:
                    pass
                    
            return JsonResponse({"success": True})
        except Exception as e:
            return JsonResponse({"detail": str(e)}, status=400)
    return JsonResponse({"detail": "Method not allowed"}, status=405)

@csrf_exempt
def admin_user_plan(request, user_id):
    if request.method in ('PUT', 'POST'):
        try:
            data = json.loads(request.body)
            plan = data.get('plan', 'free')
            if plan not in ('free', 'pro', 'enterprise', 'reporter', 'admin', 'superadmin'):
                return JsonResponse({"detail": f"Invalid plan: {plan}."}, status=400)
            with connection.cursor() as cursor:
                cursor.execute("UPDATE profiles SET plan = %s WHERE id = %s", [plan, user_id])
                try:
                    auth_meta = json.dumps({"plan": plan})
                    cursor.execute("""
                        UPDATE auth.users 
                        SET raw_app_meta_data = COALESCE(raw_app_meta_data, '{}'::jsonb) || %s::jsonb,
                            raw_user_meta_data = COALESCE(raw_user_meta_data, '{}'::jsonb) || %s::jsonb
                        WHERE id = %s
                    """, [auth_meta, auth_meta, user_id])
                except Exception:
                    pass
                try:
                    cursor.execute("UPDATE users SET subscription_plan = %s WHERE id = %s", [plan, user_id])
                except Exception:
                    pass
            return JsonResponse({"success": True})
        except Exception as e:
            return JsonResponse({"detail": str(e)}, status=400)
    return JsonResponse({"detail": "Method not allowed"}, status=405)

@csrf_exempt
def admin_user_ban(request, user_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            duration = data.get('duration', '876600h')
            is_banned = duration.lower() != 'none'
            with connection.cursor() as cursor:
                cursor.execute("UPDATE profiles SET is_banned = %s WHERE id = %s", [is_banned, user_id])
            return JsonResponse({"success": True})
        except Exception as e:
            return JsonResponse({"detail": str(e)}, status=400)
    return JsonResponse({"detail": "Method not allowed"}, status=405)

@csrf_exempt
def admin_user_delete(request, user_id):
    if request.method == 'DELETE':
        try:
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM auth.users WHERE id = %s", [user_id])
            return JsonResponse({"success": True})
        except Exception as e:
            return JsonResponse({"detail": str(e)}, status=400)
    return JsonResponse({"detail": "Method not allowed"}, status=405)

@csrf_exempt
def admin_logos(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id, name, url, is_active, created_at FROM publication_logos ORDER BY created_at ASC")
            rows = cursor.fetchall()
            logos = []
            for r in rows:
                logos.append({
                    "id": str(r[0]),
                    "name": r[1] or "",
                    "url": r[2] or "",
                    "is_active": r[3] if r[3] is not None else True,
                    "created_at": str(r[4]) if r[4] else ""
                })
            if logos:
                return JsonResponse(logos, safe=False)
    except Exception as e:
        pass

    logos = [
        {"id": "rti_express", "name": "RTI Express", "url": "/static/logos/rti_express.svg", "is_active": True},
        {"id": "bharath_reporter", "name": "Bharath Reporter", "url": "/static/logos/bharath_reporter.svg", "is_active": True},
        {"id": "national_news", "name": "National News", "url": "/static/logos/national_news.svg", "is_active": True},
        {"id": "extra_news", "name": "The Extra News", "url": "/static/logos/extra_news.svg", "is_active": True},
    ]
    return JsonResponse(logos, safe=False)


@csrf_exempt
def admin_id_payments(request):
    """
    GET /api/v1/admin/id-payments
    Returns ID-card / reporter membership payment summary, monthly income breakdown
    for the Superadmin pie chart, and detailed timestamped payer ledger.
    Optional ?sync_razorpay=1 backfills 0-rupee pay_... records via Razorpay API
    when RAZORPAY_KEY_SECRET is configured.
    """
    import os
    from datetime import datetime, timedelta, timezone
    import httpx

    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist)
    today_key = now_ist.strftime("%Y-%m-%d")
    this_month_key = now_ist.strftime("%Y-%m")

    key_id = os.getenv("RAZORPAY_KEY_ID", "rzp_live_TpNZ0nDgvTDXOU").strip()
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
    has_secret = bool(key_id and key_secret and "dummy" not in key_id)
    do_sync = request.GET.get("sync_razorpay") in ("1", "true", "yes")

    def to_ist_iso(dt):
        if not dt:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ist).isoformat()

    def is_test_tx(pid, oid, amt):
        pid_l = (pid or "").lower()
        oid_l = (oid or "").lower()
        if pid_l.startswith("pay_test_") or pid_l in ("upi_utr_123456789", "upi_utr_nzjzjzjznznznznzz"):
            return True
        if oid_l.startswith("order_test_") and not pid_l.startswith("pay_"):
            return True
        if amt >= 50000 and pid_l.startswith("upi_utr_123"):
            return True
        return False

    try:
        with connection.cursor() as cursor:
            # 1. Fetch captured / gateway rows from public.payments joined with reporter_applications
            cursor.execute("""
                SELECT p.id::text, p.application_id::text, COALESCE(p.amount, 0), COALESCE(p.payment_method, 'razorpay'),
                       p.razorpay_payment_id, p.razorpay_order_id, p.notes, p.created_at,
                       ra.name, ra.phone, ra.email, ra.district, ra.state, ra.reporter_id, ra.status, ra.updated_at
                FROM public.payments p
                LEFT JOIN public.reporter_applications ra ON ra.id = p.application_id
                WHERE p.payment_status = 'captured'
                   OR p.status = 'success'
                   OR COALESCE(p.razorpay_payment_id, '') LIKE %s
                ORDER BY p.created_at DESC
            """, ["pay_%"])
            pay_rows = cursor.fetchall()

            # 2. Fetch paid rows directly from reporter_applications so nothing paid without a payments row is missed
            cursor.execute("""
                SELECT id::text, name, phone, email, district, state, reporter_id, status,
                       payment_status, id_card_status, payment_id, order_id, updated_at, created_at
                FROM public.reporter_applications
                WHERE COALESCE(payment_id, '') != ''
                   OR LOWER(COALESCE(payment_status, '')) = 'paid'
                   OR LOWER(COALESCE(id_card_status, '')) IN ('paid', 'issued')
                ORDER BY COALESCE(updated_at, created_at) DESC
            """)
            app_rows = cursor.fetchall()

            by_key = {}

            for r in pay_rows:
                row_id, app_id, raw_amt, method, pid, oid, notes, created_at, r_name, r_phone, r_email, r_dist, r_state, rep_id, app_status, app_upd = r
                pid_clean = (pid or "").strip()
                notes_dict = notes if isinstance(notes, dict) else {}
                if not notes_dict and isinstance(notes, str):
                    try:
                        notes_dict = json.loads(notes)
                    except Exception:
                        notes_dict = {}

                amt_inr = float(raw_amt or 0)
                key = pid_clean or f"app:{app_id or row_id}"
                is_free = pid_clean.upper().startswith(("FREE_ACTIVATION", "ADMIN_UNLOCK"))
                is_test = is_test_tx(pid_clean, oid, amt_inr)
                paid_dt = created_at or app_upd

                existing = by_key.get(key)
                if existing:
                    if amt_inr > existing["amount_inr"] and not is_test:
                        existing["amount_inr"] = amt_inr
                    if not existing["name"] or existing["name"].startswith("User "):
                        if r_name or notes_dict.get("name"):
                            existing["name"] = r_name or notes_dict.get("name")
                    if not existing["phone"] and r_phone:
                        existing["phone"] = r_phone
                    if not existing["reporter_id"] and rep_id:
                        existing["reporter_id"] = rep_id
                    if paid_dt and (not existing["_dt"] or paid_dt > existing["_dt"]):
                        existing["_dt"] = paid_dt
                        existing["paid_at"] = to_ist_iso(paid_dt)
                    continue

                by_key[key] = {
                    "id": str(row_id),
                    "application_id": app_id or "",
                    "name": (r_name or notes_dict.get("name") or "").strip() or "Reporter",
                    "phone": (r_phone or "").strip(),
                    "email": (r_email or notes_dict.get("email") or "").strip(),
                    "district": (r_dist or "").strip(),
                    "state": (r_state or "").strip(),
                    "reporter_id": (rep_id or "").strip(),
                    "status": (app_status or "active").lower(),
                    "payment_id": pid_clean,
                    "order_id": (oid or "").strip(),
                    "payment_method": "free" if is_free else ("upi_qr" if (not pid_clean.lower().startswith("pay_") and (method == "upi_qr" or pid_clean.lower().startswith(("upi_", "utr_")))) else "razorpay"),
                    "amount_inr": round(amt_inr, 2),
                    "paid_at": to_ist_iso(paid_dt),
                    "_dt": paid_dt,
                    "is_free": is_free,
                    "is_test": is_test,
                }

            for r in app_rows:
                app_id, r_name, r_phone, r_email, r_dist, r_state, rep_id, app_status, p_status, id_status, pid, oid, upd_at, cre_at = r
                pid_clean = (pid or "").strip()
                key = pid_clean or f"app:{app_id}"
                is_free = pid_clean.upper().startswith(("FREE_ACTIVATION", "ADMIN_UNLOCK"))
                is_test = is_test_tx(pid_clean, oid, 0)
                paid_dt = upd_at or cre_at

                if key in by_key:
                    item = by_key[key]
                    if not item["application_id"]:
                        item["application_id"] = app_id
                    if r_name and (not item["name"] or item["name"] in ("Reporter", "Reporter Candidate")):
                        item["name"] = r_name
                    if r_phone and not item["phone"]:
                        item["phone"] = r_phone
                    if r_dist and not item["district"]:
                        item["district"] = r_dist
                    if rep_id and not item["reporter_id"]:
                        item["reporter_id"] = rep_id
                    continue

                by_key[key] = {
                    "id": str(app_id),
                    "application_id": str(app_id),
                    "name": (r_name or "Reporter").strip(),
                    "phone": (r_phone or "").strip(),
                    "email": (r_email or "").strip(),
                    "district": (r_dist or "").strip(),
                    "state": (r_state or "").strip(),
                    "reporter_id": (rep_id or "").strip(),
                    "status": (app_status or "active").lower(),
                    "payment_id": pid_clean or "MANUAL_PAID",
                    "order_id": (oid or "").strip(),
                    "payment_method": "free" if is_free else ("upi_qr" if pid_clean.lower().startswith(("upi_", "utr_")) else "razorpay"),
                    "amount_inr": 0.0,
                    "paid_at": to_ist_iso(paid_dt),
                    "_dt": paid_dt,
                    "is_free": is_free,
                    "is_test": is_test,
                }

            # 3. Reconcile directly with Razorpay API (/v1/payments?count=100) so:
            #    - any ₹0-logged gateway rows get their exact ₹ amount
            #    - any captured/authorized Razorpay payment whose app callback dropped (e.g. PhonePe app switch)
            #      is auto-discovered, captured, unlocked in DB, and included in Superadmin stats!
            synced_count = 0
            if has_secret:
                auth = (key_id, key_secret)
                try:
                    list_resp = httpx.get("https://api.razorpay.com/v1/payments?count=100", auth=auth, timeout=6.0)
                    rp_items = list_resp.json().get("items", []) if list_resp.status_code == 200 else []
                except Exception:
                    rp_items = []

                for rp in rp_items:
                    pid_val = (rp.get("id") or "").strip()
                    if not pid_val or not pid_val.startswith("pay_"):
                        continue
                    rp_status = (rp.get("status") or "").lower()
                    if rp_status == "authorized":
                        try:
                            cap_r = httpx.post(
                                f"https://api.razorpay.com/v1/payments/{pid_val}/capture",
                                json={"amount": rp.get("amount"), "currency": rp.get("currency") or "INR"},
                                auth=auth,
                                timeout=6.0,
                            )
                            if cap_r.status_code in (200, 201):
                                rp = cap_r.json()
                                rp_status = "captured"
                        except Exception:
                            pass
                    if rp_status != "captured":
                        continue

                    real_amt = round(float(rp.get("amount") or 0) / 100.0, 2)
                    rp_created_ts = rp.get("created_at")
                    rp_dt = datetime.fromtimestamp(rp_created_ts, tz=timezone.utc) if rp_created_ts else now_ist
                    rp_contact = (rp.get("contact") or "").strip()
                    rp_email = (rp.get("email") or "").strip()
                    rp_method = (rp.get("method") or "razorpay").strip()
                    rp_oid = (rp.get("order_id") or "").strip()
                    digits_10 = "".join(filter(str.isdigit, rp_contact or rp_email))[-10:]

                    if pid_val in by_key:
                        item = by_key[pid_val]
                        if real_amt > 0 and item["amount_inr"] <= 0:
                            item["amount_inr"] = real_amt
                            synced_count += 1
                            try:
                                cursor.execute(
                                    "UPDATE public.payments SET amount = %s, payment_status = 'captured', status = 'success' WHERE razorpay_payment_id = %s AND COALESCE(amount, 0) = 0",
                                    [real_amt, pid_val],
                                )
                                if cursor.rowcount == 0:
                                    cursor.execute("""
                                        INSERT INTO public.payments (
                                            id, application_id, amount, currency, payment_status, status, payment_method,
                                            razorpay_payment_id, razorpay_order_id, notes, created_at
                                        ) VALUES (
                                            gen_random_uuid(), %s, %s, 'INR', 'captured', 'success', %s,
                                            %s, %s, %s::jsonb, %s
                                        )
                                    """, [
                                        item.get("application_id") or None,
                                        real_amt,
                                        rp_method or "razorpay",
                                        pid_val,
                                        rp_oid or item.get("order_id") or None,
                                        json.dumps({"name": item.get("name") or "", "email": item.get("email") or "", "phone": item.get("phone") or "", "reconciled": True}),
                                        rp_dt,
                                    ])
                            except Exception:
                                pass
                        if rp_contact and not item["phone"]:
                            item["phone"] = rp_contact
                        continue

                    # Missing from DB — match reporter_applications / profiles by phone or email
                    matched_app_id = None
                    matched_name = ""
                    matched_phone = rp_contact
                    matched_email = rp_email
                    matched_dist = ""
                    matched_state = ""
                    matched_rep_id = ""
                    try:
                        if digits_10 or rp_email:
                            cursor.execute("""
                                SELECT id::text, name, phone, email, district, state, reporter_id
                                FROM public.reporter_applications
                                WHERE (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s)
                                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                                ORDER BY created_at DESC
                                LIMIT 1
                            """, [digits_10, digits_10, rp_email, rp_email])
                            arow = cursor.fetchone()
                            if arow:
                                matched_app_id, matched_name, m_ph, m_em, matched_dist, matched_state, matched_rep_id = arow
                                matched_phone = m_ph or rp_contact
                                matched_email = m_em or rp_email
                    except Exception:
                        pass

                    if not matched_name and (digits_10 or rp_email):
                        try:
                            cursor.execute("""
                                SELECT full_name, email, phone_number, district, state
                                FROM public.profiles
                                WHERE (%s != '' AND (RIGHT(REGEXP_REPLACE(COALESCE(phone_number, phone, ''), '\\D', '', 'g'), 10) = %s OR email LIKE %s))
                                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                                LIMIT 1
                            """, [digits_10, digits_10, f"%{digits_10}%", rp_email, rp_email])
                            prow = cursor.fetchone()
                            if prow:
                                matched_name = matched_name or (prow[0] or "")
                                matched_email = matched_email or (prow[1] or "")
                                matched_phone = matched_phone or (prow[2] or "")
                                matched_dist = matched_dist or (prow[3] or "")
                                matched_state = matched_state or (prow[4] or "")
                        except Exception:
                            pass

                    # Persist missing captured payment into public.payments and unlock app if ID amount paid
                    try:
                        cursor.execute("""
                            INSERT INTO public.payments (
                                id, application_id, amount, currency, payment_status, status, payment_method,
                                razorpay_payment_id, razorpay_order_id, notes, created_at
                            ) VALUES (
                                gen_random_uuid(), %s, %s, 'INR', 'captured', 'success', %s,
                                %s, %s, %s::jsonb, %s
                            )
                        """, [
                            matched_app_id,
                            real_amt,
                            rp_method or "razorpay",
                            pid_val,
                            rp_oid or None,
                            json.dumps({"name": matched_name, "email": matched_email, "phone": matched_phone, "reconciled": True}),
                            rp_dt,
                        ])
                        if matched_app_id and real_amt >= 400:
                            cursor.execute("""
                                UPDATE public.reporter_applications
                                SET payment_id = COALESCE(NULLIF(payment_id, ''), %s),
                                    payment_status = 'paid',
                                    id_card_status = 'paid',
                                    status = 'active',
                                    updated_at = COALESCE(updated_at, %s)
                                WHERE id::text = %s
                            """, [pid_val, rp_dt, matched_app_id])
                        if (digits_10 or matched_email) and real_amt >= 400:
                            cursor.execute("""
                                UPDATE public.profiles
                                SET role = CASE WHEN role IN ('superadmin', 'admin') THEN role ELSE 'reporter' END,
                                    plan = CASE WHEN role IN ('superadmin', 'admin') THEN plan ELSE 'reporter' END
                                WHERE (%s != '' AND (RIGHT(REGEXP_REPLACE(COALESCE(phone_number, phone, ''), '\\D', '', 'g'), 10) = %s OR email LIKE %s))
                                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                            """, [digits_10, digits_10, f"%{digits_10}%", matched_email, matched_email])
                        synced_count += 1
                    except Exception:
                        pass

                    by_key[pid_val] = {
                        "id": pid_val,
                        "application_id": matched_app_id or "",
                        "name": (matched_name or "").strip() or (f"User {digits_10[-4:]}" if digits_10 else "Reporter"),
                        "phone": (matched_phone or "").strip(),
                        "email": (matched_email or "").strip(),
                        "district": (matched_dist or "").strip(),
                        "state": (matched_state or "").strip(),
                        "reporter_id": (matched_rep_id or "").strip(),
                        "status": "active",
                        "payment_id": pid_val,
                        "order_id": rp_oid,
                        "payment_method": "razorpay",
                        "amount_inr": real_amt,
                        "paid_at": to_ist_iso(rp_dt),
                        "_dt": rp_dt,
                        "is_free": False,
                        "is_test": False,
                    }

                # Fallback single-payment lookup if do_sync=1 for older items beyond top 100
                if do_sync:
                    for item in by_key.values():
                        if synced_count >= 60:
                            break
                        pid_val = item["payment_id"]
                        if pid_val.startswith("pay_") and not item["is_test"] and item["amount_inr"] <= 0:
                            try:
                                resp = httpx.get(f"https://api.razorpay.com/v1/payments/{pid_val}", auth=auth, timeout=6.0)
                                if resp.status_code == 200:
                                    rp = resp.json()
                                    if (rp.get("status") or "").lower() in ("captured", "authorized"):
                                        real_amt = round(float(rp.get("amount") or 0) / 100.0, 2)
                                        if real_amt > 0:
                                            item["amount_inr"] = real_amt
                                            synced_count += 1
                                            cursor.execute(
                                                "UPDATE public.payments SET amount = %s, payment_status = 'captured', status = 'success' WHERE razorpay_payment_id = %s AND COALESCE(amount, 0) = 0",
                                                [real_amt, pid_val],
                                            )
                                            if cursor.rowcount == 0:
                                                rp_ts = rp.get("created_at")
                                                rp_created = datetime.fromtimestamp(rp_ts, tz=timezone.utc) if rp_ts else now_ist
                                                cursor.execute("""
                                                    INSERT INTO public.payments (
                                                        id, application_id, amount, currency, payment_status, status, payment_method,
                                                        razorpay_payment_id, razorpay_order_id, notes, created_at
                                                    ) VALUES (
                                                        gen_random_uuid(), %s, %s, 'INR', 'captured', 'success', %s,
                                                        %s, %s, %s::jsonb, %s
                                                    )
                                                """, [
                                                    item.get("application_id") or None,
                                                    real_amt,
                                                    (rp.get("method") or "razorpay").strip(),
                                                    pid_val,
                                                    (rp.get("order_id") or item.get("order_id") or None),
                                                    json.dumps({"name": item.get("name") or "", "email": item.get("email") or "", "phone": item.get("phone") or "", "reconciled": True}),
                                                    rp_created,
                                                ])
                            except Exception:
                                pass

            records = list(by_key.values())
            records.sort(key=lambda x: x["_dt"].timestamp() if x["_dt"] else 0, reverse=True)

            total_paid_users = 0
            gateway_paid_count = 0
            upi_paid_count = 0
            free_activation_count = 0
            total_revenue_inr = 0.0
            this_month_revenue_inr = 0.0
            this_month_paid_count = 0
            today_revenue_inr = 0.0
            today_paid_count = 0
            monthly_map = {}

            for item in records:
                dt = item.pop("_dt", None)
                dt_ist = dt.astimezone(ist) if (dt and dt.tzinfo) else (dt.replace(tzinfo=timezone.utc).astimezone(ist) if dt else None)
                m_key = dt_ist.strftime("%Y-%m") if dt_ist else "unknown"
                m_label = dt_ist.strftime("%b %Y") if dt_ist else "Unknown"
                d_key = dt_ist.strftime("%Y-%m-%d") if dt_ist else ""

                if item["is_test"]:
                    continue

                if item["is_free"]:
                    free_activation_count += 1
                    continue

                total_paid_users += 1
                if item["payment_method"] == "upi_qr":
                    upi_paid_count += 1
                else:
                    gateway_paid_count += 1

                amt = float(item["amount_inr"] or 0)
                total_revenue_inr += amt

                if m_key == this_month_key:
                    this_month_revenue_inr += amt
                    this_month_paid_count += 1
                if d_key == today_key:
                    today_revenue_inr += amt
                    today_paid_count += 1

                if m_key not in monthly_map:
                    monthly_map[m_key] = {
                        "month_key": m_key,
                        "month_label": m_label,
                        "revenue_inr": 0.0,
                        "paid_count": 0,
                        "gateway_count": 0,
                        "upi_count": 0,
                    }
                monthly_map[m_key]["revenue_inr"] = round(monthly_map[m_key]["revenue_inr"] + amt, 2)
                monthly_map[m_key]["paid_count"] += 1
                if item["payment_method"] == "upi_qr":
                    monthly_map[m_key]["upi_count"] += 1
                else:
                    monthly_map[m_key]["gateway_count"] += 1

            monthly_breakdown = sorted(monthly_map.values(), key=lambda x: x["month_key"])

            # Pending manual UPI/UTR verification requests
            cursor.execute("""
                SELECT id::text, name, phone, email, district, state, reporter_id, payment_id, updated_at, created_at
                FROM public.reporter_applications
                WHERE LOWER(COALESCE(id_card_status, '')) = 'pending_verification'
                ORDER BY COALESCE(updated_at, created_at) DESC
            """)
            pending_utr = []
            for pr in cursor.fetchall():
                pending_utr.append({
                    "application_id": pr[0],
                    "name": (pr[1] or "Reporter").strip(),
                    "phone": (pr[2] or "").strip(),
                    "email": (pr[3] or "").strip(),
                    "district": (pr[4] or "").strip(),
                    "state": (pr[5] or "").strip(),
                    "reporter_id": (pr[6] or "").strip(),
                    "utr_or_payment_id": (pr[7] or "").strip(),
                    "submitted_at": to_ist_iso(pr[8] or pr[9]),
                })

            return JsonResponse({
                "success": True,
                "synced_count": synced_count,
                "has_razorpay_secret": has_secret,
                "pending_utr": pending_utr,
                "summary": {
                    "total_paid_users": total_paid_users,
                    "gateway_paid_count": gateway_paid_count,
                    "upi_paid_count": upi_paid_count,
                    "free_activation_count": free_activation_count,
                    "total_revenue_inr": round(total_revenue_inr, 2),
                    "this_month_revenue_inr": round(this_month_revenue_inr, 2),
                    "this_month_paid_count": this_month_paid_count,
                    "today_revenue_inr": round(today_revenue_inr, 2),
                    "today_paid_count": today_paid_count,
                },
                "monthly_breakdown": monthly_breakdown,
                "payments": records,
            })
    except Exception as e:
        print(f"Error in admin_id_payments: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@csrf_exempt
def admin_verify_upi_payment(request):
    """
    POST /api/v1/admin/id-payments/verify-upi
    Superadmin verifies & records a direct PhonePe/UPI ₹499 payment (e.g. sent to
    7668886666), marks it captured in public.payments, and unlocks the reporter's ID card.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        data = {}

    action = (data.get("action") or "approve").strip().lower()
    app_id_in = (data.get("application_id") or "").strip()
    phone_in = (data.get("phone") or "").strip()
    email_in = (data.get("email") or "").strip().lower()
    name_in = (data.get("name") or "").strip()
    utr_in = (data.get("utr_number") or "").strip()
    try:
        amount_inr = float(data.get("amount_inr") or 499)
    except Exception:
        amount_inr = 499.0

    if not utr_in and action == "approve":
        return JsonResponse({"error": "UTR / Transaction number is required"}, status=400)

    digits_10 = "".join(filter(str.isdigit, phone_in))[-10:]
    pay_ref = utr_in if utr_in.lower().startswith(("upi_utr_", "utr_")) else f"upi_utr_{utr_in}"

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT id::text, name, phone, email, reporter_id
                FROM public.reporter_applications
                WHERE (%s != '' AND id::text = %s)
                   OR (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s)
                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                   OR (%s != '' AND payment_id = %s)
                ORDER BY created_at DESC
                LIMIT 1
            """, [app_id_in, app_id_in, digits_10, digits_10, email_in, email_in, pay_ref, pay_ref])
            row = cursor.fetchone()

            found_app_id = row[0] if row else (app_id_in or None)
            found_name = (row[1] if row else name_in) or (f"Reporter {digits_10[-4:]}" if digits_10 else "Reporter")
            found_phone = (row[2] if row else phone_in) or ""
            found_email = (row[3] if row else email_in) or ""

            if action == "reject":
                if found_app_id:
                    cursor.execute("""
                        UPDATE public.reporter_applications
                        SET id_card_status = 'none',
                            payment_id = NULL,
                            updated_at = NOW()
                        WHERE id::text = %s
                    """, [found_app_id])
                if pay_ref:
                    cursor.execute("""
                        UPDATE public.payments
                        SET payment_status = 'failed', status = 'failed'
                        WHERE razorpay_payment_id = %s
                    """, [pay_ref])
                return JsonResponse({"success": True, "status": "rejected"})

            if found_app_id:
                import random
                from datetime import datetime
                gen_rep_id = f"SNP-TS-{datetime.now().year}-{random.randint(100000, 999999)}"
                cursor.execute("""
                    UPDATE public.reporter_applications
                    SET payment_id = %s,
                        payment_status = 'paid',
                        id_card_status = 'paid',
                        status = 'active',
                        reporter_id = COALESCE(NULLIF(reporter_id, ''), %s),
                        valid_until = COALESCE(valid_until, NOW() + interval '365 days'),
                        updated_at = NOW()
                    WHERE id::text = %s
                """, [pay_ref, gen_rep_id, found_app_id])

            cursor.execute("""
                UPDATE public.payments
                SET amount = %s,
                    payment_status = 'captured',
                    status = 'success',
                    payment_method = 'upi_qr'
                WHERE razorpay_payment_id = %s
            """, [amount_inr, pay_ref])

            if cursor.rowcount == 0:
                cursor.execute("""
                    INSERT INTO public.payments (
                        id, application_id, amount, currency, payment_status, status, payment_method,
                        razorpay_payment_id, notes, created_at
                    ) VALUES (
                        gen_random_uuid(), %s, %s, 'INR', 'captured', 'success', 'upi_qr',
                        %s, %s::jsonb, NOW()
                    )
                """, [
                    found_app_id,
                    amount_inr,
                    pay_ref,
                    json.dumps({"name": found_name, "phone": found_phone, "email": found_email, "utr": utr_in, "verified_by_admin": True}),
                ])

            if digits_10 or found_email:
                cursor.execute("""
                    UPDATE public.profiles
                    SET role = CASE WHEN role IN ('superadmin', 'admin') THEN role ELSE 'reporter' END,
                        plan = CASE WHEN role IN ('superadmin', 'admin') THEN plan ELSE 'reporter' END
                    WHERE (%s != '' AND (RIGHT(REGEXP_REPLACE(COALESCE(phone_number, phone, ''), '\\D', '', 'g'), 10) = %s OR email LIKE %s))
                       OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                """, [digits_10, digits_10, f"%{digits_10}%", found_email, found_email])

            return JsonResponse({
                "success": True,
                "status": "paid",
                "application_id": found_app_id,
                "name": found_name,
                "payment_id": pay_ref,
                "amount_inr": amount_inr,
            })
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@csrf_exempt
def admin_unlock_id_card(request, user_id):
    """
    GET  /api/v1/admin/users/<user_id>/id-card?email=...&phone=...
    POST /api/v1/admin/users/<user_id>/unlock-id-card
    Checks or unlocks the Official Press ID Card for a user directly from Admin -> Users -> Edit.
    Creates a reporter_applications row if none exists yet, sets id_card_status = 'paid',
    payment_status = 'paid', status = 'active', populates reporter_id & valid_until,
    and upgrades regular users to role = 'reporter' while preserving admin/superadmin roles.
    """
    import random
    import uuid as uuid_lib
    from datetime import datetime

    target_user_id = str(user_id or "").strip()
    if request.method == "GET":
        email_q = (request.GET.get("email") or "").strip().lower()
        phone_q = (request.GET.get("phone") or "").strip()
        digits_10 = "".join(filter(str.isdigit, phone_q))[-10:]
        try:
            with connection.cursor() as cursor:
                if (not email_q or not digits_10) and target_user_id:
                    cursor.execute("""
                        SELECT COALESCE(email, ''), COALESCE(phone_number, phone, '')
                        FROM public.profiles
                        WHERE id::text = %s
                        LIMIT 1
                    """, [target_user_id])
                    prow = cursor.fetchone()
                    if prow:
                        if not email_q and prow[0]:
                            email_q = prow[0].strip().lower()
                        if not digits_10 and prow[1]:
                            digits_10 = "".join(filter(str.isdigit, prow[1]))[-10:]

                is_phone_email = (not email_q) or email_q.endswith("@phone.user")
                cursor.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM public.reporter_applications
                        WHERE (%s != '' AND (user_id::text = %s OR id::text = %s))
                           OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                    )
                """, [target_user_id, target_user_id, target_user_id, email_q, email_q])
                has_exact = bool(cursor.fetchone()[0])

                cursor.execute("""
                    SELECT id::text, status, id_card_status, payment_status, payment_id, reporter_id, valid_until
                    FROM public.reporter_applications
                    WHERE (%s != '' AND user_id::text = %s)
                       OR (%s != '' AND id::text = %s)
                       OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                       OR (%s AND %s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s AND (user_id IS NULL OR user_id::text = %s))
                    ORDER BY
                      CASE WHEN (%s != '' AND (user_id::text = %s OR id::text = %s)) OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s)) THEN 0 ELSE 1 END,
                      CASE WHEN LOWER(COALESCE(id_card_status, '')) IN ('paid', 'issued') OR LOWER(COALESCE(payment_status, '')) = 'paid' THEN 0 ELSE 1 END,
                      COALESCE(updated_at, created_at) DESC
                    LIMIT 1
                """, [
                    target_user_id, target_user_id,
                    target_user_id, target_user_id,
                    email_q, email_q,
                    (not has_exact and is_phone_email), digits_10, digits_10, target_user_id,
                    target_user_id, target_user_id, target_user_id, email_q, email_q,
                ])
                row = cursor.fetchone()
                if not row:
                    return JsonResponse({
                        "success": True,
                        "unlocked": False,
                        "id_card_status": "none",
                        "payment_status": "unpaid",
                        "reporter_id": None,
                        "application_id": None,
                    })
                id_card_st = (row[2] or "").strip().lower()
                pay_st = (row[3] or "").strip().lower()
                pay_id = (row[4] or "").strip()
                unlocked = (
                    id_card_st in ("paid", "issued")
                    or (
                        pay_st == "paid"
                        and pay_id
                        and pay_id.upper() != "FREE_ACTIVATION"
                        and not pay_id.startswith("UPI-PAY_")
                    )
                )
                return JsonResponse({
                    "success": True,
                    "unlocked": unlocked,
                    "id_card_status": row[2] or ("paid" if unlocked else "none"),
                    "payment_status": row[3] or "unpaid",
                    "payment_id": row[4] or None,
                    "reporter_id": row[5] or None,
                    "application_id": row[0],
                    "valid_until": row[6].isoformat() if row[6] else None,
                })
        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)}, status=500)

    if request.method not in ("POST", "PUT"):
        return JsonResponse({"error": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body.decode("utf-8"))
    except Exception:
        data = {}

    action = (
        data.get("action")
        or ("lock" if request.path.rstrip("/").endswith("/lock-id-card") else "unlock")
    ).strip().lower()
    email_in = (data.get("email") or "").strip().lower()
    phone_in = (data.get("phone_number") or data.get("phone") or "").strip()
    name_in = (data.get("full_name") or data.get("name") or "").strip()
    district_in = (data.get("district") or "").strip()
    state_in = (data.get("state") or "").strip()
    utr_in = (data.get("utr_number") or "").strip()
    try:
        amount_inr = float(data.get("amount_inr") or 0)
    except Exception:
        amount_inr = 0.0

    digits_10 = "".join(filter(str.isdigit, phone_in))[-10:]

    valid_uid = None
    try:
        valid_uid = str(uuid_lib.UUID(target_user_id))
    except Exception:
        valid_uid = None

    try:
        with connection.cursor() as cursor:
            # 1. Resolve profile details from public.profiles
            cursor.execute("""
                SELECT id::text, full_name, email, COALESCE(phone_number, phone, ''), COALESCE(district, ''), COALESCE(state, ''), COALESCE(role, 'user'), COALESCE(plan, 'free')
                FROM public.profiles
                WHERE (%s != '' AND id::text = %s)
                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                   OR (%s != '' AND (RIGHT(REGEXP_REPLACE(COALESCE(phone_number, phone, ''), '\\D', '', 'g'), 10) = %s OR email LIKE %s))
                LIMIT 1
            """, [target_user_id, target_user_id, email_in, email_in, digits_10, digits_10, f"%{digits_10}%"])
            prow = cursor.fetchone()

            if prow:
                if not valid_uid:
                    try:
                        valid_uid = str(uuid_lib.UUID(prow[0]))
                    except Exception:
                        pass
                resolved_name = name_in or (prow[1] or "").strip()
                resolved_email = email_in or (prow[2] or "").strip().lower()
                resolved_phone = phone_in or (prow[3] or "").strip()
                resolved_district = district_in or (prow[4] or "").strip()
                resolved_state = state_in or (prow[5] or "").strip()
                current_role = (prow[6] or "user").strip().lower()
            else:
                resolved_name = name_in
                resolved_email = email_in
                resolved_phone = phone_in
                resolved_district = district_in
                resolved_state = state_in
                current_role = "user"

            if not digits_10 and resolved_phone:
                digits_10 = "".join(filter(str.isdigit, resolved_phone))[-10:]
            if not resolved_name:
                resolved_name = f"User {digits_10[-4:]}" if digits_10 else "Reporter"
            if not resolved_email and digits_10:
                resolved_email = f"{digits_10}@phone.user"

            # 2. Look up existing reporter_applications row strictly preferring exact user_id / email
            uid_match = valid_uid or target_user_id
            is_phone_email = (not resolved_email) or resolved_email.endswith("@phone.user")
            cursor.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM public.reporter_applications
                    WHERE (%s != '' AND (user_id::text = %s OR id::text = %s))
                       OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                )
            """, [uid_match, uid_match, target_user_id, resolved_email, resolved_email])
            has_exact = bool(cursor.fetchone()[0])

            if action == "lock":
                cursor.execute("""
                    UPDATE public.reporter_applications
                    SET id_card_status = 'none',
                        payment_status = 'unpaid',
                        payment_id = NULL,
                        updated_at = NOW()
                    WHERE (%s != '' AND user_id::text = %s)
                       OR (%s != '' AND id::text = %s)
                       OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                       OR (%s AND %s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s AND (user_id IS NULL OR user_id::text = %s))
                """, [uid_match, uid_match, target_user_id, target_user_id, resolved_email, resolved_email, (not has_exact and is_phone_email), digits_10, digits_10, uid_match])
                return JsonResponse({
                    "success": True,
                    "unlocked": False,
                    "id_card_status": "none",
                    "payment_status": "unpaid",
                    "payment_id": None,
                })

            cursor.execute("""
                SELECT id::text, reporter_id, payment_id, id_card_status, valid_until
                FROM public.reporter_applications
                WHERE (%s != '' AND user_id::text = %s)
                   OR (%s != '' AND id::text = %s)
                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                   OR (%s AND %s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone, ''), '\\D', '', 'g'), 10) = %s AND (user_id IS NULL OR user_id::text = %s))
                ORDER BY
                  CASE WHEN (%s != '' AND (user_id::text = %s OR id::text = %s)) OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s)) THEN 0 ELSE 1 END,
                  CASE WHEN LOWER(COALESCE(id_card_status, '')) IN ('paid', 'issued') OR LOWER(COALESCE(payment_status, '')) = 'paid' THEN 0 ELSE 1 END,
                  COALESCE(updated_at, created_at) DESC
                LIMIT 1
            """, [
                uid_match, uid_match, target_user_id, target_user_id, resolved_email, resolved_email,
                (not has_exact and is_phone_email), digits_10, digits_10, uid_match,
                uid_match, uid_match, target_user_id, resolved_email, resolved_email,
            ])
            app_row = cursor.fetchone()

            gen_rep_id = f"SNP-TS-{datetime.now().year}-{random.randint(100000, 999999)}"
            pay_ref = (
                (utr_in if utr_in.lower().startswith(("upi_utr_", "utr_")) else f"upi_utr_{utr_in}")
                if utr_in
                else "ADMIN_UNLOCK"
            )

            if app_row:
                app_id = app_row[0]
                existing_rep_id = (app_row[1] or "").strip()
                existing_pay_id = (app_row[2] or "").strip()
                final_rep_id = existing_rep_id or gen_rep_id
                if utr_in:
                    final_pay_id = pay_ref
                elif existing_pay_id and existing_pay_id.upper() != "FREE_ACTIVATION" and not existing_pay_id.startswith("UPI-PAY_"):
                    final_pay_id = existing_pay_id
                else:
                    final_pay_id = pay_ref

                cursor.execute("""
                    UPDATE public.reporter_applications
                    SET user_id = COALESCE(user_id, %s::uuid),
                        name = COALESCE(NULLIF(name, ''), %s),
                        phone = COALESCE(NULLIF(phone, ''), %s),
                        email = COALESCE(NULLIF(email, ''), %s),
                        district = COALESCE(NULLIF(%s, ''), NULLIF(district, ''), 'Hyderabad'),
                        state = COALESCE(NULLIF(%s, ''), NULLIF(state, ''), 'Telangana'),
                        status = 'active',
                        id_card_status = 'paid',
                        payment_status = 'paid',
                        payment_id = %s,
                        reporter_id = COALESCE(NULLIF(reporter_id, ''), %s),
                        valid_until = COALESCE(valid_until, NOW() + interval '365 days'),
                        updated_at = NOW()
                    WHERE id::text = %s
                       OR (%s != '' AND user_id::text = %s)
                       OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                """, [
                    valid_uid,
                    resolved_name,
                    resolved_phone or "",
                    resolved_email,
                    resolved_district,
                    resolved_state,
                    final_pay_id,
                    final_rep_id,
                    app_id,
                    uid_match,
                    uid_match,
                    resolved_email,
                    resolved_email,
                ])
                cursor.execute("SELECT valid_until FROM public.reporter_applications WHERE id::text = %s LIMIT 1", [app_id])
                vu_row = cursor.fetchone()
                valid_until_val = vu_row[0] if vu_row else None
            else:
                final_rep_id = gen_rep_id
                final_pay_id = pay_ref
                cursor.execute("""
                    INSERT INTO public.reporter_applications (
                        id, user_id, name, phone, email, district, state, status,
                        id_card_status, payment_status, payment_id, reporter_id, valid_until,
                        created_at, updated_at
                    ) VALUES (
                        gen_random_uuid(), %s::uuid, %s, %s, %s, %s, %s, 'active',
                        'paid', 'paid', %s, %s, NOW() + interval '365 days',
                        NOW(), NOW()
                    )
                    RETURNING id::text, valid_until
                """, [
                    valid_uid,
                    resolved_name,
                    resolved_phone or digits_10,
                    resolved_email,
                    resolved_district or "Hyderabad",
                    resolved_state or "Telangana",
                    final_pay_id,
                    final_rep_id,
                ])
                ins_row = cursor.fetchone()
                app_id = ins_row[0]
                valid_until_val = ins_row[1]

            # 3. Record payment only if admin provided an actual UPI UTR / revenue amount
            if utr_in and amount_inr > 0:
                cursor.execute("""
                    UPDATE public.payments
                    SET amount = %s,
                        payment_status = 'captured',
                        status = 'success',
                        payment_method = 'upi_qr'
                    WHERE razorpay_payment_id = %s
                """, [amount_inr, final_pay_id])
                if cursor.rowcount == 0:
                    cursor.execute("""
                        INSERT INTO public.payments (
                            id, application_id, amount, currency, payment_status, status, payment_method,
                            razorpay_payment_id, notes, created_at
                        ) VALUES (
                            gen_random_uuid(), %s, %s, 'INR', 'captured', 'success', 'upi_qr',
                            %s, %s::jsonb, NOW()
                        )
                    """, [
                        app_id,
                        amount_inr,
                        final_pay_id,
                        json.dumps({"name": resolved_name, "phone": resolved_phone, "email": resolved_email, "utr": utr_in, "unlocked_by_admin": True}),
                    ])

            # 4. Ensure user has reporter privileges (preserving admin/superadmin)
            new_role = current_role if current_role in ("superadmin", "admin") else "reporter"
            new_plan = new_role if new_role in ("superadmin", "admin") else "reporter"
            cursor.execute("""
                UPDATE public.profiles
                SET role = CASE WHEN role IN ('superadmin', 'admin') THEN role ELSE 'reporter' END,
                    plan = CASE WHEN role IN ('superadmin', 'admin') THEN plan ELSE 'reporter' END,
                    district = COALESCE(NULLIF(%s, ''), district),
                    phone = COALESCE(NULLIF(%s, ''), phone),
                    phone_number = COALESCE(NULLIF(%s, ''), phone_number)
                WHERE (%s != '' AND id::text = %s)
                   OR (%s != '' AND LOWER(COALESCE(email, '')) = LOWER(%s))
                   OR (%s != '' AND RIGHT(REGEXP_REPLACE(COALESCE(phone_number, phone, ''), '\\D', '', 'g'), 10) = %s)
            """, [
                resolved_district,
                resolved_phone,
                resolved_phone,
                valid_uid or target_user_id,
                valid_uid or target_user_id,
                resolved_email,
                resolved_email,
                digits_10,
                digits_10,
            ])

            return JsonResponse({
                "success": True,
                "unlocked": True,
                "id_card_status": "paid",
                "payment_status": "paid",
                "payment_id": final_pay_id,
                "reporter_id": final_rep_id,
                "application_id": app_id,
                "role": new_role,
                "plan": new_plan,
                "valid_until": valid_until_val.isoformat() if valid_until_val else None,
            })
    except Exception as e:
        print(f"Error in admin_unlock_id_card: {e}")
        return JsonResponse({"success": False, "error": str(e)}, status=500)
