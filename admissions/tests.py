"""Tests for Priority 5: Admissions Lite (RLS, lifecycle, conversion, sibling link, RBAC)."""

import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from academic.models import Class, ClassStatus, Session, Term
from accounts.models import User
from billing.models import StudentFeeAssignment
from billing.services import create_fee_structure
from core.middleware import set_database_session_context
from core.models import AuditLog, Institution
from core.tenant import institution_context
from core.tests.school import ApprovedSchoolTestCase
from students.models import Gender, Parent, Student, StudentEnrollment

from .models import AdmissionApplication, ApplicationStatus
from .services import (
    convert_application_to_student,
    create_application,
    update_application,
    update_application_status,
)


class AdmissionRLSTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inst_a = Institution.objects.create(
            name="Alpha Admissions", code="ALPHAAD", status=Institution.Status.APPROVED
        )
        cls.inst_b = Institution.objects.create(
            name="Beta Admissions", code="BETAAD", status=Institution.Status.APPROVED
        )
        for inst, tag in ((cls.inst_a, "A"), (cls.inst_b, "B")):
            with institution_context(inst.pk):
                set_database_session_context(inst.pk)
                session = Session.objects.create(
                    institution=inst,
                    name="2026/2027",
                    start_date=datetime.date(2026, 9, 1),
                    end_date=datetime.date(2027, 7, 31),
                    is_current=True,
                )
                klass = Class.objects.create(institution=inst, name="JSS 1", order=1)
                AdmissionApplication.objects.create(
                    institution=inst,
                    application_number=f"APP-{tag}-2026-000001",
                    first_name=f"Applicant{tag}",
                    last_name="Test",
                    gender=Gender.MALE,
                    date_of_birth=datetime.date(2014, 1, 1),
                    guardian_name=f"Guardian {tag}",
                    guardian_phone="08030000001",
                    target_class=klass,
                    session=session,
                )
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)

    def test_rls_enabled_and_forced_on_admission_applications(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL RLS test")
        with connection.cursor() as cur:
            cur.execute(
                "SELECT c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = 'admission_applications';"
            )
            row = cur.fetchone()
        self.assertEqual(row, (True, True))

    def test_cross_tenant_application_read_blocked(self):
        set_database_session_context(self.inst_a.pk)
        self.assertEqual(
            list(AdmissionApplication.unscoped.values_list("application_number", flat=True)),
            ["APP-A-2026-000001"],
        )
        set_database_session_context(self.inst_b.pk)
        self.assertEqual(
            list(AdmissionApplication.unscoped.values_list("application_number", flat=True)),
            ["APP-B-2026-000001"],
        )


class AdmissionsWorkflowTests(ApprovedSchoolTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.inst = cls.institution
        with institution_context(cls.inst.pk):
            set_database_session_context(cls.inst.pk)
            cls.owner = User.objects.get(email=cls.OWNER_EMAIL)
            cls.admin = User.objects.create_user(
                institution=cls.inst,
                email="admin@admissions.test",
                password="correct-horse-9",
                full_name="Admin User",
                role=User.Role.ADMINISTRATOR,
                is_active=True,
            )
            cls.bursar = User.objects.create_user(
                institution=cls.inst,
                email="bursar@admissions.test",
                password="correct-horse-9",
                full_name="Bursar User",
                role=User.Role.BURSAR,
                is_active=True,
            )
            cls.staff = User.objects.create_user(
                institution=cls.inst,
                email="staff@admissions.test",
                password="correct-horse-9",
                full_name="Teacher User",
                role=User.Role.STAFF,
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
            cls.fs_jss1 = create_fee_structure(
                institution_id=cls.inst.pk,
                name="JSS 1 Term 1",
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                items=[{"name": "Tuition", "amount": Decimal("75000.00"), "is_mandatory": True}],
                actor=cls.owner,
            )
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)
        super().tearDown()

    def _app_data(self, first_name="Zainab", phone="+2348035556677"):
        return {
            "first_name": first_name,
            "middle_name": "",
            "last_name": "Bello",
            "gender": Gender.FEMALE,
            "date_of_birth": datetime.date(2014, 4, 15),
            "previous_school": "Bright Stars Primary",
            "previous_class": "Primary 6",
            "father_name": "Mr. Bello",
            "mother_name": "Mrs. Bello",
            "guardian_name": "Mrs. Bello",
            "guardian_phone": phone,
            "guardian_email": "bello@example.com",
            "address": "12 Palm Avenue",
            "target_class": self.jss1,
            "session": self.session,
            "application_date": datetime.date(2026, 8, 10),
            "documents_checklist": "Birth certificate, Report card",
            "notes": "Strong math aptitude",
        }

    def test_full_lifecycle_and_sibling_parent_link(self):
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            # Pre-existing parent with formatted local Nigerian phone
            existing_parent = Parent.objects.create(
                institution=self.inst,
                full_name="Mrs. Bello",
                phone="0803 555 6677",
                normalized_phone="08035556677",
            )

            app = create_application(
                institution=self.inst, data=self._app_data(), actor=self.owner
            )
            self.assertTrue(app.application_number.startswith(f"APP-{self.inst.code}-"))
            self.assertEqual(app.status, ApplicationStatus.NEW)

            # Cannot convert before acceptance
            with self.assertRaises(ValidationError):
                convert_application_to_student(
                    application=app,
                    klass=self.jss1,
                    session=self.session,
                    term=self.term,
                    actor=self.owner,
                )

            # Cannot directly set status to ENROLLED
            with self.assertRaises(ValidationError):
                update_application_status(
                    application=app,
                    new_status=ApplicationStatus.ENROLLED,
                    actor=self.owner,
                )

            update_application_status(
                application=app,
                new_status=ApplicationStatus.UNDER_REVIEW,
                assessment_score="84/100",
                interview_date=datetime.date(2026, 8, 20),
                actor=self.admin,
            )
            update_application_status(
                application=app,
                new_status=ApplicationStatus.ACCEPTED,
                decision_notes="Offered admission to JSS 1",
                actor=self.admin,
            )
            app.refresh_from_db()
            self.assertTrue(app.can_convert)
            self.assertIsNotNone(app.decision_date)

            student = convert_application_to_student(
                application=app,
                klass=self.jss1,
                session=self.session,
                term=self.term,
                date_of_admission=datetime.date(2026, 9, 1),
                actor=self.owner,
            )
            app.refresh_from_db()
            student.refresh_from_db()
            self.assertEqual(app.status, ApplicationStatus.ENROLLED)
            self.assertEqual(app.converted_student_id, student.pk)
            # Matched existing sibling parent via normalized Nigerian phone
            self.assertEqual(student.parent_id, existing_parent.pk)
            self.assertTrue(
                StudentEnrollment.objects.filter(
                    student=student, klass=self.jss1, session=self.session, term=self.term
                ).exists()
            )
            self.assertTrue(
                StudentFeeAssignment.objects.filter(
                    student=student, fee_structure=self.fs_jss1
                ).exists()
            )
            self.assertTrue(
                AuditLog.unscoped.filter(
                    institution=self.inst,
                    action="admission.converted",
                    target_id=str(app.pk),
                ).exists()
            )

            # Cannot edit or double-convert after conversion
            with self.assertRaises(ValidationError):
                update_application(application=app, data=self._app_data(), actor=self.owner)
            with self.assertRaises(ValidationError):
                convert_application_to_student(
                    application=app,
                    klass=self.jss1,
                    session=self.session,
                    term=self.term,
                    actor=self.owner,
                )

    def test_rbac_owner_admin_allowed_bursar_staff_forbidden(self):
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            app = create_application(
                institution=self.inst,
                data=self._app_data(first_name="Kemi", phone="08022223333"),
                actor=self.owner,
            )
        set_database_session_context(None)

        # Administrator can view dashboard & detail
        self.client.logout()
        self.sign_in_with("admin@admissions.test")
        self.assertEqual(self.client.get(reverse("admissions:dashboard")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("admissions:detail", args=[app.pk])).status_code, 200
        )

        # Bursar & Staff receive 403
        for email in ("bursar@admissions.test", "staff@admissions.test"):
            self.client.logout()
            self.sign_in_with(email)
            for url in (
                reverse("admissions:dashboard"),
                reverse("admissions:create"),
                reverse("admissions:detail", args=[app.pk]),
                reverse("admissions:edit", args=[app.pk]),
                reverse("admissions:convert", args=[app.pk]),
            ):
                self.assertEqual(self.client.get(url).status_code, 403, f"{email} -> {url}")
