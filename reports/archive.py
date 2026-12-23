"""
Full-school data archive exporter (.zip of Excel-ready UTF-8-BOM CSV files).

Built completely in memory using Python's stdlib zipfile so it runs cleanly on
Vercel serverless without temporary disk or cloud storage dependencies.
"""

import csv
import io
import zipfile

from django.http import HttpResponse
from django.utils import timezone

from academic.models import Class, Session, Term
from admissions.models import AdmissionApplication
from attendance.models import AttendanceRecord
from billing.models import FamilyPayment, Payment, StudentFeeAssignment
from core.models import AuditLog, Institution
from staff.models import StaffAttendanceRecord, StaffProfile
from students.models import Parent, Student, StudentEnrollment
from timetable.models import TimetableEntry
from timetable.services import DAY_LABELS


def _csv_bytes(headers, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def _current_class_map(institution_id):
    result = {}
    enrollments = (
        StudentEnrollment.objects.filter(institution_id=institution_id)
        .select_related("klass")
        .order_by("student_id", "-enrolled_at", "-pk")
    )
    for en in enrollments:
        if en.student_id not in result:
            result[en.student_id] = en.klass.name
    return result


def generate_full_school_archive_zip(institution_id):
    """Build and return an HttpResponse containing a full school .zip backup."""
    institution = Institution.objects.get(pk=institution_id)
    today_str = timezone.localdate().isoformat()
    safe_code = "".join(ch for ch in (institution.code or "SCHOOL") if ch.isalnum() or ch == "-")
    filename = f"AdminPilot_{safe_code}_Backup_{today_str}.zip"

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 01: School profile & academics
        acad_rows = [
            ["Institution", institution.name, institution.code, institution.get_type_display(), institution.email, institution.phone, institution.address, institution.timezone, institution.get_status_display()]
        ]
        for s in Session.objects.filter(institution_id=institution_id).order_by("start_date", "id"):
            acad_rows.append(["Session", s.name, str(s.start_date), str(s.end_date), "Current" if s.is_current else "", "", "", "", ""])
        for t in Term.objects.filter(institution_id=institution_id).select_related("session").order_by("session__start_date", "start_date", "id"):
            acad_rows.append(["Term", t.name, t.session.name, str(t.start_date), str(t.end_date), "Current" if t.is_current else "", "", "", ""])
        for c in Class.objects.filter(institution_id=institution_id).select_related("form_teacher").order_by("order", "name"):
            acad_rows.append(["Class", c.name, c.get_status_display(), c.form_teacher.full_name if c.form_teacher else "", "", "", "", "", ""])
        zf.writestr(
            "01_school_and_academics.csv",
            _csv_bytes(
                ["Record Type", "Name", "Col 1", "Col 2", "Col 3", "Col 4", "Col 5", "Col 6", "Col 7"],
                acad_rows,
            ),
        )

        # 02: Students
        class_map = _current_class_map(institution_id)
        student_rows = (
            (
                s.admission_number,
                s.full_name,
                s.get_gender_display(),
                str(s.date_of_birth),
                class_map.get(s.pk, ""),
                s.guardian_name,
                s.guardian_phone,
                s.guardian_email,
                s.father_name,
                s.mother_name,
                s.address,
                str(s.date_of_admission or ""),
                f"{s.credit_balance:.2f}",
                s.get_status_display(),
            )
            for s in Student.objects.filter(institution_id=institution_id).order_by("last_name", "first_name", "id")
        )
        zf.writestr(
            "02_students.csv",
            _csv_bytes(
                [
                    "Admission Number",
                    "Full Name",
                    "Gender",
                    "Date of Birth",
                    "Current Class",
                    "Guardian Name",
                    "Guardian Phone",
                    "Guardian Email",
                    "Father Name",
                    "Mother Name",
                    "Address",
                    "Date of Admission",
                    "Credit Balance (NGN)",
                    "Status",
                ],
                student_rows,
            ),
        )

        # 03: Parents
        parent_rows = []
        for p in Parent.objects.filter(institution_id=institution_id).prefetch_related("children").order_by("full_name", "id"):
            kids = list(p.children.all())
            parent_rows.append(
                (
                    p.full_name,
                    p.phone,
                    p.email,
                    p.address,
                    len(kids),
                    "; ".join(k.full_name for k in kids),
                    p.notes,
                )
            )
        zf.writestr(
            "03_parents.csv",
            _csv_bytes(
                ["Full Name", "Phone", "Email", "Address", "Children Count", "Linked Children", "Notes"],
                parent_rows,
            ),
        )

        # 04: Fee assignments & balances
        fee_rows = (
            (
                a.student.admission_number,
                a.student.full_name,
                a.fee_structure.name,
                a.fee_structure.klass.name,
                a.fee_structure.session.name,
                a.fee_structure.term.name,
                f"{a.amount_due:.2f}",
                f"{a.total_paid:.2f}",
                f"{a.outstanding_balance:.2f}",
                a.adjustment_reason,
            )
            for a in StudentFeeAssignment.objects.filter(institution_id=institution_id)
            .select_related("student", "fee_structure", "fee_structure__klass", "fee_structure__session", "fee_structure__term")
            .prefetch_related("payments__credit_transactions", "applied_credits")
            .order_by("student__last_name", "student__first_name", "id")
        )
        zf.writestr(
            "04_fee_assignments_and_balances.csv",
            _csv_bytes(
                [
                    "Admission Number",
                    "Student",
                    "Fee Structure",
                    "Class",
                    "Session",
                    "Term",
                    "Amount Due (NGN)",
                    "Total Paid (NGN)",
                    "Outstanding Balance (NGN)",
                    "Adjustment Reason",
                ],
                fee_rows,
            ),
        )

        # 05: Payments & receipts
        payment_rows = (
            (
                p.receipt.receipt_number if hasattr(p, "receipt") and p.receipt else "",
                p.family_payment.receipt_number if p.family_payment_id else "",
                p.assignment.student.admission_number,
                p.assignment.student.full_name,
                p.assignment.fee_structure.name,
                str(p.payment_date),
                f"{p.amount:.2f}",
                f"{p.credit_applied:.2f}",
                p.get_method_display(),
                p.get_status_display(),
                p.recorded_by.full_name if p.recorded_by else "",
                p.reversal_reason,
            )
            for p in Payment.objects.filter(institution_id=institution_id)
            .select_related("assignment__student", "assignment__fee_structure", "receipt", "family_payment", "recorded_by")
            .order_by("-payment_date", "-id")
        )
        zf.writestr(
            "05_payments_and_receipts.csv",
            _csv_bytes(
                [
                    "Receipt Number",
                    "Family Receipt Number",
                    "Admission Number",
                    "Student",
                    "Fee Structure",
                    "Payment Date",
                    "Cash Amount (NGN)",
                    "Credit Applied (NGN)",
                    "Method",
                    "Status",
                    "Recorded By",
                    "Reversal Reason",
                ],
                payment_rows,
            ),
        )

        # 06: Family payments
        fam_rows = (
            (
                fp.receipt_number,
                fp.parent.full_name,
                fp.parent.phone,
                str(fp.payment_date),
                f"{fp.total_amount:.2f}",
                fp.get_method_display(),
                fp.reference,
                fp.get_status_display(),
                fp.recorded_by.full_name if fp.recorded_by else "",
                fp.notes,
                fp.reversal_reason,
            )
            for fp in FamilyPayment.objects.filter(institution_id=institution_id)
            .select_related("parent", "recorded_by")
            .order_by("-payment_date", "-id")
        )
        zf.writestr(
            "06_family_payments.csv",
            _csv_bytes(
                [
                    "Family Receipt Number",
                    "Parent",
                    "Phone",
                    "Payment Date",
                    "Total Amount (NGN)",
                    "Method",
                    "Reference",
                    "Status",
                    "Recorded By",
                    "Notes",
                    "Reversal Reason",
                ],
                fam_rows,
            ),
        )

        # 07: Student attendance
        att_rows = (
            (
                str(r.register.date),
                r.register.klass.name,
                r.student.admission_number,
                r.student.full_name,
                r.get_status_display(),
                r.remark,
            )
            for r in AttendanceRecord.objects.filter(institution_id=institution_id)
            .select_related("register", "register__klass", "student")
            .order_by("-register__date", "register__klass__name", "student__last_name", "student__first_name")
        )
        zf.writestr(
            "07_student_attendance.csv",
            _csv_bytes(
                ["Date", "Class", "Admission Number", "Student", "Status", "Remark"],
                att_rows,
            ),
        )

        # 08: Staff & staff attendance
        staff_rows = []
        for sp in StaffProfile.objects.filter(institution_id=institution_id).order_by("full_name", "id"):
            staff_rows.append(
                [
                    "Staff Profile",
                    sp.full_name,
                    sp.email,
                    sp.phone,
                    sp.job_title,
                    sp.get_staff_type_display(),
                    sp.get_employment_type_display(),
                    "Active" if sp.is_active else "Inactive",
                    sp.notes,
                ]
            )
        for sa in (
            StaffAttendanceRecord.objects.filter(institution_id=institution_id)
            .select_related("staff", "marked_by")
            .order_by("-date", "staff__full_name")
        ):
            staff_rows.append(
                [
                    "Attendance",
                    sa.staff.full_name,
                    str(sa.date),
                    sa.get_status_display(),
                    sa.remark,
                    sa.marked_by.full_name if sa.marked_by else "",
                    str(sa.marked_at),
                    "",
                    "",
                ]
            )
        zf.writestr(
            "08_staff_and_attendance.csv",
            _csv_bytes(
                ["Record Type", "Name", "Col 1", "Col 2", "Col 3", "Col 4", "Col 5", "Col 6", "Col 7"],
                staff_rows,
            ),
        )

        # 09: Admissions
        adm_rows = (
            (
                a.application_number,
                a.full_name,
                a.get_gender_display(),
                str(a.date_of_birth),
                a.target_class.name,
                a.session.name,
                a.guardian_name,
                a.guardian_phone,
                a.guardian_email,
                a.get_status_display(),
                str(a.application_date),
                str(a.decision_date or ""),
                a.converted_student.admission_number if a.converted_student_id else "",
                a.notes,
            )
            for a in AdmissionApplication.objects.filter(institution_id=institution_id)
            .select_related("target_class", "session", "converted_student")
            .order_by("-application_date", "-id")
        )
        zf.writestr(
            "09_admissions.csv",
            _csv_bytes(
                [
                    "Application Number",
                    "Applicant",
                    "Gender",
                    "Date of Birth",
                    "Target Class",
                    "Session",
                    "Guardian Name",
                    "Guardian Phone",
                    "Guardian Email",
                    "Status",
                    "Application Date",
                    "Decision Date",
                    "Converted Admission No.",
                    "Notes",
                ],
                adm_rows,
            ),
        )

        # 10: Timetable
        tt_rows = (
            (
                e.session.name,
                e.term.name,
                DAY_LABELS.get(e.day_of_week, str(e.day_of_week)),
                e.period_slot.label,
                e.period_slot.time_range,
                e.klass.name,
                e.display_title,
                e.display_teacher,
                e.room_name,
                e.get_entry_type_display(),
            )
            for e in TimetableEntry.objects.filter(institution_id=institution_id)
            .select_related("session", "term", "period_slot", "klass", "subject", "teacher")
            .order_by("session__start_date", "term__start_date", "day_of_week", "period_slot__order", "klass__order")
        )
        zf.writestr(
            "10_timetable.csv",
            _csv_bytes(
                ["Session", "Term", "Day", "Period", "Time", "Class", "Subject / Title", "Teacher", "Room", "Type"],
                tt_rows,
            ),
        )

        # 11: Audit log
        audit_rows = (
            (
                str(entry.created_at),
                entry.actor.full_name if entry.actor else "System",
                entry.action,
                entry.target_type,
                entry.target_id,
                entry.summary,
                entry.reason,
            )
            for entry in AuditLog.objects.filter(institution_id=institution_id)
            .select_related("actor")
            .order_by("-created_at", "-id")
        )
        zf.writestr(
            "11_audit_log.csv",
            _csv_bytes(
                ["Timestamp", "Actor", "Action", "Target Type", "Target ID", "Summary", "Reason"],
                audit_rows,
            ),
        )

    response = HttpResponse(zip_buf.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
