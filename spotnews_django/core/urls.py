from django.urls import path
from .views import (
    clipping_share_view, reporter_follow_view, reporter_stats_view, clipping_comments_view,

    health_check, health_msg91, admin_stats, admin_auth_users,
    send_notification_view, device_tokens_stats_view, story_share_view,
    send_approval_sms_view, process_notification_events_view, morning_greeting_run_view
)
from .admin_extras import admin_generations, admin_user_role, admin_user_plan, admin_user_ban, admin_user_delete, admin_logos, admin_id_payments, admin_verify_upi_payment, admin_unlock_id_card

from .daily_newspaper_views import (
    get_eligible_clippings,
    preview_daily_newspaper,
    generate_daily_newspaper,
    list_daily_editions,
    serve_edition_pdf
)

from .clipping_views import create_clipping, list_clippings, upload_image, get_clipping_status
from .live_tv_views import (
    live_tv_studio_status,
    live_tv_whip_offer,
    live_tv_studio_end,
    live_tv_cohost_landing,
    public_live_start,
    public_live_stop,
    live_tv_interactions_state,
    live_tv_post_comment,
    live_tv_send_like,
)
from .whatsapp_views import whatsapp_webhook_view
from .whatsapp_phase2_views import (
    whatsapp_internal_daily_pdf,
    whatsapp_internal_daily_scheduler_run,
    whatsapp_internal_process_image,
    whatsapp_internal_process_text,
    whatsapp_internal_submit_done,
)
from .reporter_payment_views import (
    get_payment_config,
    create_payment_order,
    verify_payment,
    check_payment_status,
    razorpay_webhook,
    submit_upi_utr
)

urlpatterns = [
    # Social Actions: Share, Follow, Stats, Comments
    path('v1/clippings/<str:clip_id>/share', clipping_share_view, name='clipping_share'),
    path('v1/clippings/<str:clip_id>/share/', clipping_share_view),
    path('v1/reporter/follow', reporter_follow_view, name='reporter_follow'),
    path('v1/reporter/follow/', reporter_follow_view),
    path('v1/reporter/<str:reporter_id>/stats', reporter_stats_view, name='reporter_stats'),
    path('v1/reporter/<str:reporter_id>/stats/', reporter_stats_view),
    path('v1/clippings/<str:clip_id>/comments', clipping_comments_view, name='clipping_comments'),
    path('v1/clippings/<str:clip_id>/comments/', clipping_comments_view),

    # Rich Link Preview & Deep Link Share endpoint (Way2News style)
    path('n/<str:clip_id>', story_share_view, name='story_share'),
    path('n/<str:clip_id>/', story_share_view),
    path('story/<str:clip_id>', story_share_view, name='story_share_alt'),
    path('story/<str:clip_id>/', story_share_view),

    path('health', health_check, name='health_check'),
    path('health/msg91', health_msg91, name='health_msg91'),
    path('v1/admin/stats', admin_stats, name='admin_stats'),
    path('v1/admin/auth-users', admin_auth_users, name='admin_auth_users'),
    path('v1/admin/logos', admin_logos, name='admin_logos'),
    path('v1/admin/logos/', admin_logos),
    path('v1/admin/logos/active', admin_logos, name='admin_logos_active'),
    path('v1/admin/logos/active/', admin_logos),
    path('v1/admin/generations', admin_generations, name='admin_generations'),
    path('v1/admin/id-payments', admin_id_payments, name='admin_id_payments'),
    path('v1/admin/id-payments/', admin_id_payments),
    path('v1/admin/id-payments/verify-upi', admin_verify_upi_payment, name='admin_verify_upi_payment'),
    path('v1/admin/id-payments/verify-upi/', admin_verify_upi_payment),
    path('v1/admin/users/<str:user_id>/unlock-id-card', admin_unlock_id_card, name='admin_unlock_id_card'),
    path('v1/admin/users/<str:user_id>/unlock-id-card/', admin_unlock_id_card),
    path('v1/admin/users/<str:user_id>/lock-id-card', admin_unlock_id_card, name='admin_lock_id_card'),
    path('v1/admin/users/<str:user_id>/lock-id-card/', admin_unlock_id_card),
    path('v1/admin/users/<str:user_id>/id-card', admin_unlock_id_card, name='admin_user_id_card'),
    path('v1/admin/users/<str:user_id>/id-card/', admin_unlock_id_card),
    path('v1/admin/users/<str:user_id>/role', admin_user_role, name='admin_user_role'),
    path('v1/admin/users/<uuid:user_id>/role', admin_user_role),
    path('v1/admin/users/<uuid:user_id>/plan', admin_user_plan, name='admin_user_plan'),
    path('v1/admin/users/<uuid:user_id>/ban', admin_user_ban, name='admin_user_ban'),
    path('v1/admin/users/<uuid:user_id>', admin_user_delete, name='admin_user_delete'),
    
    # Reporter Approval & Payment Endpoints
    path('v1/reporter/payment/config', get_payment_config, name='get_payment_config'),
    path('v1/reporter/payment/config/', get_payment_config),
    path('v1/reporter/payment/create-order', create_payment_order, name='create_payment_order'),
    path('v1/reporter/payment/create-order/', create_payment_order),
    path('v1/reporter/payment/verify', verify_payment, name='verify_payment'),
    path('v1/reporter/payment/verify/', verify_payment),
    path('v1/reporter/payment/status', check_payment_status, name='check_payment_status'),
    path('v1/reporter/payment/status/', check_payment_status),
    path('v1/reporter/payment/webhook', razorpay_webhook, name='razorpay_webhook'),
    path('v1/reporter/payment/webhook/', razorpay_webhook),
    path('v1/reporter/payment/submit-utr', submit_upi_utr, name='submit_upi_utr'),
    path('v1/reporter/payment/submit-utr/', submit_upi_utr),
    path('v1/reporter/send-approval-sms', send_approval_sms_view, name='send_approval_sms'),
    path('v1/reporter/send-approval-sms/', send_approval_sms_view),

    # Daily Newspaper PDF Generator Endpoints
    path('v1/admin/daily-newspaper/clippings', get_eligible_clippings, name='daily_newspaper_clippings'),
    path('v1/admin/daily-newspaper/clippings/', get_eligible_clippings),
    path('v1/admin/daily-newspaper/preview', preview_daily_newspaper, name='daily_newspaper_preview'),
    path('v1/admin/daily-newspaper/preview/', preview_daily_newspaper),
    path('v1/admin/daily-newspaper/generate', generate_daily_newspaper, name='daily_newspaper_generate'),
    path('v1/admin/daily-newspaper/generate/', generate_daily_newspaper),
    path('v1/admin/daily-newspaper/editions', list_daily_editions, name='daily_newspaper_editions'),
    path('v1/admin/daily-newspaper/editions/', list_daily_editions),

    # Dedicated media server endpoint for the generated PDF
    path('editions/<str:filename>', serve_edition_pdf, name='serve_edition_pdf'),
    
    # Fast-API style Individual Clipping Generation Endpoints
    path('v1/generate', create_clipping, name='create_clipping'),
    path('v1/generate/', list_clippings, name='list_clippings'),
    path('v1/generate/<str:clipping_id>', get_clipping_status, name='get_clipping_status'),
    path('v1/generate/<str:clipping_id>/', get_clipping_status),
    path('v1/uploads/image', upload_image, name='upload_image'),

    # Push Notification Endpoints (FCM HTTP v1)
    path('v1/notifications/send', send_notification_view, name='send_notification'),
    path('v1/notifications/send/', send_notification_view),
    path('v1/notifications/process-events', process_notification_events_view, name='process_notification_events'),
    path('v1/notifications/process-events/', process_notification_events_view),
    path('v1/notifications/tokens', device_tokens_stats_view, name='device_tokens_stats'),
    path('v1/notifications/tokens/', device_tokens_stats_view),
    path('v1/notifications/morning-greeting/run', morning_greeting_run_view, name='morning_greeting_run'),
    path('v1/notifications/morning-greeting/run/', morning_greeting_run_view),

    # Live TV WebRTC WHIP -> Adaptive HLS Studio (Super Admin Only)
    path('v1/live-tv/studio/status', live_tv_studio_status, name='live_tv_studio_status'),
    path('v1/live-tv/studio/status/', live_tv_studio_status),
    path('v1/live-tv/studio/whip-offer', live_tv_whip_offer, name='live_tv_whip_offer'),
    path('v1/live-tv/studio/whip-offer/', live_tv_whip_offer),
    path('v1/live-tv/studio/end', live_tv_studio_end, name='live_tv_studio_end'),
    path('v1/live-tv/studio/end/', live_tv_studio_end),
    path('v1/live-tv/public-live/start', public_live_start, name='public_live_start'),
    path('v1/live-tv/public-live/start/', public_live_start),
    path('v1/live-tv/public-live/stop', public_live_stop, name='public_live_stop'),
    path('v1/live-tv/public-live/stop/', public_live_stop),
    path('v1/live-tv/interactions', live_tv_interactions_state, name='live_tv_interactions_state'),
    path('v1/live-tv/interactions/', live_tv_interactions_state),
    path('v1/live-tv/interactions/comment', live_tv_post_comment, name='live_tv_post_comment'),
    path('v1/live-tv/interactions/comment/', live_tv_post_comment),
    path('v1/live-tv/interactions/like', live_tv_send_like, name='live_tv_send_like'),
    path('v1/live-tv/interactions/like/', live_tv_send_like),
    path('live/cohost', live_tv_cohost_landing, name='live_tv_cohost_landing'),
    path('live/cohost/', live_tv_cohost_landing),

    # Meta WhatsApp Cloud API Webhook -> n8n Bridge
    path('whatsapp/webhook/', whatsapp_webhook_view, name='whatsapp_webhook'),
    path('whatsapp/webhook', whatsapp_webhook_view),

    # Internal WhatsApp Phase 2 endpoints called by n8n (X-N8N-Webhook-Secret auth)
    path('whatsapp/internal/process-text/', whatsapp_internal_process_text, name='whatsapp_internal_process_text'),
    path('whatsapp/internal/process-text', whatsapp_internal_process_text),
    path('whatsapp/internal/process-image/', whatsapp_internal_process_image, name='whatsapp_internal_process_image'),
    path('whatsapp/internal/process-image', whatsapp_internal_process_image),
    path('whatsapp/internal/submit-done/', whatsapp_internal_submit_done, name='whatsapp_internal_submit_done'),
    path('whatsapp/internal/submit-done', whatsapp_internal_submit_done),
    path('whatsapp/internal/daily-pdf/', whatsapp_internal_daily_pdf, name='whatsapp_internal_daily_pdf'),
    path('whatsapp/internal/daily-pdf', whatsapp_internal_daily_pdf),
    path('whatsapp/internal/daily-scheduler/run/', whatsapp_internal_daily_scheduler_run, name='whatsapp_internal_daily_scheduler_run'),
    path('whatsapp/internal/daily-scheduler/run', whatsapp_internal_daily_scheduler_run),
]

