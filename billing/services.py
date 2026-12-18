"""
Billing services: fee structures, payments, credit, and receipts.

The five invariants from docs/02_Database.md that shape this module:

  * Fee structures lock the moment the first payment lands on any of their
    student assignments. After that the only way to change an amount is a
    StudentFeeAssignment adjustment (reason required, audit-logged).
  * Payment + receipt-counter increment + receipt insert happen inside one
    transaction.atomic() block — no payment exists without a receipt number, no
    receipt number is ever skipped or duplicated under concurrent requests.
  * Credit transactions are append-only. A positive row is created when a
    payment exceeds the assignment's outstanding balance; a negative row when
    existing credit is manually applied. Credit is never auto-applied.
  * students.credit_balance is a cached running total kept in sync at write
    time — the ledger remains the audit trail.
  * Locking is application-layer only (CR-002): every write path passes
    through this service, so an AFTER UPDATE trigger would guard a path that
    cannot be reached any other way.
"""

import logging
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import InstitutionNumberSequence
from core.services import format_sequence, next_sequence_number, write_audit_log

from .models import (
    CreditTransaction,
    FeeStructure,
    FeeStructureItem,
    MasterFeePackage,
    MasterFeePackageItem,
    Payment,
    PaymentItemAllocation,
    PaymentMethod,
    PaymentStatus,
    Receipt,
    StudentFeeAssignment,
    StudentFeeItem,
)

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Master Fee Packages
# --------------------------------------------------------------------------- #
@transaction.atomic
def create_master_package(
    *,
    institution_id,
    name,
    description="",
    items,
    actor,
    ip_address=None,
):
    """Create a MasterFeePackage blueprint and its item lines.

    `items` is a list of dicts:
      [{"name": "Tuition", "amount": Decimal("50000"), "is_mandatory": True}, ...]
    """
    total = sum(Decimal(str(item["amount"])) for item in items)

    package = MasterFeePackage.unscoped.create(
        institution_id=institution_id,
        name=name,
        description=description,
        total_amount=total,
    )

    for item in items:
        MasterFeePackageItem.unscoped.create(
            institution_id=institution_id,
            package=package,
            name=item["name"],
            amount=Decimal(str(item["amount"])),
            is_mandatory=item.get("is_mandatory", True),
        )

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="fee_package.created",
        summary=f"Created master fee package '{package.name}' (Total: ₦{total})",
        target_type="MasterFeePackage",
        target_id=package.pk,
        detail={"name": name, "items": [{"name": i["name"], "amount": str(i["amount"])} for i in items]},
        ip_address=ip_address,
    )
    return package


@transaction.atomic
def update_master_package(
    *,
    package,
    name,
    description="",
    items,
    actor,
    ip_address=None,
):
    """Update a MasterFeePackage blueprint and rewrite its item lines."""
    package.name = name
    package.description = description
    total = sum(Decimal(str(item["amount"])) for item in items)
    package.total_amount = total
    package.save(update_fields=["name", "description", "total_amount", "updated_at"])

    package.items.all().delete()
    for item in items:
        MasterFeePackageItem.unscoped.create(
            institution_id=package.institution_id,
            package=package,
            name=item["name"],
            amount=Decimal(str(item["amount"])),
            is_mandatory=item.get("is_mandatory", True),
        )

    write_audit_log(
        institution_id=package.institution_id,
        actor=actor,
        action="fee_package.updated",
        summary=f"Updated master fee package '{package.name}' (Total: ₦{total})",
        target_type="MasterFeePackage",
        target_id=package.pk,
        detail={"name": name, "items": [{"name": i["name"], "amount": str(i["amount"])} for i in items]},
        ip_address=ip_address,
    )
    return package


@transaction.atomic
def apply_package_to_classes(
    *,
    institution_id,
    package,
    class_ids,
    session,
    term,
    actor,
    ip_address=None,
):
    """Apply a MasterFeePackage across multiple classes for a session/term.

    For each class:
      - Creates (or updates if unlocked) a FeeStructure for that class.
      - Populates items matching the master package.
      - Automatically enrolls & creates StudentFeeAssignment for all active students.
    """
    from academic.models import Class

    classes = Class.objects.filter(institution_id=institution_id, pk__in=class_ids)
    created_structures = []
    items_data = [
        {"name": item.name, "amount": item.amount, "is_mandatory": item.is_mandatory}
        for item in package.items.all()
    ]

    for klass in classes:
        existing = FeeStructure.unscoped.filter(
            institution_id=institution_id,
            klass=klass,
            session=session,
            term=term,
        ).first()

        if existing:
            if existing.locked:
                if not existing.template_id:
                    existing.template = package
                    existing.save(update_fields=["template"])
                created_structures.append(existing)
            else:
                existing.name = f"{package.name} - {klass.name}"
                existing.template = package
                existing.total_amount = package.total_amount
                existing.save(update_fields=["name", "template", "total_amount"])
                has_protected_allocs = PaymentItemAllocation.unscoped.filter(
                    fee_item__fee_structure=existing
                ).exists()
                if not has_protected_allocs:
                    existing.items.all().delete()
                    for it in items_data:
                        FeeStructureItem.unscoped.create(
                            institution_id=institution_id,
                            fee_structure=existing,
                            name=it["name"],
                            amount=it["amount"],
                            is_mandatory=it["is_mandatory"],
                        )
                else:
                    existing_items_by_name = {
                        fi.name.strip().lower(): fi for fi in existing.items.all()
                    }
                    kept_names = set()
                    for it in items_data:
                        key = it["name"].strip().lower()
                        kept_names.add(key)
                        fi = existing_items_by_name.get(key)
                        if fi:
                            fi.name = it["name"]
                            fi.amount = it["amount"]
                            fi.is_mandatory = it["is_mandatory"]
                            fi.save(update_fields=["name", "amount", "is_mandatory"])
                        else:
                            FeeStructureItem.unscoped.create(
                                institution_id=institution_id,
                                fee_structure=existing,
                                name=it["name"],
                                amount=it["amount"],
                                is_mandatory=it["is_mandatory"],
                            )
                    for key, fi in existing_items_by_name.items():
                        if key not in kept_names:
                            if fi.allocations.exists():
                                fi.amount = Decimal("0.00")
                                fi.save(update_fields=["amount"])
                            else:
                                fi.delete()
                for assignment in existing.assignments.all():
                    sync_student_fee_items(assignment)
                sync_fee_structure_assignments(fee_structure=existing, actor=actor, ip_address=ip_address)
                created_structures.append(existing)
        else:
            struct = create_fee_structure(
                institution_id=institution_id,
                name=f"{package.name} - {klass.name}",
                klass=klass,
                session=session,
                term=term,
                items=items_data,
                actor=actor,
                ip_address=ip_address,
            )
            struct.template = package
            struct.save(update_fields=["template"])
            created_structures.append(struct)

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="fee_package.applied",
        summary=f"Applied master fee package '{package.name}' to {len(created_structures)} classes",
        target_type="MasterFeePackage",
        target_id=package.pk,
        detail={
            "package_id": package.pk,
            "classes": [k.name for k in classes],
            "session": session.name,
            "term": term.name,
        },
        ip_address=ip_address,
    )
    return created_structures


@transaction.atomic
def convert_structure_to_package(
    *,
    structure,
    package_name,
    description="",
    actor,
    ip_address=None,
):
    """Convert an existing class FeeStructure into a reusable MasterFeePackage."""
    items_data = [
        {"name": item.name, "amount": item.amount, "is_mandatory": item.is_mandatory}
        for item in structure.items.all()
    ]
    package = create_master_package(
        institution_id=structure.institution_id,
        name=package_name,
        description=description or f"Converted from {structure.name} ({structure.klass.name})",
        items=items_data,
        actor=actor,
        ip_address=ip_address,
    )
    if not structure.template_id:
        structure.template = package
        structure.save(update_fields=["template"])

    return package


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def sync_student_fee_items(assignment):
    """Synchronize a StudentFeeAssignment's item lines with its parent FeeStructure.

    If the assignment has not been individually customized (adjustment_reason is blank):
    - Updates amount_due to match fee_structure.total_amount if different.
    - Synchronizes StudentFeeItem records:
        * Creates any new fee structure items that don't yet exist for this student.
        * Updates existing standard items (name, amount, is_mandatory, original_amount).
        * Removes or zeroes out student items whose fee structure item no longer exists.
    If the assignment HAS been customized (has adjustment_reason):
    - Adds any newly added fee structure items as standard line items without modifying
      existing custom overrides or discounts.
    """
    structure = assignment.fee_structure
    has_custom_items = (
        assignment.items.exclude(adjustment_type="standard").exists()
        or assignment.items.filter(is_included=False).exists()
        or assignment.items.filter(discount_amount__gt=Decimal("0.00")).exists()
    )
    is_unadjusted = (not bool(assignment.adjustment_reason)) and (not has_custom_items)

    if is_unadjusted and assignment.amount_due != structure.total_amount:
        assignment.amount_due = structure.total_amount
        assignment.save(update_fields=["amount_due"])

    existing_student_items = list(assignment.items.all())
    by_fsi_id = {si.fee_structure_item_id: si for si in existing_student_items if si.fee_structure_item_id}
    by_name = {si.name.strip().lower(): si for si in existing_student_items}

    structure_items = list(structure.items.all())
    current_fsi_ids = {item.pk for item in structure_items}
    structure_names = {item.name.strip().lower() for item in structure_items}
    added_amount = Decimal("0.00")

    for item in structure_items:
        s_item = by_fsi_id.get(item.pk) or by_name.get(item.name.strip().lower())
        if s_item:
            needs_save = False
            if not s_item.fee_structure_item_id:
                s_item.fee_structure_item = item
                needs_save = True
            if is_unadjusted or s_item.adjustment_type == "standard":
                if s_item.name != item.name:
                    s_item.name = item.name
                    needs_save = True
                if s_item.amount != item.amount:
                    s_item.amount = item.amount
                    needs_save = True
                if s_item.original_amount != item.amount:
                    s_item.original_amount = item.amount
                    needs_save = True
                if s_item.is_mandatory != item.is_mandatory:
                    s_item.is_mandatory = item.is_mandatory
                    needs_save = True
                if not s_item.is_included:
                    s_item.is_included = True
                    needs_save = True
            if needs_save:
                s_item.save()
        else:
            StudentFeeItem.unscoped.create(
                institution_id=assignment.institution_id,
                assignment=assignment,
                fee_structure_item=item,
                name=item.name,
                amount=item.amount,
                original_amount=item.amount,
                is_mandatory=item.is_mandatory,
                is_included=True,
                adjustment_type="standard",
                discount_amount=Decimal("0.00"),
            )
            added_amount += item.amount

    if not is_unadjusted and added_amount > Decimal("0.00"):
        assignment.amount_due += added_amount
        assignment.save(update_fields=["amount_due"])

    if is_unadjusted:
        for si in existing_student_items:
            if si.adjustment_type != "standard":
                continue
            is_orphaned_id = si.fee_structure_item_id and si.fee_structure_item_id not in current_fsi_ids
            is_orphaned_name = (not si.fee_structure_item_id) and (si.name.strip().lower() not in structure_names)
            if is_orphaned_id or is_orphaned_name:
                if si.allocations.exists():
                    if si.amount != Decimal("0.00") or si.is_included:
                        si.amount = Decimal("0.00")
                        si.is_included = False
                        si.save(update_fields=["amount", "is_included"])
                else:
                    si.delete()


def _populate_student_fee_items(assignment):
    """Populate default StudentFeeItem rows from the parent FeeStructure items."""
    sync_student_fee_items(assignment)


# --------------------------------------------------------------------------- #
# Fee structures
# --------------------------------------------------------------------------- #
@transaction.atomic
def create_fee_structure(
    *,
    institution_id,
    name,
    klass,
    session,
    term,
    items,
    actor,
    ip_address=None,
):
    """Create a FeeStructure with its itemized lines and auto-assign enrolled students.

    `items` is a list of dicts:
      [{"name": "Tuition", "amount": Decimal("50000"), "is_mandatory": True}, ...]
    """
    total = sum(item["amount"] for item in items)

    structure = FeeStructure.unscoped.create(
        institution_id=institution_id,
        name=name,
        klass=klass,
        session=session,
        term=term,
        total_amount=total,
    )

    for item in items:
        FeeStructureItem.unscoped.create(
            institution_id=institution_id,
            fee_structure=structure,
            name=item["name"],
            amount=item["amount"],
            is_mandatory=item.get("is_mandatory", True),
        )

    # Auto-assign enrolled students
    from students.models import Student, StudentEnrollment, StudentStatus

    # 1. Exact term enrollments
    term_enrollments = StudentEnrollment.unscoped.filter(
        institution_id=institution_id,
        klass=klass,
        session=session,
        term=term,
        student__status=StudentStatus.ACTIVE,
    ).select_related("student")

    assigned_students = set()
    assignments_created = 0

    for enrollment in term_enrollments:
        if enrollment.student_id in assigned_students:
            continue
        assigned_students.add(enrollment.student_id)

        assignment, created = StudentFeeAssignment.unscoped.get_or_create(
            institution_id=institution_id,
            student=enrollment.student,
            fee_structure=structure,
            defaults={"amount_due": total},
        )
        if created:
            _populate_student_fee_items(assignment)
            assignments_created += 1

    # 2. Also find active students currently in this class (whose latest enrollment in the session is this class)
    all_class_enrollments = (
        StudentEnrollment.unscoped.filter(
            institution_id=institution_id,
            klass=klass,
            session=session,
            student__status=StudentStatus.ACTIVE,
        )
        .select_related("student")
        .order_by("-enrolled_at")
    )

    for enrollment in all_class_enrollments:
        if enrollment.student_id in assigned_students:
            continue
        assigned_students.add(enrollment.student_id)

        # Create enrollment for the term if not present
        if not StudentEnrollment.unscoped.filter(
            institution_id=institution_id,
            student=enrollment.student,
            session=session,
            term=term,
        ).exists():
            StudentEnrollment.unscoped.create(
                institution_id=institution_id,
                student=enrollment.student,
                klass=klass,
                session=session,
                term=term,
                enrolled_by=actor,
            )

        assignment, created = StudentFeeAssignment.unscoped.get_or_create(
            institution_id=institution_id,
            student=enrollment.student,
            fee_structure=structure,
            defaults={"amount_due": total},
        )
        if created:
            _populate_student_fee_items(assignment)
            assignments_created += 1

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="fee_structure.created",
        summary=(
            f"Created fee structure '{name}' for {klass.name} "
            f"({total}), auto-assigned to {assignments_created} students"
        ),
        target_type="FeeStructure",
        target_id=str(structure.pk),
        ip_address=ip_address,
    )

    return structure


@transaction.atomic
def sync_fee_structure_assignments(
    *,
    fee_structure: FeeStructure,
    actor,
    ip_address=None,
) -> int:
    """Explicitly assign all unassigned active students in this class/session/term to this structure.

    Returns the count of newly assigned students.
    """
    from students.models import StudentEnrollment, StudentStatus

    institution_id = fee_structure.institution_id
    klass = fee_structure.klass
    session = fee_structure.session
    term = fee_structure.term
    total = fee_structure.total_amount

    # Find active students whose latest enrollment or session enrollment is this class
    class_enrollments = (
        StudentEnrollment.unscoped.filter(
            institution_id=institution_id,
            klass=klass,
            session=session,
            student__status=StudentStatus.ACTIVE,
        )
        .select_related("student")
        .order_by("-enrolled_at")
    )

    seen = set()
    assignments_created = 0

    for enrollment in class_enrollments:
        if enrollment.student_id in seen:
            continue
        seen.add(enrollment.student_id)

        # Ensure enrollment for this term exists
        if not StudentEnrollment.unscoped.filter(
            institution_id=institution_id,
            student=enrollment.student,
            session=session,
            term=term,
        ).exists():
            StudentEnrollment.unscoped.create(
                institution_id=institution_id,
                student=enrollment.student,
                klass=klass,
                session=session,
                term=term,
                enrolled_by=actor,
            )

        if not StudentFeeAssignment.unscoped.filter(
            institution_id=institution_id,
            student=enrollment.student,
            fee_structure=fee_structure,
        ).exists():
            assignment = StudentFeeAssignment.unscoped.create(
                institution_id=institution_id,
                student=enrollment.student,
                fee_structure=fee_structure,
                amount_due=total,
            )
            _populate_student_fee_items(assignment)
            assignments_created += 1

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="fee_structure.synced",
        summary=f"Synced fee assignments for '{fee_structure.name}': assigned {assignments_created} student(s)",
        target_type="FeeStructure",
        target_id=str(fee_structure.pk),
        detail={"assignments_created": assignments_created},
        ip_address=ip_address,
    )
    return assignments_created


@transaction.atomic
def update_fee_structure(
    *,
    fee_structure,
    name,
    items,
    actor,
    ip_address=None,
):
    """Update a fee structure's name and items.

    Safe for both open and locked fee structures. When payments already exist,
    all historical payments, receipts, and payment allocations remain completely
    intact. Student assignments without individual overrides will have their
    amount_due synchronized with the new total.
    """
    old_total = fee_structure.total_amount

    # Update or add items non-destructively so PaymentItemAllocations remain valid
    existing_items = {item.name.strip().lower(): item for item in fee_structure.items.all()}
    new_total = Decimal("0.00")
    processed_keys = set()

    for item in items:
        item_name = item["name"].strip()
        item_amount = item["amount"]
        is_mandatory = item.get("is_mandatory", True)
        key = item_name.lower()
        new_total += item_amount
        processed_keys.add(key)

        if key in existing_items:
            existing = existing_items[key]
            existing.name = item_name
            existing.amount = item_amount
            existing.is_mandatory = is_mandatory
            existing.save(update_fields=["name", "amount", "is_mandatory"])
        else:
            FeeStructureItem.unscoped.create(
                institution_id=fee_structure.institution_id,
                fee_structure=fee_structure,
                name=item_name,
                amount=item_amount,
                is_mandatory=is_mandatory,
            )

    # Clean up or zero items removed from the structure
    for key, existing in existing_items.items():
        if key not in processed_keys:
            if existing.allocations.exists():
                existing.amount = Decimal("0.00")
                existing.save(update_fields=["amount"])
            else:
                existing.delete()

    fee_structure.name = name
    fee_structure.total_amount = new_total
    fee_structure.save(update_fields=["name", "total_amount"])

    # Sync all student fee assignments under this fee structure
    for assignment in fee_structure.assignments.all():
        sync_student_fee_items(assignment)

    write_audit_log(
        institution_id=fee_structure.institution_id,
        actor=actor,
        action="fee_structure.updated",
        summary=f"Updated fee structure '{name}' (total: {new_total})",
        target_type="FeeStructure",
        target_id=str(fee_structure.pk),
        detail={"old_total": str(old_total), "new_total": str(new_total)},
        ip_address=ip_address,
    )

    return fee_structure


@transaction.atomic
def customize_student_fee_package(
    *,
    assignment: StudentFeeAssignment,
    items_data: list[dict],
    reason: str,
    actor,
    ip_address=None,
) -> StudentFeeAssignment:
    """Customize an individual student's fee package.

    Allows toggling optional items, applying item-specific discounts/exemptions,
    and adding additional custom fee lines with full audit trail.
    Historical payments, receipts, and allocations remain completely intact.
    """
    if not reason.strip():
        raise ValidationError("A reason is required for student fee package adjustments.")

    old_amount = assignment.amount_due

    # Preserve historical items referenced by reversed-payment allocations
    for existing_item in assignment.items.all():
        if existing_item.allocations.exists():
            if existing_item.is_included or existing_item.amount != Decimal("0.00"):
                existing_item.is_included = False
                existing_item.amount = Decimal("0.00")
                existing_item.save(update_fields=["is_included", "amount"])
        else:
            existing_item.delete()

    new_total = Decimal("0.00")
    recorded_items = []

    for item_data in items_data:
        is_included = item_data.get("is_included", True)
        name = item_data.get("name", "").strip()
        amount = Decimal(str(item_data.get("amount", "0.00")))
        orig_amount = Decimal(str(item_data.get("original_amount", str(amount))))
        discount = Decimal(str(item_data.get("discount_amount", "0.00")))
        is_mandatory = item_data.get("is_mandatory", True)
        adj_type = item_data.get("adjustment_type", "standard")
        notes = item_data.get("notes", "").strip()
        fsi_id = item_data.get("fee_structure_item_id")

        if not name:
            continue

        # Effective amount billed is 0 if excluded
        effective_amount = amount if is_included else Decimal("0.00")
        if is_included:
            new_total += effective_amount

        fsi = None
        if fsi_id:
            fsi = FeeStructureItem.objects.filter(
                pk=fsi_id,
                fee_structure=assignment.fee_structure,
                institution_id=assignment.institution_id,
            ).first()

        StudentFeeItem.unscoped.create(
            institution_id=assignment.institution_id,
            assignment=assignment,
            fee_structure_item=fsi,
            name=name,
            amount=effective_amount,
            original_amount=orig_amount,
            is_mandatory=is_mandatory,
            is_included=is_included,
            adjustment_type=adj_type,
            discount_amount=discount,
            notes=notes,
        )
        recorded_items.append({
            "name": name,
            "amount": str(effective_amount),
            "is_included": is_included,
            "adjustment_type": adj_type,
            "discount": str(discount),
        })

    assignment.amount_due = new_total
    assignment.adjustment_reason = reason
    assignment.adjusted_at = timezone.now()
    assignment.save(update_fields=["amount_due", "adjustment_reason", "adjusted_at"])

    write_audit_log(
        institution_id=assignment.institution_id,
        actor=actor,
        action="fee_package.customized",
        summary=f"Customized fee package for {assignment.student.full_name}: {old_amount} → {new_total}",
        target_type="StudentFeeAssignment",
        target_id=str(assignment.pk),
        reason=reason,
        detail={
            "old_amount": str(old_amount),
            "new_amount": str(new_total),
            "items": recorded_items,
        },
        ip_address=ip_address,
    )

    return assignment


@transaction.atomic
def apply_student_credit(
    *,
    student,
    assignment: StudentFeeAssignment,
    amount: Decimal,
    actor,
    ip_address=None,
) -> tuple[CreditTransaction, Payment, Receipt]:
    """Directly apply available credit from the student's credit ledger to an outstanding fee assignment.

    Enforces:
      1. Validates credit amount and clamps to outstanding balance
      2. Creates a negative CreditTransaction and reduces student.credit_balance
      3. Records an official Payment row (method=PaymentMethod.CREDIT) so it reflects in all payment registers
      4. Creates itemized PaymentItemAllocation rows across unpaid fee items
      5. Generates an official sequential Receipt
      6. Locks the fee structure if open
      7. Writes audit logs
    """
    if amount <= Decimal("0.00"):
        raise ValidationError("Credit amount to apply must be greater than zero.")

    outstanding = assignment.outstanding_balance
    if outstanding <= Decimal("0.00"):
        raise ValidationError("This fee assignment has no outstanding balance to pay.")

    # If amount requested exceeds outstanding, clamp to outstanding balance
    if amount > outstanding:
        amount = outstanding

    if student.credit_balance < amount:
        raise ValidationError(
            f"Cannot apply ₦{amount}. Student only has ₦{student.credit_balance} available credit."
        )

    institution = student.institution

    # 1. Deduct from student's credit ledger
    credit_tx = CreditTransaction.unscoped.create(
        institution_id=student.institution_id,
        amount=-amount,
        applied_to_assignment=assignment,
    )

    student.credit_balance -= amount
    student.save(update_fields=["credit_balance"])

    # 2. Record official Payment row
    today = timezone.now().date()
    payment = Payment.unscoped.create(
        institution_id=student.institution_id,
        assignment=assignment,
        amount=amount,
        payment_date=today,
        method=PaymentMethod.CREDIT,
        status=PaymentStatus.ACTIVE,
        recorded_by=actor,
    )

    # 3. Create line-item allocations (waterfall allocation across unpaid items)
    breakdown = assignment.get_item_breakdown(exclude_payment_id=payment.pk)
    remaining_to_allocate = amount
    recorded_allocations = []
    for item_data in breakdown:
        if remaining_to_allocate <= 0:
            break
        needed = item_data["remaining"]
        if needed > 0:
            alloc_amt = min(needed, remaining_to_allocate)
            raw_item = item_data.get("fee_item")
            if isinstance(raw_item, StudentFeeItem):
                if raw_item.fee_structure_item_id:
                    PaymentItemAllocation.unscoped.create(
                        institution_id=student.institution_id,
                        payment=payment,
                        fee_item_id=raw_item.fee_structure_item_id,
                        amount=alloc_amt,
                    )
                    recorded_allocations.append({
                        "fee_item_id": raw_item.fee_structure_item_id,
                        "amount": str(alloc_amt),
                    })
                else:
                    PaymentItemAllocation.unscoped.create(
                        institution_id=student.institution_id,
                        payment=payment,
                        student_fee_item=raw_item,
                        amount=alloc_amt,
                    )
                    recorded_allocations.append({
                        "student_fee_item_id": raw_item.pk,
                        "amount": str(alloc_amt),
                    })
            elif isinstance(raw_item, FeeStructureItem):
                PaymentItemAllocation.unscoped.create(
                    institution_id=student.institution_id,
                    payment=payment,
                    fee_item=raw_item,
                    amount=alloc_amt,
                )
                recorded_allocations.append({
                    "fee_item_id": raw_item.pk,
                    "amount": str(alloc_amt),
                })
            remaining_to_allocate -= alloc_amt

    # 4. Lock fee structure
    fee_structure = assignment.fee_structure
    if not fee_structure.locked:
        fee_structure.locked = True
        fee_structure.save(update_fields=["locked"])

    # 5. Generate Receipt
    from zoneinfo import ZoneInfo
    now = timezone.now().astimezone(ZoneInfo(institution.timezone))
    year = now.year
    seq = next_sequence_number(
        institution.pk, InstitutionNumberSequence.Kind.RECEIPT, year
    )
    receipt_number = format_sequence(institution.code, year, seq)

    receipt = Receipt.unscoped.create(
        institution_id=institution.pk,
        payment=payment,
        receipt_number=receipt_number,
        issued_by=actor,
    )

    # 6. Audit log
    write_audit_log(
        institution_id=student.institution_id,
        actor=actor,
        action="payment.recorded",
        summary=f"Applied ₦{amount} credit payment for {student.full_name} to {assignment.fee_structure.name} (receipt {receipt_number})",
        target_type="Payment",
        target_id=str(payment.pk),
        detail={
            "amount": str(amount),
            "assignment_id": assignment.pk,
            "student_id": student.pk,
            "method": PaymentMethod.CREDIT,
            "receipt_number": receipt_number,
            "remaining_credit": str(student.credit_balance),
            "allocations": recorded_allocations,
        },
        ip_address=ip_address,
    )

    return credit_tx, payment, receipt



@transaction.atomic
def toggle_fee_structure_lock(
    *,
    fee_structure,
    actor,
    ip_address=None,
):
    """Toggle a fee structure's locked status between open and locked with audit log."""
    new_status = not fee_structure.locked
    fee_structure.locked = new_status
    fee_structure.save(update_fields=["locked"])

    action = "fee_structure.locked" if new_status else "fee_structure.unlocked"
    status_str = "locked" if new_status else "unlocked"

    write_audit_log(
        institution_id=fee_structure.institution_id,
        actor=actor,
        action=action,
        summary=f"Fee structure '{fee_structure.name}' was marked as {status_str}.",
        target_type="FeeStructure",
        target_id=str(fee_structure.pk),
        detail={"locked": new_status},
        ip_address=ip_address,
    )
    return fee_structure


@transaction.atomic
def delete_fee_structure(
    *,
    fee_structure,
    actor,
    ip_address=None,
):
    """Delete a fee structure (open or locked).

    Purges all associated payment allocations, receipts, payments,
    credit transactions, student fee assignments, items, and the fee structure itself.
    Audit-logged.
    """
    structure_pk = fee_structure.pk
    name = fee_structure.name
    klass_name = fee_structure.klass.name
    institution_id = fee_structure.institution_id

    # Cleanly remove all payment-related rows under assignments of this structure
    # and reconcile affected students' cached credit_balance.
    student_credit_deltas = {}
    students_by_id = {}
    for assignment in fee_structure.assignments.select_related("student").all():
        student = assignment.student
        students_by_id[student.pk] = student
        for payment in assignment.payments.all():
            PaymentItemAllocation.unscoped.filter(payment=payment).delete()
            for ct in CreditTransaction.unscoped.filter(source_payment=payment):
                student_credit_deltas[student.pk] = (
                    student_credit_deltas.get(student.pk, Decimal("0.00"))
                    - (ct.amount or Decimal("0.00"))
                )
            CreditTransaction.unscoped.filter(source_payment=payment).delete()
            if hasattr(payment, "receipt") and payment.receipt:
                payment.receipt.delete()
            payment.delete()
        for ct in CreditTransaction.unscoped.filter(applied_to_assignment=assignment):
            student_credit_deltas[student.pk] = (
                student_credit_deltas.get(student.pk, Decimal("0.00"))
                - (ct.amount or Decimal("0.00"))
            )
        CreditTransaction.unscoped.filter(applied_to_assignment=assignment).delete()
        assignment.delete()

    for s_pk, delta in student_credit_deltas.items():
        if delta != Decimal("0.00"):
            st = students_by_id[s_pk]
            st.credit_balance = max(Decimal("0.00"), (st.credit_balance or Decimal("0.00")) + delta)
            st.save(update_fields=["credit_balance"])

    # Delete items
    fee_structure.items.all().delete()
    # Delete structure
    fee_structure.delete()

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="fee_structure.deleted",
        summary=f"Deleted fee structure '{name}' for {klass_name}",
        target_type="FeeStructure",
        target_id=str(structure_pk),
        ip_address=ip_address,
    )



# --------------------------------------------------------------------------- #
# Fee adjustments
# --------------------------------------------------------------------------- #
@transaction.atomic
def adjust_student_fee(
    *,
    assignment,
    new_amount,
    reason,
    actor,
    ip_address=None,
):
    """Adjust a student's fee assignment amount. Reason is required.

    This is the only path to correct a fee after the parent structure is locked
    (docs/02_Database.md).
    """
    if not reason.strip():
        raise ValidationError("A reason is required for fee adjustments.")

    old_amount = assignment.amount_due
    assignment.amount_due = new_amount
    assignment.adjustment_reason = reason
    assignment.adjusted_at = timezone.now()
    assignment.save(update_fields=["amount_due", "adjustment_reason", "adjusted_at"])

    write_audit_log(
        institution_id=assignment.institution_id,
        actor=actor,
        action="fee_assignment.adjusted",
        summary=(
            f"Adjusted fee for {assignment.student.full_name}: "
            f"{old_amount} → {new_amount}"
        ),
        target_type="StudentFeeAssignment",
        target_id=str(assignment.pk),
        reason=reason,
        detail={"old_amount": str(old_amount), "new_amount": str(new_amount)},
        ip_address=ip_address,
    )

    return assignment


# --------------------------------------------------------------------------- #
# Payment recording
# --------------------------------------------------------------------------- #
@transaction.atomic
def record_payment(
    *,
    assignment: StudentFeeAssignment,
    amount: Decimal,
    payment_date,
    method: str,
    actor=None,
    apply_credit: bool = False,
    item_allocations: list[dict] = None,
    deposit_amount: Decimal = Decimal("0.00"),
    ip_address=None,
) -> tuple[Payment, Receipt, Decimal, Decimal]:
    """Record a payment atomically with receipt number generation.

    The single write path for money landing in the system. Enforces:
      1. If apply_credit is true, applies available student credit up to the
         outstanding balance (creating a negative CreditTransaction)
      2. Creates the Payment row
      2b. Creates PaymentItemAllocation rows (custom item allocations or auto-waterfall)
      3. Flips fee_structure.locked to true if not already locked
      4. Increments the receipt counter for (institution, year) and creates the
         Receipt row
      5. If the payment + any applied credit exceeds the outstanding balance,
         record the excess as a positive CreditTransaction
      6. Update the student's cached credit_balance

    Returns (payment, receipt, credit_applied, credit_created).
    """
    from students.models import Student

    student = assignment.student
    institution = assignment.institution

    credit_applied = Decimal("0.00")
    credit_created = Decimal("0.00")
    outstanding = assignment.outstanding_balance

    # Step 1: Apply existing credit if requested
    if apply_credit and student.credit_balance > 0:
        selected_alloc_total = sum(
            (
                Decimal(str(alloc.get("amount", "0.00")))
                for alloc in (item_allocations or [])
                if Decimal(str(alloc.get("amount", "0.00"))) > Decimal("0.00")
            ),
            Decimal("0.00"),
        )
        max_credit_for_selection = (
            min(outstanding, selected_alloc_total)
            if (item_allocations and selected_alloc_total > Decimal("0.00"))
            else outstanding
        )
        credit_to_apply = min(student.credit_balance, max_credit_for_selection)
        if credit_to_apply > 0:
            CreditTransaction.unscoped.create(
                institution_id=institution.pk,
                amount=-credit_to_apply,
                applied_to_assignment=assignment,
            )
            student.credit_balance -= credit_to_apply
            student.save(update_fields=["credit_balance"])
            credit_applied = credit_to_apply

    # Step 2: Determine actual cash/external payment amount.
    # If the caller submitted a gross settlement amount (e.g. 430,000) while also applying credit,
    # clamp actual_payment_amount to max(0, amount - credit_applied) so that credit is not
    # immediately refunded back as an accidental overpayment in Step 5.
    actual_payment_amount = amount
    if credit_applied > 0 and (amount + credit_applied) > outstanding:
        fee_portion = max(Decimal("0.00"), amount - deposit_amount)
        if (fee_portion + credit_applied) > outstanding:
            fee_portion = max(Decimal("0.00"), fee_portion - credit_applied)
        actual_payment_amount = fee_portion + deposit_amount

    # If credit covers the entire fee payment and no cash/deposit is paid,
    # record the transaction as pure student credit regardless of form selection.
    if actual_payment_amount == Decimal("0.00") and credit_applied > Decimal("0.00"):
        method = PaymentMethod.CREDIT

    payment = Payment.unscoped.create(
        institution_id=institution.pk,
        assignment=assignment,
        amount=actual_payment_amount,
        credit_applied=credit_applied,
        payment_date=payment_date,
        method=method,
        recorded_by=actor,
    )

    # Step 2b: Create line-item allocations
    recorded_allocations = []
    if item_allocations:
        for alloc in item_allocations:
            fee_item_id = alloc.get("fee_item_id")
            alloc_amt = Decimal(str(alloc.get("amount", "0.00")))
            if alloc_amt > 0 and fee_item_id:
                s_item = StudentFeeItem.objects.filter(
                    pk=fee_item_id, assignment=assignment, fee_structure_item__isnull=True
                ).first()
                if s_item:
                    PaymentItemAllocation.unscoped.create(
                        institution_id=institution.pk,
                        payment=payment,
                        student_fee_item=s_item,
                        amount=alloc_amt,
                    )
                    recorded_allocations.append({
                        "student_fee_item_id": s_item.pk,
                        "amount": str(alloc_amt),
                    })
                elif FeeStructureItem.objects.filter(pk=fee_item_id, fee_structure=assignment.fee_structure).exists():
                    PaymentItemAllocation.unscoped.create(
                        institution_id=institution.pk,
                        payment=payment,
                        fee_item_id=fee_item_id,
                        amount=alloc_amt,
                    )
                    recorded_allocations.append({
                        "fee_item_id": fee_item_id,
                        "amount": str(alloc_amt),
                    })
                elif StudentFeeItem.objects.filter(pk=fee_item_id, assignment=assignment).exists():
                    PaymentItemAllocation.unscoped.create(
                        institution_id=institution.pk,
                        payment=payment,
                        student_fee_item_id=fee_item_id,
                        amount=alloc_amt,
                    )
                    recorded_allocations.append({
                        "student_fee_item_id": fee_item_id,
                        "amount": str(alloc_amt),
                    })
    else:
        # Fallback automatic priority waterfall allocation
        breakdown = assignment.get_item_breakdown(exclude_payment_id=payment.pk)
        fee_payment_portion = max(Decimal("0.00"), actual_payment_amount - deposit_amount)
        remaining_to_allocate = fee_payment_portion + credit_applied
        for item_data in breakdown:
            if remaining_to_allocate <= 0:
                break
            needed = item_data["remaining"]
            if needed > 0:
                alloc_amt = min(needed, remaining_to_allocate)
                raw_item = item_data.get("fee_item")
                if isinstance(raw_item, StudentFeeItem):
                    if raw_item.fee_structure_item_id:
                        PaymentItemAllocation.unscoped.create(
                            institution_id=institution.pk,
                            payment=payment,
                            fee_item_id=raw_item.fee_structure_item_id,
                            amount=alloc_amt,
                        )
                        recorded_allocations.append({
                            "fee_item_id": raw_item.fee_structure_item_id,
                            "amount": str(alloc_amt),
                        })
                    else:
                        PaymentItemAllocation.unscoped.create(
                            institution_id=institution.pk,
                            payment=payment,
                            student_fee_item=raw_item,
                            amount=alloc_amt,
                        )
                        recorded_allocations.append({
                            "student_fee_item_id": raw_item.pk,
                            "amount": str(alloc_amt),
                        })
                elif isinstance(raw_item, FeeStructureItem):
                    PaymentItemAllocation.unscoped.create(
                        institution_id=institution.pk,
                        payment=payment,
                        fee_item=raw_item,
                        amount=alloc_amt,
                    )
                    recorded_allocations.append({
                        "fee_item_id": raw_item.pk,
                        "amount": str(alloc_amt),
                    })
                remaining_to_allocate -= alloc_amt

    # Create allocation for advance deposit if specified
    if deposit_amount > Decimal("0.00"):
        PaymentItemAllocation.unscoped.create(
            institution_id=institution.pk,
            payment=payment,
            fee_item=None,
            student_fee_item=None,
            amount=deposit_amount,
        )
        recorded_allocations.append({
            "is_deposit": True,
            "name": "Deposit for Next Term (Advance Credit)",
            "amount": str(deposit_amount),
        })

    # Step 3: Lock the fee structure (CR-002, application-layer only)
    fee_structure = assignment.fee_structure
    if not fee_structure.locked:
        fee_structure.locked = True
        fee_structure.save(update_fields=["locked"])

    # Step 4: Receipt number and Receipt row
    from zoneinfo import ZoneInfo

    now = timezone.now().astimezone(ZoneInfo(institution.timezone))
    year = now.year
    seq = next_sequence_number(
        institution.pk, InstitutionNumberSequence.Kind.RECEIPT, year
    )
    receipt_number = format_sequence(institution.code, year, seq)

    receipt = Receipt.unscoped.create(
        institution_id=institution.pk,
        payment=payment,
        receipt_number=receipt_number,
        issued_by=actor,
    )

    # Step 5: Record advance deposits and any current-term overpayments as student credit
    fee_payment_portion = max(Decimal("0.00"), actual_payment_amount - deposit_amount)
    overpayment_portion = max(
        Decimal("0.00"), (fee_payment_portion + credit_applied) - outstanding
    )
    credit_created = deposit_amount + overpayment_portion
    if credit_created > Decimal("0.00"):
        CreditTransaction.unscoped.create(
            institution_id=institution.pk,
            amount=credit_created,
            source_payment=payment,
        )
        student.credit_balance += credit_created
        student.save(update_fields=["credit_balance"])

    # Step 6: Audit log
    summary_parts = [
        f"Recorded payment of {actual_payment_amount} for {student.full_name}",
        f"(receipt {receipt_number})",
    ]
    if credit_applied > 0:
        summary_parts.append(f"— {credit_applied} credit applied")
    if deposit_amount > 0:
        summary_parts.append(f"— includes ₦{deposit_amount} advance deposit for next term")
    elif credit_created > 0:
        summary_parts.append(f"— {credit_created} credit generated from overpayment")

    write_audit_log(
        institution_id=institution.pk,
        actor=actor,
        action="payment.recorded",
        summary=" ".join(summary_parts)[:255],
        target_type="Payment",
        target_id=str(payment.pk),
        detail={
            "amount": str(actual_payment_amount),
            "deposit_amount": str(deposit_amount),
            "method": method,
            "receipt_number": receipt_number,
            "student_id": student.pk,
            "assignment_id": assignment.pk,
            "credit_applied": str(credit_applied),
            "credit_created": str(credit_created),
            "allocations": recorded_allocations,
        },
        ip_address=ip_address,
    )

    return payment, receipt, credit_applied, credit_created


# --------------------------------------------------------------------------- #
# Payment reversal
# --------------------------------------------------------------------------- #
@transaction.atomic
def reverse_payment(
    *,
    payment,
    reason,
    actor,
    ip_address=None,
    _allow_family_member: bool = False,
):
    """Reverse an active payment.

    Marks the payment as reversed, and if an overpayment credit was created from
    this payment, removes that credit from the student's balance.

    The receipt remains for audit purposes — it is never deleted.
    """
    if not reason.strip():
        raise ValidationError("A reason is required for payment reversals.")

    if payment.status == PaymentStatus.REVERSED:
        raise ValidationError("This payment has already been reversed.")

    if payment.family_payment_id and not _allow_family_member:
        raise ValidationError(
            "This payment is part of a Family Payment. "
            "Reverse the Family Payment to reverse all linked child payments together."
        )

    student = payment.assignment.student

    # Reverse any overpayment credit that was sourced from this payment
    overpayment_credits = CreditTransaction.unscoped.filter(
        source_payment=payment,
        amount__gt=0,
    )
    credit_reversed = Decimal("0.00")
    for credit in overpayment_credits:
        credit_reversed += credit.amount
    if credit_reversed > 0:
        student.credit_balance -= credit_reversed
        # Floor at zero — defensive, should not happen with correct bookkeeping
        if student.credit_balance < 0:
            student.credit_balance = Decimal("0.00")
        student.save(update_fields=["credit_balance"])
        CreditTransaction.unscoped.create(
            institution_id=payment.institution_id,
            amount=-credit_reversed,
            source_payment=payment,
        )

    # If the payment was made via credit or included credit, restore the credit balance to the student
    # and offset the applied credit on the fee assignment so the outstanding balance goes back up
    credit_to_restore = Decimal("0.00")
    if payment.credit_applied and payment.credit_applied > Decimal("0.00"):
        credit_to_restore += payment.credit_applied
    elif payment.method == PaymentMethod.CREDIT:
        credit_to_restore += payment.amount

    if credit_to_restore > Decimal("0.00"):
        student.credit_balance += credit_to_restore
        student.save(update_fields=["credit_balance"])
        CreditTransaction.unscoped.create(
            institution_id=payment.institution_id,
            amount=credit_to_restore,
            applied_to_assignment=payment.assignment,
        )

    payment.status = PaymentStatus.REVERSED
    payment.reversal_reason = reason
    payment.reversed_at = timezone.now()
    payment.save(update_fields=["status", "reversal_reason", "reversed_at"])

    receipt_number = getattr(payment.receipt, "receipt_number", "—")

    summary_text = f"Reversed payment of {payment.total_settled} for {student.full_name} (receipt {receipt_number})"
    if credit_to_restore > Decimal("0.00"):
        summary_text += f" — restored ₦{credit_to_restore} credit"

    write_audit_log(
        institution_id=payment.institution_id,
        actor=actor,
        action="payment.reversed",
        summary=summary_text[:255],
        target_type="Payment",
        target_id=str(payment.pk),
        reason=reason,
        detail={
            "amount": str(payment.amount),
            "total_settled": str(payment.total_settled),
            "receipt_number": receipt_number,
            "credit_reversed": str(credit_reversed),
            "credit_restored": str(credit_to_restore),
        },
        ip_address=ip_address,
    )

    return payment
