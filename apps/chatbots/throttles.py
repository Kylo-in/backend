# apps/chatbots/throttles.py
#
# DRF throttles applied to the dashboard "Test your bot" preview chat endpoint
# (ChatbotChatView). The dashboard preview path is intentionally NOT metered
# (it would otherwise burn the owner's conversation budget every time they
# test their own bot) — but that makes the endpoint a free LLM faucet if a
# bad actor scripts it. These throttles cap that faucet at a level that
# leaves legitimate testing comfortable while blocking abuse.
#
# Two scopes applied together:
#   • preview_chat_hour — short-window burst cap (default 50/hour). A typical
#     "test your bot" session is 5-20 messages; 50/hour is generous headroom
#     for someone iterating on system instructions.
#   • preview_chat_day  — defense-in-depth daily cap (default 200/day). Stops
#     an attacker who paces themselves just below the hourly limit.
#
# Both are keyed on request.user.pk (UserRateThrottle's default), so a bad
# actor can't rotate IPs to escape — the cap follows the authenticated user.
# Counters live in the shared Redis cache, so limits hold across gunicorn
# workers.

from rest_framework.throttling import UserRateThrottle


class PreviewChatHourlyThrottle(UserRateThrottle):
    """Per-user-per-hour burst cap on the dashboard preview chat endpoint."""
    scope = "preview_chat_hour"


class PreviewChatDailyThrottle(UserRateThrottle):
    """Per-user-per-day defense-in-depth cap on the dashboard preview chat
    endpoint — catches pacing attackers who stay under the hourly limit."""
    scope = "preview_chat_day"
