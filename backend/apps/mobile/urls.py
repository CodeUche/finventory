from django.urls import path

from . import views

urlpatterns = [
    path("auth/login/", views.LoginView.as_view(), name="mobile-login"),
    path("auth/mfa/verify/", views.MfaVerifyView.as_view(), name="mobile-mfa-verify"),
    path("auth/refresh/", views.RefreshView.as_view(), name="mobile-refresh"),
    path("auth/logout/", views.LogoutView.as_view(), name="mobile-logout"),
    path("me/", views.MeView.as_view(), name="mobile-me"),
    path("sessions/", views.SessionListView.as_view(), name="mobile-sessions"),
    path("sessions/revoke-all/", views.SessionRevokeAllView.as_view(), name="mobile-sessions-revoke-all"),
    path("sessions/<uuid:pk>/", views.SessionDetailView.as_view(), name="mobile-session-detail"),
    path("access/", views.AccessListView.as_view(), name="mobile-access-list"),
    path("access/<uuid:pk>/", views.AccessDetailView.as_view(), name="mobile-access-detail"),
]
