"""Timetable URLs mounted at /timetable/."""

from django.urls import path

from . import views

app_name = "timetable"

urlpatterns = [
    path("", views.MasterTimetableView.as_view(), name="master"),
    path("class/<int:class_id>/", views.ClassTimetableView.as_view(), name="class_timetable"),
    path(
        "class/<int:class_id>/slot/",
        views.TimetableSlotUpdateView.as_view(),
        name="slot_update",
    ),
    path("periods/", views.PeriodScheduleView.as_view(), name="periods"),
    path("export/", views.TimetableExportView.as_view(), name="export"),
    path(
        "import/template/",
        views.TimetableTemplateDownloadView.as_view(),
        name="import_template",
    ),
    path("import/", views.TimetableImportUploadView.as_view(), name="import_upload"),
    path(
        "import/<int:batch_id>/preview/",
        views.TimetableImportPreviewView.as_view(),
        name="import_preview",
    ),
    path(
        "import/<int:batch_id>/commit/",
        views.TimetableImportCommitView.as_view(),
        name="import_commit",
    ),
    path(
        "import/<int:batch_id>/cancel/",
        views.TimetableImportCancelView.as_view(),
        name="import_cancel",
    ),
]
