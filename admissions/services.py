"""
Admissions Lite services: sequential application numbering, lifecycle updates,
and one-click atomic conversion from Accepted Application to active Student.
"""

from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.models import InstitutionNumberSequence
from core.services import format_sequence, next_sequence_number, write_audit_log
from students.models import Student
from students.services import create_student

from .models import AdmissionApplication, ApplicationStatus

DECISION_STATUSES = frozenset(
    {
        ApplicationStatus.ACCEPTED,
        ApplicationStatus.REJECTED,
        ApplicationStatus.WAITLISTED,
        ApplicationStatus.WITHDRAWN,
    }
)

EDITABLE_STATUSES = frozenset(
    {
        ApplicationStatus.NEW,
        ApplicationStatus.UNDER_REVIEW,
        ApplicationStatus.ACCEPTED,
        ApplicationStatus.WAITLISTED,
        ApplicationStatus.REJECTED,
        ApplicationStatus.WITHDRAWN,
    }
)


def _generate_application_number(institution):
    now = timezone.now().astimezone(ZoneInfo(institution.timezone))
    seq = next_sequence_number(
        institution.pk, InstitutionNumberSequence.Kind.APPLICATION, now.year
    )
    return f"APP-{format_sequence(institution.code, now.year, seq)}"


@transaction.atomic
def create_application(
    *, institution, data, actor=None, ip_address=None
) -> AdmissionApplication:
    app_number = _generate_application_number(institution)
    application = AdmissionApplication.unscoped.create(
        institution_id=institution.pk,
        application_number=app_number,
        first_name=data["first_name"].strip(),
        middle_name=(data.get("middle_name") or "").strip(),
        last_name=data["last_name"].strip(),
        gender=data["gender"],
        date_of_birth=data["date_of_birth"],
        previous_school=(data.get("previous_school") or "").strip(),
        previous_class=(data.get("previous_class") or "").strip(),
        father_name=(data.get("father_name") or "").strip(),
        mother_name=(data.get("mother_name") or "").strip(),
        guardian_name=data["guardian_name"].strip(),
        guardian_phone=data["guardian_phone"].strip(),
        guardian_email=(data.get("guardian_email") or "").strip(),
        address=(data.get("address") or "").strip(),
        target_class=data["target_class"],
        session=data["session"],
        application_date=data.get("application_date") or timezone.localdate(),
        documents_checklist=(data.get("documents_checklist") or "").strip(),
        notes=(data.get("notes") or "").strip(),
        status=ApplicationStatus.NEW,
        created_by=actor if getattr(actor, "pk", None) else None,
    )

    write_audit_log(
        institution_id=institution.pk,
        actor=actor,
        action="admission.created",
        summary=f"Created admission application {app_number} for {application.full_name}",
        target_type="AdmissionApplication",
        target_id=str(application.pk),
        detail={
            "application_number": app_number,
            "target_class": application.target_class.name,
            "session": application.session.name,
        },
        ip_address=ip_address,
    )
    return application


@transaction.atomic
def update_application(
    *, application: AdmissionApplication, data, actor=None, ip_address=None
) -> AdmissionApplication:
    if application.is_converted:
        raise ValidationError(
            "Converted applications cannot be edited. Update the Student Profile instead."
        )

    application.first_name = data["first_name"].strip()
    application.middle_name = (data.get("middle_name") or "").strip()
    application.last_name = data["last_name"].strip()
    application.gender = data["gender"]
    application.date_of_birth = data["date_of_birth"]
    application.previous_school = (data.get("previous_school") or "").strip()
    application.previous_class = (data.get("previous_class") or "").strip()
    application.father_name = (data.get("father_name") or "").strip()
    application.mother_name = (data.get("mother_name") or "").strip()
    application.guardian_name = data["guardian_name"].strip()
    application.guardian_phone = data["guardian_phone"].strip()
    application.guardian_email = (data.get("guardian_email") or "").strip()
    application.address = (data.get("address") or "").strip()
    application.target_class = data["target_class"]
    application.session = data["session"]
    application.application_date = data.get("application_date") or application.application_date
    application.documents_checklist = (data.get("documents_checklist") or "").strip()
    application.notes = (data.get("notes") or "").strip()
    application.save()

    write_audit_log(
        institution_id=application.institution_id,
        actor=actor,
        action="admission.updated",
        summary=f"Updated admission application {application.application_number} ({application.full_name})",
        target_type="AdmissionApplication",
        target_id=str(application.pk),
        ip_address=ip_address,
    )
    return application


@transaction.atomic
def update_application_status(
    *,
    application: AdmissionApplication,
    new_status: str,
    decision_notes: str = "",
    assessment_score=None,
    interview_date=None,
    actor=None,
    ip_address=None,
) -> AdmissionApplication:
    if application.is_converted:
        raise ValidationError(
            "This application has already been converted to an enrolled student."
        )

    if new_status == ApplicationStatus.ENROLLED:
        raise ValidationError(
            "Use 'Convert to Student' to mark an accepted applicant as Enrolled."
        )

    if new_status not in EDITABLE_STATUSES:
        raise ValidationError("Invalid application status.")

    old_status = application.status
    application.status = new_status
    application.decision_notes = (decision_notes or "").strip()
    if assessment_score is not None:
        application.assessment_score = (assessment_score or "").strip()
    if interview_date is not None:
        application.interview_date = interview_date
    if new_status in DECISION_STATUSES:
        application.decision_date = timezone.localdate()
        application.reviewed_by = actor if getattr(actor, "pk", None) else None
    application.save()

    write_audit_log(
        institution_id=application.institution_id,
        actor=actor,
        action="admission.status_changed",
        summary=(
            f"Application {application.application_number} status: "
            f"{old_status} → {new_status}"
        ),
        target_type="AdmissionApplication",
        target_id=str(application.pk),
        reason=application.decision_notes,
        detail={
            "application_number": application.application_number,
            "old_status": old_status,
            "new_status": new_status,
            "assessment_score": application.assessment_score,
        },
        ip_address=ip_address,
    )
    return application


@transaction.atomic
def convert_application_to_student(
    *,
    application: AdmissionApplication,
    klass,
    session,
    term,
    date_of_admission=None,
    fee_structure=None,
    assign_active_fee: bool = True,
    actor=None,
    ip_address=None,
) -> Student:
    if application.is_converted:
        raise ValidationError("This application has already been converted to a student.")

    if application.status != ApplicationStatus.ACCEPTED:
        raise ValidationError(
            "Only Accepted applications can be converted to students."
        )

    inst_id = application.institution_id
    if klass.institution_id != inst_id:
        raise ValidationError("Selected class belongs to another institution.")
    if session.institution_id != inst_id:
        raise ValidationError("Selected session belongs to another institution.")
    if term.institution_id != inst_id or term.session_id != session.pk:
        raise ValidationError("Selected term does not belong to the chosen session.")
    if fee_structure is not None and fee_structure.institution_id != inst_id:
        raise ValidationError("Selected fee structure belongs to another institution.")

    student = Student(
        first_name=application.first_name,
        middle_name=application.middle_name,
        last_name=application.last_name,
        gender=application.gender,
        date_of_birth=application.date_of_birth,
        father_name=application.father_name,
        mother_name=application.mother_name,
        guardian_name=application.guardian_name,
        guardian_phone=application.guardian_phone,
        guardian_email=application.guardian_email,
        address=application.address,
        date_of_admission=date_of_admission or timezone.localdate(),
    )

    student = create_student(
        institution=application.institution,
        student=student,
        klass=klass,
        session=session,
        term=term,
        actor=actor,
        ip_address=ip_address,
        assign_fee=(assign_active_fee and fee_structure is None),
    )

    if fee_structure is not None:
        from billing.models import StudentFeeAssignment
        from billing.services import _populate_student_fee_items

        assignment, created = StudentFeeAssignment.unscoped.get_or_create(
            institution_id=inst_id,
            student=student,
            fee_structure=fee_structure,
            defaults={"amount_due": fee_structure.total_amount},
        )
        if created:
            _populate_student_fee_items(assignment)

    application.converted_student = student
    application.converted_at = timezone.now()
    application.status = ApplicationStatus.ENROLLED
    application.save(update_fields=["converted_student", "converted_at", "status", "updated_at"])

    write_audit_log(
        institution_id=inst_id,
        actor=actor,
        action="admission.converted",
        summary=(
            f"Converted application {application.application_number} "
            f"to student {student.full_name} ({student.admission_number})"
        ),
        target_type="AdmissionApplication",
        target_id=str(application.pk),
        detail={
            "application_number": application.application_number,
            "student_id": student.pk,
            "admission_number": student.admission_number,
            "class": klass.name,
            "session": session.name,
            "term": term.name,
        },
        ip_address=ip_address,
    )
    return student
