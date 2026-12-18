"""Tests for Timetable Management: RLS, role gating, Excel template/import/export, conflicts, and editing."""

from io import BytesIO
import datetime

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from academic.models import Class, Session, Term
from accounts.models import User
from core.middleware import set_database_session_context
from core.models import AuditLog, Institution
from core.tenant import institution_context
from core.tests.school import ApprovedSchoolTestCase

from .models import PeriodSlot, Subject, TimetableEntry, TimetableImportBatch
from .services import copy_timetable_to_term, detect_timetable_conflicts


def _make_xlsx_bytes(wb):
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


class TimetableRLSTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inst_a = Institution.objects.create(
            name="Alpha High", code="ALPHATT", status=Institution.Status.APPROVED
        )
        cls.inst_b = Institution.objects.create(
            name="Beta High", code="BETATT", status=Institution.Status.APPROVED
        )
        for inst, tag in ((cls.inst_a, "A"), (cls.inst_b, "B")):
            with institution_context(inst.pk):
                set_database_session_context(inst.pk)
                Subject.objects.create(institution=inst, name=f"Math {tag}", code="MTH")
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)

    def test_rls_enabled_and_forced_on_all_timetable_tables(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL RLS test")
        with connection.cursor() as cur:
            for table in (
                "subjects",
                "period_slots",
                "timetable_entries",
                "timetable_import_batches",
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

    def test_cross_tenant_subject_read_blocked(self):
        set_database_session_context(self.inst_a.pk)
        names = list(Subject.unscoped.values_list("name", flat=True))
        self.assertEqual(names, ["Math A"])

        set_database_session_context(self.inst_b.pk)
        names_b = list(Subject.unscoped.values_list("name", flat=True))
        self.assertEqual(names_b, ["Math B"])


class TimetableWorkflowTests(ApprovedSchoolTestCase):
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
            cls.term1 = Term.objects.create(
                institution=cls.institution,
                session=cls.session,
                name="First Term",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2026, 12, 15),
                is_current=True,
            )
            cls.term2 = Term.objects.create(
                institution=cls.institution,
                session=cls.session,
                name="Second Term",
                start_date=datetime.date(2027, 1, 10),
                end_date=datetime.date(2027, 4, 15),
                is_current=False,
            )
            cls.teacher1 = User.objects.create_user(
                email="sharon@sunrise.example",
                institution=cls.institution,
                role=User.Role.STAFF,
                full_name="Sharon Eze",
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
            cls.jss1 = Class.objects.create(
                institution=cls.institution,
                name="JSS1",
                order=1,
                form_teacher=cls.teacher1,
            )
            cls.jss2 = Class.objects.create(
                institution=cls.institution,
                name="JSS2",
                order=2,
            )
        set_database_session_context(None)

    def test_role_gating_bursar_excluded_staff_scoped_admin_full(self):
        # Bursar: hidden from sidebar and 403 on all timetable URLs
        self.sign_in_with(self.bursar.email)
        dash = self.client.get(reverse("core:dashboard"))
        self.assertNotContains(dash, reverse("timetable:master"))
        for url in (
            reverse("timetable:master"),
            reverse("timetable:class_timetable", args=[self.jss1.pk]),
            reverse("timetable:periods"),
            reverse("timetable:import_upload"),
            reverse("timetable:import_template"),
            reverse("timetable:export"),
        ):
            self.assertEqual(self.client.get(url).status_code, 403, f"Bursar reached {url}")

        # Staff (Form Teacher): sees Master + assigned class (JSS1), 403 on JSS2 and write pages
        self.client.logout()
        self.sign_in_with(self.teacher1.email)
        master_resp = self.client.get(reverse("timetable:master"))
        self.assertEqual(master_resp.status_code, 200)
        self.assertEqual(
            self.client.get(reverse("timetable:class_timetable", args=[self.jss1.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("timetable:class_timetable", args=[self.jss2.pk])).status_code,
            403,
        )
        self.assertEqual(self.client.get(reverse("timetable:periods")).status_code, 403)
        self.assertEqual(self.client.get(reverse("timetable:import_upload")).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("timetable:slot_update", args=[self.jss1.pk])).status_code,
            403,
        )

        # Administrator: full view + manage access
        self.client.logout()
        self.sign_in_as(User.Role.ADMINISTRATOR, "admin.tt@sunrise.example")
        self.assertEqual(self.client.get(reverse("timetable:master")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("timetable:class_timetable", args=[self.jss2.pk])).status_code,
            200,
        )
        self.assertEqual(self.client.get(reverse("timetable:periods")).status_code, 200)
        self.assertEqual(self.client.get(reverse("timetable:import_upload")).status_code, 200)

    def test_template_download_has_one_sheet_per_active_class_only(self):
        self.sign_in_owner()
        resp = self.client.get(reverse("timetable:import_template"))
        self.assertEqual(resp.status_code, 200)
        wb = openpyxl.load_workbook(BytesIO(resp.content))
        self.assertEqual(wb.sheetnames, ["JSS1", "JSS2"])

    def test_flexible_excel_import_skips_extra_tabs_detects_conflicts_and_allows_merged(self):
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "B. JSS1"
        ws1.append(["DAY", "P1\n8:10-8:50", "Short Break\n8:50-9:05", "P2\n9:05-9:45", "Lunch Break\n12:00-12:30", "P3\n12:30-1:10"])
        ws1.append(["Monday", "English\nSharon", "BREAK", "Mathematics / Rachel", "BREAK", "Sports"])
        ws1.append(["Tuesday", "French\nUsanavi", "BREAK", "Civic Education", "BREAK", "Free"])
        ws1.append(["Saturday", "Debate", "BREAK", "", "BREAK", ""])

        ws2 = wb.create_sheet("C. JSS2")
        ws2.append(["DAY", "P1\n8:10-8:50", "Short Break\n8:50-9:05", "P2\n9:05-9:45", "Lunch Break\n12:00-12:30", "P3\n12:30-1:10"])
        # Same teacher (Sharon), DIFFERENT subject at Mon P1 -> CONFLICT
        # Same teacher (Usanavi), SAME subject (French) at Tue P1 -> MERGED (not conflict)
        ws2.append(["Monday", "Literature\nSharon", "BREAK", "Business Studies", "BREAK", "Free"])
        ws2.append(["Tuesday", "French\nUsanavi", "BREAK", "History", "BREAK", ""])

        # Extra sheets that must be skipped cleanly
        wb.create_sheet("K. Teacher Master Load")
        wb.create_sheet("L. Validation Report")
        wb.create_sheet("Unified SS2-SS3 View")

        upload = SimpleUploadedFile(
            "custom_school_tt.xlsx",
            _make_xlsx_bytes(wb),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        self.sign_in_owner()
        post_resp = self.client.post(
            reverse("timetable:import_upload"),
            {
                "session": self.session.pk,
                "term": self.term1.pk,
                "replace_mode": TimetableImportBatch.ReplaceMode.MATCHED_CLASSES,
                "file": upload,
            },
        )
        self.assertEqual(post_resp.status_code, 302)

        preview_resp = self.client.get(post_resp.url)
        self.assertEqual(preview_resp.status_code, 200)
        self.assertEqual(len(preview_resp.context["matched_sheets"]), 2)
        self.assertEqual(len(preview_resp.context["skipped_sheets"]), 3)
        self.assertEqual(len(preview_resp.context["periods"]), 5)
        self.assertEqual(preview_resp.context["matched_teacher_count"], 2)  # Sharon matched twice
        self.assertEqual(len(preview_resp.context["conflicts"]), 1)
        self.assertEqual(preview_resp.context["conflicts"][0]["who"], "Sharon Eze")
        self.assertEqual(len(preview_resp.context["merged_sessions"]), 1)
        self.assertEqual(preview_resp.context["merged_sessions"][0]["subject"], "French")

        batch = preview_resp.context["batch"]
        commit_resp = self.client.post(
            reverse("timetable:import_commit", args=[batch.pk])
        )
        self.assertEqual(commit_resp.status_code, 302)

        with self.in_school():
            batch.refresh_from_db()
            self.assertEqual(batch.status, TimetableImportBatch.Status.COMMITTED)
            self.assertEqual(PeriodSlot.objects.filter(term=self.term1).count(), 5)
            self.assertTrue(Subject.objects.filter(name="Civic Education").exists())
            self.assertTrue(
                TimetableEntry.objects.filter(
                    klass=self.jss1, day_of_week=TimetableEntry.DayOfWeek.SATURDAY
                ).exists()
            )
            self.assertTrue(
                AuditLog.objects.filter(action="timetable.imported").exists()
            )

        # Export Excel works
        export_resp = self.client.get(
            f"{reverse('timetable:export')}?session={self.session.pk}&term={self.term1.pk}"
        )
        self.assertEqual(export_resp.status_code, 200)
        out_wb = openpyxl.load_workbook(BytesIO(export_resp.content))
        self.assertEqual(out_wb.sheetnames, ["Master Timetable", "JSS1", "JSS2"])

        # Attendance register & class detail show Class Timetable link for Staff/Owner
        self.assertContains(
            self.client.get(reverse("academic:class_detail", args=[self.jss1.pk])),
            reverse("timetable:class_timetable", args=[self.jss1.pk]),
        )

    def test_manual_slot_edit_clear_and_copy_to_term(self):
        self.sign_in_owner()
        # Seed default periods via Periods view
        self.client.post(
            reverse("timetable:periods"),
            {
                "session": self.session.pk,
                "term": self.term1.pk,
                "action": "seed_defaults",
            },
        )
        with self.in_school():
            p1 = PeriodSlot.objects.get(term=self.term1, order=1)

        # Save slot with quick-created subject
        resp = self.client.post(
            reverse("timetable:slot_update", args=[self.jss1.pk]),
            {
                "term_id": self.term1.pk,
                "day_of_week": 0,
                "period_slot_id": p1.pk,
                "action": "save",
                "entry_type": "lesson",
                "new_subject_name": "Further Mathematics",
                "teacher": self.teacher1.pk,
                "room_name": "Room 4",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with self.in_school():
            entry = TimetableEntry.objects.get(
                klass=self.jss1, term=self.term1, day_of_week=0, period_slot=p1
            )
            self.assertEqual(entry.subject.name, "Further Mathematics")
            self.assertEqual(entry.teacher_id, self.teacher1.pk)

            # Copy term1 -> term2
            copied = copy_timetable_to_term(
                institution_id=self.institution.pk,
                source_term=self.term1,
                target_term=self.term2,
            )
            self.assertEqual(copied, 1)
            self.assertEqual(
                TimetableEntry.objects.filter(term=self.term2).count(), 1
            )

        # Clear slot in term1
        self.client.post(
            reverse("timetable:slot_update", args=[self.jss1.pk]),
            {
                "term_id": self.term1.pk,
                "day_of_week": 0,
                "period_slot_id": p1.pk,
                "action": "clear",
            },
        )
        with self.in_school():
            self.assertEqual(
                TimetableEntry.objects.filter(
                    klass=self.jss1, term=self.term1, day_of_week=0, period_slot=p1
                ).count(),
                0,
            )

    def test_detect_conflicts_handles_room_collisions(self):
        conflicts, merged = detect_timetable_conflicts(
            [
                {
                    "entry_type": "lesson",
                    "day_of_week": 0,
                    "period_order": 1,
                    "period_label": "P1",
                    "class_id": 1,
                    "class_name": "JSS1",
                    "subject_name": "Chemistry",
                    "teacher_id": None,
                    "teacher_name": "Zino",
                    "room_name": "Lab 1",
                },
                {
                    "entry_type": "lesson",
                    "day_of_week": 0,
                    "period_order": 1,
                    "period_label": "P1",
                    "class_id": 2,
                    "class_name": "SS1",
                    "subject_name": "Physics",
                    "teacher_id": None,
                    "teacher_name": "Rachel",
                    "room_name": "lab 1",
                },
            ]
        )
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["type"], "room")
        self.assertEqual(merged, [])
