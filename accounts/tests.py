"""
Phase 2 exit conditions, registration, login, and Phase 8 User Management & Permission Matrix audit.
"""

from datetime import timedelta
import re

from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.services import (
    _derive_code,
    activate_invited_user,
    create_direct_staff_user,
    invite_user,
    register_institution,
    update_user_role_and_status,
)
from core.middleware import institution_db_context
from core.models import AuditLog, Institution
from core.tests.school import ApprovedSchoolTestCase
from platform_admin.models import PlatformUser


class RegistrationFormTests(TestCase):
    def _extract_otp(self, body):
        match = re.search(r"\b(\d{6})\b", body)
        self.assertIsNotNone(match, f"No 6-digit OTP found in email body:\n{body}")
        return match.group(1)

    def test_registration_creates_pending_institution_and_inactive_owner(self):
        mail.outbox.clear()
        response = self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Sunrise Academy",
                "school_type": Institution.Type.SECONDARY,
                "owner_name": "Ada Obi",
                "owner_email": "ada@sunrise.example",
                "owner_phone": "08030000000",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        self.assertRedirects(response, reverse("accounts:register_verify"))
        self.assertFalse(
            Institution.objects.filter(name="Sunrise Academy").exists(),
            "Institution must not be created until OTP is verified.",
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ada@sunrise.example"])
        otp = self._extract_otp(mail.outbox[0].body)

        verify_resp = self.client.post(
            reverse("accounts:register_verify"),
            {"code": otp},
        )
        self.assertRedirects(verify_resp, reverse("accounts:register_pending"))

        institution = Institution.objects.get(name="Sunrise Academy")
        self.assertEqual(institution.status, Institution.Status.PENDING)

        with institution_db_context(institution.pk):
            owner = User.objects.get(email="ada@sunrise.example")
        self.assertEqual(owner.role, User.Role.OWNER)
        self.assertFalse(
            owner.is_active,
            "The Owner must stay inactive until a Super Admin approves.",
        )
        self.assertTrue(owner.check_password("correct-horse-9"))

    def test_registration_rejects_duplicate_email(self):
        register_institution(
            school_name="First School",
            school_type=Institution.Type.PRIMARY,
            owner_name="Ada Obi",
            owner_email="ada@first.example",
            owner_phone="",
            password="correct-horse-9",
        )

        response = self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Second School",
                "school_type": Institution.Type.PRIMARY,
                "owner_name": "Ada Obi",
                "owner_email": "ada@first.example",
                "owner_phone": "",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists")
        self.assertEqual(Institution.objects.filter(name="Second School").count(), 0)

    def test_registration_rejects_mismatched_passwords(self):
        response = self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Mismatch School",
                "school_type": Institution.Type.OTHER,
                "owner_name": "Ada Obi",
                "owner_email": "ada@mismatch.example",
                "owner_phone": "",
                "password1": "correct-horse-9",
                "password2": "correct-horse-8",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "do not match")
        self.assertFalse(Institution.objects.filter(name="Mismatch School").exists())

    def test_pending_page_names_no_institution(self):
        response = self.client.get(reverse("accounts:register_pending"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("institution", response.context)

    def test_registration_duplicate_rejected_email_points_to_support_without_leaking_note(self):
        inst = register_institution(
            school_name="Rejected School",
            school_type=Institution.Type.PRIMARY,
            owner_name="Ada Obi",
            owner_email="ada@rejected.example",
            owner_phone="",
            password="correct-horse-9",
        )
        inst.status = Institution.Status.REJECTED
        inst.review_note = "Secret internal review reason."
        inst.save(update_fields=["status", "review_note"])

        response = self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Retry School",
                "school_type": Institution.Type.PRIMARY,
                "owner_name": "Ada Obi",
                "owner_email": "ada@rejected.example",
                "owner_phone": "",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists")
        self.assertContains(response, "was not approved")
        self.assertContains(response, "contact AdminPilot support")
        self.assertNotContains(response, "sign in instead")
        self.assertNotContains(response, "Secret internal review reason.")

    def test_registration_duplicate_approved_email_says_sign_in_instead(self):
        inst = register_institution(
            school_name="Approved School",
            school_type=Institution.Type.PRIMARY,
            owner_name="Ada Obi",
            owner_email="ada@approved.example",
            owner_phone="",
            password="correct-horse-9",
        )
        inst.status = Institution.Status.APPROVED
        inst.save(update_fields=["status"])

        response = self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Retry School",
                "school_type": Institution.Type.PRIMARY,
                "owner_name": "Ada Obi",
                "owner_email": "ada@approved.example",
                "owner_phone": "",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "sign in instead")

    def test_register_page_links_to_support(self):
        response = self.client.get(reverse("accounts:register"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("core:support"))


class DerivedCodeTests(TestCase):
    def test_initials_of_first_three_words(self):
        self.assertEqual(_derive_code("Sunrise Model Academy", set()), "SMA")

    def test_short_name_falls_back_to_letters(self):
        self.assertEqual(_derive_code("Eton", set()), "ETON")

    def test_collision_gets_a_numeric_suffix(self):
        self.assertEqual(_derive_code("Sunrise Model Academy", {"SMA"}), "SMA2")


class LoginGateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owners = {}
        for status in (
            Institution.Status.APPROVED,
            Institution.Status.PENDING,
            Institution.Status.REJECTED,
            Institution.Status.SUSPENDED,
        ):
            institution = register_institution(
                school_name=f"{status.label} School",
                school_type=Institution.Type.PRIMARY,
                owner_name="Ada Obi",
                owner_email=f"owner-{status.value}@example.test",
                owner_phone="",
                password="correct-horse-9",
            )
            institution.status = status
            institution.save(update_fields=["status"])

            if status == Institution.Status.APPROVED:
                with institution_db_context(institution.pk):
                    User.objects.filter(institution_id=institution.pk).update(
                        is_active=True
                    )
            cls.owners[status] = (institution, f"owner-{status.value}@example.test")

    def _login(self, status):
        _, email = self.owners[status]
        return self.client.post(
            reverse("accounts:login"),
            {"username": email, "password": "correct-horse-9"},
        )

    def test_approved_owner_can_log_in(self):
        response = self._login(Institution.Status.APPROVED)
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_pending_owner_is_told_the_school_is_under_review(self):
        response = self._login(Institution.Status.PENDING)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "still under review")
        self.assertContains(response, "Registration under review")
        self.assertNotContains(response, 'name="password"')
        self.assertNotContains(response, "<form")
        self.assertContains(response, reverse("core:support"))
        self.assertContains(response, "Sign in with a different account")
        self.assertContains(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_rejected_owner_cannot_log_in(self):
        response = self._login(Institution.Status.REJECTED)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "was not approved")
        self.assertContains(response, "Registration not approved")
        self.assertNotContains(response, 'name="password"')
        self.assertNotContains(response, "<form")
        self.assertContains(response, reverse("core:support"))
        self.assertContains(response, "Sign in with a different account")
        self.assertContains(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_rejected_owner_sees_escaped_review_note_on_login(self):
        inst, email = self.owners[Institution.Status.REJECTED]
        inst.review_note = "Missing <script>alert(1)</script> accreditation."
        inst.save(update_fields=["review_note"])

        response = self.client.post(
            reverse("accounts:login"),
            {"username": email, "password": "correct-horse-9"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "was not approved")
        self.assertContains(
            response,
            "Missing &lt;script&gt;alert(1)&lt;/script&gt; accreditation.",
        )
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertNotContains(response, "<form")
        self.assertContains(response, reverse("core:support"))

    def test_rejected_owner_wrong_password_does_not_reveal_review_note(self):
        inst, email = self.owners[Institution.Status.REJECTED]
        inst.review_note = "Sensitive rejection reason."
        inst.save(update_fields=["review_note"])

        response = self.client.post(
            reverse("accounts:login"),
            {"username": email, "password": "wrong-password-1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="password"')
        self.assertNotContains(response, "Sensitive rejection reason.")
        self.assertNotContains(response, "was not approved")

    def test_suspended_owner_cannot_log_in(self):
        response = self._login(Institution.Status.SUSPENDED)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "suspended")
        self.assertContains(response, "School account suspended")
        self.assertNotContains(response, 'name="password"')
        self.assertNotContains(response, "<form")
        self.assertContains(response, reverse("core:support"))
        self.assertContains(response, "Sign in with a different account")
        self.assertContains(response, reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_wrong_password_stays_generic(self):
        _, email = self.owners[Institution.Status.PENDING]
        response = self.client.post(
            reverse("accounts:login"), {"username": email, "password": "wrong-pass-1"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "still under review")

    def test_platform_account_cannot_use_the_institution_login(self):
        PlatformUser.objects.create_user(
            email="staff@adminpilot.test", password="correct-horse-9"
        )
        response = self.client.post(
            reverse("accounts:login"),
            {"username": "staff@adminpilot.test", "password": "correct-horse-9"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_institution_account_cannot_use_the_platform_login(self):
        _, email = self.owners[Institution.Status.APPROVED]
        response = self.client.post(
            reverse("platform_admin:login"),
            {"username": email, "password": "correct-horse-9"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)


class AnonymousAccessTests(TestCase):
    def test_dashboard_redirects_anonymous_to_login(self):
        response = self.client.get(reverse("core:dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    def test_class_list_redirects_anonymous_to_login(self):
        response = self.client.get(reverse("academic:class_list"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])


# --------------------------------------------------------------------------- #
# Phase 8: User Management, Invitation Setup Links & Permission Matrix Audit
# --------------------------------------------------------------------------- #
class UserManagementAndPermissionTests(ApprovedSchoolTestCase):
    def setUp(self):
        super().setUp()
        self.session, self.term, self.classes = self.configure_school()
        self.sign_in_owner()

        with self.in_school():
            self.owner = User.objects.get(email=self.OWNER_EMAIL)

    def test_owner_can_invite_bursar_and_bursar_can_accept_setup_link(self):
        with self.in_school():
            invited_user, uidb64, token = invite_user(
                institution_id=self.institution.pk,
                full_name="Bursar Person",
                email="bursar-invite@sunrise.example",
                role=User.Role.BURSAR,
                actor=self.owner,
            )
            self.assertFalse(invited_user.is_active)
            self.assertTrue(
                AuditLog.unscoped.filter(
                    institution_id=self.institution.pk,
                    action="user.invited",
                ).exists()
            )

        # Accept setup link as invited user (unauthenticated)
        self.client.logout()
        accept_url = reverse(
            "accounts:user_accept_invite",
            kwargs={"uidb64": uidb64, "token": token},
        )
        response = self.client.get(accept_url)
        self.assertEqual(response.status_code, 200)

        # Submit new password
        response = self.client.post(
            accept_url,
            {"password1": "new-secure-pass-123", "password2": "new-secure-pass-123"},
        )
        self.assertEqual(response.status_code, 302)

        # Verify active and logged in
        with self.in_school():
            invited_user.refresh_from_db()
            self.assertTrue(invited_user.is_active)
        self.assertIn("_auth_user_id", self.client.session)

    def test_owner_can_edit_user_role_and_disable(self):
        bursar = self.add_staff(User.Role.BURSAR, "bursar-edit@sunrise.example")

        # Edit user
        with self.in_school():
            update_user_role_and_status(
                user=bursar,
                role=User.Role.ADMINISTRATOR,
                is_active=False,
                actor=self.owner,
            )
            bursar.refresh_from_db()
            self.assertEqual(bursar.role, User.Role.ADMINISTRATOR)
            self.assertFalse(bursar.is_active)

        # Disabled user cannot log in
        self.client.logout()
        response = self.client.post(
            reverse("accounts:login"),
            {"username": "bursar-edit@sunrise.example", "password": "correct-horse-9"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_non_owner_cannot_access_user_management(self):
        self.sign_in_as("Administrator")
        response = self.client.get(reverse("accounts:user_list"))
        self.assertEqual(response.status_code, 403)

        response = self.client.get(reverse("accounts:user_invite"))
        self.assertEqual(response.status_code, 403)

    def test_staff_role_has_no_access_to_any_module(self):
        self.sign_in_as("Staff")

        dashboard_resp = self.client.get(reverse("core:dashboard"))
        self.assertEqual(dashboard_resp.status_code, 302)
        self.assertIn("/attendance/", dashboard_resp.url)

        for url_name in [
            "academic:class_list",
            "students:list",
            "billing:fee_structure_list",
            "billing:payment_list",
            "reports:hub",
            "accounts:user_list",
            "core:institution_settings",
            "academic:structure",
        ]:
            response = self.client.get(reverse(url_name))
            self.assertEqual(
                response.status_code,
                403,
                f"Staff role must be denied access to {url_name}",
            )

    def test_owner_direct_create_teacher_success(self):
        self.sign_in_owner()
        target_class = self.classes[0]

        post_data = {
            "full_name": "Grace Adebayo",
            "email": "grace@sunrise.example",
            "phone": "08011223344",
            "password": "TeacherPassword@123",
            "assigned_class": target_class.pk,
        }
        response = self.client.post(reverse("accounts:user_direct_create"), post_data)
        self.assertRedirects(response, reverse("accounts:user_list"))

        with self.in_school():
            teacher = User.objects.get(email="grace@sunrise.example")
            self.assertEqual(teacher.full_name, "Grace Adebayo")
            self.assertEqual(teacher.role, User.Role.STAFF)
            self.assertTrue(teacher.is_active)
            self.assertTrue(teacher.check_password("TeacherPassword@123"))

            target_class.refresh_from_db()
            self.assertEqual(target_class.form_teacher, teacher)

            audit = AuditLog.objects.filter(action="user.created", institution=self.institution).first()
            self.assertIsNotNone(audit)

    def test_direct_create_teacher_ajax_json_response(self):
        self.sign_in_owner()
        post_data = {
            "full_name": "Samuel Okon",
            "email": "samuel@sunrise.example",
            "phone": "",
            "password": "Welcome@2026",
            "assigned_class": "",
        }
        response = self.client.post(
            reverse("accounts:user_direct_create"),
            post_data,
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["full_name"], "Samuel Okon")
        self.assertEqual(data["email"], "samuel@sunrise.example")
        self.assertNotIn("password", data)

    def test_non_owner_cannot_direct_create_teacher(self):
        self.sign_in_as("Administrator")
        response = self.client.post(
            reverse("accounts:user_direct_create"),
            {
                "full_name": "Sneaky Teacher",
                "email": "sneaky@sunrise.example",
                "password": "Pass",
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_disabled_user_with_active_session_is_evicted_on_next_request(self):
        self.add_staff(User.Role.ADMINISTRATOR, "admin.evict@sunrise.example")
        self.sign_in_with("admin.evict@sunrise.example")

        # Session works while active
        resp_ok = self.client.get(reverse("core:dashboard"))
        self.assertEqual(resp_ok.status_code, 200)

        with self.in_school():
            admin_user = User.objects.get(email="admin.evict@sunrise.example")
            owner = User.objects.get(email=self.OWNER_EMAIL)
            update_user_role_and_status(
                user=admin_user,
                role=User.Role.ADMINISTRATOR,
                is_active=False,
                actor=owner,
            )

        # Next request with existing session cookie must log out & redirect to login
        resp_evicted = self.client.get(reverse("core:dashboard"))
        self.assertEqual(resp_evicted.status_code, 302)
        self.assertIn(reverse("accounts:login"), resp_evicted.url)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_owner_cannot_edit_or_demote_self_via_user_update(self):
        from django.core.exceptions import ValidationError
        from accounts.services import update_user_role_and_status

        with self.in_school():
            owner = User.objects.get(email=self.OWNER_EMAIL)
            with self.assertRaises(ValidationError):
                update_user_role_and_status(
                    user=owner,
                    role=User.Role.STAFF,
                    is_active=False,
                    actor=owner,
                )

        self.sign_in_owner()
        resp = self.client.post(
            reverse("accounts:user_edit", kwargs={"pk": owner.pk}),
            {"role": User.Role.ADMINISTRATOR, "is_active": False},
        )
        self.assertEqual(resp.status_code, 403)
        with self.in_school():
            owner.refresh_from_db()
            self.assertEqual(owner.role, User.Role.OWNER)
            self.assertTrue(owner.is_active)


class EmailAndPasswordManagementTests(ApprovedSchoolTestCase):
    def _extract_otp(self, body):
        match = re.search(r"\b(\d{6})\b", body)
        self.assertIsNotNone(match, f"No 6-digit OTP found in email body:\n{body}")
        return match.group(1)

    def test_registration_emails_active_superadmins_only_after_otp_verification(self):
        from core.models import EmailVerificationCode

        PlatformUser.objects.create_user(
            email="inactive.admin@adminpilot.test",
            password="correct-horse-9",
            full_name="Inactive Admin",
            is_active=False,
        )
        mail.outbox.clear()

        response = self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Bright Horizon High",
                "school_type": Institution.Type.SECONDARY,
                "owner_name": "Chidi Eze",
                "owner_email": "chidi@brighthorizon.example",
                "owner_phone": "08090001111",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        self.assertRedirects(response, reverse("accounts:register_verify"))
        self.assertEqual(len(mail.outbox), 1)
        otp = self._extract_otp(mail.outbox[0].body)
        self.assertIn("We received", mail.outbox[0].body)
        mail.outbox.clear()

        # Cooldown blocks immediate resend
        resend_early = self.client.post(
            reverse("accounts:register_verify_resend"), follow=True
        )
        self.assertContains(resend_early, "Please wait")
        self.assertEqual(len(mail.outbox), 0)

        # Simulate elapsed cooldown -> resend issues new code and invalidates old code
        EmailVerificationCode.objects.filter(
            email="chidi@brighthorizon.example"
        ).update(created_at=timezone.now() - timedelta(seconds=65))
        self.client.post(reverse("accounts:register_verify_resend"))
        self.assertEqual(len(mail.outbox), 1)
        new_otp = self._extract_otp(mail.outbox[0].body)
        mail.outbox.clear()

        if new_otp != otp:
            bad_old = self.client.post(
                reverse("accounts:register_verify"), {"code": otp}
            )
            self.assertEqual(bad_old.status_code, 200)
            self.assertContains(bad_old, "Invalid verification code")

        verify_resp = self.client.post(
            reverse("accounts:register_verify"), {"code": new_otp}
        )
        self.assertRedirects(verify_resp, reverse("accounts:register_pending"))

        self.assertEqual(len(mail.outbox), 1)
        alert = mail.outbox[0]
        self.assertEqual(alert.to, ["reviewer@adminpilot.test"])
        self.assertIn("Bright Horizon High", alert.subject)
        self.assertIn("Chidi Eze", alert.body)
        self.assertIn("/platform/institutions/", alert.body)
        self.assertIn("/platform/login/", alert.body)

    def test_registration_otp_locks_after_five_wrong_attempts(self):
        mail.outbox.clear()
        self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Attempt Guard Academy",
                "school_type": Institution.Type.PRIMARY,
                "owner_name": "Ngozi Nnadi",
                "owner_email": "ngozi@attemptguard.example",
                "owner_phone": "",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        real_otp = self._extract_otp(mail.outbox[0].body)
        wrong_otp = "000000" if real_otp != "000000" else "999999"

        for _ in range(5):
            resp = self.client.post(
                reverse("accounts:register_verify"), {"code": wrong_otp}
            )
            self.assertEqual(resp.status_code, 200)

        # Even the previously valid OTP is now invalidated after 5 failures
        blocked = self.client.post(
            reverse("accounts:register_verify"), {"code": real_otp}
        )
        self.assertEqual(blocked.status_code, 200)
        self.assertFalse(
            Institution.objects.filter(name="Attempt Guard Academy").exists()
        )

    def test_invite_emails_invited_user(self):
        self.sign_in_owner()
        mail.outbox.clear()
        response = self.client.post(
            reverse("accounts:user_invite"),
            {
                "full_name": "Bola Ahmed",
                "email": "bola.bursar@sunrise.example",
                "role": User.Role.BURSAR,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["bola.bursar@sunrise.example"])
        self.assertIn("/settings/users/accept/", msg.body)

    def test_password_reset_otp_skips_pending_school_and_resets_approved(self):
        register_institution(
            school_name="Unapproved School",
            school_type=Institution.Type.PRIMARY,
            owner_name="Pending Owner",
            owner_email="pending.owner@example.test",
            owner_phone="",
            password="correct-horse-9",
        )
        mail.outbox.clear()

        resp_pending = self.client.post(
            reverse("accounts:password_reset"),
            {"email": "pending.owner@example.test"},
        )
        self.assertRedirects(resp_pending, reverse("accounts:password_reset_verify"))
        self.assertEqual(len(mail.outbox), 0)

        resp_approved = self.client.post(
            reverse("accounts:password_reset"),
            {"email": self.OWNER_EMAIL},
        )
        self.assertRedirects(resp_approved, reverse("accounts:password_reset_verify"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.OWNER_EMAIL])
        self.assertIn("We received a request", mail.outbox[0].body)
        otp = self._extract_otp(mail.outbox[0].body)

        # Password mismatch must NOT consume the valid OTP
        mismatch = self.client.post(
            reverse("accounts:password_reset_verify"),
            {
                "email": self.OWNER_EMAIL,
                "code": otp,
                "new_password1": "brand-new-pass-88",
                "new_password2": "different-pass-88",
            },
        )
        self.assertEqual(mismatch.status_code, 200)
        self.assertContains(mismatch, "do not match")

        # Complete reset with the same OTP
        ok_resp = self.client.post(
            reverse("accounts:password_reset_verify"),
            {
                "email": self.OWNER_EMAIL,
                "code": otp,
                "new_password1": "brand-new-pass-88",
                "new_password2": "brand-new-pass-88",
            },
        )
        self.assertRedirects(ok_resp, reverse("accounts:password_reset_complete"))

        with self.in_school():
            self.assertTrue(
                AuditLog.objects.filter(
                    institution=self.institution,
                    action="user.password_reset",
                ).exists()
            )

        # Old password rejected, new password succeeds
        bad_login = self.client.post(
            reverse("accounts:login"),
            {"username": self.OWNER_EMAIL, "password": "correct-horse-9"},
        )
        self.assertEqual(bad_login.status_code, 200)
        good_login = self.client.post(
            reverse("accounts:login"),
            {"username": self.OWNER_EMAIL, "password": "brand-new-pass-88"},
        )
        self.assertEqual(good_login.status_code, 302)

    def test_authenticated_password_change_writes_audit_log_and_updates_password(self):
        self.sign_in_owner()
        resp = self.client.get(reverse("accounts:password_change"))
        self.assertEqual(resp.status_code, 200)

        post_resp = self.client.post(
            reverse("accounts:password_change"),
            {
                "old_password": "correct-horse-9",
                "new_password1": "new-strong-pass-99",
                "new_password2": "new-strong-pass-99",
            },
        )
        self.assertRedirects(
            post_resp, reverse("core:dashboard"), fetch_redirect_response=False
        )

        with self.in_school():
            self.assertTrue(
                AuditLog.objects.filter(
                    institution=self.institution,
                    action="user.password_changed",
                ).exists()
            )

        self.client.logout()
        bad_login = self.client.post(
            reverse("accounts:login"),
            {"username": self.OWNER_EMAIL, "password": "correct-horse-9"},
        )
        self.assertEqual(bad_login.status_code, 200)
        good_login = self.client.post(
            reverse("accounts:login"),
            {"username": self.OWNER_EMAIL, "password": "new-strong-pass-99"},
        )
        self.assertEqual(good_login.status_code, 302)

    def test_platform_user_forbidden_from_institution_password_change(self):
        self.client.login(
            username="reviewer@adminpilot.test", password="correct-horse-9"
        )
        resp = self.client.get(reverse("accounts:password_change"))
        self.assertEqual(resp.status_code, 403)

    def test_resend_countdown_timer_for_registration_and_password_reset(self):
        from core.models import EmailVerificationCode

        # 1. Registration verify countdown
        self.client.post(
            reverse("accounts:register"),
            {
                "school_name": "Timer High",
                "school_type": Institution.Type.SECONDARY,
                "owner_name": "Tunde Bakare",
                "owner_email": "tunde@timer.example",
                "owner_phone": "",
                "password1": "correct-horse-9",
                "password2": "correct-horse-9",
            },
        )
        reg_page = self.client.get(reverse("accounts:register_verify"))
        self.assertEqual(reg_page.status_code, 200)
        self.assertGreater(reg_page.context["resend_cooldown_seconds"], 0)
        self.assertContains(reg_page, 'id="resend-otp-btn"')
        self.assertContains(reg_page, "disabled")

        EmailVerificationCode.objects.filter(email="tunde@timer.example").update(
            created_at=timezone.now() - timedelta(seconds=65)
        )
        reg_ready = self.client.get(reverse("accounts:register_verify"))
        self.assertEqual(reg_ready.context["resend_cooldown_seconds"], 0)
        self.assertNotContains(reg_ready, 'id="resend-otp-btn" class="btn btn--secondary" data-cooldown="0" disabled')

        # 2. Password reset verify countdown (approved account)
        self.client.post(
            reverse("accounts:password_reset"),
            {"email": self.OWNER_EMAIL},
        )
        reset_page = self.client.get(reverse("accounts:password_reset_verify"))
        self.assertEqual(reset_page.status_code, 200)
        self.assertGreater(reset_page.context["resend_cooldown_seconds"], 0)
        self.assertContains(reset_page, 'id="resend-otp-btn"')
        self.assertContains(reset_page, "disabled")

        # 3. Non-existent email gets identical countdown (no enumeration)
        self.client.post(
            reverse("accounts:password_reset"),
            {"email": "nobody@nonexistent.example"},
        )
        anon_page = self.client.get(reverse("accounts:password_reset_verify"))
        self.assertEqual(anon_page.status_code, 200)
        self.assertGreater(anon_page.context["resend_cooldown_seconds"], 0)
        self.assertContains(anon_page, "disabled")
