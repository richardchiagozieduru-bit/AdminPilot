"""Tests for Staff Directory & Staff Attendance: RLS, RBAC, sync, Off Day math, reports & CSV."""

import csv
import datetime
from io import StringIO

from django.db import connection
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from core.middleware import set_database_session_context
from core.models import AuditLog, Institution
from core.tenant import institution_context
from core.tests.school import ApprovedSchoolTestCase
from timetable.models import Subject

from .models import StaffAttendanceRecord, StaffProfile


class StaffRLSTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inst_a = Institution.objects.create(
            name="Alpha Staff", code="ALPHAST", status=Institution.Status.APPROVED
        )
        cls.inst_b = Institution.objects.create(
            name="Beta Staff", code="BETAST", status=Institution.Status.APPROVED
        )
        for inst, tag in ((cls.inst_a, "A"), (cls.inst_b, "B")):
            with institution_context(inst.pk):
                set_database_session_context(inst.pk)
                StaffProfile.objects.create(
                    institution=inst,
                    full_name=f"Teacher {tag}",
                )
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)

    def test_rls_enabled_and_forced_on_staff_tables(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL RLS test")
        with connection.cursor() as cur:
            for table in (
                "staff_profiles",
                "staff_subjects",
                "staff_attendance_records",
            ):
                cur.execute(
                    "SELECT c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = %s",
                    [table],
                )
                row = cur.fetchone()
                self.assertIsNotNone(row, f"Missing table {table}")
                self.assertTrue(row[0], f"RLS disabled on {table}")
                self.assertTrue(row[1], f"FORCE RLS disabled on {table}")

    def test_cross_tenant_staff_read_blocked(self):
        set_database_session_context(self.inst_a.pk)
        self.assertEqual(
            list(StaffProfile.unscoped.values_list("full_name", flat=True)),
            ["Teacher A"],
        )
        set_database_session_context(self.inst_b.pk)
        self.assertEqual(
            list(StaffProfile.unscoped.values_list("full_name", flat=True)),
            ["Teacher B"],
        )


class StaffDirectoryAndAttendanceTests(ApprovedSchoolTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        with institution_context(cls.institution.pk):
            set_database_session_context(cls.institution.pk)
            cls.teacher = User.objects.create_user(
                email="teacher@sunrise.example",
                institution=cls.institution,
                role=User.Role.STAFF,
                full_name="Grace Teacher",
                password="correct-horse-9",
                is_active=True,
            )
            cls.bursar = User.objects.create_user(
                email="bursar@sunrise.example",
                institution=cls.institution,
                role=User.Role.BURSAR,
                full_name="Bursar Ben",
                password="correct-horse-9",
                is_active=True,
            )
            cls.admin = User.objects.create_user(
                email="admin.st@sunrise.example",
                institution=cls.institution,
                role=User.Role.ADMINISTRATOR,
                full_name="Admin Alice",
                password="correct-horse-9",
                is_active=True,
            )
            cls.math = Subject.objects.create(
                institution=cls.institution, name="Mathematics", code="MTH"
            )
        set_database_session_context(None)

    def test_only_owner_and_admin_can_access_staff_routes(self):
        protected_urls = (
            reverse("staff:list"),
            reverse("staff:create"),
            reverse("staff:attendance"),
            reverse("staff:attendance_report"),
            reverse("staff:attendance_report_export"),
            reverse("attendance:staff_attendance_alias"),
        )
        for email in (self.bursar.email, self.teacher.email):
            self.client.logout()
            self.sign_in_with(email)
            dash = self.client.get(reverse("attendance:dashboard"))
            self.assertNotContains(dash, reverse("staff:list"))
            for url in protected_urls:
                self.assertEqual(
                    self.client.get(url).status_code, 403, f"{email} reached {url}"
                )

        # Administrator gets full access (and /attendance/staff/ redirects cleanly)
        self.client.logout()
        self.sign_in_with(self.admin.email)
        self.assertEqual(self.client.get(reverse("staff:list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("staff:attendance")).status_code, 200)
        self.assertRedirects(
            self.client.get(reverse("attendance:staff_attendance_alias")),
            reverse("staff:attendance"),
        )

    def test_auto_sync_non_login_part_time_staff_off_day_and_report_csv(self):
        self.sign_in_owner()
        # Opening /staff/ auto-syncs existing login users into StaffProfile
        list_resp = self.client.get(reverse("staff:list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "Grace Teacher")
        self.assertContains(list_resp, "Admin Alice")

        # Add a non-login part-time teacher working Mon/Wed/Fri (0, 2, 4)
        create_resp = self.client.post(
            reverse("staff:create"),
            {
                "full_name": "Part-Time Rachel",
                "job_title": "Math Specialist",
                "staff_type": StaffProfile.StaffType.TEACHING,
                "employment_type": StaffProfile.EmploymentType.PART_TIME,
                "working_days": ["0", "2", "4"],
                "subjects": [self.math.pk],
                "is_active": "on",
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        with self.in_school():
            rachel = StaffProfile.objects.get(full_name="Part-Time Rachel")
            grace = StaffProfile.objects.get(user=self.teacher)
            self.assertEqual(rachel.working_days_display, "Mon, Wed, Fri")

        detail_resp = self.client.get(reverse("staff:detail", args=[rachel.pk]))
        self.assertContains(detail_resp, "Mathematics")
        self.assertContains(detail_resp, "Mon, Wed, Fri")

        # Tuesday (2026-12-15): Mark All Present -> Rachel must get OFF_DAY, Grace gets PRESENT
        tuesday = datetime.date(2026, 12, 15)
        self.assertEqual(tuesday.weekday(), 1)
        self.client.post(
            reverse("staff:attendance_mark_all"),
            {"date": tuesday.isoformat()},
        )
        with self.in_school():
            rec_rachel = StaffAttendanceRecord.objects.get(staff=rachel, date=tuesday)
            rec_grace = StaffAttendanceRecord.objects.get(staff=grace, date=tuesday)
            self.assertEqual(rec_rachel.status, StaffAttendanceRecord.Status.OFF_DAY)
            self.assertEqual(rec_grace.status, StaffAttendanceRecord.Status.PRESENT)
            self.assertIsNotNone(rec_rachel.marked_at)
            self.assertTrue(
                AuditLog.objects.filter(action="staff_attendance.mark_all_present").exists()
            )

        # Wednesday (2026-12-16): Save manual statuses (Rachel LATE with remark, Grace ABSENT)
        wednesday = datetime.date(2026, 12, 16)
        self.client.post(
            reverse("staff:attendance"),
            {
                "date": wednesday.isoformat(),
                "staff_ids": [rachel.pk, grace.pk],
                f"status_{rachel.pk}": StaffAttendanceRecord.Status.LATE,
                f"remark_{rachel.pk}": "Traffic delay",
                f"status_{grace.pk}": StaffAttendanceRecord.Status.ABSENT,
                f"remark_{grace.pk}": "Sick leave pending",
            },
        )
        with self.in_school():
            r_wed = StaffAttendanceRecord.objects.get(staff=rachel, date=wednesday)
            self.assertEqual(r_wed.status, StaffAttendanceRecord.Status.LATE)
            self.assertEqual(r_wed.remark, "Traffic delay")
            self.assertTrue(
                AuditLog.objects.filter(action="staff_attendance.saved").exists()
            )

        # Weekly report: Rachel has 1 Off Day + 1 Late -> scheduled=1, rate=100.0%
        # Grace has 1 Present + 1 Absent -> scheduled=2, rate=50.0%
        rep_resp = self.client.get(
            f"{reverse('staff:attendance_report')}?period=weekly&date={tuesday.isoformat()}&staff_type=teaching"
        )
        self.assertEqual(rep_resp.status_code, 200)
        rows_by_name = {r["staff"].full_name: r for r in rep_resp.context["rows"]}
        self.assertEqual(rows_by_name["Part-Time Rachel"]["scheduled_days"], 1)
        self.assertEqual(rows_by_name["Part-Time Rachel"]["off_day"], 1)
        self.assertEqual(rows_by_name["Part-Time Rachel"]["rate"], 100.0)
        self.assertEqual(rows_by_name["Grace Teacher"]["scheduled_days"], 2)
        self.assertEqual(rows_by_name["Grace Teacher"]["rate"], 50.0)
        # Non-teaching admin must be excluded by staff_type=teaching
        self.assertNotIn("Admin Alice", rows_by_name)

        # CSV export
        csv_resp = self.client.get(
            f"{reverse('staff:attendance_report_export')}?period=weekly&date={tuesday.isoformat()}&staff_type=teaching"
        )
        self.assertEqual(csv_resp.status_code, 200)
        parsed = list(csv.reader(StringIO(csv_resp.content.decode("utf-8"))))
        self.assertEqual(parsed[0][0], "Staff Name")
        names_in_csv = [row[0] for row in parsed[1:]]
        self.assertIn("Part-Time Rachel", names_in_csv)
        self.assertIn("Grace Teacher", names_in_csv)
