import logging
from typing import Any, Dict, List, Optional, Sequence

from langchain_groq import ChatGroq

from ai_chat.config import get_rag_config
from ai_chat.services.prompt_service import (
    build_query_rewrite_messages,
    build_rag_messages,
    detect_user_language,
    no_results_message,
)
from ai_chat.services.retrieval_service import extract_unique_sources, retrieve_relevant_chunks
from ai_chat.services.user_context_service import get_authenticated_user_context, is_personal_query

logger = logging.getLogger(__name__)


class RagPipelineError(Exception):
    """Controlled exception carrying a safe, user-facing error message and HTTP status."""

    def __init__(self, user_message: str, status_code: int = 503, code: str = "rag_error") -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.status_code = status_code
        self.code = code


FALLBACK_GROQ_MODELS = (
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
)


def _discover_groq_chat_models(api_key: str) -> List[str]:
    """Query Groq /models to discover active chat models enabled for the API key."""
    try:
        import httpx

        resp = httpx.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        data = resp.json().get("data") or []
        ignored_tokens = ("whisper", "orpheus", "prompt-guard", "safeguard", "tts", "guard")
        discovered: List[str] = []
        for item in data:
            mid = str((item or {}).get("id") or "").strip()
            if not mid or not (item or {}).get("active", True):
                continue
            low = mid.lower()
            if any(tok in low for tok in ignored_tokens):
                continue
            discovered.append(mid)
        return discovered
    except Exception:
        return []


def _create_llm(model_override: Optional[str] = None) -> ChatGroq:
    cfg = get_rag_config()
    api_key = (cfg.groq_api_key or "").strip().strip('"').strip("'")
    model_name = (model_override or cfg.groq_model or "").strip().strip('"').strip("'")
    if not api_key:
        raise RagPipelineError(
            "AI News Assistant is temporarily unconfigured (missing Groq API key). Please try again later.",
            status_code=503,
            code="llm_unconfigured",
        )
    if api_key.startswith("xai-"):
        raise RagPipelineError(
            "GROQ_API_KEY looks like an xAI Grok key (xai-...). Please set a Groq Cloud API key (gsk_...) from console.groq.com.",
            status_code=503,
            code="llm_wrong_provider_key",
        )
    return ChatGroq(
        api_key=api_key,
        model=model_name or "openai/gpt-oss-120b",
        temperature=cfg.groq_temperature,
        timeout=cfg.groq_timeout,
        max_retries=2,
    )


def _rewrite_follow_up_query(
    question: str,
    history: Sequence[Dict[str, str]],
    llm: Optional[ChatGroq] = None,
) -> str:
    """Resolve follow-up context into a standalone retrieval query when prior turns exist."""
    if not history:
        return question
    words = (question or "").strip().split()
    # Short or pronoun-heavy follow-ups benefit most from contextual rewriting.
    needs_rewrite = len(words) <= 10 or any(
        tok in question.lower()
        for tok in ("it", "that", "those", "them", "this", "more", "details", "what about", "there", "he", "she", "they")
    )
    if not needs_rewrite:
        return question

    try:
        client = llm or _create_llm()
        resp = client.invoke(build_query_rewrite_messages(question, history))
        rewritten = (getattr(resp, "content", None) or "").strip()
        if rewritten and len(rewritten) <= 300:
            return rewritten
    except Exception as exc:
        logger.debug("Query rewrite fallback triggered: %s", exc)
        last_user = next((h.get("message", "") for h in reversed(history) if h.get("role") == "user"), "")
        if last_user:
            return f"{last_user[:160]} {question}"
    return question


def answer_question(
    question: str,
    history: Optional[Sequence[Dict[str, str]]] = None,
    filters: Optional[Dict[str, Any]] = None,
    preferred_language: str = "auto",
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute end-to-end LangChain + Groq RAG pipeline:
    1. Detect target response language
    2. Contextualize follow-up query if prior conversation history exists
    3. Retrieve published article chunks from pgvector + FTS above relevance threshold
    4. Short-circuit cleanly if no relevant articles were found
    5. Generate grounded response with Groq LLM and return citation sources
    """
    clean_question = (question or "").strip()
    if not clean_question:
        raise RagPipelineError("Please enter a valid news question.", status_code=400, code="empty_question")

    cfg = get_rag_config()
    if len(clean_question) > cfg.max_input_chars:
        raise RagPipelineError(
            f"Question exceeds maximum allowed length of {cfg.max_input_chars} characters.",
            status_code=400,
            code="question_too_long",
        )

    bounded_history = list(history or [])[-cfg.max_history_messages :] if cfg.max_history_messages > 0 else []
    target_lang = detect_user_language(
        clean_question,
        preferred_language=preferred_language,
        default_language=cfg.default_response_language,
    )

    llm = _create_llm()
    personal_mode = is_personal_query(clean_question)
    user_ctx = get_authenticated_user_context(user_id) if (personal_mode and user_id) else None
    user_profile = (user_ctx or {}).get("profile")
    user_recent_articles = (user_ctx or {}).get("recent_articles") or []

    search_query = _rewrite_follow_up_query(clean_question, bounded_history, llm=llm)

    try:
        chunks = retrieve_relevant_chunks(search_query, top_k=cfg.top_k, filters=filters)
        if not chunks and search_query != clean_question:
            chunks = retrieve_relevant_chunks(clean_question, top_k=cfg.top_k, filters=filters)
    except Exception as exc:
        logger.exception("Retrieval failure during RAG query: %s", exc)
        if not user_profile:
            raise RagPipelineError(
                "Unable to search the news database right now. Please try again shortly.",
                status_code=503,
                code="retrieval_error",
            ) from exc
        chunks = []

    if personal_mode and user_recent_articles:
        existing_ids = {str(ch.get("article_id")) for ch in chunks}
        for art in user_recent_articles:
            if str(art.get("article_id")) not in existing_ids:
                chunks.append(art)
        chunks = chunks[: max(cfg.top_k, 5)]

    if not chunks and not user_profile:
        return {
            "answer": no_results_message(target_lang),
            "sources": [],
            "grounded": False,
            "retrieval_count": 0,
            "language": target_lang,
            "search_query": search_query,
            "model": cfg.groq_model,
        }

    messages = build_rag_messages(
        question=clean_question,
        retrieved_chunks=chunks,
        history=bounded_history,
        target_language=target_lang,
        max_context_chars=cfg.max_context_chars,
        user_profile=user_profile,
    )

    used_model = cfg.groq_model
    try:
        response = llm.invoke(messages)
        answer_text = (getattr(response, "content", None) or "").strip()
    except Exception as exc:
        err_text = str(exc).lower()
        print(f"[AI_CHAT GROQ ERROR] {type(exc).__name__}: {exc}", flush=True)
        logger.warning("Groq API invocation failed (%s): %s", type(exc).__name__, exc)

        # Fallback through enabled Groq models if the configured model is unavailable or decommissioned
        if (
            "model_not_found" in err_text
            or "decommissioned" in err_text
            or "does not exist" in err_text
            or ("model" in err_text and "404" in err_text)
        ):
            api_key_clean = (cfg.groq_api_key or "").strip().strip('"').strip("'")
            candidates: List[str] = [m for m in FALLBACK_GROQ_MODELS if m != used_model]
            for disc in _discover_groq_chat_models(api_key_clean):
                if disc != used_model and disc not in candidates:
                    candidates.append(disc)

            for cand_model in candidates[:5]:
                try:
                    fallback_llm = _create_llm(model_override=cand_model)
                    response = fallback_llm.invoke(messages)
                    answer_text = (getattr(response, "content", None) or "").strip()
                    used_model = cand_model
                    break
                except Exception as fb_exc:
                    exc = fb_exc
                    err_text = str(fb_exc).lower()
                    print(f"[AI_CHAT GROQ FALLBACK ERROR ({cand_model})] {type(fb_exc).__name__}: {fb_exc}", flush=True)
            else:
                answer_text = ""

            if answer_text:
                sources = extract_unique_sources(chunks)
                return {
                    "answer": answer_text,
                    "sources": sources,
                    "grounded": True,
                    "retrieval_count": len(chunks),
                    "language": target_lang,
                    "search_query": search_query,
                    "model": used_model,
                }

        if "invalid_api_key" in err_text or "invalid api key" in err_text or "401" in err_text:
            raise RagPipelineError(
                "Groq rejected the configured GROQ_API_KEY (401). Please check GROQ_API_KEY in Render Environment Variables.",
                status_code=503,
                code="llm_auth_error",
            ) from exc
        if "403" in err_text or "permission" in err_text or "blocked" in err_text:
            raise RagPipelineError(
                "Groq API access was denied (403). Please verify your Groq account permissions or API key restrictions.",
                status_code=503,
                code="llm_permission_denied",
            ) from exc
        if "rate" in err_text or "429" in err_text:
            raise RagPipelineError(
                "The AI assistant is handling high traffic right now. Please wait a moment and try again.",
                status_code=429,
                code="llm_rate_limited",
            ) from exc
        if "timeout" in err_text or "timed out" in err_text:
            raise RagPipelineError(
                "The AI assistant timed out while generating an answer. Please retry your question.",
                status_code=504,
                code="llm_timeout",
            ) from exc
        raise RagPipelineError(
            "The AI assistant is temporarily unavailable. Please try again shortly.",
            status_code=503,
            code="llm_unavailable",
        ) from exc

    if not answer_text:
        answer_text = no_results_message(target_lang)

    sources = extract_unique_sources(chunks)
    return {
        "answer": answer_text,
        "sources": sources,
        "grounded": True,
        "retrieval_count": len(chunks),
        "language": target_lang,
        "search_query": search_query,
        "model": cfg.groq_model,
    }
