import uuid
from typing import Any, Dict, List, Optional

from django.db import transaction

from ai_chat.config import get_rag_config
from ai_chat.models import ChatMessage, ChatSession
from ai_chat.services.rag_service import RagPipelineError, answer_question


def get_or_create_user_session(
    user_id: str,
    session_id: Optional[str] = None,
    language: str = "auto",
) -> ChatSession:
    """Resolve an active session owned by `user_id` or create a new one."""
    if session_id:
        try:
            sid = uuid.UUID(str(session_id).strip())
        except ValueError as exc:
            raise RagPipelineError("Invalid chat session ID.", status_code=400, code="invalid_session") from exc

        session = ChatSession.objects.filter(id=sid, is_active=True).first()
        if session is None:
            raise RagPipelineError("Chat session not found.", status_code=404, code="session_not_found")
        if str(session.user_id) != str(user_id):
            raise RagPipelineError("You do not have access to this chat session.", status_code=403, code="forbidden")
        return session

    return ChatSession.objects.create(
        user_id=str(user_id),
        title="New Chat",
        language=(language or "auto")[:16],
    )


def get_recent_history(session: ChatSession, limit: Optional[int] = None) -> List[Dict[str, str]]:
    """Load bounded recent conversation turns from PostgreSQL in chronological order."""
    cfg = get_rag_config()
    eff_limit = cfg.max_history_messages if limit is None else max(0, int(limit))
    if eff_limit == 0:
        return []

    recent = list(session.messages.order_by("-created_at")[:eff_limit])
    recent.reverse()
    return [{"role": m.role, "message": m.message} for m in recent]


def _derive_session_title(message: str) -> str:
    clean = " ".join((message or "").split()).strip()
    if len(clean) <= 72:
        return clean or "New Chat"
    return clean[:69].rstrip() + "..."


def process_chat_turn(
    user_id: str,
    message: str,
    session_id: Optional[str] = None,
    filters: Optional[Dict[str, Any]] = None,
    preferred_language: str = "auto",
) -> Dict[str, Any]:
    """Validate ownership, persist user turn, run RAG pipeline, and store assistant reply + sources."""
    session = get_or_create_user_session(user_id=user_id, session_id=session_id, language=preferred_language)
    history = get_recent_history(session)

    result = answer_question(
        question=message,
        history=history,
        filters=filters,
        preferred_language=preferred_language if preferred_language != "auto" else session.language,
        user_id=user_id,
    )

    with transaction.atomic():
        ChatMessage.objects.create(
            session=session,
            role=ChatMessage.ROLE_USER,
            message=message.strip(),
            metadata={"language": result["language"]},
        )
        assistant_msg = ChatMessage.objects.create(
            session=session,
            role=ChatMessage.ROLE_ASSISTANT,
            message=result["answer"],
            metadata={
                "sources": result["sources"],
                "grounded": result["grounded"],
                "retrieval_count": result["retrieval_count"],
                "language": result["language"],
            },
        )
        if session.title == "New Chat":
            session.title = _derive_session_title(message)
        session.save(update_fields=["title", "updated_at"])

    return {
        "success": True,
        "session_id": str(session.id),
        "session_title": session.title,
        "message_id": str(assistant_msg.id),
        "answer": result["answer"],
        "sources": result["sources"],
        "grounded": result["grounded"],
        "retrieval_count": result["retrieval_count"],
        "language": result["language"],
    }
