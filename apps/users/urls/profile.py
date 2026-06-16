# apps/users/urls/profile.py
# FILE: apps/users/urls/profile.py

from django.urls import path
from apps.users.views.profile import (
    MeView,
    ProfileUpdateView,
    ChangePasswordView,
    TwoFAEnableView,
    TwoFADisableView,
    TwoFAStatusView,
    DeleteAccountView,
    NotificationPreferencesView,
    OnboardingView,
    SessionListView,
    SessionDetailView,
    SessionRevokeOthersView,
    SessionRevokeAllView,
    TeamView,
    TeamMemberDetailView,
)

urlpatterns = [
    # Current user info
    path("me/",                    MeView.as_view(),                      name="profile-me"),

    # Profile editing
    path("me/update/",             ProfileUpdateView.as_view(),           name="profile-update"),

    # Password
    path("me/change-password/",    ChangePasswordView.as_view(),          name="profile-change-password"),

    # 2FA
    path("me/2fa/",                TwoFAStatusView.as_view(),             name="profile-2fa-status"),
    path("me/2fa/enable/",         TwoFAEnableView.as_view(),             name="profile-2fa-enable"),
    path("me/2fa/disable/",        TwoFADisableView.as_view(),            name="profile-2fa-disable"),

    # Account deletion
    path("me/delete/",             DeleteAccountView.as_view(),           name="profile-delete"),

    # Notification preferences (PATCH; frontend NotificationsSection)
    path("me/notifications/",      NotificationPreferencesView.as_view(), name="profile-notifications"),

    # First-time onboarding flow (POST submits answers, GET fetches them)
    path("me/onboarding/",         OnboardingView.as_view(),              name="profile-onboarding"),

    # Active sessions (Profile ▸ Security). revoke-others is declared before
    # the <pk> route so it isn't shadowed by the integer capture.
    path("me/sessions/",                  SessionListView.as_view(),          name="profile-sessions"),
    path("me/sessions/revoke-others/",    SessionRevokeOthersView.as_view(),  name="profile-sessions-revoke-others"),
    path("me/sessions/revoke-all/",       SessionRevokeAllView.as_view(),     name="profile-sessions-revoke-all"),
    path("me/sessions/<int:pk>/",         SessionDetailView.as_view(),        name="profile-session-detail"),

    # Team (multi-user accounts)
    path("team/",            TeamView.as_view(),             name="team"),
    path("team/<int:pk>/",   TeamMemberDetailView.as_view(), name="team-member-detail"),
]