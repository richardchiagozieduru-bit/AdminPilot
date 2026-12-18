"""
Fees, payments, receipts, the credit ledger, and line-item allocations.

The core invariant (docs/02_Database.md): fee_structures.locked flips to true
the moment the first payment lands on any of its student assignments. After
that the only way to change an amount is a StudentFeeAssignment adjustment
(reason required, audit-logged) — never an edit of the shared structure.

Amounts are Decimal throughout; money is never stored as float.
"""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from academic.models import Class, Session, Term
from core.models import TenantScopedModel
from students.models import Parent, Student


class MasterFeePackage(TenantScopedModel):
    """A reusable master fee package blueprint (e.g. Junior Secondary Standard Package)."""

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    total_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "master_fee_packages"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.name} (₦{self.total_amount})"

    def recalculate_total(self):
        total = self.items.aggregate(total=models.Sum("amount"))["total"] or Decimal("0.00")
        if self.total_amount != total:
            self.total_amount = total
            self.save(update_fields=["total_amount", "updated_at"])


class MasterFeePackageItem(TenantScopedModel):
    """One line item under a MasterFeePackage."""

    package = models.ForeignKey(
        MasterFeePackage, on_delete=models.CASCADE, related_name="items"
    )
    name = models.CharField(max_length=100)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    is_mandatory = models.BooleanField(default=True)

    class Meta:
        db_table = "master_fee_package_items"
        ordering = ("id",)

    def __str__(self):
        return f"{self.name} — {self.amount}"


class FeeStructure(TenantScopedModel):
    """A class-wide fee package for one session/term, with itemized lines."""

    name = models.CharField(max_length=100)
    klass = models.ForeignKey(
        Class, on_delete=models.PROTECT, related_name="fee_structures"
    )
    session = models.ForeignKey(
        Session, on_delete=models.PROTECT, related_name="fee_structures"
    )
    term = models.ForeignKey(
        Term, on_delete=models.PROTECT, related_name="fee_structures"
    )
    template = models.ForeignKey(
        MasterFeePackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="applied_structures",
    )
    # Cached sum of items, recalculated on write only while unlocked — that
    # logic lives in the service layer (docs/02_Database.md CR-002).
    total_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    locked = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "fee_structures"
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.name} ({self.klass.name})"


class FeeStructureItem(TenantScopedModel):
    """One line (tuition, PTA, exam fee, transport, ...) under a FeeStructure."""

    fee_structure = models.ForeignKey(
        FeeStructure, on_delete=models.CASCADE, related_name="items"
    )
    name = models.CharField(max_length=100)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    is_mandatory = models.BooleanField(default=True)

    class Meta:
        db_table = "fee_structure_items"
        ordering = ("id",)

    def __str__(self):
        return f"{self.name} — {self.amount}"


class StudentFeeAssignment(TenantScopedModel):
    """The student-specific version of a FeeStructure.

    amount_due starts at the structure total and is adjusted per-student for
    waivers; adjustment_reason is required once it diverges (audit-logged by
    the service).
    """

    student = models.ForeignKey(
        Student, on_delete=models.PROTECT, related_name="fee_assignments"
    )
    fee_structure = models.ForeignKey(
        FeeStructure, on_delete=models.PROTECT, related_name="assignments"
    )
    amount_due = models.DecimalField(max_digits=12, decimal_places=2)
    adjustment_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    adjusted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "student_fee_assignments"
        ordering = ("-created_at",)
        indexes = [
            models.Index(
                fields=("student", "fee_structure"),
                name="ix_fee_assignment_student",
            )
        ]

    def __str__(self):
        try:
            student_str = f"{self.student.full_name} ({self.student.admission_number})"
        except Exception:
            student_str = f"Student #{self.student_id}"
        try:
            fee_str = f"{self.fee_structure.name} [{self.fee_structure.klass.name}]"
        except Exception:
            fee_str = f"Fee #{self.fee_structure_id}"
        return f"{student_str} — {fee_str}"

    @property
    def total_paid(self):
        """Active payments plus applied credit on this fee assignment."""
        active_payments = self.payments.filter(status=PaymentStatus.ACTIVE)
        total_settled_sum = sum(
            (p.total_settled for p in active_payments), Decimal("0.00")
        )
        credited_back = active_payments.order_by().aggregate(
            total=models.Sum("credit_transactions__amount")
        )["total"] or Decimal("0.00")
        active_credit_used = sum(
            (
                p.credit_applied
                if (p.credit_applied and p.credit_applied > Decimal("0.00"))
                else (p.amount if p.method == PaymentMethod.CREDIT else Decimal("0.00"))
                for p in active_payments
            ),
            Decimal("0.00"),
        )
        applied_credits_net = abs(
            self.applied_credits.order_by().aggregate(total=models.Sum("amount"))[
                "total"
            ] or Decimal("0.00")
        )
        legacy_applied_credits = max(Decimal("0.00"), applied_credits_net - active_credit_used)
        return (total_settled_sum - credited_back) + legacy_applied_credits

    @property
    def raw_balance(self):
        """docs/02_Database.md: amount_due − (payments − positive credit
        sourced from those payments) + applied_credits (which are negative).
        Un-clamped balance: negative value indicates an overpayment.
        Read-only helper; the ledger remains the audit trail.

        Reversed payments are excluded — a reversal means the money is not
        counted against the debt, so the balance goes back up.
        """
        return self.amount_due - self.total_paid

    @property
    def outstanding_balance(self):
        """docs/02_Database.md: amount_due − (payments − positive credit
        sourced from those payments) + applied_credits (which are negative).
        Clamped at 0.00. Read-only helper; the ledger remains the audit trail.
        """
        return max(Decimal("0.00"), self.raw_balance)

    @property
    def has_payments(self):
        """Returns True if active payments exist or applied credit was used."""
        return self.total_paid > Decimal("0.00")

    @property
    def is_paid_in_full(self):
        """Returns True if outstanding balance is 0 and either payments exist or fee was 0."""
        return self.outstanding_balance == Decimal("0.00") and (
            self.total_paid > Decimal("0.00") or self.amount_due == Decimal("0.00")
        )

    def get_item_breakdown(self, exclude_payment_id=None, auto_sync=True):
        """Returns a list of dicts for each FeeStructureItem / StudentFeeItem under this assignment,
        calculating how much has been paid to date, the remaining amount,
        and settlement status ('paid', 'partial', 'unpaid').
        """
        active_payments = self.payments.filter(status=PaymentStatus.ACTIVE)
        if exclude_payment_id:
            active_payments = active_payments.exclude(pk=exclude_payment_id)
        active_payments_list = list(active_payments)
        allocations = (
            PaymentItemAllocation.objects.filter(payment__in=active_payments)
            .order_by()
            .values("fee_item_id", "student_fee_item_id")
            .annotate(total_paid=models.Sum("amount"))
        )
        fee_item_paid_map = {}
        student_item_paid_map = {}
        for a in allocations:
            if a["fee_item_id"]:
                fee_item_paid_map[a["fee_item_id"]] = fee_item_paid_map.get(a["fee_item_id"], Decimal("0.00")) + (a["total_paid"] or Decimal("0.00"))
            if a["student_fee_item_id"]:
                student_item_paid_map[a["student_fee_item_id"]] = student_item_paid_map.get(a["student_fee_item_id"], Decimal("0.00")) + (a["total_paid"] or Decimal("0.00"))

        deposit_allocated = (
            PaymentItemAllocation.objects.filter(
                payment__in=active_payments,
                fee_item__isnull=True,
                student_fee_item__isnull=True,
            )
            .order_by()
            .aggregate(total=models.Sum("amount"))["total"]
            or Decimal("0.00")
        )

        credited_back = (
            active_payments.order_by().aggregate(total=models.Sum("credit_transactions__amount"))["total"]
            or Decimal("0.00")
        )
        total_settled_sum = sum(
            (p.total_settled for p in active_payments_list), Decimal("0.00")
        )
        credit_payments = sum(
            (
                p.credit_applied
                if (p.credit_applied and p.credit_applied > Decimal("0.00"))
                else (p.amount if p.method == PaymentMethod.CREDIT else Decimal("0.00"))
                for p in active_payments_list
            ),
            Decimal("0.00"),
        )
        excluded_credit_used = Decimal("0.00")
        if exclude_payment_id:
            excluded_pmt = self.payments.filter(pk=exclude_payment_id).first()
            if excluded_pmt:
                excluded_credit_used = (
                    excluded_pmt.credit_applied
                    if (excluded_pmt.credit_applied and excluded_pmt.credit_applied > Decimal("0.00"))
                    else (
                        excluded_pmt.amount
                        if excluded_pmt.method == PaymentMethod.CREDIT
                        else Decimal("0.00")
                    )
                )

        applied_credits_net = (
            self.applied_credits.order_by().aggregate(total=models.Sum("amount"))["total"]
            or Decimal("0.00")
        )
        applied_credits_total = (
            abs(applied_credits_net) if applied_credits_net < Decimal("0.00") else Decimal("0.00")
        )
        effective_applied_credits = max(Decimal("0.00"), applied_credits_total - excluded_credit_used)
        legacy_applied_credits = max(Decimal("0.00"), effective_applied_credits - credit_payments)

        item_allocated = sum(fee_item_paid_map.values(), Decimal("0.00")) + sum(
            student_item_paid_map.values(), Decimal("0.00")
        )
        uncredited_deposit = max(Decimal("0.00"), deposit_allocated - credited_back)
        total_active_paid = (total_settled_sum - credited_back) + legacy_applied_credits
        unallocated_paid = max(
            Decimal("0.00"), total_active_paid - (item_allocated + uncredited_deposit)
        )

        breakdown = []
        remaining_unallocated = unallocated_paid

        has_custom_items = (
            self.items.exclude(adjustment_type="standard").exists()
            or self.items.filter(is_included=False).exists()
            or self.items.filter(discount_amount__gt=Decimal("0.00")).exists()
        )
        # If unadjusted and items count or amounts diverge, self-heal only when allowed
        if auto_sync and not self.adjustment_reason and not has_custom_items and (
            self.amount_due != self.fee_structure.total_amount
            or self.items.count() != self.fee_structure.items.count()
        ):
            from .services import sync_student_fee_items
            sync_student_fee_items(self)
            self.refresh_from_db(fields=["amount_due"])

        # If student-specific customized items exist, use them; otherwise use fee structure items
        if self.items.exists():
            item_list = [
                (s_item.fee_structure_item_id or s_item.pk, s_item.name, s_item.amount, s_item.is_included, s_item)
                for s_item in self.items.all()
            ]
        else:
            item_list = [
                (item.pk, item.name, item.amount, True, item)
                for item in self.fee_structure.items.all()
            ]

        for item_key, item_name, billed, is_included, raw_item in item_list:
            if not is_included:
                continue

            if isinstance(raw_item, StudentFeeItem):
                if raw_item.fee_structure_item_id:
                    direct_paid = fee_item_paid_map.get(raw_item.fee_structure_item_id, Decimal("0.00")) + student_item_paid_map.get(raw_item.pk, Decimal("0.00"))
                else:
                    direct_paid = student_item_paid_map.get(raw_item.pk, Decimal("0.00"))
            else:
                direct_paid = fee_item_paid_map.get(raw_item.pk, Decimal("0.00"))

            # Waterfall fallback for legacy payments
            fallback_applied = Decimal("0.00")
            if remaining_unallocated > 0:
                needed = max(Decimal("0.00"), billed - direct_paid)
                fallback_applied = min(needed, remaining_unallocated)
                remaining_unallocated -= fallback_applied

            total_item_paid = direct_paid + fallback_applied
            remaining = max(Decimal("0.00"), billed - total_item_paid)

            if billed == Decimal("0.00"):
                status = "exempted"
                status_label = "Exempted"
                badge_class = "badge--muted"
            elif total_item_paid >= billed:
                status = "paid"
                status_label = "Paid in full"
                badge_class = "badge--success"
            elif total_item_paid > 0:
                status = "partial"
                pct = int((total_item_paid / billed) * 100)
                status_label = f"Partial ({pct}%)"
                badge_class = "badge--warning"
            else:
                status = "unpaid"
                status_label = "Unpaid"
                badge_class = "badge--danger"

            breakdown.append({
                "fee_item": raw_item,
                "fee_item_id": item_key,
                "name": item_name,
                "billed": billed,
                "paid": total_item_paid,
                "remaining": remaining,
                "status": status,
                "status_label": status_label,
                "badge_class": badge_class,
            })
        return breakdown


class StudentFeeItem(TenantScopedModel):
    """An individual line item assigned to a specific student.

    Allows per-student exemptions, scholarships/discounts, optional item toggling,
    and custom additional fee lines.
    """

    assignment = models.ForeignKey(
        StudentFeeAssignment, on_delete=models.CASCADE, related_name="items"
    )
    fee_structure_item = models.ForeignKey(
        FeeStructureItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_items",
    )
    name = models.CharField(max_length=100)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    original_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    is_mandatory = models.BooleanField(default=True)
    is_included = models.BooleanField(default=True)
    adjustment_type = models.CharField(max_length=20, default="standard")
    discount_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "student_fee_items"
        ordering = ("id",)

    def __str__(self):
        return f"{self.name} — {self.amount} ({self.adjustment_type})"


class PaymentMethod(models.TextChoices):
    CASH = "cash", "Cash"
    TRANSFER = "transfer", "Transfer"
    CARD = "card", "Card"
    POS = "pos", "POS"
    CHEQUE = "cheque", "Cheque"
    CREDIT = "credit", "Student Credit"
    OTHER = "other", "Other"


class PaymentStatus(models.TextChoices):
    ACTIVE = "active", "Active"
    REVERSED = "reversed", "Reversed"


class FamilyPayment(TenantScopedModel):
    """One lump-sum payment from a parent, split across child Payment rows."""

    parent = models.ForeignKey(
        Parent, on_delete=models.PROTECT, related_name="family_payments"
    )
    receipt_number = models.CharField(max_length=40)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_date = models.DateField()
    method = models.CharField(max_length=10, choices=PaymentMethod.choices)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.ACTIVE
    )
    reversal_reason = models.TextField(blank=True)
    reversed_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="recorded_family_payments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "family_payments"
        ordering = ("-payment_date", "-created_at")
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "receipt_number"),
                name="uniq_family_receipt_number",
            )
        ]

    def __str__(self):
        return f"{self.receipt_number} — {self.parent.full_name} (₦{self.total_amount})"


class Payment(TenantScopedModel):
    assignment = models.ForeignKey(
        StudentFeeAssignment, on_delete=models.PROTECT, related_name="payments"
    )
    family_payment = models.ForeignKey(
        FamilyPayment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="child_payments",
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    credit_applied = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    payment_date = models.DateField()
    method = models.CharField(max_length=10, choices=PaymentMethod.choices)
    status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.ACTIVE
    )
    reversal_reason = models.TextField(blank=True)
    reversed_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="recorded_payments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "payments"
        ordering = ("-payment_date", "-created_at")

    @property
    def total_settled(self):
        """Total debt settled by this transaction: external cash/bank payment + credit applied."""
        return self.amount + (self.credit_applied or Decimal("0.00"))

    def __str__(self):
        return f"{self.amount} on {self.payment_date}"


class PaymentItemAllocation(TenantScopedModel):
    """Line-item payment allocation (Custom Item Settlement).
    
    Tracks the exact portion of a payment allocated to a specific FeeStructureItem or StudentFeeItem.
    """

    payment = models.ForeignKey(
        Payment, on_delete=models.CASCADE, related_name="allocations"
    )
    fee_item = models.ForeignKey(
        FeeStructureItem, on_delete=models.PROTECT, null=True, blank=True, related_name="allocations"
    )
    student_fee_item = models.ForeignKey(
        "StudentFeeItem", on_delete=models.PROTECT, null=True, blank=True, related_name="allocations"
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "payment_item_allocations"
        ordering = ("id",)

    @property
    def is_deposit(self):
        """Returns True if this allocation represents an advance deposit for future terms."""
        return self.fee_item_id is None and self.student_fee_item_id is None

    @property
    def item_name(self):
        if self.student_fee_item:
            return self.student_fee_item.name
        if self.fee_item:
            return self.fee_item.name
        return "Deposit for Next Term (Advance Credit)"

    def __str__(self):
        return f"{self.item_name}: {self.amount} for Payment #{self.payment_id}"


class Receipt(TenantScopedModel):
    payment = models.OneToOneField(
        Payment, on_delete=models.PROTECT, related_name="receipt"
    )
    receipt_number = models.CharField(max_length=32)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="issued_receipts",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "receipts"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("institution", "receipt_number"),
                name="uniq_receipt_number",
            )
        ]


class CreditTransaction(TenantScopedModel):
    """Append-only credit ledger.

    A positive row is created when a payment exceeds its assignment's
    outstanding balance (linked via source_payment); a negative row when a
    Bursar manually applies existing credit to another assignment (linked via
    applied_to_assignment). Credit is never auto-applied (docs/02_Database.md).
    """

    amount = models.DecimalField(max_digits=12, decimal_places=2)
    source_payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="credit_transactions",
    )
    applied_to_assignment = models.ForeignKey(
        StudentFeeAssignment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="applied_credits",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "credit_transactions"
        ordering = ("-created_at",)

    def clean(self):
        super().clean()
        if (self.source_payment_id is None) == (self.applied_to_assignment_id is None):
            raise ValidationError(
                "A credit transaction must be linked to exactly one of "
                "source_payment or applied_to_assignment."
            )
