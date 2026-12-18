"""
Timetable views: Master Timetable, per-class timetable (with Owner/Admin inline
slot editing), bell schedule / subjects management, copy-between-terms, 3-step
Excel import pipeline, and Excel export.
"""

import logging
import re
from io import BytesIO

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.generic import FormView, TemplateView, View

from academic.models import Class, ClassStatus, Session, Term
from accounts.models import User
from core.mixins import RoleRequiredMixin
from core.permissions import has_module_access

from .forms import (
    CopyTimetableForm,
    PeriodSlotForm,
    SubjectCreateForm,
    TimetableSlotForm,
    TimetableUploadForm,
)
from .models import PeriodSlot, Subject, TimetableEntry, TimetableImportBatch
from .services import (
    DAY_LABELS,
    TimetableImportError,
    build_timetable_template,
    clear_single_slot,
    commit_timetable_import,
    copy_timetable_to_term,
    ensure_default_periods,
    export_timetable_workbook,
    get_term_conflicts,
    save_single_slot,
    stage_timetable_upload,
)

logger = logging.getLogger(__name__)

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


def _check_class_timetable_access(user, klass):
    if user.role in ("Owner", "Administrator"):
        return
    if user.role == "Staff" and klass.form_teacher_id == user.pk:
        return
    raise PermissionDenied("You only have access to the timetable for classes you manage.")


def _resolve_session_and_term(request, institution_id):
    """Resolve requested ?session=&term= or fall back to current session/term."""
    sessions = list(
        Session.objects.filter(institution_id=institution_id).order_by(
            "-is_current", "-start_date"
        )
    )
    terms = list(
        Term.objects.filter(institution_id=institution_id)
        .select_related("session")
        .order_by("-is_current", "-start_date")
    )

    session = None
    term = None

    raw_term = (request.GET.get("term") or request.POST.get("term") or "").strip()
    if raw_term.isdigit():
        term = next((t for t in terms if t.pk == int(raw_term)), None)

    raw_session = (request.GET.get("session") or request.POST.get("session") or "").strip()
    if raw_session.isdigit():
        session = next((s for s in sessions if s.pk == int(raw_session)), None)

    if term and not session:
        session = term.session
    if not session:
        session = next((s for s in sessions if s.is_current), None) or (sessions[0] if sessions else None)
    if not term and session:
        session_terms = [t for t in terms if t.session_id == session.pk]
        term = next((t for t in session_terms if t.is_current), None) or (
            session_terms[0] if session_terms else None
        )
    if term and session and term.session_id != session.pk:
        session_terms = [t for t in terms if t.session_id == session.pk]
        term = next((t for t in session_terms if t.is_current), None) or (
            session_terms[0] if session_terms else None
        )

    return sessions, terms, session, term


def _safe_int_in(raw_value, allowed_values):
    try:
        val = int(raw_value)
        return val if val in allowed_values else None
    except (TypeError, ValueError):
        return None


class MasterTimetableView(RoleRequiredMixin, TemplateView):
    """`GET /timetable/` — Whole-school Master Timetable grid."""

    template_name = "timetable/master.html"
    module = "timetable"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        user = self.request.user

        sessions, terms, session, term = _resolve_session_and_term(
            self.request, institution_id
        )
        classes = list(
            Class.objects.filter(
                institution_id=institution_id, status=ClassStatus.ACTIVE
            )
            .select_related("form_teacher")
            .order_by("order", "name")
        )
        managed_classes = (
            [c for c in classes if c.form_teacher_id == user.pk]
            if user.role == "Staff"
            else classes
        )

        periods = []
        rows = []
        conflicts = []
        merged_sessions = []
        active_days = list(range(5))
        selected_day = _safe_int_in(self.request.GET.get("day"), set(DAY_LABELS.keys()))

        if session and term:
            periods = list(
                PeriodSlot.objects.filter(
                    institution_id=institution_id, session=session, term=term
                ).order_by("order", "id")
            )
            entries = list(
                TimetableEntry.objects.filter(
                    institution_id=institution_id, session=session, term=term
                ).select_related("klass", "period_slot", "subject", "teacher")
            )
            entry_map = {(e.klass_id, e.day_of_week, e.period_slot_id): e for e in entries}
            entry_days = sorted({e.day_of_week for e in entries})
            if entry_days:
                active_days = entry_days
            display_days = [selected_day] if selected_day is not None else active_days

            for day in display_days:
                day_rows = []
                for p in periods:
                    cells = [
                        {
                            "klass": klass,
                            "entry": entry_map.get((klass.pk, day, p.pk)),
                        }
                        for klass in classes
                    ]
                    day_rows.append({"period": p, "cells": cells})
                rows.append({"day": day, "day_label": DAY_LABELS[day], "period_rows": day_rows})

            if entries:
                conflicts, merged_sessions = get_term_conflicts(institution_id, session, term)

        context.update(
            {
                "sessions": sessions,
                "terms": [t for t in terms if session and t.session_id == session.pk] if session else terms,
                "selected_session": session,
                "selected_term": term,
                "classes": classes,
                "managed_classes": managed_classes,
                "periods": periods,
                "day_rows": rows,
                "day_choices": [(d, DAY_LABELS[d]) for d in active_days],
                "selected_day": selected_day,
                "conflicts": conflicts,
                "merged_sessions": merged_sessions,
                "can_manage": self.can_manage(),
                "is_staff_user": user.role == "Staff",
            }
        )
        return context


class ClassTimetableView(RoleRequiredMixin, TemplateView):
    """`GET /timetable/class/<class_id>/` — Weekly grid for one class."""

    template_name = "timetable/class_timetable.html"
    module = "timetable"

    def dispatch(self, request, *args, **kwargs):
        blocked = self.check_access(request)
        if blocked is not None:
            return blocked
        self.klass = get_object_or_404(
            Class.objects.filter(institution_id=request.institution_id).select_related("form_teacher"),
            pk=kwargs["class_id"],
        )
        _check_class_timetable_access(request.user, self.klass)
        return TemplateView.dispatch(self, request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        sessions, terms, session, term = _resolve_session_and_term(
            self.request, institution_id
        )

        periods = []
        grid_rows = []
        if session and term:
            periods = list(
                PeriodSlot.objects.filter(
                    institution_id=institution_id, session=session, term=term
                ).order_by("order", "id")
            )
            entries = list(
                TimetableEntry.objects.filter(
                    institution_id=institution_id,
                    session=session,
                    term=term,
                    klass=self.klass,
                ).select_related("subject", "teacher", "period_slot")
            )
            entry_map = {(e.day_of_week, e.period_slot_id): e for e in entries}
            max_day = max([4] + [e.day_of_week for e in entries])
            days = list(range(max_day + 1))

            for day in days:
                cells = [
                    {
                        "period": p,
                        "entry": entry_map.get((day, p.pk)),
                        "day": day,
                        "day_label": DAY_LABELS[day],
                    }
                    for p in periods
                ]
                grid_rows.append({"day": day, "day_label": DAY_LABELS[day], "cells": cells})

        context.update(
            {
                "klass": self.klass,
                "sessions": sessions,
                "terms": [t for t in terms if session and t.session_id == session.pk] if session else terms,
                "selected_session": session,
                "selected_term": term,
                "periods": periods,
                "grid_rows": grid_rows,
                "can_manage": self.can_manage(),
                "slot_form": TimetableSlotForm(institution_id=institution_id) if self.can_manage() else None,
                "all_subjects": list(
                    Subject.objects.filter(institution_id=institution_id, is_active=True).order_by("name")
                ) if self.can_manage() else [],
                "all_teachers": list(
                    User.objects.filter(institution_id=institution_id, is_active=True).order_by("full_name")
                ) if self.can_manage() else [],
            }
        )
        return context


class TimetableSlotUpdateView(RoleRequiredMixin, View):
    """`POST /timetable/class/<class_id>/slot/` — Save or clear one timetable cell."""

    module = "timetable"
    module_action = "manage"

    def post(self, request, class_id):
        institution_id = request.institution_id
        klass = get_object_or_404(
            Class.objects.filter(institution_id=institution_id), pk=class_id
        )
        term = get_object_or_404(
            Term.objects.filter(institution_id=institution_id).select_related("session"),
            pk=request.POST.get("term_id"),
        )
        period_slot = get_object_or_404(
            PeriodSlot.objects.filter(institution_id=institution_id, term=term),
            pk=request.POST.get("period_slot_id"),
        )
        day_of_week = _safe_int_in(request.POST.get("day_of_week"), set(DAY_LABELS.keys()))
        redirect_url = (
            f"{reverse('timetable:class_timetable', kwargs={'class_id': klass.pk})}"
            f"?session={term.session_id}&term={term.pk}"
        )
        if day_of_week is None:
            messages.error(request, "Invalid day of week.")
            return redirect(redirect_url)

        if request.POST.get("action") == "clear":
            clear_single_slot(
                institution_id=institution_id,
                session=term.session,
                term=term,
                klass=klass,
                day_of_week=day_of_week,
                period_slot=period_slot,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(request, "Slot cleared.")
            return redirect(redirect_url)

        form = TimetableSlotForm(request.POST, institution_id=institution_id)
        if not form.is_valid():
            first_err = next(iter(form.errors.values()))[0]
            messages.error(request, str(first_err))
            return redirect(redirect_url)

        data = form.cleaned_data
        save_single_slot(
            institution_id=institution_id,
            session=term.session,
            term=term,
            klass=klass,
            day_of_week=day_of_week,
            period_slot=period_slot,
            entry_type=data["entry_type"],
            subject=data["subject"],
            new_subject_name=data["new_subject_name"],
            custom_label=data["custom_label"],
            teacher=data["teacher"],
            teacher_name=data["teacher_name"],
            room_name=data["room_name"],
            notes=data["notes"],
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )

        conflicts, _ = get_term_conflicts(institution_id, term.session, term)
        slot_conflicts = [
            c
            for c in conflicts
            if c["day_label"] == DAY_LABELS[day_of_week]
            and c["period_label"] == period_slot.label
        ]
        if slot_conflicts:
            messages.warning(
                request,
                f"Slot saved with conflict warning: {slot_conflicts[0]['who']} — {slot_conflicts[0]['detail']}",
            )
        else:
            messages.success(request, "Timetable slot updated.")
        return redirect(redirect_url)


class PeriodScheduleView(RoleRequiredMixin, TemplateView):
    """`GET/POST /timetable/periods/` — Manage bell schedule, subjects, and copy term."""

    template_name = "timetable/periods.html"
    module = "timetable"
    module_action = "manage"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        sessions, terms, session, term = _resolve_session_and_term(
            self.request, institution_id
        )
        periods = (
            list(
                PeriodSlot.objects.filter(
                    institution_id=institution_id, session=session, term=term
                ).order_by("order", "id")
            )
            if session and term
            else []
        )
        next_order = (periods[-1].order + 1) if periods else 1
        context.update(
            {
                "sessions": sessions,
                "terms": [t for t in terms if session and t.session_id == session.pk] if session else terms,
                "selected_session": session,
                "selected_term": term,
                "periods": periods,
                "subjects": list(
                    Subject.objects.filter(institution_id=institution_id).order_by("name")
                ),
                "period_form": PeriodSlotForm(initial={"order": next_order}),
                "subject_form": SubjectCreateForm(),
                "copy_form": CopyTimetableForm(institution_id=institution_id),
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        institution_id = request.institution_id
        action = request.POST.get("action", "")
        sessions, _terms, session, term = _resolve_session_and_term(
            request, institution_id
        )
        back_url = reverse("timetable:periods")
        if session and term:
            back_url += f"?session={session.pk}&term={term.pk}"

        if action == "seed_defaults" and session and term:
            ensure_default_periods(institution_id, session, term)
            messages.success(request, "Default periods added.")
            return redirect(back_url)

        if action == "add_period" and session and term:
            form = PeriodSlotForm(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                PeriodSlot.objects.update_or_create(
                    institution_id=institution_id,
                    session=session,
                    term=term,
                    order=data["order"],
                    defaults={
                        "label": data["label"].strip(),
                        "start_time": data["start_time"].strip(),
                        "end_time": data["end_time"].strip(),
                        "is_break": data["is_break"],
                    },
                )
                messages.success(request, f"Period '{data['label']}' saved.")
            else:
                messages.error(request, "Check the period order and label.")
            return redirect(back_url)

        if action == "delete_period":
            slot = get_object_or_404(
                PeriodSlot.objects.filter(institution_id=institution_id),
                pk=request.POST.get("period_id"),
            )
            label = slot.label
            slot.delete()
            messages.success(request, f"Period '{label}' removed.")
            return redirect(back_url)

        if action == "add_subject":
            form = SubjectCreateForm(request.POST)
            if form.is_valid():
                name = form.cleaned_data["name"].strip()
                code = form.cleaned_data["code"].strip().upper() or re.sub(
                    r"[^A-Z0-9]", "", name.upper()
                )[:10]
                _, created = Subject.objects.get_or_create(
                    institution_id=institution_id,
                    name=name,
                    defaults={"code": code},
                )
                if created:
                    messages.success(request, f"Subject '{name}' added.")
                else:
                    messages.info(request, f"Subject '{name}' already exists.")
            else:
                messages.error(request, "Enter a valid subject name.")
            return redirect(back_url)

        if action == "copy_term":
            form = CopyTimetableForm(request.POST, institution_id=institution_id)
            if form.is_valid():
                try:
                    count = copy_timetable_to_term(
                        institution_id=institution_id,
                        source_term=form.cleaned_data["source_term"],
                        target_term=form.cleaned_data["target_term"],
                        actor=request.user,
                        ip_address=request.META.get("REMOTE_ADDR"),
                    )
                    dst = form.cleaned_data["target_term"]
                    messages.success(
                        request,
                        f"Copied {count} timetable slots into {dst.name}.",
                    )
                    return redirect(
                        f"{reverse('timetable:master')}?session={dst.session_id}&term={dst.pk}"
                    )
                except TimetableImportError as exc:
                    messages.error(request, str(exc))
            else:
                first_err = next(iter(form.errors.values()))[0]
                messages.error(request, str(first_err))
            return redirect(back_url)

        return redirect(back_url)


# --------------------------------------------------------------------------- #
# 3-Step Excel Import Pipeline (mirrors students/imports.py)
# --------------------------------------------------------------------------- #
class TimetableTemplateDownloadView(RoleRequiredMixin, View):
    """`GET /timetable/import/template/` — Stream editable .xlsx (1 sheet per active class)."""

    module = "timetable"
    module_action = "manage"

    def get(self, request, *args, **kwargs):
        institution = request.user.institution
        if not Class.objects.filter(
            institution_id=request.institution_id, status=ClassStatus.ACTIVE
        ).exists():
            messages.error(
                request,
                "Add at least one active class before downloading the timetable template.",
            )
            return redirect("academic:class_list")

        _sessions, _terms, session, term = _resolve_session_and_term(
            request, request.institution_id
        )
        wb = build_timetable_template(institution, session=session, term=term)
        buffer = BytesIO()
        wb.save(buffer)
        response = HttpResponse(buffer.getvalue(), content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = (
            f'attachment; filename="{institution.code}_timetable_template.xlsx"'
        )
        return response


class TimetableImportUploadView(RoleRequiredMixin, FormView):
    """`GET/POST /timetable/import/` — Pick term, upload .xlsx, stage preview."""

    template_name = "timetable/import_upload.html"
    form_class = TimetableUploadForm
    module = "timetable"
    module_action = "manage"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        _sessions, _terms, session, term = _resolve_session_and_term(
            self.request, self.request.institution_id
        )
        if session:
            initial["session"] = session
        if term:
            initial["term"] = term
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["recent_batches"] = TimetableImportBatch.objects.filter(
            institution_id=self.request.institution_id
        ).select_related("term", "uploaded_by")[:10]
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            batch = stage_timetable_upload(
                institution_id=self.request.institution_id,
                session=data["session"],
                term=data["term"],
                uploaded_file=data["file"],
                uploaded_by=self.request.user,
                replace_mode=data["replace_mode"],
            )
        except TimetableImportError as exc:
            form.add_error("file", str(exc))
            return self.form_invalid(form)
        except DatabaseError:
            logger.exception("Timetable upload staging failed")
            form.add_error(None, "Something went wrong staging this file. Please try again.")
            return self.form_invalid(form)

        return redirect("timetable:import_preview", batch_id=batch.pk)


class TimetableImportPreviewView(RoleRequiredMixin, TemplateView):
    """`GET /timetable/import/<batch_id>/preview/` — Review staged upload before commit."""

    template_name = "timetable/import_preview.html"
    module = "timetable"
    module_action = "manage"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        batch = get_object_or_404(
            TimetableImportBatch.objects.filter(
                institution_id=self.request.institution_id
            ).select_related("session", "term"),
            pk=kwargs["batch_id"],
        )
        payload = batch.parsed_payload or {}
        context.update(
            {
                "batch": batch,
                "matched_sheets": payload.get("matched_sheets", []),
                "skipped_sheets": payload.get("skipped_sheets", []),
                "periods": payload.get("periods", []),
                "entries": payload.get("entries", []),
                "entry_count": len(payload.get("entries", [])),
                "new_subjects": payload.get("new_subjects", []),
                "matched_teacher_count": payload.get("matched_teacher_count", 0),
                "unmatched_teacher_names": payload.get("unmatched_teacher_names", []),
                "conflicts": payload.get("conflicts", []),
                "merged_sessions": payload.get("merged_sessions", []),
            }
        )
        return context


class TimetableImportCommitView(RoleRequiredMixin, View):
    """`POST /timetable/import/<batch_id>/commit/` — Publish staged timetable."""

    module = "timetable"
    module_action = "manage"

    def post(self, request, batch_id):
        batch = get_object_or_404(
            TimetableImportBatch.objects.filter(
                institution_id=request.institution_id
            ).select_related("session", "term"),
            pk=batch_id,
        )
        try:
            count = commit_timetable_import(
                batch,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        except TimetableImportError as exc:
            messages.error(request, str(exc))
            return redirect("timetable:import_preview", batch_id=batch.pk)

        messages.success(
            request,
            f"Timetable published — {count} slots saved for {batch.term.name}.",
        )
        return redirect(
            f"{reverse('timetable:master')}?session={batch.session_id}&term={batch.term_id}"
        )


class TimetableImportCancelView(RoleRequiredMixin, View):
    """`POST /timetable/import/<batch_id>/cancel/` — Discard staged batch."""

    module = "timetable"
    module_action = "manage"

    def post(self, request, batch_id):
        batch = get_object_or_404(
            TimetableImportBatch.objects.filter(institution_id=request.institution_id),
            pk=batch_id,
        )
        if batch.status == TimetableImportBatch.Status.STAGED:
            batch.status = TimetableImportBatch.Status.CANCELLED
            batch.save(update_fields=["status"])
            messages.info(request, "Staged timetable upload cancelled.")
        return redirect("timetable:import_upload")


class TimetableExportView(RoleRequiredMixin, View):
    """`GET /timetable/export/` — Export live timetable as .xlsx."""

    module = "timetable"

    def get(self, request, *args, **kwargs):
        _sessions, _terms, session, term = _resolve_session_and_term(
            request, request.institution_id
        )
        if not session or not term:
            messages.error(request, "Select a session and term to export.")
            return redirect("timetable:master")

        institution = request.user.institution
        data = export_timetable_workbook(institution, session, term)
        response = HttpResponse(data, content_type=XLSX_CONTENT_TYPE)
        slug_term = re.sub(r"[^A-Za-z0-9_-]+", "_", term.name).strip("_") or "term"
        response["Content-Disposition"] = (
            f'attachment; filename="{institution.code}_timetable_{slug_term}.xlsx"'
        )
        return response
