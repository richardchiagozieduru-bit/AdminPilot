"""
Super Admin URLs, mounted at /platform/.

Its own namespace and its own URLconf (docs/03_Views_and_Endpoints.md, CR-004):
no institution-scoped URL can resolve through this file, and no platform URL
can resolve through accounts/urls.py.
"""

from django.urls import path

from . import views

app_name = "platform_admin"

urlpatterns = [
    path("login/", views.PlatformLoginView.as_view(), name="login"),
    path("logout/", views.PlatformLogoutView.as_view(), name="logout"),
    path(
        "password-reset/",
        views.PlatformPasswordResetView.as_view(),
        name="password_reset",
    ),
    path(
        "password-reset/verify/",
        views.PlatformPasswordResetVerifyView.as_view(),
        name="password_reset_verify",
    ),
    path(
        "password-reset/verify/resend/",
        views.PlatformPasswordResetResendView.as_view(),
        name="password_reset_resend",
    ),
    path(
        "password-reset/sent/",
        views.PlatformPasswordResetDoneView.as_view(),
        name="password_reset_done",
    ),
    path(
        "password-reset/confirm/<uidb64>/<token>/",
        views.PlatformPasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "password-reset/complete/",
        views.PlatformPasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),
    path(
        "institutions/",
        views.PendingInstitutionsListView.as_view(),
        name="institution_list",
    ),
    path(
        "institutions/<int:pk>/approve/",
        views.ApproveInstitutionView.as_view(),
        name="approve_institution",
    ),
    path(
        "institutions/<int:pk>/reject/",
        views.RejectInstitutionView.as_view(),
        name="reject_institution",
    ),
    path(
        "institutions/<int:pk>/reopen/",
        views.ReopenInstitutionView.as_view(),
        name="reopen_institution",
    ),
    path(
        "institutions/<int:pk>/suspend/",
        views.SuspendInstitutionView.as_view(),
        name="suspend_institution",
    ),
    path(
        "institutions/<int:pk>/unsuspend/",
        views.UnsuspendInstitutionView.as_view(),
        name="unsuspend_institution",
    ),
    path(
        "feedback/",
        views.FeedbackListView.as_view(),
        name="feedback_list",
    ),
    path(
        "feedback/<int:pk>/update/",
        views.FeedbackUpdateView.as_view(),
        name="feedback_update",
    ),
]
