"""
Timetable models: school-configurable subjects, bell schedules, class timetable
slots, and staged Excel import batches.

Every table inherits TenantScopedModel and is protected by PostgreSQL
Row-Level Security (see timetable/migrations/0002_timetable_rls.py).
"""

from django.conf import settings
from django.db import models

from core.models import TenantScopedModel


class Subject(TenantScopedModel):
    """School-wide subject catalog (reusable by Results & Report Cards later)."""

    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "subjects"
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "name"),
                name="uniq_subject_name_per_inst",
            )
        ]

    def __str__(self):
        return self.name


class PeriodSlot(TenantScopedModel):
    """One configurable period/break column in a school's bell schedule for a term."""

    session = models.ForeignKey(
        "academic.Session",
        on_delete=models.PROTECT,
        related_name="period_slots",
    )
    term = models.ForeignKey(
        "academic.Term",
        on_delete=models.PROTECT,
        related_name="period_slots",
    )
    order = models.PositiveSmallIntegerField()
    label = models.CharField(max_length=60)
    start_time = models.CharField(max_length=20, blank=True)
    end_time = models.CharField(max_length=20, blank=True)
    is_break = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "period_slots"
        ordering = ("order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "session", "term", "order"),
                name="uniq_period_slot_order",
            )
        ]

    @property
    def time_range(self):
        if self.start_time and self.end_time:
            return f"{self.start_time}-{self.end_time}"
        return self.start_time or self.end_time or ""

    def __str__(self):
        return f"{self.label} ({self.time_range})" if self.time_range else self.label


class TimetableEntry(TenantScopedModel):
    """One cell on a class's weekly timetable grid."""

    class DayOfWeek(models.IntegerChoices):
        MONDAY = 0, "Monday"
        TUESDAY = 1, "Tuesday"
        WEDNESDAY = 2, "Wednesday"
        THURSDAY = 3, "Thursday"
        FRIDAY = 4, "Friday"
        SATURDAY = 5, "Saturday"

    class EntryType(models.TextChoices):
        LESSON = "lesson", "Lesson"
        ACTIVITY = "activity", "Activity / Event"
        FREE = "free", "Free Period"

    session = models.ForeignKey(
        "academic.Session",
        on_delete=models.PROTECT,
        related_name="timetable_entries",
    )
    term = models.ForeignKey(
        "academic.Term",
        on_delete=models.PROTECT,
        related_name="timetable_entries",
    )
    klass = models.ForeignKey(
        "academic.Class",
        on_delete=models.PROTECT,
        related_name="timetable_entries",
    )
    day_of_week = models.PositiveSmallIntegerField(choices=DayOfWeek.choices)
    period_slot = models.ForeignKey(
        PeriodSlot,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    entry_type = models.CharField(
        max_length=16,
        choices=EntryType.choices,
        default=EntryType.LESSON,
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="timetable_entries",
    )
    custom_label = models.CharField(max_length=120, blank=True)
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="timetable_entries",
    )
    teacher_name = models.CharField(max_length=120, blank=True)
    room_name = models.CharField(max_length=80, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "timetable_entries"
        ordering = ("day_of_week", "period_slot__order", "klass__order", "klass__name")
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "session", "term", "klass", "day_of_week", "period_slot"),
                name="uniq_timetable_slot_per_class",
            )
        ]

    @property
    def display_title(self):
        if self.entry_type == self.EntryType.FREE:
            return "Free"
        if self.subject_id:
            return self.subject.name
        return self.custom_label or "Free"

    @property
    def display_teacher(self):
        if self.teacher_id:
            return self.teacher.full_name
        return self.teacher_name

    def __str__(self):
        return f"{self.klass} · {self.get_day_of_week_display()} · {self.period_slot.label}: {self.display_title}"


class TimetableImportBatch(TenantScopedModel):
    """Staged Excel timetable upload awaiting review and commit."""

    class Status(models.TextChoices):
        STAGED = "staged", "Staged"
        COMMITTED = "committed", "Committed"
        CANCELLED = "cancelled", "Cancelled"

    class ReplaceMode(models.TextChoices):
        MATCHED_CLASSES = "matched_classes", "Replace matched classes only"
        FULL_TERM = "full_term", "Replace entire term timetable"

    session = models.ForeignKey(
        "academic.Session",
        on_delete=models.PROTECT,
        related_name="timetable_import_batches",
    )
    term = models.ForeignKey(
        "academic.Term",
        on_delete=models.PROTECT,
        related_name="timetable_import_batches",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="timetable_import_batches",
    )
    original_filename = models.CharField(max_length=255)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.STAGED,
    )
    replace_mode = models.CharField(
        max_length=24,
        choices=ReplaceMode.choices,
        default=ReplaceMode.MATCHED_CLASSES,
    )
    parsed_payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    committed_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "timetable_import_batches"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.original_filename} ({self.get_status_display()})"
