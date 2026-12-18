"""Staff directory and staff attendance URLs mounted at /staff/."""

from django.urls import path

from . import views

app_name = "staff"

urlpatterns = [
    path("", views.StaffListView.as_view(), name="list"),
    path("add/", views.StaffCreateView.as_view(), name="create"),
    path("<int:pk>/", views.StaffDetailView.as_view(), name="detail"),
    path("<int:pk>/edit/", views.StaffUpdateView.as_view(), name="edit"),
    path("attendance/", views.StaffDailyAttendanceView.as_view(), name="attendance"),
    path(
        "attendance/mark-all-present/",
        views.StaffMarkAllPresentView.as_view(),
        name="attendance_mark_all",
    ),
    path(
        "attendance/report/",
        views.StaffAttendanceReportView.as_view(),
        name="attendance_report",
    ),
    path(
        "attendance/report/export/",
        views.StaffAttendanceReportExportView.as_view(),
        name="attendance_report_export",
    ),
]
