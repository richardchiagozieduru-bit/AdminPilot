"""Hashed 6-digit OTP issuance, rate limiting, and verification helpers."""

from datetime import timedelta
import hashlib
import hmac
import secrets

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.models import EmailVerificationCode

OTP_TTL_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60


class CooldownError(Exception):
    """Raised when a verification code resend is requested too soon."""

    def __init__(self, remaining_seconds):
        self.remaining_seconds = max(1, int(remaining_seconds))
        super().__init__(
            f"Please wait {self.remaining_seconds} seconds before requesting a new code."
        )


def _normalize_email(email):
    return (email or "").strip().lower()


def get_resend_cooldown_remaining(email, purpose):
    """Return whole seconds remaining before a new OTP may be sent, or 0 if ready."""
    normalized = _normalize_email(email)
    if not normalized:
        return 0
    latest = (
        EmailVerificationCode.objects.filter(email=normalized, purpose=purpose)
        .order_by("-created_at")
        .first()
    )
    if latest is None:
        return 0
    elapsed = (timezone.now() - latest.created_at).total_seconds()
    if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
        return max(1, int(OTP_RESEND_COOLDOWN_SECONDS - elapsed + 0.999))
    return 0


def session_cooldown_remaining(sent_at_ts):
    """Return whole seconds remaining from a stored UTC timestamp, or 0 if elapsed."""
    if sent_at_ts is None:
        return 0
    try:
        elapsed = timezone.now().timestamp() - float(sent_at_ts)
    except (TypeError, ValueError):
        return 0
    if elapsed < 0:
        return OTP_RESEND_COOLDOWN_SECONDS
    if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
        return max(1, int(OTP_RESEND_COOLDOWN_SECONDS - elapsed + 0.999))
    return 0


def _hash_code(purpose, email, code):
    payload = f"{purpose}:{_normalize_email(email)}:{code}".encode("utf-8")
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        payload,
        hashlib.sha256,
    ).hexdigest()


@transaction.atomic
def issue_verification_code(email, purpose, enforce_cooldown=False):
    """Create a fresh 6-digit OTP, invalidating any prior unused codes for the same target."""
    normalized = _normalize_email(email)
    now = timezone.now()

    if enforce_cooldown:
        latest = (
            EmailVerificationCode.objects.filter(email=normalized, purpose=purpose)
            .order_by("-created_at")
            .first()
        )
        if latest is not None:
            elapsed = (now - latest.created_at).total_seconds()
            if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
                raise CooldownError(int(OTP_RESEND_COOLDOWN_SECONDS - elapsed + 0.999))

    EmailVerificationCode.objects.filter(
        email=normalized,
        purpose=purpose,
        used_at__isnull=True,
    ).update(used_at=now)

    code = f"{secrets.randbelow(1_000_000):06d}"
    record = EmailVerificationCode.objects.create(
        email=normalized,
        purpose=purpose,
        code_hash=_hash_code(purpose, normalized, code),
        expires_at=now + timedelta(minutes=OTP_TTL_MINUTES),
    )
    return record, code


@transaction.atomic
def verify_verification_code(email, purpose, code, consume=True):
    """Verify a submitted 6-digit OTP against the latest active record."""
    normalized = _normalize_email(email)
    cleaned_code = (code or "").strip()
    now = timezone.now()

    record = (
        EmailVerificationCode.objects.select_for_update()
        .filter(email=normalized, purpose=purpose, used_at__isnull=True)
        .order_by("-created_at")
        .first()
    )
    if record is None or record.expires_at <= now:
        return False, "Invalid or expired verification code."

    if record.attempts >= OTP_MAX_ATTEMPTS:
        record.used_at = now
        record.save(update_fields=["used_at"])
        return False, "Too many incorrect attempts. Please request a new code."

    expected_hash = _hash_code(purpose, normalized, cleaned_code)
    is_valid_digits = len(cleaned_code) == 6 and cleaned_code.isdigit()
    if not (is_valid_digits and hmac.compare_digest(record.code_hash, expected_hash)):
        record.attempts += 1
        update_fields = ["attempts"]
        if record.attempts >= OTP_MAX_ATTEMPTS:
            record.used_at = now
            update_fields.append("used_at")
            msg = "Too many incorrect attempts. Please request a new code."
        else:
            msg = "Invalid verification code. Please check the 6-digit code and try again."
        record.save(update_fields=update_fields)
        return False, msg

    if consume:
        record.used_at = now
        record.save(update_fields=["used_at"])
    return True, ""
