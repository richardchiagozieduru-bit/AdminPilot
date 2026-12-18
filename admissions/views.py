"""
Admissions Lite views mounted at /admissions/.
Gated by MODULE_ACCESS["admissions"] (Owner & Administrator only; Bursar & Staff 403).
"""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.views.generic import DetailView, FormView, ListView, View

from academic.models import Class, ClassStatus, Session
from core.mixins import RoleRequiredMixin

from .forms import ApplicationForm, ApplicationStatusForm, ConvertToStudentForm
from .models import AdmissionApplication, ApplicationStatus
from .services import (
    convert_application_to_student,
    create_application,
    update_application,
    update_application_status,
)


class AdmissionsDashboardView(RoleRequiredMixin, ListView):
    """`GET /admissions/` — pipeline KPIs, class breakdown & applications list."""

    model = AdmissionApplication
    template_name = "admissions/dashboard.html"
    context_object_name = "applications"
    module = "admissions"
    paginate_by = 50

    def get_queryset(self):
        institution_id = self.request.institution_id
        qs = (
            AdmissionApplication.objects.filter(institution_id=institution_id)
            .select_related("target_class", "session", "converted_student")
            .order_by("-application_date", "-created_at", "-id")
        )
        self.q = (self.request.GET.get("q") or "").strip()
        self.selected_status = (self.request.GET.get("status") or "").strip()
        raw_class = (self.request.GET.get("target_class") or "").strip()
        raw_session = (self.request.GET.get("session") or "").strip()
        self.selected_class_id = int(raw_class) if raw_class.isdigit() else None
        self.selected_session_id = int(raw_session) if raw_session.isdigit() else None

        if self.q:
            qs = qs.filter(
                Q(first_name__icontains=self.q)
                | Q(last_name__icontains=self.q)
                | Q(application_number__icontains=self.q)
                | Q(guardian_name__icontains=self.q)
                | Q(guardian_phone__icontains=self.q)
            )
        if self.selected_status:
            qs = qs.filter(status=self.selected_status)
        if self.selected_class_id is not None:
            qs = qs.filter(target_class_id=self.selected_class_id)
        if self.selected_session_id is not None:
            qs = qs.filter(session_id=self.selected_session_id)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        all_apps = AdmissionApplication.objects.filter(institution_id=institution_id)
        counts = dict(
            all_apps.order_by()
            .values_list("status")
            .annotate(total=Count("id"))
        )
        class_summary = list(
            all_apps.order_by()
            .values("target_class__id", "target_class__name")
            .annotate(total=Count("id"))
            .order_by("-total", "target_class__name")
        )
        context.update(
            {
                "q": self.q,
                "selected_status": self.selected_status,
                "selected_class_id": self.selected_class_id,
                "selected_session_id": self.selected_session_id,
                "status_choices": ApplicationStatus.choices,
                "classes": Class.objects.filter(
                    institution_id=institution_id, status=ClassStatus.ACTIVE
                ).order_by("order", "name"),
                "sessions": Session.objects.filter(
                    institution_id=institution_id
                ).order_by("-start_date", "-id"),
                "kpi_new": counts.get(ApplicationStatus.NEW, 0),
                "kpi_under_review": counts.get(ApplicationStatus.UNDER_REVIEW, 0),
                "kpi_accepted": counts.get(ApplicationStatus.ACCEPTED, 0),
                "kpi_waitlisted": counts.get(ApplicationStatus.WAITLISTED, 0),
                "kpi_enrolled": counts.get(ApplicationStatus.ENROLLED, 0),
                "kpi_rejected": counts.get(ApplicationStatus.REJECTED, 0),
                "kpi_withdrawn": counts.get(ApplicationStatus.WITHDRAWN, 0),
                "total_applications": sum(counts.values()),
                "class_summary": class_summary,
                "can_manage": self.can_manage(),
            }
        )
        return context


class ApplicationCreateView(RoleRequiredMixin, FormView):
    template_name = "admissions/application_form.html"
    form_class = ApplicationForm
    module = "admissions"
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
        application = create_application(
            institution=self.request.institution,
            data=form.cleaned_data,
            actor=self.request.user,
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        messages.success(
            self.request,
            f"Application {application.application_number} created for {application.full_name}.",
        )
        return redirect("admissions:detail", pk=application.pk)


class ApplicationDetailView(RoleRequiredMixin, DetailView):
    model = AdmissionApplication
    template_name = "admissions/application_detail.html"
    context_object_name = "application"
    module = "admissions"

    def get_queryset(self):
        return AdmissionApplication.objects.filter(
            institution_id=self.request.institution_id
        ).select_related(
            "target_class",
            "session",
            "reviewed_by",
            "converted_student",
            "created_by",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        app = self.object
        context["can_manage"] = self.can_manage()
        if not app.is_converted:
            context["status_form"] = ApplicationStatusForm(
                initial={
                    "status": app.status,
                    "assessment_score": app.assessment_score,
                    "interview_date": app.interview_date,
                    "decision_notes": app.decision_notes,
                }
            )
        return context


class ApplicationUpdateView(RoleRequiredMixin, FormView):
    template_name = "admissions/application_form.html"
    form_class = ApplicationForm
    module = "admissions"
    module_action = "manage"

    def dispatch(self, request, *args, **kwargs):
        blocked = self.check_access(request)
        if blocked is not None:
            return blocked
        self.application = get_object_or_404(
            AdmissionApplication.objects.filter(
                institution_id=request.institution_id
            ),
            pk=kwargs["pk"],
        )
        if self.application.is_converted:
            messages.error(
                request,
                "Converted applications cannot be edited. Update the Student Profile instead.",
            )
            return redirect("admissions:detail", pk=self.application.pk)
        return FormView.dispatch(self, request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        return kwargs

    def get_initial(self):
        app = self.application
        return {
            "first_name": app.first_name,
            "middle_name": app.middle_name,
            "last_name": app.last_name,
            "gender": app.gender,
            "date_of_birth": app.date_of_birth,
            "previous_school": app.previous_school,
            "previous_class": app.previous_class,
            "father_name": app.father_name,
            "mother_name": app.mother_name,
            "guardian_name": app.guardian_name,
            "guardian_phone": app.guardian_phone,
            "guardian_email": app.guardian_email,
            "address": app.address,
            "target_class": app.target_class_id,
            "session": app.session_id,
            "application_date": app.application_date,
            "documents_checklist": app.documents_checklist,
            "notes": app.notes,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_edit"] = True
        context["application"] = self.application
        return context

    def form_valid(self, form):
        try:
            update_application(
                application=self.application,
                data=form.cleaned_data,
                actor=self.request.user,
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
        except ValidationError as exc:
            messages.error(self.request, exc.message if hasattr(exc, "message") else str(exc))
            return redirect("admissions:detail", pk=self.application.pk)
        messages.success(
            self.request,
            f"Updated application {self.application.application_number}.",
        )
        return redirect("admissions:detail", pk=self.application.pk)


class ApplicationStatusUpdateView(RoleRequiredMixin, View):
    module = "admissions"
    module_action = "manage"

    def post(self, request, pk):
        application = get_object_or_404(
            AdmissionApplication.objects.filter(
                institution_id=request.institution_id
            ),
            pk=pk,
        )
        form = ApplicationStatusForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Please provide a valid status and review details.")
            return redirect("admissions:detail", pk=application.pk)
        try:
            update_application_status(
                application=application,
                new_status=form.cleaned_data["status"],
                decision_notes=form.cleaned_data.get("decision_notes", ""),
                assessment_score=form.cleaned_data.get("assessment_score", ""),
                interview_date=form.cleaned_data.get("interview_date"),
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                request,
                f"Application status updated to {application.get_status_display()}.",
            )
        except ValidationError as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
        return redirect("admissions:detail", pk=application.pk)


class ApplicationConvertView(RoleRequiredMixin, FormView):
    template_name = "admissions/convert_to_student.html"
    form_class = ConvertToStudentForm
    module = "admissions"
    module_action = "manage"

    def dispatch(self, request, *args, **kwargs):
        blocked = self.check_access(request)
        if blocked is not None:
            return blocked
        self.application = get_object_or_404(
            AdmissionApplication.objects.filter(
                institution_id=request.institution_id
            ).select_related("target_class", "session"),
            pk=kwargs["pk"],
        )
        if self.application.is_converted:
            messages.info(
                request,
                f"Already enrolled as {self.application.converted_student.full_name}.",
            )
            return redirect("students:detail", pk=self.application.converted_student_id)
        if not self.application.can_convert:
            messages.error(
                request,
                "Only Accepted applications can be converted to students.",
            )
            return redirect("admissions:detail", pk=self.application.pk)
        return FormView.dispatch(self, request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        kwargs["application"] = self.application
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["application"] = self.application
        return context

    def form_valid(self, form):
        try:
            student = convert_application_to_student(
                application=self.application,
                klass=form.cleaned_data["klass"],
                session=form.cleaned_data["session"],
                term=form.cleaned_data["term"],
                date_of_admission=form.cleaned_data["date_of_admission"],
                fee_structure=form.cleaned_data.get("fee_structure"),
                assign_active_fee=bool(form.cleaned_data.get("assign_active_fee")),
                actor=self.request.user,
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
        except ValidationError as exc:
            messages.error(self.request, exc.message if hasattr(exc, "message") else str(exc))
            return self.form_invalid(form)
        messages.success(
            self.request,
            f"Enrolled {student.full_name} with admission number {student.admission_number}.",
        )
        return redirect("students:detail", pk=student.pk)
