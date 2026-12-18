"""
Staff directory and staff attendance views.

Strictly restricted to Owner & Administrator via MODULE_ACCESS["staff"].
Bursar and Staff/Teachers receive 403 on every route here.
"""

import calendar
import csv
from datetime import date, timedelta

from django.contrib import messages
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.generic import DetailView, FormView, ListView, TemplateView, View

from academic.models import Class, Term
from attendance.services import get_institution_today
from core.mixins import RoleRequiredMixin
from timetable.models import TimetableEntry

from .forms import StaffProfileForm
from .models import StaffAttendanceRecord, StaffProfile, StaffSubject
from .services import (
    build_staff_attendance_report,
    mark_all_scheduled_staff_present,
    save_daily_staff_attendance,
    save_staff_profile,
    sync_user_staff_profiles,
)


def _parse_iso_date(raw, fallback):
    if not raw:
        return fallback
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return fallback


def _resolve_report_range(request, institution_id, today):
    period = (request.GET.get("period") or "monthly").strip().lower()
    terms = list(
        Term.objects.filter(institution_id=institution_id)
        .select_related("session")
        .order_by("-is_current", "-start_date")
    )
    selected_term = None

    if period == "daily":
        d = _parse_iso_date(request.GET.get("date"), today)
        start_date, end_date = d, d
        label = d.strftime("%a, %d %b %Y")
    elif period == "weekly":
        anchor = _parse_iso_date(request.GET.get("date"), today)
        monday = anchor - timedelta(days=anchor.weekday())
        saturday = monday + timedelta(days=5)
        start_date, end_date = monday, saturday
        label = f"{monday.strftime('%d %b')} – {saturday.strftime('%d %b %Y')}"
    elif period == "term":
        raw_term = (request.GET.get("term") or "").strip()
        if raw_term.isdigit():
            selected_term = next((t for t in terms if t.pk == int(raw_term)), None)
        if not selected_term:
            selected_term = next((t for t in terms if t.is_current), None) or (
                terms[0] if terms else None
            )
        if selected_term:
            start_date, end_date = selected_term.start_date, selected_term.end_date
            label = f"{selected_term.session.name} · {selected_term.name}"
        else:
            start_date = today.replace(day=1)
            end_date = today
            label = "Current Period"
    elif period == "custom":
        start_date = _parse_iso_date(request.GET.get("start"), today.replace(day=1))
        end_date = _parse_iso_date(request.GET.get("end"), today)
        if end_date < start_date:
            start_date, end_date = end_date, start_date
        label = f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
    else:
        period = "monthly"
        raw_month = (request.GET.get("month") or "").strip()
        year, month = today.year, today.month
        if raw_month and "-" in raw_month:
            parts = raw_month.split("-", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                y, m = int(parts[0]), int(parts[1])
                if 1900 <= y <= 2100 and 1 <= m <= 12:
                    year, month = y, m
        last_day = calendar.monthrange(year, month)[1]
        start_date = date(year, month, 1)
        end_date = date(year, month, last_day)
        label = start_date.strftime("%B %Y")

    return {
        "period": period,
        "start_date": start_date,
        "end_date": end_date,
        "label": label,
        "terms": terms,
        "selected_term": selected_term,
        "month_value": start_date.strftime("%Y-%m"),
    }


class StaffAttendanceAliasView(RoleRequiredMixin, View):
    """Redirect `/attendance/staff/` → `/staff/attendance/` with strict staff RBAC."""

    module = "staff"

    def get(self, request, *args, **kwargs):
        return redirect("staff:attendance")


class StaffListView(RoleRequiredMixin, ListView):
    """`GET /staff/` — Central Staff Directory (Owner & Administrator only)."""

    model = StaffProfile
    template_name = "staff/staff_list.html"
    context_object_name = "staff_list"
    module = "staff"
    paginate_by = 50

    def get_queryset(self):
        institution_id = self.request.institution_id
        sync_user_staff_profiles(institution_id)
        qs = (
            StaffProfile.objects.filter(institution_id=institution_id)
            .select_related("user")
            .prefetch_related("staff_subjects__subject")
            .order_by("-is_active", "full_name")
        )
        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(full_name__icontains=q)
                | Q(job_title__icontains=q)
                | Q(email__icontains=q)
                | Q(phone__icontains=q)
            )
        staff_type = (self.request.GET.get("staff_type") or "").strip()
        if staff_type in StaffProfile.StaffType.values:
            qs = qs.filter(staff_type=staff_type)
        emp_type = (self.request.GET.get("employment_type") or "").strip()
        if emp_type in StaffProfile.EmploymentType.values:
            qs = qs.filter(employment_type=emp_type)
        status = (self.request.GET.get("status") or "active").strip()
        if status == "active":
            qs = qs.filter(is_active=True)
        elif status == "inactive":
            qs = qs.filter(is_active=False)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        classes_by_teacher = {}
        for c in Class.objects.filter(
            institution_id=institution_id, form_teacher_id__isnull=False
        ).order_by("order", "name"):
            classes_by_teacher.setdefault(c.form_teacher_id, []).append(c.name)

        enriched = []
        for s in context["staff_list"]:
            enriched.append(
                {
                    "profile": s,
                    "subjects": [ss.subject.name for ss in s.staff_subjects.all()],
                    "classes": classes_by_teacher.get(s.user_id, []) if s.user_id else [],
                }
            )
        context["enriched_staff"] = enriched
        context["q"] = (self.request.GET.get("q") or "").strip()
        context["active_staff_type"] = (self.request.GET.get("staff_type") or "").strip()
        context["active_employment_type"] = (self.request.GET.get("employment_type") or "").strip()
        context["active_status"] = (self.request.GET.get("status") or "active").strip()
        context["staff_type_choices"] = StaffProfile.StaffType.choices
        context["employment_type_choices"] = StaffProfile.EmploymentType.choices
        context["active_count"] = StaffProfile.objects.filter(
            institution_id=institution_id, is_active=True
        ).count()
        context["teaching_count"] = StaffProfile.objects.filter(
            institution_id=institution_id,
            is_active=True,
            staff_type=StaffProfile.StaffType.TEACHING,
        ).count()
        context["part_time_count"] = StaffProfile.objects.filter(
            institution_id=institution_id,
            is_active=True,
            employment_type=StaffProfile.EmploymentType.PART_TIME,
        ).count()
        return context


class StaffCreateView(RoleRequiredMixin, FormView):
    """`GET/POST /staff/add/` — Add directory-only staff (part-time or non-teaching)."""

    template_name = "staff/staff_form.html"
    form_class = StaffProfileForm
    module = "staff"
    module_action = "manage"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_edit"] = False
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        subject_ids = [s.pk for s in data.get("subjects") or []]
        profile = save_staff_profile(
            institution_id=self.request.institution_id,
            data=data,
            subject_ids=subject_ids,
            actor=self.request.user,
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        messages.success(self.request, f"Staff profile created for {profile.full_name}.")
        return redirect("staff:detail", pk=profile.pk)


class StaffUpdateView(RoleRequiredMixin, FormView):
    """`GET/POST /staff/<pk>/edit/` — Edit a staff profile."""

    template_name = "staff/staff_form.html"
    form_class = StaffProfileForm
    module = "staff"
    module_action = "manage"

    def dispatch(self, request, *args, **kwargs):
        blocked = self.check_access(request)
        if blocked is not None:
            return blocked
        self.profile = get_object_or_404(
            StaffProfile.objects.filter(institution_id=request.institution_id),
            pk=kwargs["pk"],
        )
        return FormView.dispatch(self, request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        return kwargs

    def get_initial(self):
        current_subject_ids = list(
            StaffSubject.objects.filter(
                institution_id=self.request.institution_id, staff=self.profile
            ).values_list("subject_id", flat=True)
        )
        return {
            "full_name": self.profile.full_name,
            "job_title": self.profile.job_title,
            "staff_type": self.profile.staff_type,
            "employment_type": self.profile.employment_type,
            "email": self.profile.email,
            "phone": self.profile.phone,
            "working_days": [str(d) for d in (self.profile.working_days or [0, 1, 2, 3, 4])],
            "subjects": current_subject_ids,
            "is_active": self.profile.is_active,
            "notes": self.profile.notes,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_edit"] = True
        context["profile"] = self.profile
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        subject_ids = [s.pk for s in data.get("subjects") or []]
        save_staff_profile(
            institution_id=self.request.institution_id,
            profile=self.profile,
            data=data,
            subject_ids=subject_ids,
            actor=self.request.user,
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        messages.success(self.request, f"Updated staff profile for {self.profile.full_name}.")
        return redirect("staff:detail", pk=self.profile.pk)


class StaffDetailView(RoleRequiredMixin, DetailView):
    """`GET /staff/<pk>/` — Rich staff profile with classes, subjects, and attendance."""

    model = StaffProfile
    template_name = "staff/staff_detail.html"
    context_object_name = "profile"
    module = "staff"

    def get_queryset(self):
        return StaffProfile.objects.filter(
            institution_id=self.request.institution_id
        ).select_related("user")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        profile = self.object

        subjects = list(
            StaffSubject.objects.filter(institution_id=institution_id, staff=profile)
            .select_related("subject")
            .order_by("subject__name")
        )
        managed_classes = (
            list(
                Class.objects.filter(
                    institution_id=institution_id, form_teacher_id=profile.user_id
                ).order_by("order", "name")
            )
            if profile.user_id
            else []
        )
        timetable_subjects = (
            sorted(
                set(
                    TimetableEntry.objects.filter(
                        institution_id=institution_id,
                        teacher_id=profile.user_id,
                        subject__isnull=False,
                    ).values_list("subject__name", flat=True)
                )
            )
            if profile.user_id
            else []
        )

        recent_records = list(
            StaffAttendanceRecord.objects.filter(
                institution_id=institution_id, staff=profile
            )
            .select_related("marked_by")
            .order_by("-date")[:20]
        )
        today = get_institution_today(institution_id)
        term = Term.objects.filter(institution_id=institution_id, is_current=True).first()
        start_d = term.start_date if term else today.replace(day=1)
        end_d = term.end_date if term else today
        _totals, rows = build_staff_attendance_report(
            institution_id=institution_id, start_date=start_d, end_date=end_d
        )
        my_summary = next((r for r in rows if r["staff"].pk == profile.pk), None)

        context.update(
            {
                "subjects": [ss.subject for ss in subjects],
                "managed_classes": managed_classes,
                "timetable_subjects": timetable_subjects,
                "recent_records": recent_records,
                "my_summary": my_summary,
                "summary_label": term.name if term else today.strftime("%B %Y"),
            }
        )
        return context


class StaffDailyAttendanceView(RoleRequiredMixin, TemplateView):
    """`GET/POST /staff/attendance/` — Daily staff roll call (Owner & Admin only)."""

    template_name = "staff/staff_attendance.html"
    module = "staff"
    module_action = "manage"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        sync_user_staff_profiles(institution_id)

        today = get_institution_today(institution_id)
        selected_date = _parse_iso_date(self.request.GET.get("date"), today)
        staff_type = (self.request.GET.get("staff_type") or "").strip()

        staff_qs = StaffProfile.objects.filter(
            institution_id=institution_id, is_active=True
        ).order_by("full_name")
        if staff_type in StaffProfile.StaffType.values:
            staff_qs = staff_qs.filter(staff_type=staff_type)
        staff_list = list(staff_qs)

        existing = {
            r.staff_id: r
            for r in StaffAttendanceRecord.objects.filter(
                institution_id=institution_id, date=selected_date
            ).select_related("marked_by")
        }

        weekday = selected_date.weekday()
        rows = []
        summary = {"scheduled": 0, "present": 0, "late": 0, "absent": 0, "on_leave": 0, "off_day": 0}
        for s in staff_list:
            rec = existing.get(s.pk)
            is_scheduled = s.works_on_weekday(weekday)
            if rec:
                status = rec.status
                remark = rec.remark
                marked_at = rec.marked_at
                marked_by = rec.marked_by
            else:
                status = (
                    StaffAttendanceRecord.Status.PRESENT
                    if is_scheduled
                    else StaffAttendanceRecord.Status.OFF_DAY
                )
                remark = ""
                marked_at = None
                marked_by = None

            if rec:
                summary[status] = summary.get(status, 0) + 1
                if status != StaffAttendanceRecord.Status.OFF_DAY:
                    summary["scheduled"] += 1

            rows.append(
                {
                    "staff": s,
                    "record": rec,
                    "is_scheduled": is_scheduled,
                    "status": status,
                    "remark": remark,
                    "marked_at": marked_at,
                    "marked_by": marked_by,
                }
            )

        summary["rate"] = (
            round((summary["present"] + summary["late"]) / summary["scheduled"] * 100, 1)
            if summary["scheduled"]
            else None
        )

        context.update(
            {
                "today": today,
                "selected_date": selected_date,
                "staff_type": staff_type,
                "staff_type_choices": StaffProfile.StaffType.choices,
                "status_choices": StaffAttendanceRecord.Status.choices,
                "rows": rows,
                "has_saved_records": bool(existing),
                "summary": summary,
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        institution_id = request.institution_id
        today = get_institution_today(institution_id)
        target_date = _parse_iso_date(request.POST.get("date"), today)
        staff_type = (request.POST.get("staff_type") or "").strip()

        rows = []
        for raw_id in request.POST.getlist("staff_ids"):
            if not raw_id.isdigit():
                continue
            sid = int(raw_id)
            rows.append(
                {
                    "staff_id": sid,
                    "status": request.POST.get(f"status_{sid}", ""),
                    "remark": request.POST.get(f"remark_{sid}", ""),
                }
            )

        count = save_daily_staff_attendance(
            institution_id=institution_id,
            target_date=target_date,
            rows=rows,
            marked_by=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(
            request,
            f"Saved staff attendance for {target_date.strftime('%d %b %Y')} ({count} staff).",
        )
        url = f"{reverse('staff:attendance')}?date={target_date.isoformat()}"
        if staff_type in StaffProfile.StaffType.values:
            url += f"&staff_type={staff_type}"
        return redirect(url)


class StaffMarkAllPresentView(RoleRequiredMixin, View):
    """`POST /staff/attendance/mark-all-present/` — Mark scheduled staff Present, others Off Day."""

    module = "staff"
    module_action = "manage"

    def post(self, request, *args, **kwargs):
        institution_id = request.institution_id
        today = get_institution_today(institution_id)
        target_date = _parse_iso_date(request.POST.get("date"), today)
        present_count, off_day_count = mark_all_scheduled_staff_present(
            institution_id=institution_id,
            target_date=target_date,
            marked_by=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(
            request,
            f"Marked {present_count} scheduled staff Present ({off_day_count} Off Day) for {target_date.strftime('%d %b %Y')}.",
        )
        return redirect(f"{reverse('staff:attendance')}?date={target_date.isoformat()}")


class StaffAttendanceReportView(RoleRequiredMixin, TemplateView):
    """`GET /staff/attendance/report/` — Daily/Weekly/Monthly/Term staff reports."""

    template_name = "staff/staff_attendance_report.html"
    module = "staff"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        today = get_institution_today(institution_id)
        meta = _resolve_report_range(self.request, institution_id, today)
        staff_type = (self.request.GET.get("staff_type") or "").strip()

        totals, rows = build_staff_attendance_report(
            institution_id=institution_id,
            start_date=meta["start_date"],
            end_date=meta["end_date"],
            staff_type=staff_type,
        )
        context.update(
            {
                **meta,
                "today": today,
                "staff_type": staff_type,
                "staff_type_choices": StaffProfile.StaffType.choices,
                "totals": totals,
                "rows": rows,
                "query_string": self.request.GET.urlencode(),
            }
        )
        return context


class StaffAttendanceReportExportView(RoleRequiredMixin, View):
    """`GET /staff/attendance/report/export/` — Stream CSV staff attendance report."""

    module = "staff"

    def get(self, request, *args, **kwargs):
        institution_id = request.institution_id
        today = get_institution_today(institution_id)
        meta = _resolve_report_range(request, institution_id, today)
        staff_type = (request.GET.get("staff_type") or "").strip()

        _totals, rows = build_staff_attendance_report(
            institution_id=institution_id,
            start_date=meta["start_date"],
            end_date=meta["end_date"],
            staff_type=staff_type,
        )

        response = HttpResponse(content_type="text/csv")
        filename = (
            f"staff_attendance_{meta['start_date'].isoformat()}_to_{meta['end_date'].isoformat()}.csv"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "Staff Name",
                "Job Title",
                "Staff Type",
                "Employment",
                "Working Days",
                "Scheduled Days",
                "Present",
                "Late",
                "Absent",
                "On Leave",
                "Off Days",
                "Attendance Rate (%)",
            ]
        )
        for r in rows:
            s = r["staff"]
            writer.writerow(
                [
                    s.full_name,
                    s.job_title,
                    s.get_staff_type_display(),
                    s.get_employment_type_display(),
                    s.working_days_display,
                    r["scheduled_days"],
                    r["present"],
                    r["late"],
                    r["absent"],
                    r["on_leave"],
                    r["off_day"],
                    r["rate"] if r["rate"] is not None else "",
                ]
            )
        return response
