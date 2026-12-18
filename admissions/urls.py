from django.urls import path

from . import views

app_name = "admissions"

urlpatterns = [
    path("", views.AdmissionsDashboardView.as_view(), name="dashboard"),
    path("add/", views.ApplicationCreateView.as_view(), name="create"),
    path("<int:pk>/", views.ApplicationDetailView.as_view(), name="detail"),
    path("<int:pk>/edit/", views.ApplicationUpdateView.as_view(), name="edit"),
    path("<int:pk>/status/", views.ApplicationStatusUpdateView.as_view(), name="update_status"),
    path("<int:pk>/convert/", views.ApplicationConvertView.as_view(), name="convert"),
]
