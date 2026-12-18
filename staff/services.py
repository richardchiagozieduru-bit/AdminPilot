"""Staff directory, user-profile sync, daily staff attendance, and report services."""

from collections import defaultdict

from django.db import transaction
from django.utils import timezone

from academic.models import Session, Term
from accounts.models import User
from core.services import write_audit_log
from timetable.models import Subject

from .models import StaffAttendanceRecord, StaffProfile, StaffSubject

_ROLE_DEFAULTS = {
    User.Role.OWNER: ("School Owner", StaffProfile.StaffType.NON_TEACHING),
    User.Role.ADMINISTRATOR: ("Administrator", StaffProfile.StaffType.NON_TEACHING),
    User.Role.BURSAR: ("Bursar", StaffProfile.StaffType.NON_TEACHING),
    User.Role.STAFF: ("Teacher", StaffProfile.StaffType.TEACHING),
}


@transaction.atomic
def sync_user_staff_profiles(institution_id):
    """Ensure every User account in the institution has a linked StaffProfile."""
    existing_user_ids = set(
        StaffProfile.objects.filter(
            institution_id=institution_id, user_id__isnull=False
        ).values_list("user_id", flat=True)
    )
    users = User.objects.filter(institution_id=institution_id).exclude(
        pk__in=existing_user_ids
    )
    created = 0
    for user in users:
        job_title, staff_type = _ROLE_DEFAULTS.get(
            user.role, ("Staff", StaffProfile.StaffType.TEACHING)
        )
        StaffProfile.objects.create(
            institution_id=institution_id,
            user=user,
            full_name=user.full_name,
            email=user.email,
            phone=user.phone or "",
            job_title=job_title,
            staff_type=staff_type,
            employment_type=StaffProfile.EmploymentType.FULL_TIME,
            is_active=user.is_active,
        )
        created += 1
    return created


@transaction.atomic
def save_staff_profile(
    *, institution_id, profile=None, data, subject_ids=None, actor=None, ip_address=None
):
    """Create or update a StaffProfile and sync its StaffSubject rows."""
    working_days = sorted({int(d) for d in (data.get("working_days") or [0, 1, 2, 3, 4])})
    is_new = profile is None
    if is_new:
        profile = StaffProfile.objects.create(
            institution_id=institution_id,
            full_name=data["full_name"].strip(),
            email=(data.get("email") or "").strip(),
            phone=(data.get("phone") or "").strip(),
            job_title=(data.get("job_title") or "").strip(),
            staff_type=data["staff_type"],
            employment_type=data["employment_type"],
            working_days=working_days,
            is_active=bool(data.get("is_active", True)),
            notes=(data.get("notes") or "").strip(),
        )
        action = "staff.created"
        summary = f"Added staff profile: {profile.full_name}"
    else:
        profile.full_name = data["full_name"].strip()
        profile.email = (data.get("email") or "").strip()
        profile.phone = (data.get("phone") or "").strip()
        profile.job_title = (data.get("job_title") or "").strip()
        profile.staff_type = data["staff_type"]
        profile.employment_type = data["employment_type"]
        profile.working_days = working_days
        profile.is_active = bool(data.get("is_active", True))
        profile.notes = (data.get("notes") or "").strip()
        profile.save(
            update_fields=[
                "full_name",
                "email",
                "phone",
                "job_title",
                "staff_type",
                "employment_type",
                "working_days",
                "is_active",
                "notes",
                "updated_at",
            ]
        )
        action = "staff.updated"
        summary = f"Updated staff profile: {profile.full_name}"

    if subject_ids is not None:
        valid_ids = list(
            Subject.objects.filter(
                institution_id=institution_id, pk__in=subject_ids
            ).values_list("pk", flat=True)
        )
        StaffSubject.objects.filter(
            institution_id=institution_id, staff=profile
        ).exclude(subject_id__in=valid_ids).delete()
        existing_ids = set(
            StaffSubject.objects.filter(
                institution_id=institution_id, staff=profile
            ).values_list("subject_id", flat=True)
        )
        to_create = [
            StaffSubject(
                institution_id=institution_id,
                staff=profile,
                subject_id=sid,
            )
            for sid in valid_ids
            if sid not in existing_ids
        ]
        if to_create:
            StaffSubject.objects.bulk_create(to_create)

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action=action,
        summary=summary,
        target_type="StaffProfile",
        target_id=str(profile.pk),
        ip_address=ip_address,
    )
    return profile


def _current_session_and_term(institution_id):
    session = Session.objects.filter(
        institution_id=institution_id, is_current=True
    ).first()
    term = Term.objects.filter(
        institution_id=institution_id, is_current=True
    ).first()
    if term and not session:
        session = term.session
    return session, term


@transaction.atomic
def save_daily_staff_attendance(
    *, institution_id, target_date, rows, marked_by=None, ip_address=None
):
    """Upsert daily attendance records for submitted staff rows."""
    session, term = _current_session_and_term(institution_id)
    valid_statuses = set(StaffAttendanceRecord.Status.values)
    staff_ids = [r["staff_id"] for r in rows]
    valid_staff = {
        s.pk: s
        for s in StaffProfile.objects.filter(
            institution_id=institution_id, pk__in=staff_ids
        )
    }

    now = timezone.now()
    saved_count = 0
    for row in rows:
        staff = valid_staff.get(row["staff_id"])
        status = row.get("status")
        if staff is None or status not in valid_statuses:
            continue
        remark = (row.get("remark") or "").strip()[:255]
        StaffAttendanceRecord.objects.update_or_create(
            institution_id=institution_id,
            staff=staff,
            date=target_date,
            defaults={
                "session": session,
                "term": term,
                "status": status,
                "remark": remark,
                "marked_by": marked_by,
                "marked_at": now,
            },
        )
        saved_count += 1

    write_audit_log(
        institution_id=institution_id,
        actor=marked_by,
        action="staff_attendance.saved",
        summary=f"Saved staff attendance for {target_date.isoformat()} ({saved_count} staff)",
        target_type="StaffAttendanceRecord",
        target_id=target_date.isoformat(),
        detail={"date": target_date.isoformat(), "count": saved_count},
        ip_address=ip_address,
    )
    return saved_count


@transaction.atomic
def mark_all_scheduled_staff_present(
    *, institution_id, target_date, marked_by=None, ip_address=None
):
    """Mark all scheduled active staff Present and unscheduled staff Off Day."""
    session, term = _current_session_and_term(institution_id)
    weekday = target_date.weekday()
    active_staff = list(
        StaffProfile.objects.filter(institution_id=institution_id, is_active=True)
    )
    now = timezone.now()
    present_count = 0
    off_day_count = 0

    for staff in active_staff:
        if staff.works_on_weekday(weekday):
            status = StaffAttendanceRecord.Status.PRESENT
            present_count += 1
        else:
            status = StaffAttendanceRecord.Status.OFF_DAY
            off_day_count += 1

        StaffAttendanceRecord.objects.update_or_create(
            institution_id=institution_id,
            staff=staff,
            date=target_date,
            defaults={
                "session": session,
                "term": term,
                "status": status,
                "remark": "",
                "marked_by": marked_by,
                "marked_at": now,
            },
        )

    write_audit_log(
        institution_id=institution_id,
        actor=marked_by,
        action="staff_attendance.mark_all_present",
        summary=(
            f"Marked all scheduled staff present for {target_date.isoformat()} "
            f"({present_count} present, {off_day_count} off day)"
        ),
        target_type="StaffAttendanceRecord",
        target_id=target_date.isoformat(),
        detail={
            "date": target_date.isoformat(),
            "present": present_count,
            "off_day": off_day_count,
        },
        ip_address=ip_address,
    )
    return present_count, off_day_count


def build_staff_attendance_report(
    *, institution_id, start_date, end_date, staff_type=""
):
    """Aggregate staff attendance across [start_date, end_date], excluding Off Day from rate."""
    staff_qs = StaffProfile.objects.filter(
        institution_id=institution_id, is_active=True
    ).order_by("full_name")
    if staff_type in StaffProfile.StaffType.values:
        staff_qs = staff_qs.filter(staff_type=staff_type)
    staff_list = list(staff_qs)
    staff_ids = [s.pk for s in staff_list]

    counts = defaultdict(
        lambda: {
            "present": 0,
            "late": 0,
            "absent": 0,
            "on_leave": 0,
            "off_day": 0,
        }
    )
    records = StaffAttendanceRecord.objects.filter(
        institution_id=institution_id,
        staff_id__in=staff_ids,
        date__gte=start_date,
        date__lte=end_date,
    ).values_list("staff_id", "status")
    for sid, st in records:
        if st in counts[sid]:
            counts[sid][st] += 1

    totals = {
        "present": 0,
        "late": 0,
        "absent": 0,
        "on_leave": 0,
        "off_day": 0,
        "scheduled_days": 0,
    }
    rows = []
    for staff in staff_list:
        c = counts[staff.pk]
        scheduled = c["present"] + c["late"] + c["absent"] + c["on_leave"]
        rate = round((c["present"] + c["late"]) / scheduled * 100, 1) if scheduled else None
        rows.append(
            {
                "staff": staff,
                "present": c["present"],
                "late": c["late"],
                "absent": c["absent"],
                "on_leave": c["on_leave"],
                "off_day": c["off_day"],
                "scheduled_days": scheduled,
                "rate": rate,
            }
        )
        for key in ("present", "late", "absent", "on_leave", "off_day"):
            totals[key] += c[key]
        totals["scheduled_days"] += scheduled

    totals["rate"] = (
        round((totals["present"] + totals["late"]) / totals["scheduled_days"] * 100, 1)
        if totals["scheduled_days"]
        else None
    )
    return totals, rows
