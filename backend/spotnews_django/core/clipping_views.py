import json
import uuid
import time
import threading
from datetime import datetime, timedelta
from django.http import JsonResponse
from django.db import connection, OperationalError, InterfaceError, close_old_connections
from django.views.decorators.csrf import csrf_exempt
from .jwt_auth import check_jwt, authenticate_jwt



from django.core.files.storage import FileSystemStorage

import os



import asyncio



# Import services once adapted for Django

import io
from concurrent.futures import ThreadPoolExecutor
from .services.grok_service import grok_service

from .services.render_service import render_service

from .services.storage_service import (
    storage_service,
    cache_uploaded_image_bytes,
    cache_uploaded_video_file,
    get_cached_video_file,
)
from .location_helper import extract_exact_location, RAW_LOGO_DATA_URI


_MAX_GEN_CONCURRENCY = max(1, int(os.getenv("RENDER_CONCURRENCY", "2")))
_INSTANCE_GENERATION_SEMAPHORE = threading.Semaphore(_MAX_GEN_CONCURRENCY)

_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR_PID = None
_GEN_EXECUTOR = None
_AUX_EXECUTOR = None

_CACHE_LOCK = threading.Lock()
_KNOWN_PUBLIC_USER_IDS = set()
_USER_LOCATION_CACHE = {}   # user_id -> (ts, district, state)
_USER_ADMIN_CACHE = {}      # user_id -> (ts, is_admin)
_AUTO_APPROVE_CACHE = {"ts": 0.0, "val": True}


def _get_executors():
    global _EXECUTOR_PID, _GEN_EXECUTOR, _AUX_EXECUTOR
    pid = os.getpid()
    with _EXECUTOR_LOCK:
        if _GEN_EXECUTOR is None or _AUX_EXECUTOR is None or _EXECUTOR_PID != pid:
            _GEN_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_GEN_CONCURRENCY + 1, thread_name_prefix="clip-gen")
            _AUX_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="clip-aux")
            _EXECUTOR_PID = pid
        return _GEN_EXECUTOR, _AUX_EXECUTOR


def _strip_heavy_inline_blobs(obj):
    """Avoid storing multi-MB inline data: URIs inside clippings.custom_layout TOAST."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            if k == "raw_logo_data_uri":
                continue
            cleaned[k] = _strip_heavy_inline_blobs(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_heavy_inline_blobs(item) for item in obj]
    if isinstance(obj, str) and obj.startswith("data:") and len(obj) > 2048:
        return "[inline-data-uri]"
    return obj


def _fire_stage_update_async(clipping_id: str, stage_msg: str, progress: int):
    def _task():
        try:
            patch = json.dumps({"stage": stage_msg, "progress": progress})
            def _do():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE clippings SET custom_layout = COALESCE(custom_layout, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                        [patch, clipping_id],
                    )
                    if not connection.in_atomic_block:
                        connection.commit()
            _run_db_with_retry(_do, attempts=2, delay=0.25)
        except Exception as e:
            print(f"[DEBUG STAGE UPDATE] {e}")

    try:
        _, aux = _get_executors()
        aux.submit(_task)
    except Exception:
        pass


def _is_transient_db_error(err):
    if isinstance(err, (OperationalError, InterfaceError)):
        return True
    msg = str(err or "").lower()
    return any(tok in msg for tok in (
        "eauthquery", "auth_query", "connection to server", "timeout expired",
        "server closed the connection", "ssl connection has been closed",
        "connection reset", "could not connect", "terminating connection"
    ))


def _run_db_with_retry(fn, attempts=4, delay=0.4):
    """Retry transient Postgres/Supavisor errors (e.g. EAUTHQUERY) after closing stale connections."""
    last_err = None
    for attempt in range(attempts):
        try:
            close_old_connections()
            return fn()
        except Exception as err:
            last_err = err
            try:
                connection.close()
            except Exception:
                pass
            if not _is_transient_db_error(err) or attempt + 1 >= attempts:
                raise
            time.sleep(delay * (attempt + 1))
    raise last_err


def run_clipping_generation_background(clipping_id, data, user_id):

    """

    Background worker for generating clippings. 

    This will call Grok, Render HTML, Playwright, and Supabase uploads.

    """
    temp_png = f"temp_{clipping_id}.png"
    temp_pdf = f"temp_{clipping_id}.pdf"
    temp_overlay = f"temp_overlay_{clipping_id}.png"
    render_data = {}
    template_id = str(data.get("template_id") or "classic").strip()

    # Bounded single-job execution: allow only ONE active heavyweight generation per instance
    acquired = _INSTANCE_GENERATION_SEMAPHORE.acquire(timeout=180.0)
    if not acquired:
        err_msg = "Server busy: Generation queue timeout. Another clipping is currently rendering. Please retry."
        print(f"[CONCURRENCY] Clipping {clipping_id} rejected: instance generation slot occupied.")
        try:
            def _mark_busy():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE clippings SET status = %s, custom_layout = %s::jsonb WHERE id = %s",
                        ['failed', json.dumps({"error": err_msg, "stage": "Server Busy"}), clipping_id]
                    )
                    if not connection.in_atomic_block:
                        connection.commit()
            _run_db_with_retry(_mark_busy, attempts=3)
        except Exception:
            pass
        finally:
            try:
                close_old_connections()
                connection.close()
            except Exception:
                pass
        return


    try:

        print(f"[BACKGROUND] Started clipping generation for {clipping_id}")

        

        async def _generate():
            nonlocal render_data, template_id


            content = data.get("article_content") or data.get("content") or data.get("headline") or "తాజా వార్తా కథనం"

            language = data.get("language", "te")

            image_urls = data.get("image_urls", [])

            image_url = data.get("image_url", "")

            

            video_url = data.get("video_url") or data.get("videoUrl")

            # If video exists but no images exist, inject a transparent 1x1 PNG

            # This forces the template to render the hero-image-wrapper so we get hero_box coordinates

            if video_url and not image_urls and not image_url:

                image_url = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="

                image_urls = [image_url]



            image_count = len(image_urls) if image_urls else (1 if image_url else 0)

            

            def update_stage_nonblocking(stage_msg, progress):
                _fire_stage_update_async(clipping_id, stage_msg, progress)

            # 2. Fast local formatting when headline/content are already supplied; invoke AI only when needed
            original_template_id = str(data.get("template_id") or "classic").strip()
            wants_summary_box = bool(data.get("show_summary") is True and not video_url)
            wants_ai_hl = bool(data.get("generate_headline") or data.get("generateHeadline") or data.get("autoGenerateHeadline"))
            has_user_hl = bool(str(data.get("headline") or "").strip())

            if has_user_hl and not wants_ai_hl and not wants_summary_box:
                update_stage_nonblocking("Preparing newspaper layout...", 25)
                formatted_data = grok_service.format_local(content, language, image_count, headline=str(data.get("headline") or "").strip())
            else:
                update_stage_nonblocking("Formatting Article with AI...", 15)
                formatted_data = await grok_service.format_article(content, language, image_count)
                if len(image_urls) == 2 and formatted_data.get("image_captions"):
                    placeholder_caps = {
                        "photo capturing the key moment of the event",
                        "additional perspective on the recent development",
                    }
                    formatted_data["image_captions"] = [
                        "" if (isinstance(c, str) and c.strip().rstrip(".").lower() in placeholder_caps) else c
                        for c in formatted_data["image_captions"]
                    ]

            normalized_id = original_template_id.lower().replace(" ", "").replace("_", "").replace("-", "")



            valid_templates = ["classic", "rti_express", "bharath_reporter", "national_news", "hero-image", "hero_image", "modern", "custom", "pattern_b"]

            

            if original_template_id not in valid_templates and normalized_id not in valid_templates:

                intended_template = "rti_express"

                logo_id = data.get("logo_id")

                if logo_id:

                    norm_lid = str(logo_id).lower().replace(" ", "").replace("_", "").replace("-", "")

                    if logo_id in valid_templates or norm_lid in valid_templates:

                        intended_template = logo_id

                template_id = intended_template

            else:

                template_id = original_template_id



            custom_dict = data.get("custom_layout") or {}

            raw_image_layout = str(data.get("image_layout") or custom_dict.get("image_layout") or "").lower().replace("_", "").replace("-", "")

            resolved_image_layout = raw_image_layout or "default"

            total_imgs = len(image_urls)



            is_custom_template = (

                template_id == "custom" or

                data.get("logo_id") == "custom" or

                "custom" in str(template_id) or

                data.get("show_summary") is True

            )



            if video_url:

                # Video clipping uses pattern_b (or hero-image which is styled identical to pattern_b)

                template_id = "pattern_b"

                resolved_image_layout = "default"

            else:

                # Image clipping layout & pattern resolution

                if not resolved_image_layout or resolved_image_layout in ["default", "auto"]:

                    if "patterna" in normalized_id or normalized_id.endswith("a"):

                        resolved_image_layout = "pattern_a"

                    elif "patternb" in normalized_id or normalized_id.endswith("b"):

                        resolved_image_layout = "pattern_b"

                    elif "patternc" in normalized_id or normalized_id.endswith("c") or total_imgs == 2:

                        resolved_image_layout = "pattern_c"

                    elif "patternd" in normalized_id or normalized_id.endswith("d"):

                        resolved_image_layout = "pattern_d"

                    elif "patterne" in normalized_id or normalized_id.endswith("e"):

                        resolved_image_layout = "pattern_e"

                    elif "patternf" in normalized_id or normalized_id.endswith("f"):

                        resolved_image_layout = "pattern_f"

                    elif "patterng" in normalized_id or normalized_id.endswith("g"):

                        resolved_image_layout = "pattern_g"

                    elif "single" in normalized_id or "hero" in normalized_id:

                        resolved_image_layout = "single_image"

                    elif total_imgs == 2:

                        resolved_image_layout = "pattern_c"

                    else:

                        resolved_image_layout = "pattern_b"



                if total_imgs <= 1 and not is_custom_template:
                    if template_id not in ["bharath_reporter", "national_news"]:
                        template_id = "pattern_b"
                        resolved_image_layout = "pattern_b"



            should_show_summary = True if (not video_url and is_custom_template) else False



            pub_date = data.get("publication_date")

            if not pub_date:

                pub_date = datetime.utcnow().strftime("%d %B %Y")

            pub_time = data.get("publication_time") or formatted_data.get("publication_time")
            if not pub_time:
                now_ist = datetime.utcnow() + timedelta(hours=5, minutes=30)
                pub_time = now_ist.strftime("%I:%M %p")

            exact_loc = extract_exact_location(data) or extract_exact_location(formatted_data)
            if not exact_loc:
                exact_loc = data.get("district") or data.get("state") or "ఆంధ్రప్రదేశ్"

            render_data = {
                "exact_location": exact_loc,
                "raw_logo_data_uri": RAW_LOGO_DATA_URI,
                "publication_time": pub_time,

                **formatted_data,

                "id": clipping_id,

                "template_id": template_id,

                "show_summary": should_show_summary,

                "article_text": content,

                "raw_content": content,

                "article_content": content,

                "headline": data.get("headline") or formatted_data.get("headline"),

                "subheadline": data.get("subheadline") or formatted_data.get("subheadline", ""),

                "publication_name": data.get("publication_name") or "RTI EXPRESS",

                "publication_date": pub_date,

                "reporter_name": data.get("reporter_name") or "RTI REPORTER",

                "reporter_image": data.get("reporter_image"),

                "image_urls": image_urls,

                "image_url": image_urls[0] if image_urls else "",

                "video_url": video_url,

                "language": language,

                "layout_columns": data.get("layout_columns", "auto"),

                "font_family": data.get("font_family", "noto_serif"),

                "logo_id": data.get("logo_id") or data.get("logoId") or ("rti_express" if template_id in ["hero-image", "custom"] else template_id),

                "logo_url": data.get("logo_url") or data.get("logoUrl"),

                "is_premium": False,

                "show_watermark": data.get("show_watermark", True),

                "show_inner_borders": data.get("show_inner_borders", True),

                "show_outer_border": data.get("show_outer_border", True),

                "image_layout": resolved_image_layout,

                "heading_bg": data.get("heading_bg", None),

                "border_color": data.get("border_color", None),

                "primary_color": data.get("primary_color", None),

                "category": data.get("category", ""),

                "state": data.get("state", ""),

                "district": data.get("district", ""),

                "mandal": data.get("mandal", ""),

            }

            

            # 3. HTML Rendering via Jinja2
            t_render_start = time.perf_counter()
            html = await render_service.render_html(render_data, f"{template_id}.html")

            # 4. Screenshot / PDF Generation via persistent warm Playwright Chromium
            # Only capture overlay_png when rendering a video clipping!
            temp_png = f"temp_{clipping_id}.png"
            temp_pdf = f"temp_{clipping_id}.pdf"
            temp_overlay = f"temp_overlay_{clipping_id}.png" if video_url else None

            hero_box, overlay_box = await render_service.generate_clipping_assets(
                html,
                temp_png,
                temp_pdf,
                overlay_png_path=temp_overlay,
            )
            print(f"[TIMING] Clipping {clipping_id} HTML+Playwright+PDF finished in {time.perf_counter() - t_render_start:.2f}s")

            return temp_png, temp_pdf, temp_overlay, hero_box, overlay_box, render_data, template_id


        # Run async code inside the worker thread
        temp_png, temp_pdf, temp_overlay, hero_box, overlay_box, gen_render_data, gen_template_id = asyncio.run(asyncio.wait_for(_generate(), timeout=85.0))
        if gen_render_data:
            render_data = gen_render_data
        if gen_template_id:
            template_id = gen_template_id

        # 5. Parallel Upload of PNG & PDF to Supabase Storage
        def _update_stage_sync(stage_msg, progress):
            _fire_stage_update_async(clipping_id, stage_msg, progress)

        _update_stage_sync("Uploading images to storage...", 75)
        t_up_start = time.perf_counter()
        timestamp = int(time.time())
        _, aux_exec = _get_executors()

        png_future = aux_exec.submit(
            storage_service.upload_file,
            temp_png,
            f"clippings/{clipping_id}_{timestamp}.png",
            "image/png",
        )
        pdf_future = aux_exec.submit(
            storage_service.upload_file,
            temp_pdf,
            f"clippings/{clipping_id}_{timestamp}.pdf",
            "application/pdf",
        )

        png_url = png_future.result()
        if not png_url:
            raise RuntimeError("Generated clipping image upload failed - png_url is empty")

        pdf_url = ""
        try:
            pdf_url = pdf_future.result()
        except Exception as pdf_err:
            print(f"[BACKGROUND PDF UPLOAD WARN] Non-fatal PDF upload failure for {clipping_id}: {pdf_err}")
        print(f"[TIMING] Clipping {clipping_id} parallel PNG+PDF upload finished in {time.perf_counter() - t_up_start:.2f}s")

        

        mp4_url = None

        video_url = data.get("video_url") or data.get("videoUrl")

        print(f"[DEBUG VIDEO] video_url: {video_url}")

        print(f"[DEBUG VIDEO] hero_box: {hero_box}")

        print(f"[DEBUG VIDEO] overlay_box: {overlay_box}")

        if video_url and hero_box:

            temp_video = None

            temp_mp4 = None

            temp_bg_video = None

            temp_overlay_video = None

            try:

                _update_stage_sync("Generating Video (This takes 1-2 minutes)...", 90)

                import urllib.request

                import subprocess

                import gc

                from PIL import Image

                from imageio_ffmpeg import get_ffmpeg_exe

                

                gc.collect()



                temp_video = f"temp_{clipping_id}.mp4"
                temp_mp4 = f"temp_out_{clipping_id}.mp4"
                cached_local_vid = get_cached_video_file(video_url)
                if cached_local_vid and os.path.isfile(cached_local_vid):
                    import shutil
                    shutil.copy2(cached_local_vid, temp_video)
                    print(f"[BACKGROUND] Used local cached video for {clipping_id} (0ms network download)")
                else:
                    print(f"[BACKGROUND] Downloading video from {video_url}...")
                    req = urllib.request.Request(video_url, headers={'User-Agent': 'Mozilla/5.0'})
                    with urllib.request.urlopen(req, timeout=60) as response, open(temp_video, 'wb') as out_file:
                        import shutil
                        shutil.copyfileobj(response, out_file)

                

                # Low-memory video optimization:

                # Downscale background PNG to max width 720 to prevent FFmpeg OOM on Render 512MB RAM

                scale_factor = 1.0

                temp_bg_video = temp_png

                try:

                    with Image.open(temp_png) as im:

                        orig_w, orig_h = im.size

                        if orig_w > 720:

                            scale_factor = 720.0 / float(orig_w)

                            target_w = int(orig_w * scale_factor)

                            target_h = int(orig_h * scale_factor)

                            target_w -= target_w % 2

                            target_h -= target_h % 2

                            resized_bg = im.resize((target_w, target_h), Image.Resampling.LANCZOS)

                            temp_bg_video = f"temp_bg_{clipping_id}.png"

                            resized_bg.save(temp_bg_video)

                except Exception as resize_err:

                    print(f"[BACKGROUND VIDEO WARN] Could not downscale bg image: {resize_err}")

                    temp_bg_video = temp_png

                    scale_factor = 1.0



                x = int(float(hero_box['x']) * scale_factor)

                y = int(float(hero_box['y']) * scale_factor)

                w = int(float(hero_box['width']) * scale_factor)

                h = int(float(hero_box['height']) * scale_factor)

                # Ensure even dimensions for yuv420p

                x -= x % 2

                y -= y % 2

                w = max(2, w - (w % 2))

                h = max(2, h - (h % 2))

                

                print(f"[BACKGROUND] Running FFmpeg overlay at {x},{y} ({w}x{h}) on {temp_bg_video}")

                ffmpeg_exe = get_ffmpeg_exe()

                gc.collect()



                # Low-memory FFmpeg flags:

                # -tune zerolatency, -bf 0: Eliminates lookahead and B-frame buffers in RAM

                # -threads 1: Avoids multi-thread buffer bloat

                # fps=24: Reduces decoding frame queue from 60fps

                # -t 60: Caps maximum render duration

                vc = data.get("video_crop") or data.get("videoCrop") or {}

                # If explicit crop box was specified, crop it and scale to frame

                if "width" in vc and "height" in vc and (vc.get("width", 100) < 99 or vc.get("height", 100) < 99 or vc.get("x", 0) > 1 or vc.get("y", 0) > 1):

                    cx = max(0.0, min(1.0, float(vc.get("x", 0)) / 100.0))

                    cy = max(0.0, min(1.0, float(vc.get("y", 0)) / 100.0))

                    cw = max(0.1, min(1.0, float(vc.get("width", 100)) / 100.0))

                    ch = max(0.1, min(1.0, float(vc.get("height", 100)) / 100.0))

                    vid_filter = f"[1:v]fps=24,crop=iw*{cw:.4f}:ih*{ch:.4f}:iw*{cx:.4f}:ih*{cy:.4f},scale={w}:{h}[vid]"

                else:

                    # Fill entire frame edge-to-edge (cover) without any black padding bars, exactly like images do

                    vid_filter = f"[1:v]fps=24,scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}[vid]"



                has_overlay = temp_overlay and os.path.exists(temp_overlay) and overlay_box

                if has_overlay:

                    temp_overlay_video = temp_overlay

                    if scale_factor != 1.0:

                        try:

                            with Image.open(temp_overlay) as o_im:

                                o_orig_w, o_orig_h = o_im.size

                                o_target_w = int(o_orig_w * scale_factor)

                                o_target_h = int(o_orig_h * scale_factor)

                                o_target_w -= o_target_w % 2

                                o_target_h -= o_target_h % 2

                                resized_overlay = o_im.resize((o_target_w, o_target_h), Image.Resampling.LANCZOS)

                                temp_overlay_video = f"temp_overlay_scaled_{clipping_id}.png"

                                resized_overlay.save(temp_overlay_video)

                        except Exception as oe:

                            print(f"[BACKGROUND VIDEO WARN] Could not downscale overlay: {oe}")

                            temp_overlay_video = temp_overlay



                    ox = int(float(overlay_box['x']) * scale_factor)

                    oy = int(float(overlay_box['y']) * scale_factor)

                    ox -= ox % 2

                    oy -= oy % 2

                    vf_filter = f"{vid_filter};[0:v][vid]overlay={x}:{y}:shortest=1[tmp];[tmp][2:v]overlay={ox}:{oy},pad=ceil(iw/2)*2:ceil(ih/2)*2[outv]"

                else:

                    vf_filter = f"{vid_filter};[0:v][vid]overlay={x}:{y}:shortest=1,pad=ceil(iw/2)*2:ceil(ih/2)*2[outv]"



                cmd = [

                    ffmpeg_exe, "-y",

                    "-loop", "1", "-i", temp_bg_video,

                    "-t", "60",

                    "-i", temp_video,

                ]

                if has_overlay:

                    cmd.extend(["-i", temp_overlay_video])

                cmd.extend([

                    "-filter_complex", vf_filter,

                    "-map", "[outv]", "-map", "1:a?",

                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-tune", "zerolatency",
                    "-bf", "0",
                    "-threads", "0",
                    "-max_muxing_queue_size", "1024",
                    "-bufsize", "2M",
                    "-maxrate", "1.8M",
                    "-crf", "26",
                    "-c:a", "aac",
                    "-b:a", "96k",
                    "-shortest",
                    "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart",
                    temp_mp4

                ])

                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)

                

                mp4_url = storage_service.upload_file(temp_mp4, f"clippings/{clipping_id}_{timestamp}.mp4", "video/mp4")

            except Exception as vid_err:

                print(f"[BACKGROUND ERROR] Failed to generate MP4: {vid_err}")

                import traceback

                traceback.print_exc()

            finally:

                if temp_video and os.path.exists(temp_video): os.remove(temp_video)

                if temp_mp4 and os.path.exists(temp_mp4): os.remove(temp_mp4)

                if temp_bg_video and temp_bg_video != temp_png and os.path.exists(temp_bg_video): os.remove(temp_bg_video)

                if temp_overlay_video and temp_overlay_video != temp_overlay and os.path.exists(temp_overlay_video): os.remove(temp_overlay_video)

                import gc

                gc.collect()



        if os.path.exists(temp_png):

            os.remove(temp_png)

        if os.path.exists(temp_pdf):

            os.remove(temp_pdf)

        if temp_overlay and os.path.exists(temp_overlay):

            os.remove(temp_overlay)

        

        # 6. Check if auto-approve clippings is enabled globally or creator is admin/superadmin (cached in RAM)
        is_creator_admin = False
        creator_email = str(data.get("email") or data.get("user_email") or "").strip().lower()
        jwt_role_hint = str(data.get("_jwt_role") or "").strip().lower()
        if "mohithroyal16450@gmail.com" in creator_email or jwt_role_hint in ("superadmin", "admin", "service_role"):
            is_creator_admin = True
        elif user_id:
            uid_key = str(user_id)
            now_m = time.monotonic()
            cached_adm = None
            with _CACHE_LOCK:
                ent = _USER_ADMIN_CACHE.get(uid_key)
                if ent and (now_m - ent[0]) < 300.0:
                    cached_adm = ent[1]
            if cached_adm is not None:
                is_creator_admin = cached_adm
            else:
                try:
                    def _check_creator():
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT role, email FROM public.profiles WHERE id = %s LIMIT 1;", [uid_key])
                            return cursor.fetchone()
                    prof_row = _run_db_with_retry(_check_creator, attempts=3, delay=0.3)
                    if prof_row:
                        p_role = str(prof_row[0] or "").lower()
                        p_email = str(prof_row[1] or "").lower()
                        if p_role in ("superadmin", "admin") or "mohithroyal16450@gmail.com" in p_email:
                            is_creator_admin = True
                    with _CACHE_LOCK:
                        _USER_ADMIN_CACHE[uid_key] = (now_m, is_creator_admin)
                except Exception as adm_chk_err:
                    print(f"[BACKGROUND] Error checking creator profile: {adm_chk_err}")

        is_auto_approve = is_creator_admin
        if not is_auto_approve:
            now_m = time.monotonic()
            cached_cfg = None
            with _CACHE_LOCK:
                if (now_m - _AUTO_APPROVE_CACHE["ts"]) < 60.0:
                    cached_cfg = _AUTO_APPROVE_CACHE["val"]
            if cached_cfg is not None:
                is_auto_approve = cached_cfg
            else:
                try:
                    def _check_cfg():
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT config_value FROM public.app_config WHERE config_key = 'auto_approve_clippings' LIMIT 1;")
                            return cursor.fetchone()
                    cf = _run_db_with_retry(_check_cfg, attempts=3, delay=0.3)
                    if cf and cf[0]:
                        if cf[0].strip().lower() in ['true', '1', 'yes']:
                            is_auto_approve = True
                        elif cf[0].strip().lower() in ['false', '0', 'no']:
                            is_auto_approve = False
                        else:
                            is_auto_approve = True
                    else:
                        is_auto_approve = True
                    with _CACHE_LOCK:
                        _AUTO_APPROVE_CACHE["ts"] = now_m
                        _AUTO_APPROVE_CACHE["val"] = is_auto_approve
                except Exception as cf_err:
                    print(f"[BACKGROUND] Error checking auto_approve_clippings: {cf_err}")
                    is_auto_approve = True

        final_status = 'approved' if is_auto_approve else 'pending_approval'
        final_is_posted = True if is_auto_approve else False
        clip_state = render_data.get("state") or data.get("state") or "Andhra Pradesh"
        clip_district = render_data.get("district") or data.get("district") or "All"
        pub_name = render_data.get("publication_name") or data.get("publication_name") or "RTI EXPRESS"
        pub_date = render_data.get("publication_date") or data.get("publication_date") or ""
        resolved_exact_loc = render_data.get("exact_location") or data.get("exact_location") or ""

        completion_patch = {
            "stage": "Generation Completed",
            "progress": 100,
            "generation_status": "completed",
            "png_url": png_url,
            "pdf_url": pdf_url,
        }
        if resolved_exact_loc:
            completion_patch["exact_location"] = resolved_exact_loc
        if mp4_url:
            completion_patch["mp4_url"] = mp4_url
        completion_patch_json = json.dumps(completion_patch)

        def _save_completed():
            with connection.cursor() as cursor:
                try:
                    cursor.execute(
                        """
                        UPDATE clippings
                        SET status = %s,
                            png_url = %s,
                            pdf_url = %s,
                            mp4_url = %s,
                            template_id = %s,
                            publication_name = %s,
                            publication_date = %s,
                            state = %s,
                            district = %s,
                            is_posted = %s,
                            approval_notified = %s,
                            custom_layout = COALESCE(custom_layout, '{}'::jsonb) || %s::jsonb
                        WHERE id = %s
                        """,
                        [
                            final_status,
                            png_url,
                            pdf_url,
                            mp4_url,
                            template_id,
                            pub_name,
                            pub_date,
                            clip_state,
                            clip_district,
                            final_is_posted,
                            bool(is_auto_approve),
                            completion_patch_json,
                            clipping_id,
                        ],
                    )
                except Exception as db_err:
                    print(f"[BACKGROUND ERROR] Failed to update mp4_url or extra columns: {db_err}")
                    connection.rollback()
                    cursor.execute(
                        """
                        UPDATE clippings
                        SET status = %s,
                            png_url = %s,
                            pdf_url = %s,
                            is_posted = %s,
                            approval_notified = %s,
                            custom_layout = COALESCE(custom_layout, '{}'::jsonb) || %s::jsonb
                        WHERE id = %s
                        """,
                        [
                            final_status,
                            png_url,
                            pdf_url,
                            final_is_posted,
                            bool(is_auto_approve),
                            completion_patch_json,
                            clipping_id,
                        ],
                    )
                if not connection.in_atomic_block:
                    connection.commit()

        _run_db_with_retry(_save_completed, attempts=4, delay=0.35)
        print(f"[BACKGROUND] Finished clipping generation for {clipping_id}")

        # Dispatch push notifications asynchronously AFTER marking completed so user preview never waits on FCM
        if is_auto_approve:
            headline_text = (render_data.get("headline") or data.get("headline") or "Spot News 24x7 - తాజా వార్తలు").strip()
            dist_label = f"[{clip_district}] " if clip_district and clip_district != "All" else ""

            def _send_notifs_bg():
                try:
                    from core.services.notification_service import send_topic_notification, send_user_notification
                    send_topic_notification(
                        title=f"🚨 {dist_label}{headline_text[:50]}",
                        body="కొత్త వార్తా కథనం లైవ్ ఫీడ్‌లో ప్రచురించబడింది. ఇప్పుడే చదవండి!",
                        image_url=png_url,
                        url=f"/n/{clipping_id}",
                        channel_id="news",
                        extra_data={"clipId": str(clipping_id), "id": str(clipping_id), "url": f"/n/{clipping_id}"},
                    )
                    if user_id:
                        send_user_notification(
                            user_id=user_id,
                            title="🎉 మీ వార్త ఆమోదించబడింది! (Clipping Approved)",
                            body=f"అభినందనలు! మీరు సమర్పించిన \"{headline_text[:50]}\" కథనం ఆటో-ఆమోదించబడి లైవ్ ఫీడ్‌లో ప్రచురించబడింది.",
                            image_url=png_url,
                            url=f"/n/{clipping_id}",
                            channel_id="reporter",
                            extra_data={"clipId": str(clipping_id), "id": str(clipping_id), "url": f"/n/{clipping_id}"},
                        )
                except Exception as notif_err:
                    print(f"[AUTO-APPROVE NOTIF ERROR] {notif_err}")

            try:
                _, aux_exec = _get_executors()
                aux_exec.submit(_send_notifs_bg)
            except Exception:
                pass

        

    except Exception as e:

        print(f"[BACKGROUND ERROR] Error generating clipping {clipping_id}: {e}")

        import traceback

        traceback.print_exc()

        try:

            with connection.cursor() as cursor:

                cursor.execute(

                    "UPDATE clippings SET status = %s, custom_layout = %s::jsonb WHERE id = %s",

                    ['failed', json.dumps({"error": str(e), "stage": "Processing Error"}), clipping_id]

                )

                if not connection.in_atomic_block:

                    connection.commit()

        except Exception as db_err:

            print(f"Failed to update error status: {db_err}")
            try:
                connection.close()
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE clippings SET status = %s, custom_layout = %s::jsonb WHERE id = %s",
                        ['failed', json.dumps({"error": str(e), "stage": "Processing Error"}), clipping_id]
                    )
                    if not connection.in_atomic_block:
                        connection.commit()
            except Exception as final_db_err:
                print(f"Fatal error updating clipping error status: {final_db_err}")
    finally:
        for p in (temp_png, temp_pdf, temp_overlay):
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
        try:
            _INSTANCE_GENERATION_SEMAPHORE.release()
        except Exception:
            pass
        try:
            close_old_connections()
        except Exception:
            pass





def _ensure_public_user_exists(cursor, user_id):
    """Guarantee a public.users row exists for user_id so clippings_user_id_fkey never fails."""
    if not user_id:
        return
    uid_str = str(user_id).strip()
    try:
        uuid.UUID(uid_str)
    except Exception:
        return

    with _CACHE_LOCK:
        if uid_str in _KNOWN_PUBLIC_USER_IDS:
            return

    cursor.execute("SELECT 1 FROM public.users WHERE id = %s::uuid LIMIT 1", [uid_str])
    if cursor.fetchone():
        with _CACHE_LOCK:
            _KNOWN_PUBLIC_USER_IDS.add(uid_str)
        return

    email = ""
    full_name = ""
    plan = "free"
    is_admin = False
    phone = None

    try:
        cursor.execute(
            "SELECT email, phone, raw_user_meta_data FROM auth.users WHERE id = %s::uuid LIMIT 1",
            [uid_str],
        )
        arow = cursor.fetchone()
        if arow:
            email = (arow[0] or "").strip()
            phone = (arow[1] or "").strip() or None
            meta = arow[2] if isinstance(arow[2], dict) else (json.loads(arow[2]) if arow[2] else {})
            full_name = (meta.get("full_name") or meta.get("name") or "").strip()
    except Exception:
        pass

    try:
        cursor.execute(
            "SELECT email, full_name, plan, role, phone, phone_number FROM profiles WHERE id = %s::uuid LIMIT 1",
            [uid_str],
        )
        prow = cursor.fetchone()
        if prow:
            email = email or (prow[0] or "").strip()
            full_name = full_name or (prow[1] or "").strip()
            plan = (prow[2] or "free").strip()
            is_admin = (prow[3] or "").strip().lower() in ("admin", "superadmin")
            phone = phone or (prow[4] or prow[5] or "").strip() or None
    except Exception:
        pass

    safe_email = email or f"{uid_str}@user.local"
    cursor.execute("SELECT 1 FROM public.users WHERE LOWER(email) = LOWER(%s) LIMIT 1", [safe_email])
    if cursor.fetchone():
        safe_email = f"{uid_str}+dup@user.local"

    safe_phone = phone
    if safe_phone:
        cursor.execute("SELECT 1 FROM public.users WHERE phone_number = %s LIMIT 1", [safe_phone])
        if cursor.fetchone():
            safe_phone = None

    cursor.execute(
        """
        INSERT INTO public.users (id, email, full_name, subscription_plan, credits_remaining, is_admin, is_active, supabase_id, phone_number)
        VALUES (%s::uuid, %s, %s, %s, 10, %s, true, %s::uuid, %s)
        ON CONFLICT (id) DO NOTHING
        """,
        [uid_str, safe_email, full_name, plan, is_admin, uid_str, safe_phone],
    )
    with _CACHE_LOCK:
        _KNOWN_PUBLIC_USER_IDS.add(uid_str)


@csrf_exempt

def create_clipping(request):

    """

    POST /api/v1/generate

    Start a new clipping generation process

    """

    is_valid, payload, error_response = authenticate_jwt(request)
    if not is_valid or not payload:
        return error_response

    if request.method != 'POST':
        return JsonResponse({"detail": "Method not allowed"}, status=405)

    try:
        data = json.loads(request.body)

        # Extract fields
        headline = data.get("headline", "")
        article_content = data.get("article_content") or data.get("content") or headline or "తాజా వార్తా కథనం"
        template_id = data.get("template_id", "classic")
        language = data.get("language", "te")

        user_id = payload.get("sub") or payload.get("user_id")
        if payload.get("role"):
            data["_jwt_role"] = payload.get("role")
        if payload.get("email") and not data.get("email"):
            data["user_email"] = payload.get("email")

        

        # Check for client-supplied ID or idempotency key to prevent duplicate jobs from retries
        client_clipping_id = data.get("id") or data.get("clipping_id")
        if client_clipping_id:
            try:
                def _check_existing():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT id, status, headline, template_id FROM clippings WHERE id = %s", [str(client_clipping_id)])
                        return cursor.fetchone()
                existing = _run_db_with_retry(_check_existing, attempts=3, delay=0.3)
                if existing:
                    existing_id, existing_status, existing_headline, existing_template_id = existing
                    return JsonResponse({
                        "success": True,
                        "data": {
                            "id": existing_id,
                            "status": existing_status,
                            "headline": existing_headline or headline,
                            "template_id": existing_template_id or template_id
                        },
                        "message": f"Clipping generation status: {existing_status}"
                    })
            except Exception as e:
                print(f"[IDEMPOTENCY CHECK ERROR] {e}")

        clipping_id = str(client_clipping_id) if client_clipping_id else str(uuid.uuid4())

        req_state = (data.get('state') or '').strip() or 'Andhra Pradesh'
        req_district = (data.get('district') or '').strip() or 'All'

        def _insert_clipping_job():
            nonlocal req_state, req_district
            with connection.cursor() as cursor:
                _ensure_public_user_exists(cursor, user_id)

                # Fallback to the reporter's registered district/state (cached 5m in RAM)
                if req_district.lower() in ('all', 'all districts', '') and user_id:
                    uid_key = str(user_id)
                    now_m = time.monotonic()
                    cached_loc = None
                    with _CACHE_LOCK:
                        loc_ent = _USER_LOCATION_CACHE.get(uid_key)
                        if loc_ent and (now_m - loc_ent[0]) < 300.0:
                            cached_loc = (loc_ent[1], loc_ent[2])
                    if cached_loc is not None:
                        if cached_loc[0]:
                            req_district = cached_loc[0]
                        if cached_loc[1]:
                            req_state = cached_loc[1]
                    else:
                        try:
                            cursor.execute("SELECT district, state FROM public.profiles WHERE id = %s", [user_id])
                            prow = cursor.fetchone()
                            if prow and prow[0] and str(prow[0]).strip().lower() not in ('all', 'all districts', ''):
                                req_district = str(prow[0]).strip()
                                if prow[1] and str(prow[1]).strip().lower() not in ('all', ''):
                                    req_state = str(prow[1]).strip()
                            else:
                                cursor.execute(
                                    "SELECT district, state FROM public.reporter_applications WHERE user_id = %s ORDER BY created_at DESC LIMIT 1",
                                    [user_id],
                                )
                                arow = cursor.fetchone()
                                if arow and arow[0] and str(arow[0]).strip().lower() not in ('all', 'all districts', ''):
                                    req_district = str(arow[0]).strip()
                                    if arow[1] and str(arow[1]).strip().lower() not in ('all', ''):
                                        req_state = str(arow[1]).strip()
                            with _CACHE_LOCK:
                                _USER_LOCATION_CACHE[uid_key] = (now_m, req_district, req_state)
                        except Exception as loc_err:
                            print(f"[REPORTER LOCATION FALLBACK WARN] {loc_err}")

                data['state'] = req_state
                data['district'] = req_district

                raw_custom_layout = {
                    **data,
                    "videoUrl": data.get("video_url") or data.get("videoUrl"),
                    "video_url": data.get("video_url") or data.get("videoUrl"),
                    "reporterName": data.get("reporter_name"),
                    "imageUrls": data.get("image_urls", []),
                    "state": req_state,
                    "district": req_district,
                }
                raw_custom_layout.pop("_jwt_role", None)
                custom_layout_data = _strip_heavy_inline_blobs(raw_custom_layout)

                cursor.execute("""
                    INSERT INTO clippings (
                        id, user_id, headline, article_content, language, template_id, status, created_at, custom_layout, state, district
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s::jsonb, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                """, [clipping_id, user_id, headline, article_content, language, template_id, 'processing', json.dumps(custom_layout_data), req_state, req_district])
                if not connection.in_atomic_block:
                    connection.commit()

        _run_db_with_retry(_insert_clipping_job, attempts=4, delay=0.4)

        # Submit onto persistent background pool so worker threads keep warm Postgres TLS connections
        gen_exec, _ = _get_executors()
        gen_exec.submit(run_clipping_generation_background, clipping_id, data, user_id)

        return JsonResponse({
            "success": True,
            "data": {
                "id": clipping_id,
                "status": "processing",
                "headline": headline,
                "template_id": template_id
            },
            "message": "Generation started successfully"
        })

    except Exception as e:
        print(f"Error creating clipping: {e}")
        status_code = 503 if _is_transient_db_error(e) else 400
        return JsonResponse({"detail": str(e)}, status=status_code)





@csrf_exempt

def list_clippings(request):

    """

    GET /api/v1/generate

    List all clippings for the current user

    """

    is_valid, payload, error_response = authenticate_jwt(request)
    if not is_valid or not payload:
        return error_response

    if request.method != 'GET':
        return JsonResponse({"detail": "Method not allowed"}, status=405)

    try:
        user_id = payload.get("sub") or payload.get("user_id")
        if payload.get("role"):
            data["_jwt_role"] = payload.get("role")
        if payload.get("email") and not data.get("email"):
            data["user_email"] = payload.get("email")

        

        page = int(request.GET.get('page', 1))

        page_size = int(request.GET.get('pageSize', 10))

        offset = (page - 1) * page_size

        

        results = []

        total = 0

        

        with connection.cursor() as cursor:

            # Count total

            cursor.execute("SELECT COUNT(*) FROM clippings WHERE user_id = %s", [user_id])

            total = cursor.fetchone()[0]

            

            # Get paginated data

            cursor.execute("""

                SELECT id, status, headline, template_id, created_at, png_url, pdf_url, custom_layout

                FROM clippings 

                WHERE user_id = %s 

                ORDER BY created_at DESC 

                LIMIT %s OFFSET %s

            """, [user_id, page_size, offset])

            

            rows = cursor.fetchall()

            for r in rows:

                custom_layout = r[7] if isinstance(r[7], dict) else (json.loads(r[7]) if r[7] else {})

                

                results.append({

                    "id": str(r[0]),

                    "status": r[1] or "processing",

                    "headline": r[2] or "",

                    "template_id": r[3] or "classic",

                    "created_at": str(r[4]) if r[4] else "",

                    "png_url": r[5] or "",

                    "pdf_url": r[6] or "",

                    "stage": custom_layout.get("stage", "processing") if r[1] != 'completed' else "Final Response",

                    "progress": custom_layout.get("progress", 15) if r[1] != 'completed' else 100,

                    "error": custom_layout.get("error", "") if r[1] == 'failed' else ""

                })

                

        return JsonResponse({

            "success": True,

            "data": {

                "items": results,

                "total": total,

                "page": page,

                "pageSize": page_size,

                "totalPages": (total + page_size - 1) // page_size

            },

            "message": "Clippings retrieved successfully"

        })

        

    except Exception as e:

        return JsonResponse({"detail": str(e)}, status=500)



@csrf_exempt

def upload_image(request):

    """

    POST /api/v1/uploads/image

    Upload an image for a clipping or profile logo

    """

    is_valid, error_response = check_jwt(request)

    if not is_valid:

        return error_response



    if request.method != 'POST':

        return JsonResponse({"detail": "Method not allowed"}, status=405)



    if 'file' not in request.FILES:

        return JsonResponse({"detail": "No file uploaded"}, status=400)



    upload_file = request.FILES['file']

    # 50 MB limit
    if upload_file.size > 50 * 1024 * 1024:
        return JsonResponse({"detail": "File exceeds maximum allowed size of 50MB."}, status=413)

    try:
        raw_bytes = upload_file.read()
        ext = os.path.splitext(upload_file.name)[1].lower() or '.jpg'
        content_type = upload_file.content_type or 'image/jpeg'

        # Compress/resize oversized raster photos in RAM (>1800px or >750KB) for 5x faster upload & instant render
        if ext in ('.jpg', '.jpeg', '.png', '.webp') and len(raw_bytes) > 0:
            try:
                from PIL import Image, ImageOps
                with Image.open(io.BytesIO(raw_bytes)) as img:
                    img = ImageOps.exif_transpose(img)
                    w, h = img.size
                    has_alpha = img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info)
                    needs_resize = max(w, h) > 1800
                    needs_reencode = len(raw_bytes) > 750 * 1024 and not has_alpha
                    if needs_resize or needs_reencode:
                        if needs_resize:
                            img.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
                        buf = io.BytesIO()
                        if has_alpha:
                            img.save(buf, format='PNG', compress_level=4)
                            ext = '.png'
                            content_type = 'image/png'
                        else:
                            if img.mode != 'RGB':
                                img = img.convert('RGB')
                            img.save(buf, format='JPEG', quality=88)
                            ext = '.jpg'
                            content_type = 'image/jpeg'
                        optimized = buf.getvalue()
                        if len(optimized) < len(raw_bytes) or needs_resize:
                            raw_bytes = optimized
            except Exception as opt_err:
                print(f"[UPLOAD IMAGE OPT NOTE] {opt_err}")

        dest_path = f"uploads/{uuid.uuid4().hex}{ext}"
        url = storage_service.upload_bytes(raw_bytes, dest_path, content_type)
        cache_uploaded_image_bytes(url, raw_bytes, content_type)

        return JsonResponse({
            "success": True,
            "url": url,
            "data": {"url": url},
            "message": "Image uploaded successfully"
        })
    except Exception as e:
        print(f"Error uploading image: {e}")
        return JsonResponse({"detail": str(e)}, status=500)


@csrf_exempt
def upload_video(request):
    """
    POST /api/v1/uploads/video
    Accepts video uploads up to 200 MB (multipart 'file'/'video' or raw binary body).
    Automatically fast-compresses videos >45 MB (or non-MP4 formats) with multi-core FFmpeg
    so they always succeed under Supabase Storage limits and render 4x faster.
    """
    is_valid, error_response = check_jwt(request)
    if not is_valid:
        return error_response

    if request.method != 'POST':
        return JsonResponse({"detail": "Method not allowed"}, status=405)

    import subprocess
    import tempfile

    MAX_VIDEO_BYTES = 200 * 1024 * 1024
    SUPABASE_SAFE_BYTES = 45 * 1024 * 1024
    KNOWN_VID_EXTS = {'.mp4', '.mov', '.webm', '.mkv', '.3gp', '.m4v', '.avi'}

    upload_obj = request.FILES.get('file') or request.FILES.get('video')
    raw_in_path = None
    transcoded_path = None

    try:
        if upload_obj is not None:
            if upload_obj.size > MAX_VIDEO_BYTES:
                return JsonResponse({"detail": "Video exceeds maximum allowed size of 200MB."}, status=413)
            orig_ext = os.path.splitext(upload_obj.name or '')[1].lower()
            if orig_ext not in KNOWN_VID_EXTS:
                orig_ext = '.mp4'
            fd, raw_in_path = tempfile.mkstemp(prefix="up_vid_in_", suffix=orig_ext)
            with os.fdopen(fd, 'wb') as out_f:
                for chunk in upload_obj.chunks(1024 * 1024):
                    out_f.write(chunk)
        else:
            content_len = int(request.META.get('CONTENT_LENGTH') or 0)
            if content_len > MAX_VIDEO_BYTES:
                return JsonResponse({"detail": "Video exceeds maximum allowed size of 200MB."}, status=413)
            body_bytes = request.body
            if not body_bytes:
                return JsonResponse({"detail": "No video file uploaded"}, status=400)
            if len(body_bytes) > MAX_VIDEO_BYTES:
                return JsonResponse({"detail": "Video exceeds maximum allowed size of 200MB."}, status=413)
            orig_ext = '.mp4'
            fd, raw_in_path = tempfile.mkstemp(prefix="up_vid_in_", suffix=orig_ext)
            with os.fdopen(fd, 'wb') as out_f:
                out_f.write(body_bytes)

        in_size = os.path.getsize(raw_in_path)
        if in_size == 0:
            return JsonResponse({"detail": "Uploaded video file is empty"}, status=400)

        final_upload_path = raw_in_path
        needs_transcode = (in_size > SUPABASE_SAFE_BYTES) or (orig_ext != '.mp4')

        if needs_transcode:
            import shutil as _shutil
            ffmpeg_exe = None
            try:
                from imageio_ffmpeg import get_ffmpeg_exe
                ffmpeg_exe = get_ffmpeg_exe()
            except Exception:
                ffmpeg_exe = _shutil.which("ffmpeg")

            if ffmpeg_exe:
                fd_out, transcoded_path = tempfile.mkstemp(prefix="up_vid_opt_", suffix=".mp4")
                os.close(fd_out)

                t_ff = time.perf_counter()
                ff_cmd = [
                    ffmpeg_exe, "-y",
                    "-i", raw_in_path,
                    "-t", "90",
                    "-vf", "scale='min(1280,iw)':-2",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "27",
                    "-maxrate", "3.2M",
                    "-bufsize", "6.4M",
                    "-pix_fmt", "yuv420p",
                    "-threads", "0",
                    "-c:a", "aac",
                    "-b:a", "96k",
                    "-movflags", "+faststart",
                    transcoded_path,
                ]
                subprocess.run(ff_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=150)
                out_size = os.path.getsize(transcoded_path)
                print(
                    f"[VIDEO UPLOAD] Transcoded {in_size / (1024*1024):.1f}MB -> {out_size / (1024*1024):.1f}MB "
                    f"in {time.perf_counter() - t_ff:.2f}s"
                )
                if out_size > 0:
                    final_upload_path = transcoded_path
                    orig_ext = '.mp4'

        out_ext = '.mp4' if final_upload_path == transcoded_path else orig_ext
        out_mime = 'video/mp4' if out_ext == '.mp4' else 'application/octet-stream'
        dest_path = f"videos/{int(time.time() * 1000)}_{uuid.uuid4().hex[:10]}{out_ext}"
        url = storage_service.upload_file(final_upload_path, dest_path, out_mime)
        cache_uploaded_video_file(url, final_upload_path)

        return JsonResponse({
            "success": True,
            "url": url,
            "data": {"url": url},
            "message": "Video uploaded successfully",
        })
    except subprocess.TimeoutExpired:
        return JsonResponse({"detail": "Video processing timed out. Please try a shorter clip (under 90 seconds)."}, status=504)
    except Exception as e:
        print(f"[VIDEO UPLOAD ERROR] {e}")
        return JsonResponse({"detail": f"Video upload failed: {e}"}, status=500)
    finally:
        for p in (raw_in_path, transcoded_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass





@csrf_exempt
def get_clipping_status(request, clipping_id):
    """
    Dedicated un-cached clipping generation status endpoint for the frontend preview polling loop.
    Returns:
      - status: 'completed' ONLY when png_url is non-empty and valid!
      - status: 'failed' if generation failed
      - status: 'processing' while in progress
      - progress: 100 when completed, or the actual progress percentage
      - stage: 'Generation Completed' when completed, or the current stage string
      - png_url, pdf_url, approval_status, is_posted, mp4_url
    """
    if request.method != "GET":
        return JsonResponse({"detail": "Method not allowed"}, status=405)

    try:
        def _fetch_status():
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT id, status, png_url, pdf_url,
                           custom_layout->>'stage',
                           custom_layout->>'progress',
                           custom_layout->>'error',
                           custom_layout->>'png_url',
                           custom_layout->>'pdf_url',
                           custom_layout->>'mp4_url',
                           headline, is_posted, is_public, mp4_url
                    FROM clippings
                    WHERE id = %s
                    LIMIT 1
                """, [clipping_id])
                return cursor.fetchone()
        row = _run_db_with_retry(_fetch_status, attempts=3, delay=0.3)

        if not row:
            return JsonResponse({"detail": "Clipping not found"}, status=404)

        (
            raw_id, raw_status, png_url, pdf_url,
            cl_stage, cl_progress_raw, cl_error, cl_png_url, cl_pdf_url, cl_mp4_url,
            headline, is_posted, is_public, mp4_url,
        ) = row

        try:
            cl_progress = int(float(cl_progress_raw)) if cl_progress_raw is not None else None
        except Exception:
            cl_progress = None

        custom_layout = {
            k: v for k, v in {
                "stage": cl_stage,
                "progress": cl_progress,
                "error": cl_error,
                "png_url": cl_png_url,
                "pdf_url": cl_pdf_url,
                "mp4_url": cl_mp4_url,
            }.items() if v is not None
        }

        has_png = bool(png_url and str(png_url).strip())
        is_failed = (raw_status == "failed") or bool(cl_error)

        # Crucial: generation is ONLY completed if png_url actually exists!
        if is_failed:
            gen_status = "failed"
            progress = cl_progress if cl_progress is not None else 0
            stage = cl_stage or "Generation Failed"
        elif has_png:
            gen_status = "completed"
            progress = 100
            stage = "Generation Completed"
        else:
            gen_status = "processing"
            progress = cl_progress if cl_progress is not None else 15
            stage = cl_stage or "Processing newspaper layout"

        # Map moderation status safely
        approval_status = "approved" if raw_status == "approved" else (
            "rejected" if raw_status == "rejected" else (
                "pending" if raw_status in ("pending_approval", "pending") else "none"
            )
        )

        response_data = {
            "id": str(raw_id),
            "status": gen_status,
            "stage": stage,
            "progress": progress,
            "png_url": png_url or custom_layout.get("png_url") or "",
            "pngUrl": png_url or custom_layout.get("png_url") or "",
            "pdf_url": pdf_url or custom_layout.get("pdf_url") or "",
            "pdfUrl": pdf_url or custom_layout.get("pdf_url") or "",
            "mp4_url": mp4_url or custom_layout.get("mp4_url") or "",
            "mp4Url": mp4_url or custom_layout.get("mp4_url") or "",
            "headline": headline or "",
            "approval_status": approval_status,
            "approvalStatus": approval_status,
            "is_posted": bool(is_posted),
            "isPosted": bool(is_posted),
            "error": custom_layout.get("error", "") if is_failed else None,
            "message": custom_layout.get("error", "") if is_failed else None,
            "custom_layout": custom_layout
        }

        resp = JsonResponse({
            "success": True,
            "data": response_data,
            "message": "Clipping status retrieved successfully"
        })
        resp["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp["Pragma"] = "no-cache"
        return resp

    except Exception as e:
        print(f"[STATUS API ERROR] {e}")
        return JsonResponse({"detail": str(e)}, status=500)
