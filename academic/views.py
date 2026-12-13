"""
Academic structure views: the Class list and its CRUD, plus the ongoing
Session/Term screen.

Class deactivation is the one rule worth reading before editing this file: it is
allowed while students are still enrolled. Deactivating a class means "stop
putting new students in here", not "this class never happened" — its historical
enrollments, fee assignments and receipts all keep pointing at it
(docs/03_Views_and_Endpoints.md, /classes/<id>/deactivate/). Nothing here should
start refusing deactivation because a class is occupied, and nothing should
cascade a delete from it.
"""

import logging

from django.contrib import messages
from django.db import DatabaseError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.views.generic import (
    CreateView,
    DetailView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)

from core.mixins import AuditedFormMixin, RoleRequiredMixin, TenantScopedQuerysetMixin
from core.permissions import has_module_access
from core.services import write_audit_log
from students.models import StudentEnrollment, StudentStatus

from .forms import ClassForm, SessionForm, TermForm
from .models import Class, ClassStatus, Session, Term
from .services import set_current_session, set_current_term

logger = logging.getLogger(__name__)


class ClassListView(RoleRequiredMixin, TenantScopedQuerysetMixin, ListView):
    """`/classes/` — list with the current student count per class.

    A Bursar reaches this read-only: "classes" grants view to every role and
    manage to Owner/Administrator, so the mixin lets a Bursar in and
    `can_manage` keeps the edit controls out of their page.
    """

    model = Class
    template_name = "academic/class_list.html"
    context_object_name = "classes"
    module = "classes"

    def get_queryset(self):
        queryset = super().get_queryset()
        session = Session.objects.filter(is_current=True).first()
        if session is None:
            term = Term.objects.filter(is_current=True).first()
            if term:
                session = term.session

        if session is None:
            # No current session means no enrollment belongs to the current academic year,
            # so the queryset is not annotated and shows 0.
            return queryset

        classes_list = list(queryset)
        latest_class_by_student = {}
        for student_id, klass_id in (
            StudentEnrollment.objects.filter(
                session=session,
                student__status=StudentStatus.ACTIVE,
            )
            .order_by("student_id", "-enrolled_at", "-pk")
            .values_list("student_id", "klass_id")
        ):
            if student_id not in latest_class_by_student:
                latest_class_by_student[student_id] = klass_id

        counts_by_class = {}
        for klass_id in latest_class_by_student.values():
            counts_by_class[klass_id] = counts_by_class.get(klass_id, 0) + 1

        for klass in classes_list:
            klass.student_count = counts_by_class.get(klass.pk, 0)
        return classes_list

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        current_session = Session.objects.filter(is_current=True).first()
        current_term = Term.objects.filter(is_current=True).first()
        if not current_session and current_term:
            current_session = current_term.session
        context["current_session"] = current_session
        context["current_term"] = current_term
        context["can_manage"] = self.can_manage()
        context["active_count"] = sum(
            1 for klass in context["classes"] if klass.status == ClassStatus.ACTIVE
        )
        return context


class ClassDetailView(RoleRequiredMixin, TenantScopedQuerysetMixin, DetailView):
    """`/classes/<id>/` — class hub showing enrolled students, fee structures, and actions."""

    model = Class
    template_name = "academic/class_detail.html"
    context_object_name = "klass"
    module = "classes"

    def get_context_data(self, **kwargs):
        from billing.models import FeeStructure
        from students.models import StudentEnrollment, StudentStatus

        context = super().get_context_data(**kwargs)
        klass = self.object
        current_term = Term.objects.filter(
            institution_id=self.request.institution_id, is_current=True
        ).first()
        current_session = Session.objects.filter(
            institution_id=self.request.institution_id, is_current=True
        ).first()
        if not current_session and current_term:
            current_session = current_term.session

        unique_enrollments = []
        if current_session:
            latest_by_student = {}
            for enr in (
                StudentEnrollment.unscoped.filter(
                    institution_id=self.request.institution_id,
                    student__status=StudentStatus.ACTIVE,
                    session=current_session,
                )
                .select_related("student", "session", "term")
                .order_by("student_id", "-enrolled_at", "-pk")
            ):
                if enr.student_id not in latest_by_student:
                    latest_by_student[enr.student_id] = enr
            unique_enrollments = sorted(
                (enr for enr in latest_by_student.values() if enr.klass_id == klass.pk),
                key=lambda e: (e.student.last_name or "", e.student.first_name or ""),
            )

        context["enrollments"] = unique_enrollments
        context["student_count"] = len(unique_enrollments)
        context["current_term"] = current_term
        context["current_session"] = current_session
        context["fee_structures"] = (
            FeeStructure.objects.filter(
                institution_id=self.request.institution_id, klass=klass
            )
            .select_related("session", "term")
            .order_by("-created_at")
        )
        context["can_manage"] = self.can_manage()
        context["can_manage_fees"] = has_module_access(
            self.request.user, "fee_structures", "manage"
        )
        return context



class ClassFormKwargsMixin:
    """ClassForm needs the institution for its per-institution name check."""

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_create_teacher"] = has_module_access(
            self.request.user, "users", "manage"
        )
        return context


class ClassCreateView(
    RoleRequiredMixin, ClassFormKwargsMixin, AuditedFormMixin, CreateView
):
    """`/classes/add/`."""

    model = Class
    form_class = ClassForm
    template_name = "academic/class_form.html"
    module = "classes"
    module_action = "manage"
    success_url = reverse_lazy("academic:class_list")
    audit_action = "class.created"

    def audit_summary(self, obj):
        return f"Added class {obj.name}"

    def form_valid(self, form):
        form.instance.institution_id = self.request.institution_id
        with transaction.atomic():
            response = super().form_valid(form)
            self.log_audit(self.object)
        messages.success(self.request, f"Class “{self.object.name}” added.")
        return response


class ClassUpdateView(
    RoleRequiredMixin,
    ClassFormKwargsMixin,
    AuditedFormMixin,
    TenantScopedQuerysetMixin,
    UpdateView,
):
    """`/classes/<id>/edit/` — name, order, status."""

    model = Class
    form_class = ClassForm
    template_name = "academic/class_form.html"
    context_object_name = "klass"
    module = "classes"
    module_action = "manage"
    success_url = reverse_lazy("academic:class_list")
    audit_action = "class.updated"

    def audit_summary(self, obj):
        return f"Updated class {obj.name}"

    def form_valid(self, form):
        changed = list(form.changed_data)
        with transaction.atomic():
            response = super().form_valid(form)
            if changed:
                self.log_audit(self.object, detail={"fields": changed})
        if changed:
            messages.success(self.request, f"Class “{self.object.name}” updated.")
        return response


class ClassStatusChangeView(RoleRequiredMixin, View):
    """Shared body of deactivate and reactivate.

    POST only, both of them: a state change reachable by GET can be triggered by
    a link prefetch or a crawler following the page.
    """

    module = "classes"
    module_action = "manage"
    target_status = None
    audit_action = None

    def post(self, request, pk):
        klass = get_object_or_404(
            Class.objects.filter(institution_id=request.institution_id), pk=pk
        )

        if klass.status == self.target_status:
            messages.info(request, self.already_message(klass))
            return redirect("academic:class_list")

        try:
            with transaction.atomic():
                klass.status = self.target_status
                klass.save(update_fields=["status"])
                write_audit_log(
                    institution_id=request.institution_id,
                    actor=request.user,
                    action=self.audit_action,
                    summary=self.audit_summary(klass),
                    target_type="Class",
                    target_id=klass.pk,
                    ip_address=request.META.get("REMOTE_ADDR"),
                )
        except DatabaseError:
            # CLAUDE.md: log server-side, hand back something generic.
            logger.exception("Class status change failed for class %s", pk)
            messages.error(
                request,
                "Something went wrong updating that class. Please try again.",
            )
            return redirect("academic:class_list")

        messages.success(request, self.done_message(klass))
        return redirect("academic:class_list")


class ClassDeactivateView(ClassStatusChangeView):
    """`/classes/<id>/deactivate/`.

    Enrolled students are not a reason to refuse — see the module docstring.
    """

    target_status = ClassStatus.INACTIVE
    audit_action = "class.deactivated"

    def already_message(self, klass):
        return f"“{klass.name}” is already inactive."

    def audit_summary(self, klass):
        return f"Deactivated class {klass.name}"

    def done_message(self, klass):
        return (
            f"“{klass.name}” is now inactive. Students already in it keep their "
            f"records — it just won't be offered for new enrollments."
        )


class ClassReactivateView(ClassStatusChangeView):
    """`/classes/<id>/reactivate/`.

    Not a row in docs/03_Views_and_Endpoints.md's table, but ClassUpdateView
    already lists `status` among its editable fields, so reactivation is reachable
    with or without this. Having it as its own POST means it carries an audit
    entry naming the operation, rather than showing up as a generic field edit.
    """

    target_status = ClassStatus.ACTIVE
    audit_action = "class.reactivated"

    def already_message(self, klass):
        return f"“{klass.name}” is already active."

    def audit_summary(self, klass):
        return f"Reactivated class {klass.name}"

    def done_message(self, klass):
        return f"“{klass.name}” is active again."


class ClassDeleteView(RoleRequiredMixin, TenantScopedQuerysetMixin, View):
    """`/classes/<id>/delete/` — delete an empty class (0 enrollments and 0 fee structures)."""

    template_name = "academic/class_confirm_delete.html"
    module = "classes"
    module_action = "manage"

    def get_object(self):
        return get_object_or_404(
            Class.objects.filter(institution_id=self.request.institution_id),
            pk=self.kwargs["pk"],
        )

    def get(self, request, *args, **kwargs):
        klass = self.get_object()
        enrollment_count = klass.enrollments.count()
        fee_structure_count = klass.fee_structures.count()
        attendance_register_count = klass.attendance_registers.count()
        is_deletable = (
            enrollment_count == 0
            and fee_structure_count == 0
            and attendance_register_count == 0
        )

        context = {
            "klass": klass,
            "enrollment_count": enrollment_count,
            "fee_structure_count": fee_structure_count,
            "attendance_register_count": attendance_register_count,
            "is_deletable": is_deletable,
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        klass = self.get_object()
        class_name = klass.name
        enrollment_count = klass.enrollments.count()
        fee_structure_count = klass.fee_structures.count()
        attendance_register_count = klass.attendance_registers.count()

        if enrollment_count > 0 or fee_structure_count > 0 or attendance_register_count > 0:
            messages.error(
                request,
                f"Cannot delete class “{class_name}” because it has "
                f"{enrollment_count} student enrollment(s), {fee_structure_count} fee structure(s), "
                f"and {attendance_register_count} attendance register(s). "
                f"Deactivate the class instead to preserve historical records.",
            )
            return redirect("academic:class_detail", pk=klass.pk)

        try:
            with transaction.atomic():
                write_audit_log(
                    institution_id=request.institution_id,
                    actor=request.user,
                    action="class.deleted",
                    summary=f"Deleted empty class {class_name}",
                    target_type="Class",
                    target_id=klass.pk,
                    ip_address=request.META.get("REMOTE_ADDR"),
                )
                klass.delete()

            messages.success(request, f"Class “{class_name}” was deleted.")
            return redirect("academic:class_list")
        except DatabaseError:
            logger.exception("Failed to delete class %s", klass.pk)
            messages.error(
                request,
                "Something went wrong deleting the class. Please try again.",
            )
            return redirect("academic:class_detail", pk=klass.pk)


class AcademicStructureView(RoleRequiredMixin, TemplateView):
    """`/settings/academic/` — ongoing Session and Term creation. Owner only.

    One URL taking GET and POST, as the endpoint table specifies, with three POST
    actions distinguished by an `action` field in the submitted data. They all
    operate on the same small object graph this page is already showing, so
    splitting them across URLs would only mean three templates rendering the same
    list.
    """

    template_name = "academic/structure.html"
    module = "academic_structure"
    module_action = "manage"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        open_form = self.request.GET.get("open_form")
        new_session_id = self.request.GET.get("new_session_id")
        session_id_param = self.request.GET.get("session_id") or new_session_id
        if open_form and "open_form" not in context:
            context["open_form"] = open_form

        if new_session_id and new_session_id.isdigit():
            new_session = Session.objects.filter(
                institution_id=self.request.institution_id, pk=int(new_session_id)
            ).first()
            if new_session:
                context["new_session"] = new_session

        context.setdefault("session_form", self.build_session_form())
        context.setdefault("term_form", self.build_term_form(session_id=session_id_param))
        context["sessions"] = Session.objects.filter(
            institution_id=self.request.institution_id
        ).prefetch_related("terms")
        context["current_session"] = Session.objects.filter(
            institution_id=self.request.institution_id, is_current=True
        ).first()
        context["current_term"] = Term.objects.filter(
            institution_id=self.request.institution_id, is_current=True
        ).first()
        context["selected_session_id"] = session_id_param or ""
        return context

    def build_session_form(self, data=None):
        return SessionForm(data=data, institution_id=self.request.institution_id)

    def build_term_form(self, data=None, session_id=None):
        initial = {}
        if session_id:
            initial["session"] = session_id
        elif self.request.GET.get("session_id"):
            initial["session"] = self.request.GET.get("session_id")
        elif self.request.GET.get("new_session_id"):
            initial["session"] = self.request.GET.get("new_session_id")
        return TermForm(data=data, initial=initial, institution_id=self.request.institution_id)

    def post(self, request, *args, **kwargs):
        handler = {
            "add_session": self.add_session,
            "add_term": self.add_term,
            "set_current_term": self.mark_current_term,
            "set_current_session": self.mark_current_session,
        }.get(request.POST.get("action"))

        if handler is None:
            messages.error(request, "Unrecognised action.")
            return redirect("academic:structure")
        return handler(request)

    def add_session(self, request):
        form = self.build_session_form(request.POST)
        if not form.is_valid():
            return self.render_to_response(
                self.get_context_data(session_form=form, open_form="session")
            )

        with transaction.atomic():
            session = form.save(commit=False)
            session.institution_id = request.institution_id
            session.save()
            write_audit_log(
                institution_id=request.institution_id,
                actor=request.user,
                action="session.created",
                summary=f"Created session {session.name}",
                target_type="Session",
                target_id=session.pk,
                ip_address=request.META.get("REMOTE_ADDR"),
            )

        # Deliberately not made current. A school entering next year's session in
        # March is still teaching this year's, and moving the dashboard's term
        # under them as a side effect of adding a row would be wrong.
        messages.success(
            request,
            f"Session “{session.name}” created! Now add its terms (e.g. First Term, Second Term) below.",
        )
        return redirect(f"{reverse('academic:structure')}?new_session_id={session.pk}&open_form=term#term-form-card")

    def add_term(self, request):
        form = self.build_term_form(request.POST)
        if not form.is_valid():
            return self.render_to_response(
                self.get_context_data(term_form=form, open_form="term")
            )

        with transaction.atomic():
            term = form.save(commit=False)
            term.institution_id = request.institution_id
            term.save()
            write_audit_log(
                institution_id=request.institution_id,
                actor=request.user,
                action="term.created",
                summary=f"Created term {term.name} in {term.session.name}",
                target_type="Term",
                target_id=term.pk,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        messages.success(request, f"Term “{term.name}” added to {term.session.name}.")
        return redirect("academic:structure")

    def mark_current_term(self, request):
        term_id = (request.POST.get("term_id") or "").strip()
        if not term_id.isdigit():
            messages.error(request, "Invalid term selected.")
            return redirect("academic:structure")
        term = get_object_or_404(
            Term.objects.filter(institution_id=request.institution_id).select_related(
                "session"
            ),
            pk=int(term_id),
        )
        set_current_term(
            request.institution_id,
            term,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(request, f"{term.session.name} — {term.name} is now current.")
        return redirect("academic:structure")

    def mark_current_session(self, request):
        session_id = (request.POST.get("session_id") or "").strip()
        if not session_id.isdigit():
            messages.error(request, "Invalid session selected.")
            return redirect("academic:structure")
        session = get_object_or_404(
            Session.objects.filter(institution_id=request.institution_id),
            pk=int(session_id),
        )
        set_current_session(
            request.institution_id,
            session,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(request, f"“{session.name}” is now the current session.")
        return redirect("academic:structure")
