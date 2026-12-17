from django.urls import path

from ai_chat.views import (
    AiChatView,
    AiIndexStatusView,
    AiSearchView,
    AiSessionDetailView,
    AiSessionListCreateView,
    AiSessionMessagesView,
)

urlpatterns = [
    path("chat/", AiChatView.as_view(), name="ai-chat"),
    path("sessions/", AiSessionListCreateView.as_view(), name="ai-sessions"),
    path("sessions/<uuid:session_id>/", AiSessionDetailView.as_view(), name="ai-session-detail"),
    path("sessions/<uuid:session_id>/messages/", AiSessionMessagesView.as_view(), name="ai-session-messages"),
    path("search/", AiSearchView.as_view(), name="ai-search"),
    path("index-status/", AiIndexStatusView.as_view(), name="ai-index-status"),
]
