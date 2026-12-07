import base64
import os
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from typing import Optional

import httpx
from django.conf import settings
from supabase import Client, create_client


_UPLOAD_CACHE_LOCK = threading.Lock()
_RECENT_UPLOAD_DATA_URIS: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_UPLOAD_CACHE_MAX_ITEMS = 24
_UPLOAD_CACHE_TTL_SEC = 600.0
_UPLOAD_CACHE_MAX_BYTES = 2_500_000


def cache_uploaded_image_bytes(public_url: str, payload_bytes: bytes, content_type: str = "image/jpeg") -> None:
    """Cache recently uploaded images in RAM so Playwright renders them in <1ms without re-downloading."""
    if not public_url or not payload_bytes or len(payload_bytes) > _UPLOAD_CACHE_MAX_BYTES:
        return
    mime = (content_type or "image/jpeg").split(";")[0].strip() or "image/jpeg"
    if not mime.startswith("image/"):
        return
    try:
        b64 = base64.b64encode(payload_bytes).decode("ascii")
        data_uri = f"data:{mime};base64,{b64}"
    except Exception:
        return

    now_ts = time.monotonic()
    with _UPLOAD_CACHE_LOCK:
        expired = [k for k, (ts, _) in _RECENT_UPLOAD_DATA_URIS.items() if (now_ts - ts) > _UPLOAD_CACHE_TTL_SEC]
        for k in expired:
            _RECENT_UPLOAD_DATA_URIS.pop(k, None)
        _RECENT_UPLOAD_DATA_URIS[public_url] = (now_ts, data_uri)
        _RECENT_UPLOAD_DATA_URIS.move_to_end(public_url)
        while len(_RECENT_UPLOAD_DATA_URIS) > _UPLOAD_CACHE_MAX_ITEMS:
            _RECENT_UPLOAD_DATA_URIS.popitem(last=False)


def get_cached_image_data_uri(public_url: str) -> Optional[str]:
    if not public_url or not isinstance(public_url, str) or public_url.startswith("data:"):
        return None
    now_ts = time.monotonic()
    with _UPLOAD_CACHE_LOCK:
        entry = _RECENT_UPLOAD_DATA_URIS.get(public_url)
        if not entry:
            return None
        ts, data_uri = entry
        if (now_ts - ts) > _UPLOAD_CACHE_TTL_SEC:
            _RECENT_UPLOAD_DATA_URIS.pop(public_url, None)
            return None
        _RECENT_UPLOAD_DATA_URIS.move_to_end(public_url)
        return data_uri


_VID_CACHE_LOCK = threading.Lock()
_RECENT_UPLOADED_VIDEOS: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_VID_CACHE_MAX_ITEMS = 6
_VID_CACHE_TTL_SEC = 900.0


def _cleanup_expired_videos_locked(now_ts: float) -> None:
    expired = [k for k, (ts, _) in _RECENT_UPLOADED_VIDEOS.items() if (now_ts - ts) > _VID_CACHE_TTL_SEC]
    for k in expired:
        _, old_path = _RECENT_UPLOADED_VIDEOS.pop(k, (0.0, ""))
        if old_path and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except Exception:
                pass
    while len(_RECENT_UPLOADED_VIDEOS) > _VID_CACHE_MAX_ITEMS:
        _, (_, old_path) = _RECENT_UPLOADED_VIDEOS.popitem(last=False)
        if old_path and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except Exception:
                pass


def cache_uploaded_video_file(public_url: str, src_path: str) -> None:
    """Keep a local temp copy of recently uploaded videos for 15m so FFmpeg generation skips re-downloading."""
    if not public_url or not src_path or not os.path.isfile(src_path):
        return
    try:
        cache_dir = os.path.join(tempfile.gettempdir(), "spotnews_vid_cache")
        os.makedirs(cache_dir, exist_ok=True)
        cached_path = os.path.join(cache_dir, f"vid_{int(time.time() * 1000)}_{os.path.basename(src_path)}")
        shutil.copy2(src_path, cached_path)
    except Exception:
        return

    now_ts = time.monotonic()
    with _VID_CACHE_LOCK:
        _RECENT_UPLOADED_VIDEOS[public_url] = (now_ts, cached_path)
        _RECENT_UPLOADED_VIDEOS.move_to_end(public_url)
        _cleanup_expired_videos_locked(now_ts)


def get_cached_video_file(public_url: str) -> Optional[str]:
    if not public_url or not isinstance(public_url, str):
        return None
    now_ts = time.monotonic()
    with _VID_CACHE_LOCK:
        _cleanup_expired_videos_locked(now_ts)
        entry = _RECENT_UPLOADED_VIDEOS.get(public_url)
        if not entry:
            return None
        _, path = entry
        if not path or not os.path.isfile(path):
            _RECENT_UPLOADED_VIDEOS.pop(public_url, None)
            return None
        _RECENT_UPLOADED_VIDEOS.move_to_end(public_url)
        return path


def _supabase_public_url(destination_path: str) -> str:
    """
    Always build a guaranteed absolute HTTPS Supabase Storage URL.
    Pattern: https://<project>.supabase.co/storage/v1/object/public/<bucket>/<path>
    """
    base = (getattr(settings, 'SUPABASE_URL', None) or "https://placeholder-project.supabase.co").rstrip("/")
    bucket = getattr(settings, 'SUPABASE_STORAGE_BUCKET', "newscraft")
    return f"{base}/storage/v1/object/public/{bucket}/{destination_path}"


def _rewrite_to_absolute(url: str) -> str:
    """
    If a stored image URL is a relative /static/uploads/... path, rewrite it
    to a Supabase absolute URL so Playwright can load it.
    """
    if not url:
        return url

    if url.startswith("http://") or url.startswith("https://") or url.startswith("data:"):
        return url

    if getattr(settings, 'SUPABASE_URL', None):
        if "/static/uploads/" in url:
            filename = url.split("/static/uploads/")[-1]
            return _supabase_public_url(f"uploads/{filename}")

    service_url = os.getenv("RENDER_EXTERNAL_URL", "http://localhost:8000").rstrip("/")
    return f"{service_url}{url}"


def _guess_content_type(destination_path: str, explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    lower = destination_path.lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".pdf"):
        return "application/pdf"
    if lower.endswith(".mp4"):
        return "video/mp4"
    return "application/octet-stream"


class StorageService:
    def __init__(self):
        self.supabase_url = (getattr(settings, 'SUPABASE_URL', None) or "").rstrip("/")
        self.supabase_key = getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', None) or ""
        if self.supabase_url and self.supabase_key:
            self.supabase: Optional[Client] = create_client(self.supabase_url, self.supabase_key)
        else:
            self.supabase = None
        self.bucket = getattr(settings, 'SUPABASE_STORAGE_BUCKET', "newscraft")
        self._http_lock = threading.Lock()
        self._http_client: Optional[httpx.Client] = None
        self._http_pid: Optional[int] = None

    def _get_http_client(self) -> httpx.Client:
        pid = os.getpid()
        with self._http_lock:
            if self._http_client is None or self._http_pid != pid or self._http_client.is_closed:
                self._http_client = httpx.Client(
                    timeout=httpx.Timeout(120.0, connect=8.0),
                    limits=httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=45.0),
                )
                self._http_pid = pid
            return self._http_client

    def _reset_http_client(self) -> None:
        with self._http_lock:
            old = self._http_client
            self._http_client = None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def validate_storage(self):
        if not self.supabase:
            raise Exception("Supabase credentials missing from configuration")
        try:
            self.supabase.storage.get_bucket(self.bucket)
        except Exception as e:
            raise Exception(f"Supabase connection/permissions failed for bucket '{self.bucket}': {e}")

    def upload_bytes(self, payload_bytes: bytes, destination_path: str, content_type: Optional[str] = None) -> str:
        """
        Fast pooled HTTP keep-alive upload directly from memory to Supabase Storage.
        """
        if not self.supabase_url or not self.supabase_key:
            raise Exception("Supabase credentials missing from configuration")

        resolved_ct = _guess_content_type(destination_path, content_type)
        upload_url = f"{self.supabase_url}/storage/v1/object/{self.bucket}/{destination_path}"
        headers = {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Content-Type": resolved_ct,
            "x-upsert": "true",
            "cache-control": "public, max-age=31536000",
        }

        last_err = None
        for attempt in range(3):
            if attempt > 0:
                time.sleep(0.35 * attempt)
            try:
                client = self._get_http_client()
                resp = client.post(upload_url, headers=headers, content=payload_bytes)
                if resp.status_code >= 400:
                    raise Exception(f"HTTP {resp.status_code}: {resp.text[:160]}")
                url = _supabase_public_url(destination_path)
                print(f"[STORAGE] Uploaded to Supabase (attempt {attempt + 1}) -> {url}")
                return url
            except Exception as e:
                last_err = e
                self._reset_http_client()
                print(f"[STORAGE] Supabase upload attempt {attempt + 1} failed: {e}")

        raise Exception(f"Supabase upload failed: {last_err}")

    def upload_file(self, file_path: str, destination_path: str, content_type: Optional[str] = None) -> str:
        """
        Upload a local file to Supabase Storage using the pooled HTTP client.
        """
        with open(file_path, "rb") as f:
            payload_bytes = f.read()
        resolved_ct = _guess_content_type(destination_path, content_type)
        url = self.upload_bytes(payload_bytes, destination_path, resolved_ct)
        if destination_path.startswith("uploads/") and resolved_ct.startswith("image/"):
            cache_uploaded_image_bytes(url, payload_bytes, resolved_ct)
        return url

    def create_signed_url(self, destination_path: str, expires_in: int = 3600) -> str:
        if not self.supabase:
            return _supabase_public_url(destination_path)
        try:
            res = self.supabase.storage.from_(self.bucket).create_signed_url(destination_path, expires_in)
            if isinstance(res, dict):
                return res.get("signedURL") or res.get("signedUrl") or str(res)
            return str(res)
        except Exception as e:
            print(f"[STORAGE] Signed URL generation note: {e}")
            return _supabase_public_url(destination_path)

    def delete_file(self, path: str):
        try:
            if self.supabase:
                self.supabase.storage.from_(self.bucket).remove([path])
        except Exception as e:
            print(f"[STORAGE] Supabase delete warning: {e}")


storage_service = StorageService()
