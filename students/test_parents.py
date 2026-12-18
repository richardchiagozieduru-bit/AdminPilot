"""Tests for Priority 3: Parents Directory (RLS, RBAC, dedup, filters, merge, CSV export)."""

import csv
import datetime
from io import StringIO

from django.db import connection
from django.test import TestCase
from django.urls import reverse

from academic.models import Class, Session, Term
from accounts.models import User
from core.middleware import set_database_session_context
from core.models import AuditLog, Institution
from core.tenant import institution_context
from core.tests.school import ApprovedSchoolTestCase

from .models import Parent, Student, StudentEnrollment
from .parent_services import consolidate_institution_parents, normalize_phone
from .services import create_student


class ParentRLSTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inst_a = Institution.objects.create(
            name="Alpha Parents", code="ALPHAPR", status=Institution.Status.APPROVED
        )
        cls.inst_b = Institution.objects.create(
            name="Beta Parents", code="BETAPR", status=Institution.Status.APPROVED
        )
        for inst, tag in ((cls.inst_a, "A"), (cls.inst_b, "B")):
            with institution_context(inst.pk):
                set_database_session_context(inst.pk)
                Parent.objects.create(institution=inst, full_name=f"Parent {tag}")
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)

    def test_rls_enabled_and_forced_on_parents(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL RLS test")
        with connection.cursor() as cur:
            cur.execute(
                "SELECT c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = 'parents'"
            )
            row = cur.fetchone()
            self.assertIsNotNone(row)
            self.assertTrue(row[0])
            self.assertTrue(row[1])

    def test_cross_tenant_parent_read_blocked(self):
        set_database_session_context(self.inst_a.pk)
        self.assertEqual(
            list(Parent.unscoped.values_list("full_name", flat=True)), ["Parent A"]
        )
        set_database_session_context(self.inst_b.pk)
        self.assertEqual(
            list(Parent.unscoped.values_list("full_name", flat=True)), ["Parent B"]
        )


class ParentsDirectoryTests(ApprovedSchoolTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        with institution_context(cls.institution.pk):
            set_database_session_context(cls.institution.pk)
            cls.session = Session.objects.create(
                institution=cls.institution,
                name="2026/2027",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2027, 7, 30),
                is_current=True,
            )
            cls.term = Term.objects.create(
                institution=cls.institution,
                session=cls.session,
                name="First Term",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2026, 12, 15),
                is_current=True,
            )
            cls.jss1 = Class.objects.create(
                institution=cls.institution, name="JSS1", order=1
            )
            cls.jss2 = Class.objects.create(
                institution=cls.institution, name="JSS2", order=2
            )
            cls.bursar = User.objects.create_user(
                email="bursar.p@sunrise.example",
                institution=cls.institution,
                role=User.Role.BURSAR,
                full_name="Bursar Ben",
                password="correct-horse-9",
                is_active=True,
            )
            cls.teacher = User.objects.create_user(
                email="teacher.p@sunrise.example",
                institution=cls.institution,
                role=User.Role.STAFF,
                full_name="Teacher Tess",
                password="correct-horse-9",
                is_active=True,
            )
        set_database_session_context(None)

    def test_phone_normalization(self):
        self.assertEqual(normalize_phone("0803 123 4567"), "08031234567")
        self.assertEqual(normalize_phone("0803-123-4567"), "08031234567")
        self.assertEqual(normalize_phone("+234 803 123 4567"), "08031234567")

    def test_role_gating_staff_excluded_bursar_readonly_owner_full(self):
        self.sign_in_with(self.teacher.email)
        self.assertEqual(self.client.get(reverse("parents:list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("parents:export_csv")).status_code, 403)

        self.client.logout()
        self.sign_in_with(self.bursar.email)
        self.assertEqual(self.client.get(reverse("parents:list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("parents:export_csv")).status_code, 200)
        self.assertEqual(self.client.get(reverse("parents:create")).status_code, 403)

    def test_consolidation_deduplicates_siblings_filters_exports_and_merges(self):
        # Create 3 legacy unlinked siblings with differently formatted Nigerian phones
        with self.in_school():
            s1 = Student.unscoped.create(
                institution=self.institution,
                first_name="Kemi",
                last_name="Adeyemi",
                gender="female",
                date_of_birth=datetime.date(2014, 1, 1),
                admission_number="SUN-2026-900001",
                guardian_name="Mr Adeyemi",
                guardian_phone="0803 123 4567",
                guardian_email="",
                address="",
            )
            s2 = Student.unscoped.create(
                institution=self.institution,
                first_name="Tobi",
                last_name="Adeyemi",
                gender="male",
                date_of_birth=datetime.date(2015, 2, 2),
                admission_number="SUN-2026-900002",
                guardian_name="Mr Adeyemi",
                guardian_phone="0803-123-4567",
                guardian_email="adeyemi@example.com",
                address="",
            )
            s3 = Student.unscoped.create(
                institution=self.institution,
                first_name="Femi",
                last_name="Adeyemi",
                gender="male",
                date_of_birth=datetime.date(2016, 3, 3),
                admission_number="SUN-2026-900003",
                guardian_name="Mr Adeyemi",
                guardian_phone="+2348031234567",
                guardian_email="",
                address="12 Marina Road",
            )
            StudentEnrollment.unscoped.create(
                institution=self.institution, student=s1, klass=self.jss1, session=self.session, term=self.term
            )
            StudentEnrollment.unscoped.create(
                institution=self.institution, student=s2, klass=self.jss2, session=self.session, term=self.term
            )
            # Single-child family created via create_student (auto-links on create)
            single = create_student(
                institution=self.institution,
                student=Student(
                    first_name="Zainab",
                    last_name="Bello",
                    gender="female",
                    date_of_birth=datetime.date(2014, 5, 5),
                    guardian_name="Mrs Bello",
                    guardian_phone="08099998888",
                    guardian_email="bello@example.com",
                ),
                klass=self.jss1,
                session=self.session,
                term=self.term,
            )
            self.assertIsNotNone(single.parent_id)

            linked = consolidate_institution_parents(self.institution.pk)
            self.assertEqual(linked, 3)

            self.assertEqual(Parent.objects.filter(institution=self.institution).count(), 2)
            adeyemi = Parent.objects.get(normalized_phone="08031234567")
            self.assertEqual(adeyemi.children.count(), 3)
            self.assertEqual(adeyemi.email, "adeyemi@example.com")
            self.assertEqual(adeyemi.address, "12 Marina Road")

        self.sign_in_owner()
        # Multi-child filter returns ONLY Mr Adeyemi
        multi_resp = self.client.get(f"{reverse('parents:list')}?family_size=multi")
        self.assertContains(multi_resp, "Mr Adeyemi")
        self.assertNotContains(multi_resp, "Mrs Bello")

        # Class filter (JSS2) returns ONLY Mr Adeyemi
        jss2_resp = self.client.get(f"{reverse('parents:list')}?klass={self.jss2.pk}")
        self.assertContains(jss2_resp, "Mr Adeyemi")
        self.assertNotContains(jss2_resp, "Mrs Bello")

        # Search by child's name finds parent
        q_resp = self.client.get(f"{reverse('parents:list')}?q=Zainab")
        self.assertContains(q_resp, "Mrs Bello")
        self.assertNotContains(q_resp, "Mr Adeyemi")

        # CSV export respects filters
        csv_resp = self.client.get(f"{reverse('parents:export_csv')}?family_size=multi")
        parsed = list(csv.reader(StringIO(csv_resp.content.decode("utf-8"))))
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[1][0], "Mr Adeyemi")
        self.assertEqual(parsed[1][4], "3")

        # Edit with sync_to_children=True updates linked students' guardian info
        self.client.post(
            reverse("parents:edit", args=[adeyemi.pk]),
            {
                "full_name": "Chief Adeyemi",
                "phone": "0803 123 4567",
                "email": "chief@example.com",
                "address": "99 Ikoyi Crescent",
                "sync_to_children": "on",
            },
        )
        with self.in_school():
            s1.refresh_from_db()
            self.assertEqual(s1.guardian_name, "Chief Adeyemi")
            self.assertEqual(s1.guardian_email, "chief@example.com")

        # Create a duplicate parent, link a child, then merge into Chief Adeyemi
        dup_resp = self.client.post(
            reverse("parents:create"),
            {
                "full_name": "Duplicate Adeyemi",
                "phone": "08011112222",
            },
        )
        self.assertEqual(dup_resp.status_code, 302)
        with self.in_school():
            dup = Parent.objects.get(full_name="Duplicate Adeyemi")
        self.client.post(
            reverse("parents:link_student", args=[dup.pk]),
            {"student_id": single.pk},
        )
        self.client.post(
            reverse("parents:merge", args=[adeyemi.pk]),
            {"source_parent_id": dup.pk},
        )
        with self.in_school():
            self.assertFalse(Parent.objects.filter(pk=dup.pk).exists())
            adeyemi.refresh_from_db()
            self.assertEqual(adeyemi.children.count(), 4)
            self.assertTrue(AuditLog.objects.filter(action="parent.merged").exists())

        # Student detail page shows clickable parent link
        detail_resp = self.client.get(reverse("students:detail", args=[s1.pk]))
        self.assertContains(detail_resp, reverse("parents:detail", args=[adeyemi.pk]))
