from django.urls import path

from . import views, views_account

urlpatterns = [
    path("auth/login/", views.LoginView.as_view(), name="mobile-login"),
    path("auth/mfa/verify/", views.MfaVerifyView.as_view(), name="mobile-mfa-verify"),
    path("auth/refresh/", views.RefreshView.as_view(), name="mobile-refresh"),
    path("auth/logout/", views.LogoutView.as_view(), name="mobile-logout"),
    path("me/", views.MeView.as_view(), name="mobile-me"),
    path("sessions/", views.SessionListView.as_view(), name="mobile-sessions"),
    path("sessions/revoke-all/", views.SessionRevokeAllView.as_view(), name="mobile-sessions-revoke-all"),
    path("sessions/<uuid:pk>/", views.SessionDetailView.as_view(), name="mobile-session-detail"),
    path("auth/password-reset/", views_account.MobileResetRequestView.as_view(), name="mobile-password-reset"),
    path("auth/password-reset/confirm/", views_account.MobileResetConfirmView.as_view(), name="mobile-password-reset-confirm"),
    path("account/delete/", views_account.DeleteAccountView.as_view(), name="mobile-account-delete"),
    path("plan/", views_account.PlanStatusView.as_view(), name="mobile-plan"),
    path("access/", views.AccessListView.as_view(), name="mobile-access-list"),
    path("access/<uuid:pk>/sessions/", views_account.PersonSessionListView.as_view(), name="mobile-person-sessions"),
    path("access/<uuid:pk>/sessions/revoke-all/", views_account.PersonSessionRevokeAllView.as_view(), name="mobile-person-sessions-revoke-all"),
    path("access/<uuid:pk>/sessions/<uuid:session_id>/", views_account.PersonSessionDetailView.as_view(), name="mobile-person-session-detail"),
    path("access/<uuid:pk>/", views.AccessDetailView.as_view(), name="mobile-access-detail"),
]
