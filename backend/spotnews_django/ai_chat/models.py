import uuid
from django.db import models
from pgvector.django import VectorField


EMBEDDING_DIMENSION = 384


class ArticleIndexStatus(models.Model):
    """Tracks indexing state and content hash for each public clipping in `public.clippings`."""

    STATUS_PENDING = "pending"
    STATUS_INDEXED = "indexed"
    STATUS_FAILED = "failed"
    STATUS_SKIPPED = "skipped"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_INDEXED, "Indexed"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    article_id = models.UUIDField(unique=True, db_index=True)
    content_hash = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    chunk_count = models.IntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    source_updated_at = models.DateTimeField(null=True, blank=True)
    indexed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_chat_article_index_status"
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"{self.article_id} ({self.status})"


class ArticleChunk(models.Model):
    """Stores chunked published clipping text alongside its pgvector embedding and citation metadata."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    article_id = models.UUIDField(db_index=True)
    chunk_index = models.IntegerField(default=0)
    chunk_text = models.TextField()
    embedding = VectorField(dimensions=EMBEDDING_DIMENSION)
    title = models.TextField(blank=True, default="")
    category = models.CharField(max_length=120, blank=True, default="", db_index=True)
    language = models.CharField(max_length=16, blank=True, default="en", db_index=True)
    district = models.CharField(max_length=120, blank=True, default="", db_index=True)
    state = models.CharField(max_length=120, blank=True, default="", db_index=True)
    author = models.CharField(max_length=160, blank=True, default="")
    image_url = models.TextField(blank=True, default="")
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    article_url = models.TextField(blank=True, default="")
    content_hash = models.CharField(max_length=64, blank=True, default="")
    indexed_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_chat_article_chunk"
        unique_together = [("article_id", "chunk_index")]
        indexes = [
            models.Index(fields=["article_id", "chunk_index"], name="ai_chunk_art_idx"),
            models.Index(fields=["published_at"], name="ai_chunk_pub_idx"),
            models.Index(fields=["category", "language"], name="ai_chunk_cat_lang_idx"),
        ]

    def __str__(self) -> str:
        return f"Chunk {self.article_id}#{self.chunk_index}"


class ChatSession(models.Model):
    """Persistent conversation session owned by an authenticated SpotNews user."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Stored as string to match both Supabase UUIDs (`sub`) and Django/OTP user IDs cleanly.
    user_id = models.CharField(max_length=64, db_index=True)
    title = models.CharField(max_length=200, blank=True, default="New Chat")
    language = models.CharField(max_length=16, blank=True, default="auto")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_chat_session"
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["user_id", "is_active", "-updated_at"], name="ai_sess_user_act_idx"),
        ]

    def __str__(self) -> str:
        return f"Session {self.id} ({self.user_id})"


class ChatMessage(models.Model):
    """Individual chat turn stored in PostgreSQL with grounded source citations metadata."""

    ROLE_USER = "user"
    ROLE_ASSISTANT = "assistant"
    ROLE_CHOICES = [
        (ROLE_USER, "User"),
        (ROLE_ASSISTANT, "Assistant"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(ChatSession, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    message = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "ai_chat_message"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["session", "created_at"], name="ai_msg_sess_time_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.role}@{self.session_id}: {self.message[:40]}"
