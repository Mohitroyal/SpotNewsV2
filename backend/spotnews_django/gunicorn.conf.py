import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
# 2 workers fit comfortably within 2 GB RAM ($25/mo Standard) while preventing
# Chromium/Pillow renders from stalling health checks or concurrent API requests
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = 4
# max_requests disabled (0) so Gunicorn never kills in-flight background generation threads
max_requests = 0
timeout = 300
keepalive = 65
accesslog = "-"
errorlog = "-"
capture_output = True
enable_stdio_inheritance = True
