"""
Family Payment services: umbrella lump-sum payment split across linked siblings.

Each FamilyPayment writes inside one transaction.atomic() block:
  1. Reserves a sequential FAM-<CODE>-<YEAR>-<SEQ> receipt number
  2. Creates one FamilyPayment row linked to the Parent
  3. Delegates every child split to billing.services.record_payment(...) so
     waterfall allocations, fee structure locking, receipts, credit ledger, and
     all existing reports remain 100% consistent without double counting.
  4. Option A Advance Credit: if a child's split exceeds their current
     outstanding balance, the excess is passed as deposit_amount, which
     record_payment writes as Advance Credit on that child's ledger.
  5. Writes one family_payment.recorded audit entry.

Reversal atomically reverses every active child payment via reverse_payment
with _allow_family_member=True, keeping receipts intact for audit.
"""

from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import Institution, InstitutionNumberSequence
from core.services import format_sequence, next_sequence_number, write_audit_log

from .models import (
    FamilyPayment,
    PaymentMethod,
    PaymentStatus,
    StudentFeeAssignment,
)
from .services import record_payment, reverse_payment

ALLOWED_FAMILY_METHODS = (
    PaymentMethod.TRANSFER,
    PaymentMethod.CASH,
    PaymentMethod.POS,
    PaymentMethod.CARD,
    PaymentMethod.CHEQUE,
    PaymentMethod.OTHER,
)

FAMILY_METHOD_CHOICES = [
    (value, label)
    for value, label in PaymentMethod.choices
    if value in ALLOWED_FAMILY_METHODS
]


def get_parent_payable_assignments(institution_id, parent):
    """Return all fee assignments for a parent's linked children.

    Unpaid assignments (outstanding > 0) come first so auto-distribute settles
    debt before cleared assignments; cleared assignments are still returned so
    Option A advance credit can be assigned to any linked child.
    """
    assignments = list(
        StudentFeeAssignment.unscoped.filter(
            institution_id=institution_id,
            student__parent=parent,
        )
        .select_related(
            "student",
            "fee_structure",
            "fee_structure__klass",
            "fee_structure__session",
            "fee_structure__term",
        )
        .prefetch_related("payments__credit_transactions", "applied_credits")
        .order_by(
            "student__last_name",
            "student__first_name",
            "-id",
        )
    )

    rows = []
    for a in assignments:
        total_paid = a.total_paid
        outstanding = a.outstanding_balance
        rows.append(
            {
                "assignment": a,
                "student": a.student,
                "klass": a.fee_structure.klass,
                "fee_structure": a.fee_structure,
                "amount_due": a.amount_due,
                "total_paid": total_paid,
                "outstanding": outstanding,
                "credit_balance": a.student.credit_balance or Decimal("0.00"),
            }
        )

    rows.sort(
        key=lambda r: (
            0 if r["outstanding"] > Decimal("0.00") else 1,
            r["student"].last_name.lower(),
            r["student"].first_name.lower(),
            -r["assignment"].pk,
        )
    )
    return rows


@transaction.atomic
def record_family_payment(
    *,
    institution_id,
    parent,
    total_amount: Decimal,
    payment_date,
    method: str,
    splits: list[dict],
    reference: str = "",
    notes: str = "",
    actor=None,
    ip_address=None,
) -> FamilyPayment:
    """Atomically record a FamilyPayment and its linked child Payments."""
    if parent.institution_id != institution_id:
        raise ValidationError("Selected parent does not belong to this institution.")

    total_amount = Decimal(str(total_amount))
    if total_amount <= Decimal("0.00"):
        raise ValidationError("Total family payment amount must be greater than zero.")

    if method not in ALLOWED_FAMILY_METHODS:
        raise ValidationError("Select a valid external payment method (not Student Credit).")

    if not splits:
        raise ValidationError("Allocate the payment to at least one child's fee assignment.")

    seen_assignment_ids = set()
    normalized_splits = []
    allocated_total = Decimal("0.00")

    for entry in splits:
        assignment = entry["assignment"]
        split_amount = Decimal(str(entry["amount"]))

        if assignment.pk in seen_assignment_ids:
            raise ValidationError("Duplicate fee assignment in payment split.")
        seen_assignment_ids.add(assignment.pk)

        if split_amount <= Decimal("0.00"):
            raise ValidationError("Each split amount must be greater than zero.")

        if assignment.institution_id != institution_id:
            raise ValidationError("One or more fee assignments belong to another institution.")

        if assignment.student.parent_id != parent.pk:
            raise ValidationError(
                f"{assignment.student.full_name} is not linked to {parent.full_name}."
            )

        allocated_total += split_amount
        normalized_splits.append((assignment, split_amount))

    if allocated_total != total_amount:
        raise ValidationError(
            f"Child split total (₦{allocated_total:,.2f}) must equal total received (₦{total_amount:,.2f})."
        )

    institution = Institution.objects.get(pk=institution_id)
    now = timezone.now().astimezone(ZoneInfo(institution.timezone))
    seq = next_sequence_number(
        institution.pk, InstitutionNumberSequence.Kind.FAMILY_RECEIPT, now.year
    )
    receipt_number = f"FAM-{format_sequence(institution.code, now.year, seq)}"

    family_payment = FamilyPayment.unscoped.create(
        institution_id=institution_id,
        parent=parent,
        receipt_number=receipt_number,
        total_amount=total_amount,
        payment_date=payment_date,
        method=method,
        reference=(reference or "").strip()[:100],
        notes=(notes or "").strip(),
        status=PaymentStatus.ACTIVE,
        recorded_by=actor if getattr(actor, "pk", None) else None,
    )

    breakdown_detail = []
    total_credit_created = Decimal("0.00")

    for assignment, split_amount in normalized_splits:
        outstanding = assignment.outstanding_balance
        deposit_amount = max(Decimal("0.00"), split_amount - outstanding)

        payment, receipt, _credit_applied, credit_created = record_payment(
            assignment=assignment,
            amount=split_amount,
            payment_date=payment_date,
            method=method,
            actor=actor,
            apply_credit=False,
            deposit_amount=deposit_amount,
            ip_address=ip_address,
        )
        payment.family_payment = family_payment
        payment.save(update_fields=["family_payment"])

        total_credit_created += credit_created
        breakdown_detail.append(
            {
                "student_id": assignment.student_id,
                "student_name": assignment.student.full_name,
                "assignment_id": assignment.pk,
                "payment_id": payment.pk,
                "amount": str(split_amount),
                "deposit_amount": str(deposit_amount),
                "credit_created": str(credit_created),
                "receipt_number": receipt.receipt_number,
            }
        )

    summary = (
        f"Recorded family payment of ₦{total_amount:,.2f} from {parent.full_name} "
        f"across {len(normalized_splits)} assignment(s) (receipt {receipt_number})"
    )
    if total_credit_created > Decimal("0.00"):
        summary += f" — includes ₦{total_credit_created:,.2f} advance credit"

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="family_payment.recorded",
        summary=summary[:255],
        target_type="FamilyPayment",
        target_id=str(family_payment.pk),
        detail={
            "receipt_number": receipt_number,
            "parent_id": parent.pk,
            "parent_name": parent.full_name,
            "total_amount": str(total_amount),
            "method": method,
            "reference": family_payment.reference,
            "total_credit_created": str(total_credit_created),
            "splits": breakdown_detail,
        },
        ip_address=ip_address,
    )

    return family_payment


@transaction.atomic
def reverse_family_payment(
    *,
    family_payment: FamilyPayment,
    reason: str,
    actor,
    ip_address=None,
) -> FamilyPayment:
    """Atomically reverse a FamilyPayment and every linked active child Payment."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValidationError("A reason is required to reverse a family payment.")

    if family_payment.status == PaymentStatus.REVERSED:
        raise ValidationError("This family payment has already been reversed.")

    child_payments = list(
        family_payment.child_payments.filter(status=PaymentStatus.ACTIVE).select_related(
            "assignment__student", "receipt"
        )
    )
    member_reason = f"Family payment {family_payment.receipt_number} reversed: {clean_reason}"
    for payment in child_payments:
        reverse_payment(
            payment=payment,
            reason=member_reason,
            actor=actor,
            ip_address=ip_address,
            _allow_family_member=True,
        )

    family_payment.status = PaymentStatus.REVERSED
    family_payment.reversal_reason = clean_reason
    family_payment.reversed_at = timezone.now()
    family_payment.save(update_fields=["status", "reversal_reason", "reversed_at"])

    write_audit_log(
        institution_id=family_payment.institution_id,
        actor=actor,
        action="family_payment.reversed",
        summary=(
            f"Reversed family payment {family_payment.receipt_number} "
            f"(₦{family_payment.total_amount:,.2f}, {len(child_payments)} child payment(s))"
        )[:255],
        target_type="FamilyPayment",
        target_id=str(family_payment.pk),
        reason=clean_reason,
        detail={
            "receipt_number": family_payment.receipt_number,
            "total_amount": str(family_payment.total_amount),
            "child_payments_reversed": len(child_payments),
            "child_payment_ids": [p.pk for p in child_payments],
        },
        ip_address=ip_address,
    )

    return family_payment
