"""
Parents Directory services: phone normalization, smart sibling deduplication,
backfill consolidation, manual link/unlink, duplicate merging, and family
outstanding balance summary.
"""

from decimal import Decimal
import re

from django.db import transaction

from core.services import write_audit_log

from .models import Parent, Student, StudentEnrollment


def normalize_phone(raw):
    """Normalize phone numbers so '0803 123 4567' and '+2348031234567' match."""
    digits = re.sub(r"\D+", "", str(raw or ""))
    if not digits:
        return ""
    # Nigerian international prefix (+234 / 234 + 10 digits) -> local 0 + 10 digits
    if digits.startswith("234") and len(digits) == 13:
        digits = "0" + digits[3:]
    elif digits.startswith("00234") and len(digits) == 15:
        digits = "0" + digits[5:]
    return digits[:32]


def find_or_create_parent_for_student(student):
    """Match an existing unique Parent for `student` or create one, then link."""
    institution_id = student.institution_id
    name = (student.guardian_name or "").strip() or (
        student.father_name or student.mother_name or "Unnamed Guardian"
    ).strip()
    phone = (student.guardian_phone or "").strip()
    norm_phone = normalize_phone(phone)
    email = (student.guardian_email or "").strip()
    address = (student.address or "").strip()

    parent = None
    qs = Parent.unscoped.filter(institution_id=institution_id)
    if norm_phone:
        parent = qs.filter(normalized_phone=norm_phone).order_by("id").first()
    if parent is None and email:
        parent = qs.filter(email__iexact=email).order_by("id").first()
    if parent is None and not norm_phone and not email and name:
        parent = qs.filter(full_name__iexact=name).order_by("id").first()

    if parent is None:
        parent = Parent.unscoped.create(
            institution_id=institution_id,
            full_name=name[:150],
            phone=phone[:32],
            normalized_phone=norm_phone,
            email=email,
            address=address,
        )
    else:
        changed = []
        if not parent.phone and phone:
            parent.phone = phone[:32]
            parent.normalized_phone = norm_phone
            changed.extend(["phone", "normalized_phone"])
        if not parent.email and email:
            parent.email = email
            changed.append("email")
        if not parent.address and address:
            parent.address = address
            changed.append("address")
        if (not parent.full_name or parent.full_name == "Unnamed Guardian") and name:
            parent.full_name = name[:150]
            changed.append("full_name")
        if changed:
            changed.append("updated_at")
            parent.save(update_fields=changed)

    if student.parent_id != parent.pk:
        student.parent = parent
        student.save(update_fields=["parent"])
    return parent


@transaction.atomic
def consolidate_institution_parents(institution_id):
    """Link all unlinked students in the institution to deduplicated Parent rows."""
    unlinked = list(
        Student.unscoped.filter(
            institution_id=institution_id, parent__isnull=True
        ).order_by("id")
    )
    for student in unlinked:
        find_or_create_parent_for_student(student)
    return len(unlinked)


@transaction.atomic
def save_parent(
    *,
    institution_id,
    parent=None,
    data,
    sync_to_children=False,
    actor=None,
    ip_address=None,
):
    phone = (data.get("phone") or "").strip()[:32]
    norm_phone = normalize_phone(phone)
    is_new = parent is None
    if is_new:
        parent = Parent.objects.create(
            institution_id=institution_id,
            full_name=data["full_name"].strip()[:150],
            phone=phone,
            normalized_phone=norm_phone,
            email=(data.get("email") or "").strip(),
            address=(data.get("address") or "").strip(),
            notes=(data.get("notes") or "").strip(),
        )
        action = "parent.created"
        summary = f"Added parent {parent.full_name}"
    else:
        parent.full_name = data["full_name"].strip()[:150]
        parent.phone = phone
        parent.normalized_phone = norm_phone
        parent.email = (data.get("email") or "").strip()
        parent.address = (data.get("address") or "").strip()
        parent.notes = (data.get("notes") or "").strip()
        parent.save(
            update_fields=[
                "full_name",
                "phone",
                "normalized_phone",
                "email",
                "address",
                "notes",
                "updated_at",
            ]
        )
        action = "parent.updated"
        summary = f"Updated parent {parent.full_name}"

        if sync_to_children:
            update_kwargs = {"guardian_name": parent.full_name[:100]}
            if parent.phone:
                update_kwargs["guardian_phone"] = parent.phone[:20]
            if parent.email:
                update_kwargs["guardian_email"] = parent.email
            if parent.address:
                update_kwargs["address"] = parent.address
            Student.objects.filter(
                institution_id=institution_id, parent=parent
            ).update(**update_kwargs)

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action=action,
        summary=summary,
        target_type="Parent",
        target_id=str(parent.pk),
        ip_address=ip_address,
    )
    return parent


@transaction.atomic
def link_student_to_parent(*, institution_id, parent, student, actor=None, ip_address=None):
    student.parent = parent
    student.save(update_fields=["parent"])
    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="parent.student_linked",
        summary=f"Linked {student.full_name} to parent {parent.full_name}",
        target_type="Parent",
        target_id=str(parent.pk),
        detail={"student_id": student.pk, "admission_number": student.admission_number},
        ip_address=ip_address,
    )


@transaction.atomic
def unlink_student_from_parent(
    *, institution_id, parent, student, actor=None, ip_address=None
):
    if student.parent_id == parent.pk:
        student.parent = None
        student.save(update_fields=["parent"])
        write_audit_log(
            institution_id=institution_id,
            actor=actor,
            action="parent.student_unlinked",
            summary=f"Unlinked {student.full_name} from parent {parent.full_name}",
            target_type="Parent",
            target_id=str(parent.pk),
            detail={"student_id": student.pk},
            ip_address=ip_address,
        )


@transaction.atomic
def merge_parents(
    *, institution_id, source_parent, target_parent, actor=None, ip_address=None
):
    if source_parent.pk == target_parent.pk:
        raise ValueError("Cannot merge a parent record into itself.")

    changed = []
    if not target_parent.phone and source_parent.phone:
        target_parent.phone = source_parent.phone
        target_parent.normalized_phone = source_parent.normalized_phone
        changed.extend(["phone", "normalized_phone"])
    if not target_parent.email and source_parent.email:
        target_parent.email = source_parent.email
        changed.append("email")
    if not target_parent.address and source_parent.address:
        target_parent.address = source_parent.address
        changed.append("address")
    if source_parent.notes:
        merged_note = (
            f"{target_parent.notes}\n{source_parent.notes}".strip()
            if target_parent.notes
            else source_parent.notes
        )
        target_parent.notes = merged_note[:1000]
        changed.append("notes")
    if changed:
        changed.append("updated_at")
        target_parent.save(update_fields=changed)

    moved_count = Student.objects.filter(
        institution_id=institution_id, parent=source_parent
    ).update(parent=target_parent)
    from billing.models import FamilyPayment

    FamilyPayment.unscoped.filter(
        institution_id=institution_id, parent=source_parent
    ).update(parent=target_parent)
    src_name = source_parent.full_name
    src_id = source_parent.pk
    source_parent.delete()

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="parent.merged",
        summary=f"Merged duplicate parent '{src_name}' into '{target_parent.full_name}' ({moved_count} students moved)",
        target_type="Parent",
        target_id=str(target_parent.pk),
        detail={"merged_from_id": src_id, "moved_students": moved_count},
        ip_address=ip_address,
    )
    return moved_count


def _current_class_map(institution_id, student_ids):
    if not student_ids:
        return {}
    enrollments = (
        StudentEnrollment.objects.filter(
            institution_id=institution_id, student_id__in=student_ids
        )
        .select_related("klass")
        .order_by("student_id", "-enrolled_at", "-pk")
    )
    result = {}
    for en in enrollments:
        if en.student_id not in result:
            result[en.student_id] = en.klass
    return result


def get_parent_family_financials(institution_id, parent):
    """Return per-child class & outstanding balance plus total family balance."""
    from billing.models import StudentFeeAssignment

    children = list(
        Student.objects.filter(institution_id=institution_id, parent=parent).order_by(
            "last_name", "first_name"
        )
    )
    child_ids = [c.pk for c in children]
    class_map = _current_class_map(institution_id, child_ids)

    balances = {cid: Decimal("0.00") for cid in child_ids}
    if child_ids:
        assignments = (
            StudentFeeAssignment.unscoped.filter(
                institution_id=institution_id, student_id__in=child_ids
            )
            .select_related("fee_structure")
            .prefetch_related("payments__credit_transactions", "applied_credits")
        )
        for a in assignments:
            bal = a.outstanding_balance
            if bal > Decimal("0.00"):
                balances[a.student_id] += bal

    rows = []
    total_outstanding = Decimal("0.00")
    for child in children:
        bal = balances.get(child.pk, Decimal("0.00"))
        total_outstanding += bal
        rows.append(
            {
                "student": child,
                "klass": class_map.get(child.pk),
                "outstanding": bal,
            }
        )
    return rows, total_outstanding
