import logging
import uuid
from typing import Any, Dict

from django.core.paginator import Paginator
from django.db import DatabaseError
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from rest_framework.response import Response
from rest_framework.views import APIView

from ai_chat.ingestion.indexer import get_index_summary
from ai_chat.models import ChatSession
from ai_chat.permissions import authenticate_rag_user, check_user_rate_limit
from ai_chat.serializers import (
    ChatRequestSerializer,
    CreateSessionSerializer,
    SearchRequestSerializer,
)
from ai_chat.services.chat_service import process_chat_turn
from ai_chat.services.rag_service import RagPipelineError
from ai_chat.services.retrieval_service import extract_unique_sources, retrieve_relevant_chunks

logger = logging.getLogger(__name__)


def _serialize_session(session: ChatSession) -> Dict[str, Any]:
    return {
        "id": str(session.id),
        "title": session.title,
        "language": session.language,
        "is_active": session.is_active,
        "created_at": session.created_at.isoformat(),
        "updated_at": session.updated_at.isoformat(),
    }


def _clean_sources(raw_sources: Any) -> list:
    if not isinstance(raw_sources, list):
        return []
    safe = []
    for src in raw_sources:
        if not isinstance(src, dict):
            continue
        safe.append(
            {
                "article_id": str(src.get("article_id") or ""),
                "title": str(src.get("title") or "Untitled Article"),
                "url": str(src.get("url") or ""),
                "published_at": str(src.get("published_at") or ""),
                "category": str(src.get("category") or ""),
                "language": str(src.get("language") or "en"),
                "district": str(src.get("district") or ""),
                "author": str(src.get("author") or ""),
                "image_url": str(src.get("image_url") or ""),
            }
        )
    return safe


def _error_response(message: str, status_code: int, code: str = "error") -> Response:
    return Response({"success": False, "error": message, "code": code}, status=status_code)


@method_decorator(csrf_exempt, name="dispatch")
class AiChatView(APIView):
    """POST `/api/ai/chat/` — Send a message and receive a grounded RAG answer + article sources."""

    def post(self, request):
        ok, user_id, _payload, err_resp = authenticate_rag_user(request)
        if not ok:
            return err_resp

        allowed, retry_after = check_user_rate_limit(user_id)
        if not allowed:
            return _error_response(
                f"Too many requests. Please wait {retry_after} seconds and try again.",
                status_code=429,
                code="rate_limit_exceeded",
            )

        serializer = ChatRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return _error_response(
                "Please enter a valid news question.",
                status_code=400,
                code="validation_error",
            )

        validated = serializer.validated_data
        session_id = str(validated["session_id"]) if validated.get("session_id") else None
        message = validated["message"].strip()
        language = validated.get("language", "auto")
        filters = validated.get("filters") or None

        if not message:
            return _error_response("Please enter a valid news question.", status_code=400, code="empty_question")

        try:
            result = process_chat_turn(
                user_id=user_id,
                message=message,
                session_id=session_id,
                filters=filters,
                preferred_language=language,
            )
            return Response(result, status=200)
        except RagPipelineError as exc:
            return _error_response(exc.user_message, status_code=exc.status_code, code=exc.code)
        except DatabaseError as exc:
            logger.exception("Database error in AiChatView: %s", exc)
            return _error_response(
                "The news database is temporarily unavailable. Please try again shortly.",
                status_code=503,
                code="database_unavailable",
            )
        except Exception as exc:
            logger.exception("Unexpected error in AiChatView: %s", exc)
            return _error_response(
                "Unable to process your question right now. Please try again.",
                status_code=500,
                code="internal_error",
            )


@method_decorator(csrf_exempt, name="dispatch")
class AiSessionListCreateView(APIView):
    """GET/POST `/api/ai/sessions/` — List or create authenticated user's chat sessions."""

    def get(self, request):
        ok, user_id, _payload, err_resp = authenticate_rag_user(request)
        if not ok:
            return err_resp

        try:
            page_num = max(1, int(request.GET.get("page", "1")))
            page_size = min(50, max(1, int(request.GET.get("page_size", "20"))))
        except ValueError:
            page_num, page_size = 1, 20

        try:
            qs = ChatSession.objects.filter(user_id=user_id, is_active=True).order_by("-updated_at")
            paginator = Paginator(qs, page_size)
            page_obj = paginator.get_page(page_num)
            return Response(
                {
                    "success": True,
                    "count": paginator.count,
                    "page": page_obj.number,
                    "total_pages": paginator.num_pages,
                    "results": [_serialize_session(s) for s in page_obj.object_list],
                },
                status=200,
            )
        except DatabaseError as exc:
            logger.exception("Database error listing sessions: %s", exc)
            return _error_response("Database temporarily unavailable.", status_code=503, code="database_unavailable")

    def post(self, request):
        ok, user_id, _payload, err_resp = authenticate_rag_user(request)
        if not ok:
            return err_resp

        serializer = CreateSessionSerializer(data=request.data or {})
        if not serializer.is_valid():
            return _error_response("Invalid session parameters.", status_code=400, code="validation_error")

        data = serializer.validated_data
        title = (data.get("title") or "").strip()[:200] or "New Chat"
        language = data.get("language", "auto")

        try:
            session = ChatSession.objects.create(user_id=user_id, title=title, language=language)
            return Response({"success": True, "session": _serialize_session(session)}, status=201)
        except DatabaseError as exc:
            logger.exception("Database error creating session: %s", exc)
            return _error_response("Database temporarily unavailable.", status_code=503, code="database_unavailable")


@method_decorator(csrf_exempt, name="dispatch")
class AiSessionDetailView(APIView):
    """DELETE `/api/ai/sessions/<session_id>/` — Soft-delete/archive a session owned by the user."""

    def delete(self, request, session_id):
        ok, user_id, _payload, err_resp = authenticate_rag_user(request)
        if not ok:
            return err_resp

        try:
            sid = uuid.UUID(str(session_id))
        except ValueError:
            return _error_response("Invalid session ID.", status_code=400, code="invalid_session")

        try:
            session = ChatSession.objects.filter(id=sid, is_active=True).first()
            if not session:
                return _error_response("Chat session not found.", status_code=404, code="session_not_found")
            if str(session.user_id) != str(user_id):
                return _error_response("You do not have access to this chat session.", status_code=403, code="forbidden")

            session.is_active = False
            session.save(update_fields=["is_active", "updated_at"])
            return Response({"success": True, "session_id": str(session.id)}, status=200)
        except DatabaseError as exc:
            logger.exception("Database error deleting session: %s", exc)
            return _error_response("Database temporarily unavailable.", status_code=503, code="database_unavailable")


@method_decorator(csrf_exempt, name="dispatch")
class AiSessionMessagesView(APIView):
    """GET `/api/ai/sessions/<session_id>/messages/` — Retrieve persistent conversation history."""

    def get(self, request, session_id):
        ok, user_id, _payload, err_resp = authenticate_rag_user(request)
        if not ok:
            return err_resp

        try:
            sid = uuid.UUID(str(session_id))
        except ValueError:
            return _error_response("Invalid session ID.", status_code=400, code="invalid_session")

        try:
            session = ChatSession.objects.filter(id=sid, is_active=True).first()
            if not session:
                return _error_response("Chat session not found.", status_code=404, code="session_not_found")
            if str(session.user_id) != str(user_id):
                return _error_response("You do not have access to this chat session.", status_code=403, code="forbidden")

            page_num = max(1, int(request.GET.get("page", "1")))
            page_size = min(100, max(1, int(request.GET.get("page_size", "50"))))
            qs = session.messages.order_by("created_at")
            paginator = Paginator(qs, page_size)
            page_obj = paginator.get_page(page_num)

            messages = [
                {
                    "id": str(m.id),
                    "role": m.role,
                    "message": m.message,
                    "sources": _clean_sources((m.metadata or {}).get("sources")),
                    "grounded": bool((m.metadata or {}).get("grounded", True)),
                    "created_at": m.created_at.isoformat(),
                }
                for m in page_obj.object_list
            ]
            return Response(
                {
                    "success": True,
                    "session": _serialize_session(session),
                    "count": paginator.count,
                    "page": page_obj.number,
                    "total_pages": paginator.num_pages,
                    "messages": messages,
                },
                status=200,
            )
        except DatabaseError as exc:
            logger.exception("Database error loading messages: %s", exc)
            return _error_response("Database temporarily unavailable.", status_code=503, code="database_unavailable")


@method_decorator(csrf_exempt, name="dispatch")
class AiSearchView(APIView):
    """POST `/api/ai/search/` — Retrieve relevant published news articles using hybrid vector search."""

    def post(self, request):
        ok, user_id, _payload, err_resp = authenticate_rag_user(request)
        if not ok:
            return err_resp

        allowed, retry_after = check_user_rate_limit(user_id)
        if not allowed:
            return _error_response(
                f"Too many requests. Please wait {retry_after} seconds and try again.",
                status_code=429,
                code="rate_limit_exceeded",
            )

        serializer = SearchRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return _error_response("Please enter a valid search query.", status_code=400, code="validation_error")

        data = serializer.validated_data
        try:
            chunks = retrieve_relevant_chunks(
                query=data["query"],
                top_k=data.get("top_k", 5),
                filters=data.get("filters") or None,
            )
            articles = extract_unique_sources(chunks)
            return Response({"success": True, "count": len(articles), "articles": articles}, status=200)
        except DatabaseError as exc:
            logger.exception("Database error in AiSearchView: %s", exc)
            return _error_response("Database temporarily unavailable.", status_code=503, code="database_unavailable")
        except Exception as exc:
            logger.exception("Search error in AiSearchView: %s", exc)
            return _error_response("Unable to search articles right now.", status_code=500, code="retrieval_error")


@method_decorator(csrf_exempt, name="dispatch")
class AiIndexStatusView(APIView):
    """GET `/api/ai/index-status/` — Admin observability endpoint for article indexing state."""

    def get(self, request):
        ok, _user_id, _payload, err_resp = authenticate_rag_user(request, require_admin=True)
        if not ok:
            return err_resp

        try:
            summary = get_index_summary()
            return Response({"success": True, **summary}, status=200)
        except Exception as exc:
            logger.exception("Error fetching index summary: %s", exc)
            return _error_response("Unable to read indexing status.", status_code=500, code="internal_error")
