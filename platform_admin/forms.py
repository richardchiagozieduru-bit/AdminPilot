"""
Super Admin forms.

Separate from accounts/forms.py on purpose (CR-004): "no shared code path from
Super Admin into tenant data" should hold at the form layer too, not only at
the URL. Nothing here imports a tenant-scoped model.
"""

from django import forms
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from core.emails import _build_absolute_url, _send_safe
from core.forms import AccessibleFormMixin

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
        email = self.cleaned_data["email"].strip()
        users = PlatformUser.objects.filter(email__iexact=email, is_active=True)
        for user in users:
            if not user.has_usable_password():
                continue
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_path = reverse(
                "platform_admin:password_reset_confirm",
                kwargs={"uidb64": uid, "token": token},
            )
            body = render_to_string(
                "platform_admin/password_reset_email.txt",
                {
                    "user": user,
                    "reset_url": _build_absolute_url(request, reset_path),
                },
            )
            _send_safe(
                subject="Reset your AdminPilot Platform password",
                body=body,
                recipients=[user.email],
            )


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
