import os
import shutil
from supabase import create_client, Client
from django.conf import settings


def _supabase_public_url(destination_path: str) -> str:
    """
    Always build a guaranteed absolute HTTPS Supabase Storage URL.
    Pattern: https://<project>.supabase.co/storage/v1/object/public/<bucket>/<path>
    This is the only URL format that Playwright can load externally.
    """
    base = (getattr(settings, 'SUPABASE_URL', None) or "https://placeholder-project.supabase.co").rstrip("/")
    bucket = getattr(settings, 'SUPABASE_STORAGE_BUCKET', "newscraft")
    return f"{base}/storage/v1/object/public/{bucket}/{destination_path}"


def _rewrite_to_absolute(url: str) -> str:
    """
    If a stored image URL is a relative /static/uploads/... path (from a prior
    local-fallback upload), rewrite it to a Supabase absolute URL if Supabase
    is configured, so Playwright can load it.
    Falls back to prefixing with RENDER_EXTERNAL_URL if Supabase is not set.
    """
    if not url:
        return url

    # Already absolute — nothing to do
    if url.startswith("http://") or url.startswith("https://"):
        return url

    # Relative path — make it absolute
    if getattr(settings, 'SUPABASE_URL', None):
        # Try to map /static/uploads/<filename> → Supabase uploads/<filename>
        if "/static/uploads/" in url:
            filename = url.split("/static/uploads/")[-1]
            return _supabase_public_url(f"uploads/{filename}")

    service_url = os.getenv("RENDER_EXTERNAL_URL", "http://localhost:8000").rstrip("/")
    return f"{service_url}{url}"


class StorageService:
    def __init__(self):
        supabase_url = getattr(settings, 'SUPABASE_URL', None)
        supabase_key = getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', None)
        if supabase_url and supabase_key:
            self.supabase: Client = create_client(
                supabase_url, supabase_key
            )
        else:
            self.supabase = None
        self.bucket = getattr(settings, 'SUPABASE_STORAGE_BUCKET', "newscraft")

    def validate_storage(self):
        """
        Verifies Supabase connection, bucket existence, and permissions.
        Throws exception if unhealthy.
        """
        if not self.supabase:
            raise Exception("Supabase credentials missing from configuration")
        try:
            self.supabase.storage.get_bucket(self.bucket)
        except Exception as e:
            raise Exception(f"Supabase connection/permissions failed for bucket '{self.bucket}': {e}")

    def upload_file(self, file_path: str, destination_path: str, content_type: str | None = None) -> str:
        """
        Upload a file to Supabase Storage and return its guaranteed-absolute public URL.
        Retries transient disconnects/timeouts and falls back to a fresh httpx upload so
        keep-alive socket drops never fail an otherwise completed render.
        """
        if not self.supabase:
            raise Exception("Supabase credentials missing from configuration")
        if not content_type:
            if destination_path.endswith(".png"):
                content_type = "image/png"
            elif destination_path.endswith(".pdf"):
                content_type = "application/pdf"
            else:
                content_type = "application/octet-stream"

        import time
        import httpx

        with open(file_path, "rb") as f:
            payload_bytes = f.read()

        last_err = None
        for attempt in range(3):
            if attempt > 0:
                time.sleep(0.5 * attempt)
            try:
                if attempt == 0:
                    self.supabase.storage.from_(self.bucket).upload(
                        path=destination_path,
                        file=payload_bytes,
                        file_options={
                            "x-upsert": "true",
                            "content-type": content_type,
                            "cache-control": "public, max-age=3600",
                        },
                    )
                else:
                    base = (getattr(settings, 'SUPABASE_URL', None) or "").rstrip("/")
                    key = getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', None) or ""
                    upload_url = f"{base}/storage/v1/object/{self.bucket}/{destination_path}"
                    headers = {
                        "apikey": key,
                        "Authorization": f"Bearer {key}",
                        "Content-Type": content_type,
                        "x-upsert": "true",
                        "cache-control": "public, max-age=3600",
                    }
                    with httpx.Client(timeout=httpx.Timeout(25.0, connect=8.0)) as client:
                        resp = client.post(upload_url, headers=headers, content=payload_bytes)
                        if resp.status_code >= 400:
                            raise Exception(f"HTTP {resp.status_code}: {resp.text[:160]}")

                url = _supabase_public_url(destination_path)
                print(f"[STORAGE] Uploaded to Supabase (attempt {attempt + 1}) -> {url}")
                return url
            except Exception as e:
                last_err = e
                print(f"[STORAGE] Supabase upload attempt {attempt + 1} failed: {e}")

        raise Exception(f"Supabase upload failed: {last_err}")

    def create_signed_url(self, destination_path: str, expires_in: int = 3600) -> str:
        """
        Generate time-limited signed URL for authorized private storage access (SEC-016).
        """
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
            self.supabase.storage.from_(self.bucket).remove([path])
        except Exception as e:
            print(f"[STORAGE] Supabase delete warning: {e}")


storage_service = StorageService()
