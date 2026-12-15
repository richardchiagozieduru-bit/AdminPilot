"""
Super Admin forms.

Separate from accounts/forms.py on purpose (CR-004): "no shared code path from
Super Admin into tenant data" should hold at the form layer too, not only at
the URL. Nothing here imports a tenant-scoped model.
"""

from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm

from core.emails import send_verification_code_email
from core.forms import AccessibleFormMixin
from core.models import EmailVerificationCode
from core.otp import issue_verification_code

from .models import FeedbackSubmission, PlatformUser


class PlatformLoginForm(AccessibleFormMixin, AuthenticationForm):
    """`/platform/login/`.

    No institution status check, because a PlatformUser has no institution.
    That absence is the separation, not an omission.
    """

    username = forms.EmailField(
        label="Email",
        widget=forms.EmailInput(attrs={"autofocus": True, "autocomplete": "email"}),
    )

    def confirm_login_allowed(self, user):
        # authenticate() tries both backends, so an institution user's email
        # typed here can come back as accounts.User. They must not receive a
        # platform session — this is the mirror of the same check in
        # InstitutionLoginForm.
        if not isinstance(user, PlatformUser):
            raise forms.ValidationError(
                self.error_messages["invalid_login"],
                code="invalid_login",
                params={"username": self.username_field.verbose_name},
            )
        if not user.is_active:
            raise forms.ValidationError("This account is not active.", code="inactive")


class RejectInstitutionForm(AccessibleFormMixin, forms.Form):
    """Reason is required — docs/03_Views_and_Endpoints.md and 08_UI_UX.md.

    It is shown to the applicant, so it is a message, not an internal note.
    """

    reason = forms.CharField(
        label="Reason for rejection",
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=1000,
        help_text="Shown to the applicant. Be specific enough to act on.",
    )


class PlatformPasswordResetForm(AccessibleFormMixin, forms.Form):
    """Password reset request for PlatformUser accounts only."""

    email = forms.EmailField(
        label="Platform email",
        widget=forms.EmailInput(attrs={"autofocus": True, "autocomplete": "email"}),
    )

    def save(self, request=None):
        email = self.cleaned_data["email"].strip().lower()
        users = PlatformUser.objects.filter(email__iexact=email, is_active=True)
        for user in users:
            if not user.has_usable_password():
                continue
            _, code = issue_verification_code(
                email, EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET
            )
            send_verification_code_email(
                email=user.email,
                code=code,
                purpose=EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET,
                recipient_name=user.full_name,
            )


class PlatformPasswordResetVerifyForm(AccessibleFormMixin, forms.Form):
    """Verify a 6-digit OTP and set a new PlatformUser password."""

    email = forms.EmailField(
        label="Platform email",
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    code = forms.CharField(
        label="6-digit verification code",
        min_length=6,
        max_length=6,
        widget=forms.TextInput(
            attrs={
                "autofocus": True,
                "inputmode": "numeric",
                "autocomplete": "one-time-code",
                "placeholder": "123456",
            }
        ),
    )
    new_password1 = forms.CharField(
        label="New password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    new_password2 = forms.CharField(
        label="Confirm new password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            raise forms.ValidationError("Enter the 6-digit numeric verification code.")
        return code

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get("new_password1")
        p2 = cleaned.get("new_password2")
        if p1 and p2 and p1 != p2:
            self.add_error("new_password2", "The two passwords do not match.")
        elif p1:
            try:
                password_validation.validate_password(p1)
            except forms.ValidationError as error:
                self.add_error("new_password1", error)
        return cleaned


class PlatformSetPasswordForm(AccessibleFormMixin, SetPasswordForm):
    """Set new password for a PlatformUser during reset confirmation."""


class FeedbackStatusForm(AccessibleFormMixin, forms.Form):
    """Update status and optional internal note on a feedback submission."""

    status = forms.ChoiceField(
        label="Status",
        choices=FeedbackSubmission.Status.choices,
    )
    admin_note = forms.CharField(
        label="Internal note",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
