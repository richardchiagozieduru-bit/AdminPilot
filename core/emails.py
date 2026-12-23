"""Fail-safe transactional email helpers for onboarding, invites, and feedback."""

import logging

from django.conf import settings
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.urls import reverse

logger = logging.getLogger(__name__)


def _build_absolute_url(request, path):
    if request is not None:
        return request.build_absolute_uri(path)
    site_url = getattr(settings, "SITE_URL", "")
    if site_url:
        return f"{site_url}{path}"
    return path


def _active_superadmin_emails():
    from platform_admin.models import PlatformUser

    return list(
        PlatformUser.objects.filter(is_active=True)
        .exclude(email="")
        .values_list("email", flat=True)
    )


def _send_safe(subject, body, recipients, reply_to=None):
    cleaned = [addr.strip() for addr in (recipients or []) if addr and addr.strip()]
    if not cleaned:
        return False
    try:
        email = EmailMessage(
            subject=subject.strip(),
            body=body.strip() + "\n",
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=cleaned,
            reply_to=[addr.strip() for addr in (reply_to or []) if addr and addr.strip()],
        )
        email.send(fail_silently=False)
        return True
    except Exception:
        logger.exception("Failed sending transactional email %r to %s", subject, cleaned)
        return False


def send_new_school_superadmin_alert(institution, owner_name, request=None):
    recipients = _active_superadmin_emails()
    if not recipients:
        return False
    context = {
        "institution": institution,
        "owner_name": owner_name,
        "review_url": _build_absolute_url(
            request, reverse("platform_admin:institution_list")
        ),
        "login_url": _build_absolute_url(request, reverse("platform_admin:login")),
    }
    body = render_to_string("emails/new_school_superadmin.txt", context)
    return _send_safe(
        subject=f"[AdminPilot] New school awaiting approval: {institution.name}",
        body=body,
        recipients=recipients,
        reply_to=[institution.email] if institution.email else None,
    )


def send_institution_approved_email(institution, request=None):
    if not institution.email:
        return False
    context = {
        "institution": institution,
        "login_url": _build_absolute_url(request, reverse("accounts:login")),
    }
    body = render_to_string("emails/institution_approved.txt", context)
    return _send_safe(
        subject=f"Your AdminPilot account for {institution.name} is approved",
        body=body,
        recipients=[institution.email],
    )


def send_institution_rejected_email(institution, reason, request=None):
    if not institution.email:
        return False
    context = {
        "institution": institution,
        "reason": reason,
        "support_url": _build_absolute_url(request, reverse("core:support")),
    }
    body = render_to_string("emails/institution_rejected.txt", context)
    return _send_safe(
        subject=f"Update on your AdminPilot registration for {institution.name}",
        body=body,
        recipients=[institution.email],
    )


def send_staff_invite_email(user, accept_url, inviter_name):
    if not user.email:
        return False
    context = {
        "user": user,
        "institution": user.institution,
        "accept_url": accept_url,
        "inviter_name": inviter_name,
    }
    body = render_to_string("emails/staff_invite.txt", context)
    return _send_safe(
        subject=f"You're invited to join {user.institution.name} on AdminPilot",
        body=body,
        recipients=[user.email],
    )


def send_feedback_superadmin_alert(feedback, request=None):
    recipients = _active_superadmin_emails()
    if not recipients:
        return False
    context = {
        "feedback": feedback,
        "inbox_url": _build_absolute_url(
            request, reverse("platform_admin:feedback_list")
        ),
    }
    body = render_to_string("emails/new_feedback_superadmin.txt", context)
    return _send_safe(
        subject=f"[AdminPilot {feedback.get_category_display()}] {feedback.subject}",
        body=body,
        recipients=recipients,
        reply_to=[feedback.sender_email] if feedback.sender_email else None,
    )


def send_verification_code_email(
    email, code, purpose, recipient_name="", ttl_minutes=10
):
    from core.models import EmailVerificationCode

    configs = {
        EmailVerificationCode.Purpose.REGISTRATION: {
            "subject": "Verify your email for AdminPilot",
            "intro": (
                f"We received a registration request using {email}. "
                "Enter the verification code below to complete your school's application:"
            ),
            "outro": "If you didn't start a registration, you can ignore this email.",
            "brand": "AdminPilot",
        },
        EmailVerificationCode.Purpose.PASSWORD_RESET: {
            "subject": "Your AdminPilot password reset code",
            "intro": (
                f"We received a request to reset the AdminPilot password for {email}. "
                "Enter this code on the verification page to choose a new password:"
            ),
            "outro": "If you didn't ask for this, you can ignore this email — your password stays as it is.",
            "brand": "AdminPilot",
        },
        EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET: {
            "subject": "Your AdminPilot Platform password reset code",
            "intro": (
                f"We received a request to reset the AdminPilot Platform password for {email}. "
                "Enter this code on the platform verification page to choose a new password:"
            ),
            "outro": "If you didn't ask for this, you can ignore this email — your password stays as it is.",
            "brand": "AdminPilot Platform",
        },
    }
    cfg = configs[purpose]
    body = render_to_string(
        "emails/verification_code.txt",
        {
            "recipient_name": recipient_name,
            "intro": cfg["intro"],
            "code": code,
            "ttl_minutes": ttl_minutes,
            "outro": cfg["outro"],
            "brand": cfg["brand"],
        },
    )
    return _send_safe(subject=cfg["subject"], body=body, recipients=[email])


def send_institution_suspended_email(institution, reason, request=None):
    if not institution.email:
        return False
    context = {
        "institution": institution,
        "reason": reason,
        "support_url": _build_absolute_url(request, reverse("core:support")),
    }
    body = render_to_string("emails/institution_suspended.txt", context)
    return _send_safe(
        subject=f"Your AdminPilot account for {institution.name} has been suspended",
        body=body,
        recipients=[institution.email],
    )


def send_institution_unsuspended_email(institution, request=None):
    if not institution.email:
        return False
    context = {
        "institution": institution,
        "login_url": _build_absolute_url(request, reverse("accounts:login")),
    }
    body = render_to_string("emails/institution_unsuspended.txt", context)
    return _send_safe(
        subject=f"Your AdminPilot account for {institution.name} has been restored",
        body=body,
        recipients=[institution.email],
    )


def send_institution_deleted_email(*, school_name, school_code, recipient_email, owner_name):
    if not recipient_email:
        return False
    context = {
        "school_name": school_name,
        "school_code": school_code,
        "owner_name": owner_name or school_name,
    }
    body = render_to_string("emails/institution_deleted.txt", context)
    return _send_safe(
        subject=f"Confirmation: {school_name} has been permanently deleted from AdminPilot",
        body=body,
        recipients=[recipient_email],
    )
