"""
Permanent institution deletion (Owner self-delete).

Deletes every tenant-scoped row belonging to the institution in strict
child-before-parent order inside `institution_db_context(institution.pk)` so
PostgreSQL FORCE ROW LEVEL SECURITY permits the purge and physically blocks
touching any other institution's rows.
"""

from django.core.exceptions import PermissionDenied
from django.db import transaction

from core.middleware import institution_db_context
from core.models import AuditLog, EmailVerificationCode, Institution, InstitutionNumberSequence


@transaction.atomic
def delete_institution_permanently(*, institution, actor):
    """Permanently purge an institution, all its data, and all its users."""
    if (
        not actor
        or not actor.is_authenticated
        or getattr(actor, "institution_id", None) != institution.pk
        or not actor.is_owner
    ):
        raise PermissionDenied("Only the school Owner can permanently delete this school.")

    inst_id = institution.pk
    summary = {
        "school_name": institution.name,
        "school_code": institution.code,
        "owner_email": actor.email,
        "owner_name": actor.full_name,
        "institution_email": institution.email,
    }

    from academic.models import Class, Session, Term
    from accounts.models import User
    from admissions.models import AdmissionApplication
    from attendance.models import AttendanceRecord, ClassAttendanceRegister
    from billing.models import (
        CreditTransaction,
        FamilyPayment,
        FeeStructure,
        FeeStructureItem,
        MasterFeePackage,
        MasterFeePackageItem,
        Payment,
        PaymentItemAllocation,
        Receipt,
        StudentFeeAssignment,
        StudentFeeItem,
    )
    from staff.models import StaffAttendanceRecord, StaffProfile, StaffSubject
    from students.models import (
        BulkImportBatch,
        BulkImportRow,
        Parent,
        Student,
        StudentEnrollment,
    )
    from timetable.models import PeriodSlot, Subject, TimetableEntry, TimetableImportBatch

    with institution_db_context(inst_id):
        emails = {
            e.strip().lower()
            for e in User.objects.filter(institution_id=inst_id).values_list("email", flat=True)
            if e and e.strip()
        }
        if institution.email and institution.email.strip():
            emails.add(institution.email.strip().lower())

        # 1. Billing (deepest leaves first)
        PaymentItemAllocation.unscoped.filter(institution_id=inst_id).delete()
        CreditTransaction.unscoped.filter(institution_id=inst_id).delete()
        Receipt.unscoped.filter(institution_id=inst_id).delete()
        Payment.unscoped.filter(institution_id=inst_id).delete()
        FamilyPayment.unscoped.filter(institution_id=inst_id).delete()
        StudentFeeItem.unscoped.filter(institution_id=inst_id).delete()
        StudentFeeAssignment.unscoped.filter(institution_id=inst_id).delete()
        FeeStructureItem.unscoped.filter(institution_id=inst_id).delete()
        FeeStructure.unscoped.filter(institution_id=inst_id).delete()
        MasterFeePackageItem.unscoped.filter(institution_id=inst_id).delete()
        MasterFeePackage.unscoped.filter(institution_id=inst_id).delete()

        # 2. Student attendance
        AttendanceRecord.unscoped.filter(institution_id=inst_id).delete()
        ClassAttendanceRegister.unscoped.filter(institution_id=inst_id).delete()

        # 3. Staff & staff attendance
        StaffAttendanceRecord.unscoped.filter(institution_id=inst_id).delete()
        StaffSubject.unscoped.filter(institution_id=inst_id).delete()
        StaffProfile.unscoped.filter(institution_id=inst_id).delete()

        # 4. Timetable
        TimetableEntry.unscoped.filter(institution_id=inst_id).delete()
        TimetableImportBatch.unscoped.filter(institution_id=inst_id).delete()
        PeriodSlot.unscoped.filter(institution_id=inst_id).delete()
        Subject.unscoped.filter(institution_id=inst_id).delete()

        # 5. Admissions, imports, enrollments, students & parents
        AdmissionApplication.unscoped.filter(institution_id=inst_id).delete()
        BulkImportRow.unscoped.filter(institution_id=inst_id).delete()
        BulkImportBatch.unscoped.filter(institution_id=inst_id).delete()
        StudentEnrollment.unscoped.filter(institution_id=inst_id).delete()
        Student.unscoped.filter(institution_id=inst_id).delete()
        Parent.unscoped.filter(institution_id=inst_id).delete()

        # 6. Academic structure
        Class.unscoped.filter(institution_id=inst_id).delete()
        Term.unscoped.filter(institution_id=inst_id).delete()
        Session.unscoped.filter(institution_id=inst_id).delete()

        # 7. Audit logs, sequences, OTP codes & users
        AuditLog.unscoped.filter(institution_id=inst_id).delete()
        InstitutionNumberSequence.unscoped.filter(institution_id=inst_id).delete()
        if emails:
            EmailVerificationCode.objects.filter(email__in=emails).delete()
        User.objects.filter(institution_id=inst_id).delete()

        # 8. Finally remove the Institution row itself
        Institution.objects.filter(pk=inst_id).delete()

    return summary
