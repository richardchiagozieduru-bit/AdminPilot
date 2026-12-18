"""
Staff records and daily staff attendance models.

Every table inherits TenantScopedModel and is protected by PostgreSQL
Row-Level Security (see staff/migrations/0002_staff_rls.py).
"""

from django.conf import settings
from django.db import models

from core.models import TenantScopedModel

WEEKDAY_SHORT_LABELS = {
    0: "Mon",
    1: "Tue",
    2: "Wed",
    3: "Thu",
    4: "Fri",
    5: "Sat",
}


def default_working_days():
    return [0, 1, 2, 3, 4]


class StaffProfile(TenantScopedModel):
    """Directory profile for any school staff member (with or without login access)."""

    class StaffType(models.TextChoices):
        TEACHING = "teaching", "Teaching"
        NON_TEACHING = "non_teaching", "Non-Teaching"

    class EmploymentType(models.TextChoices):
        FULL_TIME = "full_time", "Full-Time"
        PART_TIME = "part_time", "Part-Time"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="staff_profile",
    )
    full_name = models.CharField(max_length=255)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=32, blank=True)
    job_title = models.CharField(max_length=100, blank=True)
    staff_type = models.CharField(
        max_length=20,
        choices=StaffType.choices,
        default=StaffType.TEACHING,
    )
    employment_type = models.CharField(
        max_length=20,
        choices=EmploymentType.choices,
        default=EmploymentType.FULL_TIME,
    )
    working_days = models.JSONField(default=default_working_days)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "staff_profiles"
        ordering = ("full_name",)

    def works_on_weekday(self, weekday):
        days = self.working_days if isinstance(self.working_days, list) else default_working_days()
        return int(weekday) in {int(d) for d in days}

    @property
    def working_days_display(self):
        days = sorted(
            {
                int(d)
                for d in (
                    self.working_days
                    if isinstance(self.working_days, list)
                    else default_working_days()
                )
                if int(d) in WEEKDAY_SHORT_LABELS
            }
        )
        if not days:
            return "None"
        if days == [0, 1, 2, 3, 4]:
            return "Mon–Fri"
        if days == [0, 1, 2, 3, 4, 5]:
            return "Mon–Sat"
        return ", ".join(WEEKDAY_SHORT_LABELS[d] for d in days)

    def __str__(self):
        return self.full_name


class StaffSubject(TenantScopedModel):
    """Explicit tenant-scoped join between StaffProfile and timetable.Subject."""

    staff = models.ForeignKey(
        StaffProfile,
        on_delete=models.CASCADE,
        related_name="staff_subjects",
    )
    subject = models.ForeignKey(
        "timetable.Subject",
        on_delete=models.CASCADE,
        related_name="staff_assignments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "staff_subjects"
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "staff", "subject"),
                name="uniq_staff_subject",
            )
        ]

    def __str__(self):
        return f"{self.staff} — {self.subject}"


class StaffAttendanceRecord(TenantScopedModel):
    """One staff member's attendance status on one calendar date."""

    class Status(models.TextChoices):
        PRESENT = "present", "Present"
        LATE = "late", "Late"
        ABSENT = "absent", "Absent"
        ON_LEAVE = "on_leave", "On Leave"
        OFF_DAY = "off_day", "Off Day"

    staff = models.ForeignKey(
        StaffProfile,
        on_delete=models.PROTECT,
        related_name="attendance_records",
    )
    session = models.ForeignKey(
        "academic.Session",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="staff_attendance_records",
    )
    term = models.ForeignKey(
        "academic.Term",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="staff_attendance_records",
    )
    date = models.DateField(db_index=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PRESENT,
    )
    remark = models.CharField(max_length=255, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="staff_attendance_marked",
    )
    marked_at = models.DateTimeField(auto_now=True)

    class Meta(TenantScopedModel.Meta):
        db_table = "staff_attendance_records"
        ordering = ("-date", "staff__full_name")
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "staff", "date"),
                name="uniq_staff_attendance_per_day",
            )
        ]

    def __str__(self):
        return f"{self.staff} · {self.date}: {self.get_status_display()}"
