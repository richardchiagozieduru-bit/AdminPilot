"""
Phase 2 exit conditions, Super Admin half — plus the standing guarantee from
CLAUDE.md rule 3: "Super Admin (platform staff) never reads institution data."

The roadmap asks for that path to be confirmed as having "zero queries touching
any tenant-scoped table". That is asserted here by capturing the SQL of every
query a request makes and checking it against the list of tenant-scoped table
names, rather than by reading the code and being satisfied — a future edit that
adds a student count to the review screen would fail this file.

The one deliberate exception is documented on
test_approval_touches_users_and_nothing_else: approval activates the Owner, which
is a write into `users`. That is the whole mechanism by which approval grants
access, and it is one UPDATE against one column.
"""

from django.core import mail
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse

from accounts.models import User
from accounts.services import register_institution
from core.middleware import institution_db_context
from core.models import Institution
from platform_admin.models import FeedbackSubmission, PlatformUser
from platform_admin.services import (
    ApprovalError,
    approve_institution,
    reject_institution,
    reopen_institution,
)

# Every table carrying an institution_id (docs/02_Database.md). `users` is listed
# separately below because approval writes to it by design.
TENANT_TABLES = (
    "students",
    "parents",
    "admission_applications",
    "student_enrollments",
    "classes",
    "sessions",
    "terms",
    "fee_structures",
    "fee_structure_items",
    "master_fee_packages",
    "master_fee_package_items",
    "student_fee_assignments",
    "student_fee_items",
    "family_payments",
    "payments",
    "payment_item_allocations",
    "receipts",
    "credit_transactions",
    "class_attendance_registers",
    "attendance_records",
    "subjects",
    "period_slots",
    "timetable_entries",
    "timetable_import_batches",
    "staff_profiles",
    "staff_subjects",
    "staff_attendance_records",
    "bulk_import_batches",
    "bulk_import_rows",
    "institution_number_sequences",
    "audit_logs",
)


def tenant_tables_in(queries):
    """Which tenant-scoped tables the captured SQL mentions."""
    hit = set()
    for query in queries:
        sql = query["sql"].lower()
        for table in TENANT_TABLES:
            if f"[{table}]" in sql or f'"{table}"' in sql or f" {table} " in sql:
                hit.add(table)
    return hit


class PlatformIsolationTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reviewer = PlatformUser.objects.create_user(
            email="reviewer@adminpilot.test",
            password="correct-horse-9",
            full_name="Platform Reviewer",
        )
        cls.pending = register_institution(
            school_name="Pending Academy",
            school_type=Institution.Type.SECONDARY,
            owner_name="Ada Obi",
            owner_email="ada@pending.example",
            owner_phone="",
            password="correct-horse-9",
        )

    def sign_in_reviewer(self):
        self.assertTrue(
            self.client.login(
                username="reviewer@adminpilot.test", password="correct-horse-9"
            )
        )


class PendingListTests(PlatformIsolationTestCase):
    def test_list_requires_a_platform_account(self):
        response = self.client.get(reverse("platform_admin:institution_list"))
        self.assertEqual(response.status_code, 302)

    def test_institution_user_cannot_reach_the_platform_list(self):
        """An approved Owner with a valid session is still not platform staff.

        SuperAdminRequiredMixin tests `isinstance(user, PlatformUser)`, not a role
        value — Super Admin is a separate model, so that is the only honest check.
        """
        approve_institution(self.pending, self.reviewer)
        self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        response = self.client.get(reverse("platform_admin:institution_list"))
        self.assertIn(response.status_code, (302, 403))

    def test_review_screen_queries_no_tenant_table(self):
        self.sign_in_reviewer()
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("platform_admin:institution_list"))
        self.assertEqual(response.status_code, 200)

        touched = tenant_tables_in(captured.captured_queries)
        self.assertEqual(
            touched,
            set(),
            f"The Super Admin review screen queried tenant-scoped tables: {touched}. "
            f"CLAUDE.md rule 3 makes this a structural guarantee, not a preference.",
        )

    def test_review_screen_shows_the_pending_school(self):
        self.sign_in_reviewer()
        response = self.client.get(reverse("platform_admin:institution_list"))
        self.assertContains(response, "Pending Academy")
        self.assertContains(response, "ada@pending.example")


class ApprovalTests(PlatformIsolationTestCase):
    def test_approval_activates_the_owner(self):
        approve_institution(self.pending, self.reviewer)

        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.APPROVED)
        self.assertEqual(self.pending.reviewed_by, self.reviewer)
        self.assertIsNotNone(self.pending.reviewed_at)

        with institution_db_context(self.pending.pk):
            owner = User.objects.get(institution_id=self.pending.pk)
        self.assertTrue(owner.is_active)

    def test_approval_touches_users_and_nothing_else(self):
        """The one write into a tenant table on this path, and only that one.

        Activating the Owner is how approval grants access; there is no other
        mechanism. Every *other* tenant table must stay untouched.
        """
        with CaptureQueriesContext(connection) as captured:
            approve_institution(self.pending, self.reviewer)

        touched = tenant_tables_in(captured.captured_queries)
        self.assertEqual(
            touched,
            set(),
            f"Approval touched tenant-scoped tables beyond `users`: {touched}.",
        )
        self.assertTrue(
            any("users" in q["sql"].lower() for q in captured.captured_queries),
            "Approval must activate the Owner — if it stopped writing to `users`, "
            "an approved school could not log in.",
        )

    def test_approving_twice_is_refused(self):
        approve_institution(self.pending, self.reviewer)
        with self.assertRaises(ApprovalError):
            approve_institution(self.pending, self.reviewer)

    def test_approve_endpoint_is_post_only(self):
        self.sign_in_reviewer()
        response = self.client.get(
            reverse("platform_admin:approve_institution", args=[self.pending.pk])
        )
        self.assertEqual(response.status_code, 405)

    def test_approve_endpoint_approves(self):
        self.sign_in_reviewer()
        response = self.client.post(
            reverse("platform_admin:approve_institution", args=[self.pending.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.APPROVED)


class RejectionTests(PlatformIsolationTestCase):
    def test_rejection_records_the_reason_and_keeps_the_row(self):
        reject_institution(self.pending, self.reviewer, "Could not verify the school.")

        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.REJECTED)
        self.assertEqual(self.pending.review_note, "Could not verify the school.")
        self.assertTrue(
            Institution.objects.filter(pk=self.pending.pk).exists(),
            "A rejected registration is retained, never deleted.",
        )

    def test_rejection_writes_to_no_tenant_table_at_all(self):
        """Unlike approval, rejection has no reason to touch `users`.

        The Owner stays inactive because it was created inactive — there is nothing
        to change.
        """
        with CaptureQueriesContext(connection) as captured:
            reject_institution(self.pending, self.reviewer, "Duplicate submission.")

        touched = tenant_tables_in(captured.captured_queries)
        self.assertEqual(touched, set())
        writes_to_users = [
            q["sql"]
            for q in captured.captured_queries
            if "users" in q["sql"].lower()
            and any(verb in q["sql"].lower() for verb in ("update", "insert", "delete"))
        ]
        self.assertEqual(writes_to_users, [])

    def test_rejection_requires_a_reason(self):
        self.sign_in_reviewer()
        response = self.client.post(
            reverse("platform_admin:reject_institution", args=[self.pending.pk]),
            {"reason": ""},
        )
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.PENDING)
        self.assertEqual(response.status_code, 302)

    def test_cannot_reject_an_approved_institution(self):
        approve_institution(self.pending, self.reviewer)
        with self.assertRaises(ApprovalError):
            reject_institution(self.pending, self.reviewer, "Changed my mind.")

    def test_rejected_owner_cannot_log_in(self):
        reject_institution(self.pending, self.reviewer, "Not a real school.")
        response = self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_cannot_approve_or_re_reject_non_pending_institution(self):
        reject_institution(self.pending, self.reviewer, "Incomplete docs.")
        with self.assertRaises(ApprovalError):
            approve_institution(self.pending, self.reviewer)
        with self.assertRaises(ApprovalError):
            reject_institution(self.pending, self.reviewer, "Overwrite reason.")

    def test_reopen_transitions_rejected_to_pending_without_touching_tenant_tables(self):
        reject_institution(self.pending, self.reviewer, "Missing verification doc.")
        other_reviewer = PlatformUser.objects.create_user(
            email="reviewer2@adminpilot.test",
            password="correct-horse-9",
            full_name="Second Reviewer",
        )

        with CaptureQueriesContext(connection) as captured:
            reopen_institution(self.pending, other_reviewer)

        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.PENDING)
        self.assertEqual(self.pending.reviewed_by, other_reviewer)
        self.assertIsNotNone(self.pending.reviewed_at)
        self.assertEqual(self.pending.review_note, "Missing verification doc.")

        touched = tenant_tables_in(captured.captured_queries)
        self.assertEqual(touched, set())
        writes_to_users = [
            q["sql"]
            for q in captured.captured_queries
            if "users" in q["sql"].lower()
            and any(verb in q["sql"].lower() for verb in ("update", "insert", "delete"))
        ]
        self.assertEqual(writes_to_users, [])

    def test_reject_reopen_approve_full_recovery_flow(self):
        reject_institution(self.pending, self.reviewer, "Could not reach principal.")
        reopen_institution(self.pending, self.reviewer)
        approve_institution(self.pending, self.reviewer)

        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.APPROVED)
        self.assertEqual(self.pending.review_note, "")
        with institution_db_context(self.pending.pk):
            owner = User.objects.get(institution_id=self.pending.pk)
        self.assertTrue(owner.is_active)

        login_resp = self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        self.assertEqual(login_resp.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_cannot_reopen_pending_or_approved_institution(self):
        with self.assertRaises(ApprovalError):
            reopen_institution(self.pending, self.reviewer)

        approve_institution(self.pending, self.reviewer)
        with self.assertRaises(ApprovalError):
            reopen_institution(self.pending, self.reviewer)

    def test_reopen_endpoint_is_post_only_requires_platform_user_and_renders_button(self):
        reject_institution(self.pending, self.reviewer, "Need accreditation proof.")
        reopen_url = reverse("platform_admin:reopen_institution", args=[self.pending.pk])

        # Anonymous user is redirected to platform login.
        anon_resp = self.client.post(reopen_url)
        self.assertEqual(anon_resp.status_code, 302)
        self.assertIn(reverse("platform_admin:login"), anon_resp["Location"])

        self.sign_in_reviewer()

        # Rejected list renders the Re-open button.
        list_resp = self.client.get(
            f"{reverse('platform_admin:institution_list')}?status=rejected"
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "Re-open for review")

        # GET is refused (POST-only).
        get_resp = self.client.get(reopen_url)
        self.assertEqual(get_resp.status_code, 405)

        # POST reopens and redirects to institution_list.
        post_resp = self.client.post(reopen_url)
        self.assertRedirects(post_resp, reverse("platform_admin:institution_list"))
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.PENDING)

    def test_platform_login_renders_200_for_authenticated_school_user(self):
        from accounts.models import User
        from core.middleware import institution_db_context

        approve_institution(self.pending, self.reviewer)
        with institution_db_context(self.pending.pk):
            self.assertTrue(User.objects.filter(email="ada@pending.example", is_active=True).exists())
        login_resp = self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        self.assertEqual(login_resp.status_code, 302)

        resp = self.client.get(reverse("platform_admin:login"))
        self.assertEqual(resp.status_code, 200)


class PlatformNotificationResetAndFeedbackTests(PlatformIsolationTestCase):
    def test_approve_sends_welcome_email_with_login_link(self):
        self.sign_in_reviewer()
        mail.outbox.clear()
        response = self.client.post(
            reverse("platform_admin:approve_institution", args=[self.pending.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["ada@pending.example"])
        self.assertIn("approved", msg.subject.lower())
        self.assertIn("/login/", msg.body)

    def test_reject_sends_email_with_reason(self):
        self.sign_in_reviewer()
        mail.outbox.clear()
        response = self.client.post(
            reverse("platform_admin:reject_institution", args=[self.pending.pk]),
            {"reason": "Registration number is incomplete."},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["ada@pending.example"])
        self.assertIn("Registration number is incomplete.", msg.body)
        self.assertIn("/support/", msg.body)

    def test_unauthenticated_redirect_preserves_next_on_login(self):
        feedback_url = reverse("platform_admin:feedback_list")
        resp = self.client.get(feedback_url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(f"?next={feedback_url}", resp.url)

        login_resp = self.client.post(
            f"{reverse('platform_admin:login')}?next={feedback_url}",
            {
                "username": "reviewer@adminpilot.test",
                "password": "correct-horse-9",
                "next": feedback_url,
            },
        )
        self.assertRedirects(login_resp, feedback_url)

    def test_platform_password_reset_flow_touches_no_tenant_tables(self):
        import re

        mail.outbox.clear()
        with CaptureQueriesContext(connection) as captured:
            resp = self.client.post(
                reverse("platform_admin:password_reset"),
                {"email": "reviewer@adminpilot.test"},
            )
            self.assertRedirects(resp, reverse("platform_admin:password_reset_verify"))
        self.assertEqual(tenant_tables_in(captured.captured_queries), set())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("We received a request", mail.outbox[0].body)

        match = re.search(r"\b(\d{6})\b", mail.outbox[0].body)
        self.assertIsNotNone(match)
        otp = match.group(1)

        with CaptureQueriesContext(connection) as captured_get:
            verify_get = self.client.get(reverse("platform_admin:password_reset_verify"))
        self.assertEqual(verify_get.status_code, 200)
        self.assertEqual(tenant_tables_in(captured_get.captured_queries), set())
        self.assertGreater(verify_get.context["resend_cooldown_seconds"], 0)
        self.assertContains(verify_get, 'id="resend-otp-btn"')
        self.assertContains(verify_get, "disabled")

        with CaptureQueriesContext(connection) as captured_verify:
            post_verify = self.client.post(
                reverse("platform_admin:password_reset_verify"),
                {
                    "email": "reviewer@adminpilot.test",
                    "code": otp,
                    "new_password1": "Platform-Reset-2026!",
                    "new_password2": "Platform-Reset-2026!",
                },
            )
        self.assertRedirects(
            post_verify, reverse("platform_admin:password_reset_complete")
        )
        self.assertEqual(tenant_tables_in(captured_verify.captured_queries), set())

        self.assertTrue(
            self.client.login(
                username="reviewer@adminpilot.test", password="Platform-Reset-2026!"
            )
        )

    def test_feedback_inbox_list_filter_update_and_school_forbidden(self):
        open_item = FeedbackSubmission.objects.create(
            institution=self.pending,
            category=FeedbackSubmission.Category.COMPLAINT,
            subject="Receipts not printing",
            message="Need help printing fees.",
            sender_name="Ada Obi",
            sender_email="ada@pending.example",
            sender_role="Owner",
        )
        FeedbackSubmission.objects.create(
            institution=None,
            category=FeedbackSubmission.Category.BUG,
            subject="Resolved bug",
            message="Already fixed.",
            sender_name="Guest",
            sender_email="guest@example.com",
            status=FeedbackSubmission.Status.RESOLVED,
        )

        self.sign_in_reviewer()
        with CaptureQueriesContext(connection) as captured:
            resp = self.client.get(reverse("platform_admin:feedback_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(tenant_tables_in(captured.captured_queries), set())
        self.assertContains(resp, "Receipts not printing")
        self.assertNotContains(resp, "Resolved bug")

        post_resp = self.client.post(
            reverse("platform_admin:feedback_update", args=[open_item.pk]),
            {
                "status": FeedbackSubmission.Status.RESOLVED,
                "admin_note": "Followed up via email.",
            },
        )
        self.assertRedirects(post_resp, reverse("platform_admin:feedback_list"))
        open_item.refresh_from_db()
        self.assertEqual(open_item.status, FeedbackSubmission.Status.RESOLVED)
        self.assertEqual(open_item.admin_note, "Followed up via email.")
        self.assertEqual(open_item.handled_by, self.reviewer)
        self.assertIsNotNone(open_item.handled_at)

        # School owner cannot open platform feedback inbox
        self.client.logout()
        approve_institution(self.pending, self.reviewer)
        self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        forbidden = self.client.get(reverse("platform_admin:feedback_list"))
        self.assertEqual(forbidden.status_code, 403)


class SuspendUnsuspendTests(PlatformIsolationTestCase):
    def test_suspend_and_unsuspend_zero_tenant_queries_and_lockout(self):
        approve_institution(self.pending, self.reviewer)

        # School Owner signs in while approved
        self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        self.assertIn("_auth_user_id", self.client.session)

        # Super Admin suspends in a separate client session (requires reason)
        admin_client = self.client_class()
        self.assertTrue(
            admin_client.login(
                username="reviewer@adminpilot.test", password="correct-horse-9"
            )
        )
        mail.outbox.clear()
        with CaptureQueriesContext(connection) as captured:
            resp = admin_client.post(
                reverse("platform_admin:suspend_institution", args=[self.pending.pk]),
                {"reason": "Overdue subscription invoice."},
            )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(tenant_tables_in(captured.captured_queries), set())
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.SUSPENDED)
        self.assertEqual(self.pending.review_note, "Overdue subscription invoice.")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Overdue subscription invoice.", mail.outbox[0].body)

        # Already-signed-in Owner is immediately logged out on next request
        locked_resp = self.client.get(reverse("core:dashboard"))
        self.assertRedirects(locked_resp, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

        # Unsuspend restores access cleanly with zero tenant table queries
        mail.outbox.clear()
        with CaptureQueriesContext(connection) as captured_restore:
            restore_resp = admin_client.post(
                reverse("platform_admin:unsuspend_institution", args=[self.pending.pk])
            )
        self.assertEqual(restore_resp.status_code, 302)
        self.assertEqual(tenant_tables_in(captured_restore.captured_queries), set())
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.APPROVED)
        self.assertEqual(self.pending.review_note, "")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("reinstated", mail.outbox[0].body.lower())

        # Owner can sign back in
        login_again = self.client.post(
            reverse("accounts:login"),
            {"username": "ada@pending.example", "password": "correct-horse-9"},
        )
        self.assertEqual(login_again.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_suspend_requires_reason(self):
        approve_institution(self.pending, self.reviewer)
        self.sign_in_reviewer()
        resp = self.client.post(
            reverse("platform_admin:suspend_institution", args=[self.pending.pk]),
            {"reason": "   "},
        )
        self.assertEqual(resp.status_code, 302)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, Institution.Status.APPROVED)
