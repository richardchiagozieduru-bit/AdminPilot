"""
Attendance views: dashboard overview, unified monthly register, and action
endpoints for marking attendance and exporting CSV.

Role gating follows docs/04_Permission_Matrix.md via MODULE_ACCESS:
  - Owner, Administrator: full access to all classes
  - Staff (Form Teacher): access only to their assigned class
  - Bursar: read-only access
"""

import csv
import json
import logging
import re
from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views import View
from django.views.generic import TemplateView

from academic.models import Class, ClassStatus, Session, Term
from core.mixins import RoleRequiredMixin, TenantScopedQuerysetMixin
from core.permissions import has_module_access

from .models import AttendanceStatus, ClassAttendanceRegister
from .services import (
    clear_daily_attendance_for_class,
    get_class_monthly_matrix,
    get_institution_today,
    get_month_school_days,
    mark_all_present_for_class,
    save_daily_attendance_for_class,
)

logger = logging.getLogger(__name__)


def _parse_year_month(request, fallback_date):
    """Safely parse `?year=YYYY&month=MM`, returning fallback on invalid input."""
    try:
        year = int(request.GET.get("year", fallback_date.year))
        month = int(request.GET.get("month", fallback_date.month))
        if not (1900 <= year <= 2100 and 1 <= month <= 12):
            return fallback_date.year, fallback_date.month
        return year, month
    except (ValueError, TypeError):
        return fallback_date.year, fallback_date.month


def _build_class_card(klass, register):
    return {
        "klass": klass,
        "register": register,
        "completed": register is not None and register.total_students > 0,
        "rate": register.attendance_rate if register else None,
        "present": register.present_count if register else 0,
        "absent": register.absent_count if register else 0,
        "late": register.late_count if register else 0,
        "excused": register.excused_count if register else 0,
        "total": register.total_students if register else 0,
    }


# --------------------------------------------------------------------------- #
# Permission helper
# --------------------------------------------------------------------------- #
def _check_class_access(user, klass):
    """Staff (form teachers) can only access their assigned class.

    Owners and Administrators can access any class.
    Bursars are handled at the view level (read-only).
    """
    if user.role in ("Owner", "Administrator"):
        return True
    if user.role == "Staff":
        return klass.form_teacher_id == user.pk
    if user.role == "Bursar":
        return True  # read-only enforced by module_action="manage" on write views
    return False


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
class AttendanceDashboardView(RoleRequiredMixin, TemplateView):
    """`/attendance/` — school-wide attendance overview.

    Form Teachers see their class prominently at the top with a direct
    "Open Register" action. All users see the class grid showing today's
    completion status.
    """

    template_name = "attendance/dashboard.html"
    module = "attendance"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        institution_id = self.request.institution_id
        today = get_institution_today(institution_id)

        date_str = self.request.GET.get("date", "").strip()
        selected_date = today
        if date_str:
            try:
                selected_date = date.fromisoformat(date_str)
            except ValueError:
                selected_date = today

        # All active classes with form teacher info
        classes = (
            Class.objects.filter(status=ClassStatus.ACTIVE)
            .select_related("form_teacher")
            .order_by("order", "name")
        )

        # Registers for selected date (scoped to active classes)
        todays_registers = {
            r.klass_id: r
            for r in ClassAttendanceRegister.objects.filter(
                date=selected_date, klass__in=classes
            )
        }

        # Build class cards
        my_classes = []
        my_class = None
        class_cards = []

        if user.role == "Staff":
            my_classes = list(classes.filter(form_teacher=user))
            if len(my_classes) == 1:
                my_class = my_classes[0]
            for klass in my_classes:
                class_cards.append(_build_class_card(klass, todays_registers.get(klass.id)))
        else:
            for klass in classes:
                class_cards.append(_build_class_card(klass, todays_registers.get(klass.id)))

        # Overall school rate for selected date (for admins/overview)
        completed_registers = [
            r for r in todays_registers.values() if r.total_students > 0
        ]
        total_present = sum(
            r.present_count + r.late_count for r in completed_registers
        )
        total_absent = sum(r.absent_count for r in completed_registers)
        total_late = sum(r.late_count for r in completed_registers)
        total_excused = sum(r.excused_count for r in completed_registers)
        total_students = sum(r.total_students for r in completed_registers)
        school_rate = (
            round(total_present / total_students * 100, 1)
            if total_students > 0
            else None
        )
        total_classes = classes.count()
        completed_count = len(completed_registers)
        pending_count = max(0, total_classes - completed_count)

        context.update({
            "today": today,
            "selected_date": selected_date,
            "class_cards": class_cards,
            "my_class": my_class,
            "my_classes": my_classes,
            "completed_count": completed_count,
            "pending_count": pending_count,
            "total_classes": total_classes,
            "school_rate": school_rate,
            "total_absent": total_absent,
            "total_late": total_late,
            "total_excused": total_excused,
            "can_manage": self.can_manage(),
            "can_manage_classes": has_module_access(user, "classes", "manage"),
        })
        return context


# --------------------------------------------------------------------------- #
# Unified Monthly Register
# --------------------------------------------------------------------------- #
class ClassMonthlyRegisterView(RoleRequiredMixin, TemplateView):
    """`/attendance/class/<class_id>/` — the Unified Monthly Interactive Sheet.

    Query params: ?year=YYYY&month=MM (defaults to current month).
    """

    template_name = "attendance/class_monthly_register.html"
    module = "attendance"

    def dispatch(self, request, *args, **kwargs):
        self.klass = get_object_or_404(
            Class.objects.all(),
            pk=kwargs["class_id"],
        )
        if not _check_class_access(request.user, self.klass):
            raise PermissionDenied("You do not have access to this class register.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = get_institution_today(self.request.institution_id)
        year, month = _parse_year_month(self.request, today)

        active_date = None
        date_str = self.request.GET.get("date")
        if date_str:
            try:
                parsed = date.fromisoformat(date_str)
                if parsed.year == year and parsed.month == month:
                    active_date = parsed
            except ValueError:
                pass

        matrix = get_class_monthly_matrix(
            institution_id=self.request.institution_id,
            klass=self.klass,
            year=year,
            month=month,
            active_date=active_date,
        )
        active_date = matrix["active_date"]

        # Organize school days by week for the template
        school_days = matrix["school_days"]
        weeks = []
        current_week = []
        for d in school_days:
            iso_week = d.isocalendar()[1]
            if current_week and current_week[0].isocalendar()[1] != iso_week:
                weeks.append(current_week)
                current_week = []
            current_week.append(d)
        if current_week:
            weeks.append(current_week)

        # Month navigation
        if month == 1:
            prev_year, prev_month = year - 1, 12
        else:
            prev_year, prev_month = year, month - 1
        if month == 12:
            next_year, next_month = year + 1, 1
        else:
            next_year, next_month = year, month + 1

        # Prepare status choices for the template
        status_choices = [
            {"value": s.value, "label": s.label}
            for s in AttendanceStatus
        ]

        from django.core.paginator import Paginator

        all_students = matrix["students"]
        paginator = Paginator(all_students, 20)
        page_number = self.request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        context.update({
            "klass": self.klass,
            "year": year,
            "month": month,
            "month_name": date(year, month, 1).strftime("%B %Y"),
            "today": today,
            "active_date": active_date,
            "current_school_day": matrix.get("current_school_day", today),
            "school_days": school_days,
            "weeks": weeks,
            "student_rows": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "total_students_count": len(all_students),
            "daily_totals": matrix["daily_totals"],
            "daily_totals_list": matrix["daily_totals_list"],
            "registers": matrix["registers"],
            "current_session": matrix["current_session"],
            "current_term": matrix["current_term"],
            "prev_year": prev_year,
            "prev_month": prev_month,
            "next_year": next_year,
            "next_month": next_month,
            "status_choices": status_choices,
            "can_manage": self.can_manage(),
            "is_current_month": year == today.year and month == today.month,
        })
        return context


# --------------------------------------------------------------------------- #
# Mark Today All Present
# --------------------------------------------------------------------------- #
class MarkTodayAllPresentView(RoleRequiredMixin, View):
    """`POST /attendance/class/<class_id>/mark-all-present/`"""

    module = "attendance"
    module_action = "manage"

    def post(self, request, class_id):
        klass = get_object_or_404(Class.objects.all(), pk=class_id)
        if not _check_class_access(request.user, klass):
            raise PermissionDenied

        today = get_institution_today(request.institution_id)
        date_str = request.POST.get("date", "")
        try:
            target_date = date.fromisoformat(date_str) if date_str else today
        except ValueError:
            target_date = today

        try:
            register = mark_all_present_for_class(
                institution_id=request.institution_id,
                klass=klass,
                date_obj=target_date,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                request,
                f"All {register.total_students} students marked present for "
                f"{klass.name} on {target_date}.",
            )
        except Exception:
            logger.exception("Mark all present failed for class %s", class_id)
            messages.error(request, "Could not mark all students present. Please try again.")

        redirect_url = reverse("attendance:class_register", kwargs={"class_id": class_id})
        page = request.POST.get("page", "")
        page_param = f"&page={page}" if page else ""
        return redirect(
            f"{redirect_url}?year={target_date.year}&month={target_date.month}&date={target_date.isoformat()}{page_param}"
        )


# --------------------------------------------------------------------------- #
# Clear / Unmark All Daily Attendance
# --------------------------------------------------------------------------- #
class ClearDailyAttendanceView(RoleRequiredMixin, View):
    """`POST /attendance/class/<class_id>/unmark-all/`"""

    module = "attendance"
    module_action = "manage"

    def post(self, request, class_id):
        klass = get_object_or_404(Class.objects.all(), pk=class_id)
        if not _check_class_access(request.user, klass):
            raise PermissionDenied

        today = get_institution_today(request.institution_id)
        date_str = request.POST.get("date", "")
        try:
            target_date = date.fromisoformat(date_str) if date_str else today
        except ValueError:
            target_date = today

        try:
            clear_daily_attendance_for_class(
                institution_id=request.institution_id,
                klass=klass,
                date_obj=target_date,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                request,
                f"Attendance cleared/unmarked for {klass.name} on {target_date}.",
            )
        except Exception:
            logger.exception("Clear attendance failed for class %s", class_id)
            messages.error(request, "Could not unmark attendance. Please try again.")

        redirect_url = reverse("attendance:class_register", kwargs={"class_id": class_id})
        page = request.POST.get("page", "")
        page_param = f"&page={page}" if page else ""
        return redirect(
            f"{redirect_url}?year={target_date.year}&month={target_date.month}&date={target_date.isoformat()}{page_param}"
        )


# --------------------------------------------------------------------------- #
# Save Daily Register
# --------------------------------------------------------------------------- #
class SaveDailyRegisterView(RoleRequiredMixin, View):
    """`POST /attendance/class/<class_id>/save-daily/`

    Accepts JSON body with records_data and the target date.
    """

    module = "attendance"
    module_action = "manage"

    def post(self, request, class_id):
        klass = get_object_or_404(Class.objects.all(), pk=class_id)
        if not _check_class_access(request.user, klass):
            raise PermissionDenied

        # Support both JSON and form-encoded POST
        if request.content_type == "application/json":
            try:
                body = json.loads(request.body)
            except json.JSONDecodeError:
                return JsonResponse({"error": "Invalid JSON"}, status=400)
            date_str = body.get("date", "")
            records_data = body.get("records", [])
            notes = body.get("notes") if "notes" in body else None
        else:
            date_str = request.POST.get("date", "")
            notes = request.POST.get("notes", "") if "notes" in request.POST else None
            # Parse form-encoded records: student_<id>=status (including "" to unmark)
            records_data = []
            for key, value in request.POST.items():
                if key.startswith("student_"):
                    try:
                        student_id = int(key.replace("student_", ""))
                        remark = request.POST.get(f"remark_{student_id}", "")
                        records_data.append({
                            "student_id": student_id,
                            "status": value,
                            "remark": remark,
                        })
                    except (ValueError, TypeError):
                        continue

        today = get_institution_today(request.institution_id)
        try:
            target_date = date.fromisoformat(date_str) if date_str else today
        except ValueError:
            target_date = today

        if not records_data and notes is None:
            if request.content_type == "application/json":
                return JsonResponse({"error": "No records provided"}, status=400)
            messages.error(request, "No attendance records to save.")
            return redirect("attendance:class_register", class_id=class_id)

        try:
            register = save_daily_attendance_for_class(
                institution_id=request.institution_id,
                klass=klass,
                date_obj=target_date,
                records_data=records_data,
                actor=request.user,
                notes=notes,
                ip_address=request.META.get("REMOTE_ADDR"),
            )

            if request.content_type == "application/json":
                return JsonResponse({
                    "status": "ok",
                    "present": register.present_count,
                    "absent": register.absent_count,
                    "late": register.late_count,
                    "excused": register.excused_count,
                    "total": register.total_students,
                    "rate": register.attendance_rate,
                })

            messages.success(
                request,
                f"Attendance saved for {klass.name} on {target_date} — "
                f"{register.attendance_rate}% present.",
            )
        except ValidationError as exc:
            error_msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            if request.content_type == "application/json":
                return JsonResponse({"error": error_msg}, status=400)
            return HttpResponseBadRequest(error_msg)
        except Exception:
            logger.exception("Save daily attendance failed for class %s", class_id)
            if request.content_type == "application/json":
                return JsonResponse({"error": "Save failed"}, status=500)
            messages.error(request, "Could not save attendance. Please try again.")

        redirect_url = reverse("attendance:class_register", kwargs={"class_id": class_id})
        page = request.POST.get("page", "")
        page_param = f"&page={page}" if page else ""
        return redirect(
            f"{redirect_url}?year={target_date.year}&month={target_date.month}&date={target_date.isoformat()}{page_param}"
        )


# --------------------------------------------------------------------------- #
# CSV Export
# --------------------------------------------------------------------------- #
class ClassAttendanceExportView(RoleRequiredMixin, View):
    """`GET /attendance/class/<class_id>/export/` — downloadable monthly CSV."""

    module = "attendance"

    def get(self, request, class_id):
        klass = get_object_or_404(Class.objects.all(), pk=class_id)
        if not _check_class_access(request.user, klass):
            raise PermissionDenied

        today = get_institution_today(request.institution_id)
        year, month = _parse_year_month(request, today)

        matrix = get_class_monthly_matrix(
            institution_id=request.institution_id,
            klass=klass,
            year=year,
            month=month,
        )

        month_name = date(year, month, 1).strftime("%B_%Y")
        safe_class_name = re.sub(r"[^A-Za-z0-9._-]+", "_", klass.name).strip("_") or "Class"
        filename = f"Attendance_{safe_class_name}_{month_name}.csv"

        response = HttpResponse("\ufeff", content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        writer = csv.writer(response)

        # Header row
        header = ["#", "Student Name", "Admission No."]
        for d in matrix["school_days"]:
            header.append(d.strftime("%a %d"))
        header.extend(["Present", "Absent", "Late", "Excused", "Rate %"])
        writer.writerow(header)

        # Student rows
        for idx, row in enumerate(matrix["students"], 1):
            student = row["student"]
            csv_row = [idx, student.full_name, student.admission_number]
            for cell in row["cells"]:
                if cell["status"]:
                    csv_row.append(cell["status_display"][0].upper())  # P/A/L/E
                else:
                    csv_row.append("-")
            totals = row["totals"]
            csv_row.extend([
                totals["present"],
                totals["absent"],
                totals["late"],
                totals["excused"],
                f"{totals['rate']}%",
            ])
            writer.writerow(csv_row)

        # Daily totals row
        totals_row = ["", "Daily Total", ""]
        for d in matrix["school_days"]:
            dt = matrix["daily_totals"][d]
            totals_row.append(
                f"{dt['present']}P/{dt['absent']}A/{dt['late']}L/{dt['excused']}E"
            )
        totals_row.extend(["", "", "", "", ""])
        writer.writerow(totals_row)

        return response
