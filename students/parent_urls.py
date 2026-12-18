"""Parents Directory URLs mounted at /parents/."""

from django.urls import path

from . import parent_views as views

app_name = "parents"

urlpatterns = [
    path("", views.ParentListView.as_view(), name="list"),
    path("add/", views.ParentCreateView.as_view(), name="create"),
    path("export/", views.ParentExportCSVView.as_view(), name="export_csv"),
    path("<int:pk>/", views.ParentDetailView.as_view(), name="detail"),
    path("<int:pk>/edit/", views.ParentUpdateView.as_view(), name="edit"),
    path(
        "<int:pk>/link-student/",
        views.ParentLinkStudentView.as_view(),
        name="link_student",
    ),
    path(
        "<int:pk>/unlink-student/<int:student_id>/",
        views.ParentUnlinkStudentView.as_view(),
        name="unlink_student",
    ),
    path("<int:pk>/merge/", views.ParentMergeView.as_view(), name="merge"),
]
