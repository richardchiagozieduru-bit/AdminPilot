"""
Parents Directory views mounted at /parents/.

Permissions follow MODULE_ACCESS["parents"]:
  - Owner & Administrator: full view + manage (create/edit/link/unlink/merge/export)
  - Bursar: view + CSV export (sees children, classes, contact & balances)
  - Staff (Teachers): 403 excluded
"""

import csv

from django.contrib import messages
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.generic import DetailView, FormView, ListView, View

from academic.models import Class, ClassStatus
from core.mixins import RoleRequiredMixin
from core.permissions import has_module_access

from .models import Parent, Student, StudentEnrollment
from .parent_forms import ParentForm
from .parent_services import (
    _current_class_map,
    consolidate_institution_parents,
    get_parent_family_financials,
    link_student_to_parent,
    merge_parents,
    save_parent,
    unlink_student_from_parent,
)


def _filtered_parents_queryset(request, institution_id):
    qs = (
        Parent.objects.filter(institution_id=institution_id)
        .annotate(children_count=Count("children", distinct=True))
        .order_by("full_name", "id")
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(full_name__icontains=q)
            | Q(phone__icontains=q)
            | Q(email__icontains=q)
            | Q(address__icontains=q)
            | Q(children__first_name__icontains=q)
            | Q(children__last_name__icontains=q)
        ).distinct()

    family_size = (request.GET.get("family_size") or "all").strip()
    if family_size == "multi":
        qs = qs.filter(children_count__gte=2)
    elif family_size == "single":
        qs = qs.filter(children_count=1)

    raw_klass = (request.GET.get("klass") or "").strip()
    selected_klass_id = int(raw_klass) if raw_klass.isdigit() else None
    if selected_klass_id is not None:
        # Match parents with at least one child whose latest enrollment is in this class.
        latest_in_class = []
        all_en = (
            StudentEnrollment.objects.filter(institution_id=institution_id)
            .order_by("student_id", "-enrolled_at", "-pk")
            .values_list("student_id", "klass_id")
        )
        seen_students = set()
        for sid, kid in all_en:
            if sid in seen_students:
                continue
            seen_students.add(sid)
            if kid == selected_klass_id:
                latest_in_class.append(sid)
        qs = qs.filter(children__id__in=latest_in_class).distinct()

    return qs, q, family_size, selected_klass_id


class ParentListView(RoleRequiredMixin, ListView):
    """`GET /parents/` — Deduplicated parents/guardians directory."""

    model = Parent
    template_name = "parents/parent_list.html"
    context_object_name = "parents"
    module = "parents"
    paginate_by = 50

    def get_queryset(self):
        institution_id = self.request.institution_id
        consolidate_institution_parents(institution_id)
        qs, self.q, self.family_size, self.selected_klass_id = (
            _filtered_parents_queryset(self.request, institution_id)
        )
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        page_parents = list(context["parents"])
        parent_ids = [p.pk for p in page_parents]

        children_qs = list(
            Student.objects.filter(
                institution_id=institution_id, parent_id__in=parent_ids
            ).order_by("last_name", "first_name")
        )
        class_map = _current_class_map(institution_id, [c.pk for c in children_qs])
        children_by_parent = {}
        for c in children_qs:
            children_by_parent.setdefault(c.parent_id, []).append(
                {"student": c, "klass": class_map.get(c.pk)}
            )

        rows = [
            {
                "parent": p,
                "children_count": p.children_count,
                "children": children_by_parent.get(p.pk, []),
            }
            for p in page_parents
        ]

        all_parents_annotated = Parent.objects.filter(
            institution_id=institution_id
        ).annotate(cc=Count("children", distinct=True))
        context.update(
            {
                "rows": rows,
                "q": self.q,
                "family_size": self.family_size,
                "selected_klass_id": self.selected_klass_id,
                "active_classes": list(
                    Class.objects.filter(
                        institution_id=institution_id, status=ClassStatus.ACTIVE
                    ).order_by("order", "name")
                ),
                "total_parents": all_parents_annotated.count(),
                "multi_child_count": all_parents_annotated.filter(cc__gte=2).count(),
                "total_linked_students": Student.objects.filter(
                    institution_id=institution_id, parent__isnull=False
                ).count(),
                "can_manage": self.can_manage(),
                "query_string": self.request.GET.urlencode(),
            }
        )
        return context


class ParentDetailView(RoleRequiredMixin, DetailView):
    """`GET /parents/<pk>/` — Single parent profile with linked children & family balance."""

    model = Parent
    template_name = "parents/parent_detail.html"
    context_object_name = "parent"
    module = "parents"

    def get_queryset(self):
        return Parent.objects.filter(institution_id=self.request.institution_id)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id
        parent = self.object
        child_rows, total_outstanding = get_parent_family_financials(
            institution_id, parent
        )
        can_manage = self.can_manage()
        can_record_payment = has_module_access(self.request.user, "payments", "manage")
        from billing.models import FamilyPayment

        family_payments = list(
            FamilyPayment.objects.filter(
                institution_id=institution_id, parent=parent
            ).prefetch_related("child_payments")[:20]
        )
        context.update(
            {
                "child_rows": child_rows,
                "total_outstanding": total_outstanding,
                "can_manage": can_manage,
                "can_record_payment": can_record_payment,
                "family_payments": family_payments,
                "linkable_students": (
                    list(
                        Student.objects.filter(institution_id=institution_id)
                        .exclude(parent=parent)
                        .order_by("last_name", "first_name")[:200]
                    )
                    if can_manage
                    else []
                ),
                "merge_candidates": (
                    list(
                        Parent.objects.filter(institution_id=institution_id)
                        .exclude(pk=parent.pk)
                        .order_by("full_name")[:200]
                    )
                    if can_manage
                    else []
                ),
            }
        )
        return context


class ParentCreateView(RoleRequiredMixin, FormView):
    template_name = "parents/parent_form.html"
    form_class = ParentForm
    module = "parents"
    module_action = "manage"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_edit"] = False
        return context

    def form_valid(self, form):
        parent = save_parent(
            institution_id=self.request.institution_id,
            data=form.cleaned_data,
            actor=self.request.user,
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        messages.success(self.request, f"Parent record created for {parent.full_name}.")
        return redirect("parents:detail", pk=parent.pk)


class ParentUpdateView(RoleRequiredMixin, FormView):
    template_name = "parents/parent_form.html"
    form_class = ParentForm
    module = "parents"
    module_action = "manage"

    def dispatch(self, request, *args, **kwargs):
        blocked = self.check_access(request)
        if blocked is not None:
            return blocked
        self.parent = get_object_or_404(
            Parent.objects.filter(institution_id=request.institution_id),
            pk=kwargs["pk"],
        )
        return FormView.dispatch(self, request, *args, **kwargs)

    def get_initial(self):
        return {
            "full_name": self.parent.full_name,
            "phone": self.parent.phone,
            "email": self.parent.email,
            "address": self.parent.address,
            "notes": self.parent.notes,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_edit"] = True
        context["parent"] = self.parent
        return context

    def form_valid(self, form):
        save_parent(
            institution_id=self.request.institution_id,
            parent=self.parent,
            data=form.cleaned_data,
            sync_to_children=bool(form.cleaned_data.get("sync_to_children")),
            actor=self.request.user,
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        messages.success(self.request, f"Updated parent profile for {self.parent.full_name}.")
        return redirect("parents:detail", pk=self.parent.pk)


class ParentLinkStudentView(RoleRequiredMixin, View):
    module = "parents"
    module_action = "manage"

    def post(self, request, pk):
        parent = get_object_or_404(
            Parent.objects.filter(institution_id=request.institution_id), pk=pk
        )
        raw_sid = (request.POST.get("student_id") or "").strip()
        if not raw_sid.isdigit():
            messages.error(request, "Select a valid student to link.")
            return redirect("parents:detail", pk=parent.pk)
        student = get_object_or_404(
            Student.objects.filter(institution_id=request.institution_id),
            pk=int(raw_sid),
        )
        link_student_to_parent(
            institution_id=request.institution_id,
            parent=parent,
            student=student,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(request, f"Linked {student.full_name} to {parent.full_name}.")
        return redirect("parents:detail", pk=parent.pk)


class ParentUnlinkStudentView(RoleRequiredMixin, View):
    module = "parents"
    module_action = "manage"

    def post(self, request, pk, student_id):
        parent = get_object_or_404(
            Parent.objects.filter(institution_id=request.institution_id), pk=pk
        )
        student = get_object_or_404(
            Student.objects.filter(institution_id=request.institution_id),
            pk=student_id,
        )
        unlink_student_from_parent(
            institution_id=request.institution_id,
            parent=parent,
            student=student,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        messages.success(request, f"Unlinked {student.full_name} from {parent.full_name}.")
        return redirect("parents:detail", pk=parent.pk)


class ParentMergeView(RoleRequiredMixin, View):
    module = "parents"
    module_action = "manage"

    def post(self, request, pk):
        target_parent = get_object_or_404(
            Parent.objects.filter(institution_id=request.institution_id), pk=pk
        )
        raw_src = (request.POST.get("source_parent_id") or "").strip()
        if not raw_src.isdigit():
            messages.error(request, "Select a duplicate parent record to merge.")
            return redirect("parents:detail", pk=target_parent.pk)
        source_parent = get_object_or_404(
            Parent.objects.filter(institution_id=request.institution_id),
            pk=int(raw_src),
        )
        try:
            moved = merge_parents(
                institution_id=request.institution_id,
                source_parent=source_parent,
                target_parent=target_parent,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                f"Merged duplicate record into {target_parent.full_name} ({moved} student(s) moved).",
            )
        return redirect("parents:detail", pk=target_parent.pk)


class ParentExportCSVView(RoleRequiredMixin, View):
    module = "parents"

    def get(self, request, *args, **kwargs):
        institution_id = request.institution_id
        consolidate_institution_parents(institution_id)
        qs, _q, _fs, _kid = _filtered_parents_queryset(request, institution_id)
        parents = list(qs)
        parent_ids = [p.pk for p in parents]
        children_qs = list(
            Student.objects.filter(
                institution_id=institution_id, parent_id__in=parent_ids
            ).order_by("last_name", "first_name")
        )
        class_map = _current_class_map(institution_id, [c.pk for c in children_qs])
        children_by_parent = {}
        for c in children_qs:
            children_by_parent.setdefault(c.parent_id, []).append(c)

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="parents_directory.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "Parent Name",
                "Phone",
                "Email",
                "Address",
                "Children Count",
                "Linked Students",
                "Classes",
            ]
        )
        for p in parents:
            kids = children_by_parent.get(p.pk, [])
            classes = sorted(
                {class_map[k.pk].name for k in kids if k.pk in class_map}
            )
            writer.writerow(
                [
                    p.full_name,
                    p.phone,
                    p.email,
                    p.address,
                    len(kids),
                    "; ".join(k.full_name for k in kids),
                    "; ".join(classes),
                ]
            )
        return response
