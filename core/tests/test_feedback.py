"""Tests for in-app feedback, public support form, and fail-safe email delivery."""

from unittest.mock import patch

from django.core import mail
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from core.emails import _send_safe
from core.tests.school import ApprovedSchoolTestCase
from platform_admin.models import FeedbackSubmission


class FeedbackAndSupportTests(ApprovedSchoolTestCase):
    def test_authenticated_roles_can_submit_feedback_and_only_see_own_submissions(self):
        bursar = self.add_staff(User.Role.BURSAR, "bursar@sunrise.example")
        staff = self.add_staff(User.Role.STAFF, "teacher@sunrise.example")

        # Bursar submits feedback
        self.sign_in_with(bursar.email)
        mail.outbox.clear()
        resp = self.client.post(
            f"{reverse('core:feedback')}?from=/payments/",
            {
                "category": FeedbackSubmission.Category.BUG,
                "subject": "CSV export header cutoff",
                "message": "The header row cuts off on narrow screens.",
                "page_url": "/payments/",
            },
        )
        self.assertRedirects(resp, reverse("core:feedback"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.reviewer.email])
        self.assertEqual(mail.outbox[0].reply_to, [bursar.email])
        self.assertIn("Sunrise Academy", mail.outbox[0].body)

        submission = FeedbackSubmission.objects.get(subject="CSV export header cutoff")
        self.assertEqual(submission.institution, self.institution)
        self.assertEqual(submission.sender_role, User.Role.BURSAR)
        self.assertEqual(submission.page_url, "/payments/")

        # Admin sets an internal note — must NOT render to the school user
        submission.admin_note = "Secret internal triage note"
        submission.save(update_fields=["admin_note"])

        bursar_page = self.client.get(reverse("core:feedback"))
        self.assertContains(bursar_page, "CSV export header cutoff")
        self.assertNotContains(bursar_page, "Secret internal triage note")

        # Staff member can submit too and does not see Bursar's submission
        self.client.logout()
        self.sign_in_with(staff.email)
        staff_page = self.client.get(reverse("core:feedback"))
        self.assertEqual(staff_page.status_code, 200)
        self.assertNotContains(staff_page, "CSV export header cutoff")

        staff_post = self.client.post(
            reverse("core:feedback"),
            {
                "category": FeedbackSubmission.Category.FEATURE,
                "subject": "Weekly attendance summary",
                "message": "Would love a weekly PDF view.",
                "page_url": "/attendance/",
            },
        )
        self.assertRedirects(staff_post, reverse("core:feedback"))
        self.assertTrue(
            FeedbackSubmission.objects.filter(
                subject="Weekly attendance summary",
                sender_email=staff.email,
                sender_role=User.Role.STAFF,
            ).exists()
        )

    def test_feedback_requires_login_and_turns_away_platform_user(self):
        anon = self.client.get(reverse("core:feedback"))
        self.assertEqual(anon.status_code, 302)
        self.assertIn(reverse("accounts:login"), anon.url)

        self.client.login(username=self.reviewer.email, password="correct-horse-9")
        platform_resp = self.client.get(reverse("core:feedback"))
        self.assertRedirects(platform_resp, reverse("platform_admin:institution_list"))

    def test_public_support_saves_and_alerts_superadmin_and_drops_honeypot(self):
        mail.outbox.clear()
        resp = self.client.post(
            reverse("core:support"),
            {
                "sender_name": "Kemi Adeyemi",
                "sender_email": "kemi@prospect.example",
                "school_name": "Prospect College",
                "category": FeedbackSubmission.Category.COMPLAINT,
                "subject": "Approval inquiry",
                "message": "We registered yesterday and want an update.",
                "website": "",
            },
        )
        self.assertRedirects(resp, reverse("core:support"))
        self.assertEqual(len(mail.outbox), 1)
        item = FeedbackSubmission.objects.get(subject="Approval inquiry")
        self.assertIsNone(item.institution)
        self.assertEqual(item.sender_role, "Public")
        self.assertIn("[School: Prospect College]", item.message)

        # Honeypot filled -> silently ignored (no DB row, no email)
        mail.outbox.clear()
        bot_resp = self.client.post(
            reverse("core:support"),
            {
                "sender_name": "Spam Bot",
                "sender_email": "bot@spam.example",
                "school_name": "",
                "category": FeedbackSubmission.Category.GENERAL,
                "subject": "Buy SEO",
                "message": "Spam message",
                "website": "https://spam.example",
            },
        )
        self.assertRedirects(bot_resp, reverse("core:support"))
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(FeedbackSubmission.objects.filter(subject="Buy SEO").exists())


class FailSafeEmailTests(TestCase):
    def test_send_safe_swallows_smtp_errors_and_returns_false(self):
        with patch("core.emails.EmailMessage.send", side_effect=OSError("SMTP down")):
            with self.assertLogs("core.emails", level="ERROR"):
                ok = _send_safe(
                    subject="Test alert",
                    body="Body",
                    recipients=["admin@example.com"],
                )
        self.assertFalse(ok)
