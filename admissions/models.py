"""
Admissions Lite models: prospective student applications from initial inquiry
through review, decision, and one-click conversion into an active Student.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone

from academic.models import Class, Session
from core.models import TenantScopedModel
from students.models import Gender, Student


class ApplicationStatus(models.TextChoices):
    NEW = "new", "New"
    UNDER_REVIEW = "under_review", "Under Review"
    ACCEPTED = "accepted", "Accepted"
    WAITLISTED = "waitlisted", "Waitlisted"
    REJECTED = "rejected", "Rejected"
    WITHDRAWN = "withdrawn", "Withdrawn"
    ENROLLED = "enrolled", "Enrolled"


class AdmissionApplication(TenantScopedModel):
    """One prospective student application."""

    application_number = models.CharField(max_length=40)

    # Applicant details
    first_name = models.CharField(max_length=100)
    middle_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100)
    gender = models.CharField(max_length=10, choices=Gender.choices)
    date_of_birth = models.DateField()
    previous_school = models.CharField(max_length=150, blank=True)
    previous_class = models.CharField(max_length=64, blank=True)

    # Guardian details
    father_name = models.CharField(max_length=100, blank=True)
    mother_name = models.CharField(max_length=100, blank=True)
    guardian_name = models.CharField(max_length=100)
    guardian_phone = models.CharField(max_length=20)
    guardian_email = models.EmailField(blank=True)
    address = models.TextField(blank=True)

    # Target placement
    target_class = models.ForeignKey(
        Class, on_delete=models.PROTECT, related_name="admission_applications"
    )
    session = models.ForeignKey(
        Session, on_delete=models.PROTECT, related_name="admission_applications"
    )
    application_date = models.DateField(default=timezone.localdate)

    # Review & decision
    status = models.CharField(
        max_length=20,
        choices=ApplicationStatus.choices,
        default=ApplicationStatus.NEW,
        db_index=True,
    )
    assessment_score = models.CharField(max_length=64, blank=True)
    interview_date = models.DateField(null=True, blank=True)
    documents_checklist = models.CharField(
        max_length=255,
        blank=True,
        help_text="e.g. Birth certificate, Last report card, Passport photo",
    )
    notes = models.TextField(blank=True)
    decision_notes = models.TextField(blank=True)
    decision_date = models.DateField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_applications",
    )

    # Conversion link
    converted_student = models.OneToOneField(
        Student,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="admission_application",
    )
    converted_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_applications",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "admission_applications"
        ordering = ("-application_date", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "application_number"),
                name="uniq_application_number",
            )
        ]

    def __str__(self):
        return f"{self.application_number} — {self.full_name} ({self.get_status_display()})"

    @property
    def full_name(self):
        return " ".join(
            part for part in (self.first_name, self.middle_name, self.last_name) if part
        )

    @property
    def is_converted(self):
        return self.converted_student_id is not None

    @property
    def can_convert(self):
        return (
            self.status == ApplicationStatus.ACCEPTED
            and self.converted_student_id is None
        )
