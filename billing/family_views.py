"""
Family Payment views: list, create (with sibling split & Option A advance credit),
detail, printable combined receipt, and atomic reversal.

All routes use module = "payments" (Owner, Administrator, Bursar allowed;
Staff excluded with 403).
"""

import datetime
from decimal import Decimal, InvalidOperation
import logging

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import DatabaseError, models
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.generic import DetailView, FormView, ListView, TemplateView

from core.mixins import RoleRequiredMixin, TenantScopedQuerysetMixin
from students.models import Parent
from students.parent_services import (
    consolidate_institution_parents,
    get_parent_family_financials,
)

from .family_services import (
    ALLOWED_FAMILY_METHODS,
    FAMILY_METHOD_CHOICES,
    get_parent_payable_assignments,
    record_family_payment,
    reverse_family_payment,
)
from .forms import PaymentReversalForm
from .models import FamilyPayment, PaymentStatus, StudentFeeAssignment

logger = logging.getLogger(__name__)


def _parse_money(raw_val, label="amount"):
    cleaned = str(raw_val or "").strip().replace(",", "")
    if not cleaned:
        return Decimal("0.00")
    try:
        val = Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Enter a valid numeric {label}.") from exc
    if val < Decimal("0.00"):
        raise ValidationError(f"{label.capitalize()} cannot be negative.")
    return val


def _build_child_payment_rows(family_payment):
    """Build enriched rows for detail and receipt templates."""
    child_payments = list(
        family_payment.child_payments.select_related(
            "assignment__student",
            "assignment__fee_structure",
            "assignment__fee_structure__klass",
            "assignment__fee_structure__term",
            "receipt",
        )
        .prefetch_related(
            "credit_transactions",
            "assignment__payments__credit_transactions",
            "assignment__applied_credits",
        )
        .order_by("assignment__student__last_name", "assignment__student__first_name", "id")
    )
    rows = []
    total_credit_created = Decimal("0.00")
    for p in child_payments:
        credit_created = sum(
            (ct.amount for ct in p.credit_transactions.all() if ct.amount > Decimal("0.00")),
            Decimal("0.00"),
        )
        total_credit_created += credit_created
        fee_applied = max(Decimal("0.00"), p.amount - credit_created)
        rows.append(
            {
                "payment": p,
                "student": p.assignment.student,
                "klass": p.assignment.fee_structure.klass,
                "fee_structure": p.assignment.fee_structure,
                "receipt": getattr(p, "receipt", None),
                "amount": p.amount,
                "fee_applied": fee_applied,
                "credit_created": credit_created,
                "remaining_balance": p.assignment.outstanding_balance,
            }
        )
    return rows, total_credit_created


class FamilyPaymentListView(
    RoleRequiredMixin, TenantScopedQuerysetMixin, ListView
):
    """`GET /family-payments/` — list all umbrella family payments."""

    model = FamilyPayment
    template_name = "billing/family_payment_list.html"
    context_object_name = "family_payments"
    module = "payments"
    paginate_by = 50

    def get_queryset(self):
        qs = (
            super()
            .get_queryset()
            .select_related("parent", "recorded_by")
            .annotate(children_count=Count("child_payments", distinct=True))
            .order_by("-payment_date", "-created_at", "-id")
        )
        q = (self.request.GET.get("q") or "").strip()
        date_from = (self.request.GET.get("date_from") or "").strip()
        date_to = (self.request.GET.get("date_to") or "").strip()
        method = (self.request.GET.get("method") or "").strip()
        status = (self.request.GET.get("status") or "").strip()

        if q:
            qs = qs.filter(
                Q(parent__full_name__icontains=q)
                | Q(parent__phone__icontains=q)
                | Q(receipt_number__icontains=q)
                | Q(reference__icontains=q)
            )
        if date_from:
            try:
                qs = qs.filter(payment_date__gte=datetime.date.fromisoformat(date_from))
            except ValueError:
                pass
        if date_to:
            try:
                qs = qs.filter(payment_date__lte=datetime.date.fromisoformat(date_to))
            except ValueError:
                pass
        if method:
            qs = qs.filter(method=method)
        if status:
            qs = qs.filter(status=status)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filtered_qs = self.get_queryset()
        context.update(
            {
                "can_manage": self.can_manage(),
                "method_choices": FAMILY_METHOD_CHOICES,
                "status_choices": PaymentStatus.choices,
                "selected_q": self.request.GET.get("q", ""),
                "selected_date_from": self.request.GET.get("date_from", ""),
                "selected_date_to": self.request.GET.get("date_to", ""),
                "selected_method": self.request.GET.get("method", ""),
                "selected_status": self.request.GET.get("status", ""),
                "total_collected": (
                    filtered_qs.filter(status=PaymentStatus.ACTIVE)
                    .order_by()
                    .aggregate(total=models.Sum("total_amount"))["total"]
                    or Decimal("0.00")
                ),
                "total_count": filtered_qs.count(),
            }
        )
        return context


class FamilyPaymentCreateView(RoleRequiredMixin, TemplateView):
    """`GET/POST /family-payments/add/` and `/parents/<parent_id>/family-payment/`."""

    template_name = "billing/family_payment_form.html"
    module = "payments"
    module_action = "manage"

    def _resolve_parent(self, request, kwargs):
        institution_id = request.institution_id
        raw_parent_id = (
            kwargs.get("parent_id")
            or request.POST.get("parent_id")
            or request.GET.get("parent_id")
        )
        if raw_parent_id and str(raw_parent_id).strip().isdigit():
            return get_object_or_404(
                Parent.objects.filter(institution_id=institution_id),
                pk=int(str(raw_parent_id).strip()),
            )
        return None

    def _base_context(self, request, selected_parent, posted=None):
        institution_id = request.institution_id
        consolidate_institution_parents(institution_id)
        parents_list = list(
            Parent.objects.filter(institution_id=institution_id)
            .annotate(children_count=Count("children", distinct=True))
            .filter(children_count__gte=1)
            .order_by("full_name", "id")
        )

        payable_rows = []
        total_family_outstanding = Decimal("0.00")
        if selected_parent is not None:
            payable_rows = get_parent_payable_assignments(institution_id, selected_parent)
            total_family_outstanding = sum(
                (r["outstanding"] for r in payable_rows), Decimal("0.00")
            )
            for row in payable_rows:
                key = f"split_{row['assignment'].pk}"
                row["submitted_amount"] = (posted or {}).get(key, "")

        today_str = timezone.localdate().isoformat()
        return {
            "parents_list": parents_list,
            "selected_parent": selected_parent,
            "payable_rows": payable_rows,
            "total_family_outstanding": total_family_outstanding,
            "method_choices": FAMILY_METHOD_CHOICES,
            "form_total_amount": (posted or {}).get("total_amount", ""),
            "form_payment_date": (posted or {}).get("payment_date", today_str),
            "form_method": (posted or {}).get("method", "transfer"),
            "form_reference": (posted or {}).get("reference", ""),
            "form_notes": (posted or {}).get("notes", ""),
        }

    def get(self, request, *args, **kwargs):
        selected_parent = self._resolve_parent(request, kwargs)
        context = self._base_context(request, selected_parent)
        return self.render_to_response(context)

    def post(self, request, *args, **kwargs):
        institution_id = request.institution_id
        selected_parent = self._resolve_parent(request, kwargs)
        if selected_parent is None:
            messages.error(request, "Please select a parent/family first.")
            return self.render_to_response(
                self._base_context(request, None, posted=request.POST)
            )

        try:
            total_amount = _parse_money(request.POST.get("total_amount"), "total amount")
            if total_amount <= Decimal("0.00"):
                raise ValidationError("Total family payment amount must be greater than zero.")

            raw_date = (request.POST.get("payment_date") or "").strip()
            try:
                payment_date = datetime.date.fromisoformat(raw_date)
            except ValueError as exc:
                raise ValidationError("Enter a valid payment date.") from exc

            method = (request.POST.get("method") or "").strip()
            if method not in ALLOWED_FAMILY_METHODS:
                raise ValidationError("Select a valid payment method.")

            reference = (request.POST.get("reference") or "").strip()
            notes = (request.POST.get("notes") or "").strip()

            payable_assignments = {
                str(a.pk): a
                for a in StudentFeeAssignment.objects.filter(
                    institution_id=institution_id,
                    student__parent=selected_parent,
                ).select_related("student", "fee_structure")
            }

            splits = []
            for key, raw_val in request.POST.items():
                if not key.startswith("split_"):
                    continue
                assignment_id = key[len("split_"):]
                split_amt = _parse_money(raw_val, "split amount")
                if split_amt <= Decimal("0.00"):
                    continue
                assignment = payable_assignments.get(assignment_id)
                if assignment is None:
                    raise ValidationError("One or more fee assignments are invalid for this family.")
                splits.append({"assignment": assignment, "amount": split_amt})

            family_payment = record_family_payment(
                institution_id=institution_id,
                parent=selected_parent,
                total_amount=total_amount,
                payment_date=payment_date,
                method=method,
                splits=splits,
                reference=reference,
                notes=notes,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                request,
                f"Family payment of ₦{family_payment.total_amount:,.2f} recorded — "
                f"receipt {family_payment.receipt_number}.",
            )
            return redirect("billing:family_payment_receipt", pk=family_payment.pk)
        except ValidationError as exc:
            err_msg = exc.message if hasattr(exc, "message") else "; ".join(exc.messages)
            messages.error(request, err_msg)
            return self.render_to_response(
                self._base_context(request, selected_parent, posted=request.POST)
            )
        except DatabaseError:
            logger.exception("Family payment recording failed")
            messages.error(
                request,
                "Something went wrong recording the family payment. Please try again.",
            )
            return self.render_to_response(
                self._base_context(request, selected_parent, posted=request.POST)
            )


class FamilyPaymentDetailView(
    RoleRequiredMixin, TenantScopedQuerysetMixin, DetailView
):
    """`GET /family-payments/<pk>/` — breakdown of a family payment."""

    model = FamilyPayment
    template_name = "billing/family_payment_detail.html"
    context_object_name = "family_payment"
    module = "payments"

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .select_related("parent", "recorded_by")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        child_rows, total_credit_created = _build_child_payment_rows(self.object)
        _family_rows, family_outstanding = get_parent_family_financials(
            self.request.institution_id, self.object.parent
        )
        context.update(
            {
                "can_manage": self.can_manage(),
                "child_rows": child_rows,
                "total_credit_created": total_credit_created,
                "family_outstanding": family_outstanding,
            }
        )
        return context


class FamilyPaymentReceiptView(
    RoleRequiredMixin, TenantScopedQuerysetMixin, DetailView
):
    """`GET /family-payments/<pk>/receipt/` — combined printable family receipt."""

    model = FamilyPayment
    template_name = "billing/family_payment_receipt.html"
    context_object_name = "family_payment"
    module = "receipts"

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .select_related("parent", "institution", "recorded_by")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        child_rows, total_credit_created = _build_child_payment_rows(self.object)
        _family_rows, family_outstanding = get_parent_family_financials(
            self.request.institution_id, self.object.parent
        )
        context.update(
            {
                "institution": self.object.institution,
                "parent": self.object.parent,
                "child_rows": child_rows,
                "total_credit_created": total_credit_created,
                "family_outstanding": family_outstanding,
            }
        )
        return context


class FamilyPaymentReverseView(RoleRequiredMixin, FormView):
    """`GET/POST /family-payments/<pk>/reverse/` — atomic reversal of all linked splits."""

    template_name = "billing/family_payment_reverse.html"
    form_class = PaymentReversalForm
    module = "payments"
    module_action = "manage"

    def dispatch(self, request, *args, **kwargs):
        blocked = self.check_access(request)
        if blocked is not None:
            return blocked
        self.family_payment = get_object_or_404(
            FamilyPayment.objects.filter(
                institution_id=request.institution_id
            ).select_related("parent"),
            pk=kwargs["pk"],
        )
        return FormView.dispatch(self, request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        child_rows, total_credit_created = _build_child_payment_rows(self.family_payment)
        context.update(
            {
                "family_payment": self.family_payment,
                "child_rows": child_rows,
                "total_credit_created": total_credit_created,
            }
        )
        return context

    def form_valid(self, form):
        try:
            reverse_family_payment(
                family_payment=self.family_payment,
                reason=form.cleaned_data["reversal_reason"],
                actor=self.request.user,
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                self.request,
                f"Family payment {self.family_payment.receipt_number} and all linked child payments reversed.",
            )
            return redirect("billing:family_payment_detail", pk=self.family_payment.pk)
        except ValidationError as exc:
            err_msg = exc.message if hasattr(exc, "message") else "; ".join(exc.messages)
            messages.error(self.request, err_msg)
            return self.form_invalid(form)
        except DatabaseError:
            logger.exception("Family payment reversal failed")
            messages.error(
                self.request,
                "Something went wrong reversing the family payment.",
            )
            return self.form_invalid(form)
