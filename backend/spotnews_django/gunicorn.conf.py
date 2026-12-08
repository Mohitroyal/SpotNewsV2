import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
# 2 workers fit comfortably within 2 GB RAM ($25/mo Standard) while preventing
# Chromium/Pillow renders from stalling health checks or concurrent API requests
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = int(os.environ.get("GUNICORN_THREADS", "12"))
# max_requests disabled (0) so Gunicorn never kills in-flight background generation threads
max_requests = 0
timeout = 300
keepalive = 65
accesslog = "-"
errorlog = "-"
capture_output = True
enable_stdio_inheritance = True


def post_fork(server, worker):
    """Pre-warm Playwright Chromium in the background so the very first clipping renders instantly."""
    import asyncio
    import threading
    import time

    def _prewarm():
        time.sleep(1.5)
        try:
            from core.services.render_service import render_service
            loop = render_service._ensure_pw_loop()
            fut = asyncio.run_coroutine_threadsafe(render_service._get_warm_browser(), loop)
            fut.result(timeout=30.0)
        except Exception as err:
            print(f"[PREWARM NOTE] Chromium prewarm skipped: {err}", flush=True)

    threading.Thread(target=_prewarm, name="chromium-prewarm", daemon=True).start()
