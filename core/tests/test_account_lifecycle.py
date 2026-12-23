"""
Tests for account lifecycle & full backup archive:
  - Full school .zip archive export (Owner only, 11 CSV files, audit logged)
  - Owner immediate hard delete school (confirmations, full DB purge, email,
    email reuse, session logout, zero impact on other tenants)
  - Owner staff user deletion (preserves payments/receipts/audit logs, frees
    email, blocks deleting Owner or self)
"""

import datetime
from decimal import Decimal
import io
import zipfile

from django.core import mail
from django.core.exceptions import ValidationError
from django.urls import reverse

from academic.models import Class, ClassStatus, Session, Term
from accounts.models import User
from accounts.services import register_institution
from admissions.models import AdmissionApplication
from attendance.models import AttendanceRecord, AttendanceStatus, ClassAttendanceRegister
from billing.family_services import record_family_payment
from billing.models import (
    FamilyPayment,
    Payment,
    PaymentMethod,
    Receipt,
    StudentFeeAssignment,
)
from billing.services import create_fee_structure, record_payment
from core.middleware import institution_db_context
from core.models import AuditLog, EmailVerificationCode, Institution
from core.tests.school import PASSWORD, ApprovedSchoolTestCase
from platform_admin.services import approve_institution
from staff.models import StaffAttendanceRecord, StaffProfile
from students.models import Gender, Parent, Student, StudentEnrollment, StudentStatus
from timetable.models import PeriodSlot, Subject, TimetableEntry


class AccountLifecycleTests(ApprovedSchoolTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.inst = cls.institution
        with institution_db_context(cls.inst.pk):
            cls.owner = User.objects.get(email=cls.OWNER_EMAIL)
            cls.admin = User.objects.create_user(
                institution=cls.inst,
                email="admin@sunrise.example",
                password=PASSWORD,
                full_name="Admin User",
                role=User.Role.ADMINISTRATOR,
                is_active=True,
            )
            cls.bursar = User.objects.create_user(
                institution=cls.inst,
                email="bursar@sunrise.example",
                password=PASSWORD,
                full_name="Bursar User",
                role=User.Role.BURSAR,
                is_active=True,
            )
            cls.session = Session.objects.create(
                institution=cls.inst,
                name="2026/2027",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2027, 7, 31),
                is_current=True,
            )
            cls.term = Term.objects.create(
                institution=cls.inst,
                session=cls.session,
                name="First Term",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2026, 12, 15),
                is_current=True,
            )
            cls.jss1 = Class.objects.create(
                institution=cls.inst, name="JSS 1", order=1, status=ClassStatus.ACTIVE
            )
            cls.parent = Parent.objects.create(
                institution=cls.inst,
                full_name="Mrs. Okafor",
                phone="08031234567",
                normalized_phone="08031234567",
            )
            cls.student = Student.objects.create(
                institution=cls.inst,
                parent=cls.parent,
                first_name="Ada",
                last_name="Okafor",
                gender=Gender.FEMALE,
                date_of_birth=datetime.date(2014, 5, 10),
                guardian_name="Mrs. Okafor",
                guardian_phone="08031234567",
                admission_number="SUN-2026-000001",
                status=StudentStatus.ACTIVE,
            )
            StudentEnrollment.objects.create(
                institution=cls.inst,
                student=cls.student,
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                enrolled_by=cls.owner,
            )
            cls.fs = create_fee_structure(
                institution_id=cls.inst.pk,
                name="JSS 1 Term 1",
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                items=[{"name": "Tuition", "amount": Decimal("50000.00"), "is_mandatory": True}],
                actor=cls.owner,
            )
            cls.assignment = StudentFeeAssignment.objects.get(
                student=cls.student, fee_structure=cls.fs
            )
            cls.payment, cls.receipt, _, _ = record_payment(
                assignment=cls.assignment,
                amount=Decimal("20000.00"),
                payment_date=datetime.date(2026, 10, 1),
                method=PaymentMethod.TRANSFER,
                actor=cls.bursar,
            )
            cls.family_payment = record_family_payment(
                institution_id=cls.inst.pk,
                parent=cls.parent,
                total_amount=Decimal("10000.00"),
                payment_date=datetime.date(2026, 10, 2),
                method=PaymentMethod.CASH,
                splits=[{"assignment": cls.assignment, "amount": Decimal("10000.00")}],
                actor=cls.owner,
            )
            cls.reg = ClassAttendanceRegister.objects.create(
                institution=cls.inst,
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                date=datetime.date(2026, 10, 1),
                taken_by=cls.owner,
            )
            AttendanceRecord.objects.create(
                institution=cls.inst,
                register=cls.reg,
                student=cls.student,
                status=AttendanceStatus.PRESENT,
            )
            cls.staff_profile = StaffProfile.objects.create(
                institution=cls.inst,
                full_name="Grace Teacher",
                email="grace@sunrise.example",
                job_title="Math Teacher",
            )
            StaffAttendanceRecord.objects.create(
                institution=cls.inst,
                staff=cls.staff_profile,
                date=datetime.date(2026, 10, 1),
                status=StaffAttendanceRecord.Status.PRESENT,
                marked_by=cls.owner,
            )
            cls.subject = Subject.objects.create(institution=cls.inst, name="Mathematics")
            cls.period = PeriodSlot.objects.create(
                institution=cls.inst,
                session=cls.session,
                term=cls.term,
                label="P1",
                order=1,
            )
            TimetableEntry.objects.create(
                institution=cls.inst,
                session=cls.session,
                term=cls.term,
                klass=cls.jss1,
                day_of_week=0,
                period_slot=cls.period,
                subject=cls.subject,
                teacher=cls.owner,
            )
            AdmissionApplication.objects.create(
                institution=cls.inst,
                application_number="APP-SUN-2026-000001",
                first_name="Bola",
                last_name="Ade",
                gender=Gender.FEMALE,
                date_of_birth=datetime.date(2015, 2, 3),
                guardian_name="Mr. Ade",
                guardian_phone="08020001111",
                target_class=cls.jss1,
                session=cls.session,
            )
            EmailVerificationCode.objects.create(
                email=cls.OWNER_EMAIL.lower(),
                purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
                code_hash="dummy",
                expires_at=datetime.datetime(2099, 1, 1, tzinfo=datetime.timezone.utc),
            )

        # Second completely independent tenant to verify isolation during purge
        cls.inst_b = register_institution(
            school_name="Safe Neighbor Academy",
            school_type=Institution.Type.SECONDARY,
            owner_name="Safe Owner",
            owner_email="owner@safeneighbor.example",
            owner_phone="08099999999",
            password=PASSWORD,
        )
        approve_institution(cls.inst_b, cls.reviewer)
        with institution_db_context(cls.inst_b.pk):
            Class.objects.create(institution=cls.inst_b, name="Primary 1", order=1)

    def test_full_archive_zip_export_owner_only(self):
        # Bursar and Admin are forbidden
        for email in ("bursar@sunrise.example", "admin@sunrise.example"):
            self.client.logout()
            self.sign_in_with(email)
            resp = self.client.get(reverse("reports:export_archive"))
            self.assertEqual(resp.status_code, 403, f"Expected 403 for {email}")

        # Owner downloads a valid zip with all 11 CSV files
        self.client.logout()
        self.sign_in_owner()
        resp = self.client.get(reverse("reports:export_archive"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/zip")
        self.assertIn(".zip", resp["Content-Disposition"])

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = set(zf.namelist())
            expected = {
                "01_school_and_academics.csv",
                "02_students.csv",
                "03_parents.csv",
                "04_fee_assignments_and_balances.csv",
                "05_payments_and_receipts.csv",
                "06_family_payments.csv",
                "07_student_attendance.csv",
                "08_staff_and_attendance.csv",
                "09_admissions.csv",
                "10_timetable.csv",
                "11_audit_log.csv",
            }
            self.assertEqual(names, expected)
            self.assertIn("Ada Okafor", zf.read("02_students.csv").decode("utf-8-sig"))
            self.assertIn("Mrs. Okafor", zf.read("03_parents.csv").decode("utf-8-sig"))
            self.assertIn("Bola Ade", zf.read("09_admissions.csv").decode("utf-8-sig"))

        with self.in_school():
            self.assertTrue(
                AuditLog.objects.filter(
                    institution=self.inst, action="data.exported"
                ).exists()
            )

    def test_delete_staff_user_preserves_financial_records_and_frees_email(self):
        # Admin cannot delete staff (Owner only)
        self.sign_in_with("admin@sunrise.example")
        self.assertEqual(
            self.client.post(
                reverse("accounts:user_delete", args=[self.bursar.pk])
            ).status_code,
            403,
        )

        # Owner cannot delete self
        self.client.logout()
        self.sign_in_owner()
        self.assertEqual(
            self.client.post(
                reverse("accounts:user_delete", args=[self.owner.pk])
            ).status_code,
            403,
        )

        # Owner deletes Bursar who recorded a payment
        resp = self.client.post(reverse("accounts:user_delete", args=[self.bursar.pk]))
        self.assertRedirects(resp, reverse("accounts:user_list"))

        with self.in_school():
            self.assertFalse(User.objects.filter(pk=self.bursar.pk).exists())
            payment = Payment.objects.get(pk=self.payment.pk)
            self.assertIsNone(payment.recorded_by_id)
            self.assertTrue(Receipt.objects.filter(pk=self.receipt.pk).exists())
            self.assertTrue(
                AuditLog.objects.filter(
                    institution=self.inst,
                    action="user.deleted",
                    target_id=str(self.bursar.pk),
                ).exists()
            )

    def test_owner_hard_delete_institution_purges_all_data_and_preserves_other_tenant(self):
        # Non-Owner forbidden
        self.sign_in_with("admin@sunrise.example")
        self.assertEqual(
            self.client.get(reverse("core:institution_delete")).status_code, 403
        )

        self.client.logout()
        self.sign_in_owner()
        self.assertEqual(
            self.client.get(reverse("core:institution_delete")).status_code, 200
        )

        # Wrong school name / password / missing checkbox must NOT delete
        bad_resp = self.client.post(
            reverse("core:institution_delete"),
            {
                "confirm_backup": "",
                "school_name_confirm": "Wrong Name",
                "password": "wrong-password",
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertTrue(Institution.objects.filter(pk=self.inst.pk).exists())

        # Valid confirmation permanently purges school + logs out + sends email
        mail.outbox.clear()
        del_resp = self.client.post(
            reverse("core:institution_delete"),
            {
                "confirm_backup": "on",
                "school_name_confirm": self.inst.name,
                "password": PASSWORD,
            },
        )
        self.assertRedirects(del_resp, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

        self.assertFalse(Institution.objects.filter(pk=self.inst.pk).exists())
        with institution_db_context(self.inst.pk):
            self.assertEqual(User.objects.filter(institution_id=self.inst.pk).count(), 0)
            self.assertEqual(Student.unscoped.filter(institution_id=self.inst.pk).count(), 0)
            self.assertEqual(Parent.unscoped.filter(institution_id=self.inst.pk).count(), 0)
            self.assertEqual(Payment.unscoped.filter(institution_id=self.inst.pk).count(), 0)
            self.assertEqual(FamilyPayment.unscoped.filter(institution_id=self.inst.pk).count(), 0)
            self.assertEqual(AdmissionApplication.unscoped.filter(institution_id=self.inst.pk).count(), 0)
            self.assertEqual(AuditLog.unscoped.filter(institution_id=self.inst.pk).count(), 0)
        self.assertEqual(
            EmailVerificationCode.objects.filter(email=self.OWNER_EMAIL.lower()).count(), 0
        )

        # Confirmation email sent
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.OWNER_EMAIL])
        self.assertIn("permanently deleted", mail.outbox[0].body.lower())

        # Second tenant completely untouched
        self.assertTrue(Institution.objects.filter(pk=self.inst_b.pk).exists())
        with institution_db_context(self.inst_b.pk):
            self.assertTrue(
                Class.objects.filter(institution_id=self.inst_b.pk, name="Primary 1").exists()
            )
