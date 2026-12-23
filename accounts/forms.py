"""
Registration, login, user invitation, setup accept, and user edit forms.

The login form carries most of the interesting behaviour: docs/08_UI_UX.md
makes a deliberate exception to normal auth-error vagueness for the
pending-institution case, and that exception has to be implemented somewhere
that can tell the two situations apart.
"""

from django import forms
from django.contrib.auth import password_validation
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    PasswordResetForm,
)

from core.forms import AccessibleFormMixin
from core.middleware import auth_lookup_context
from core.models import Institution

from .models import User


def duplicate_registration_email_message(institution_status):
    """Status-aware message when registering with an email that already exists.

    Deliberately does not reveal `review_note` on unauthenticated registration.
    """
    if institution_status == Institution.Status.REJECTED:
        return (
            "A school registration with this email already exists and was not approved. "
            "Please contact AdminPilot support to appeal or get help instead of registering again."
        )
    if institution_status == Institution.Status.PENDING:
        return (
            "An account with this email already exists and your school's registration is "
            "pending approval. We'll email you once it's reviewed."
        )
    if institution_status == Institution.Status.SUSPENDED:
        return (
            "An account with this email already exists for a suspended school. "
            "Please contact AdminPilot support."
        )
    return (
        "An account with this email already exists. "
        "If your school has already registered, sign in instead."
    )


class InstitutionRegistrationForm(AccessibleFormMixin, forms.Form):
    """The public registration form."""

    school_name = forms.CharField(
        label="School name",
        max_length=255,
        widget=forms.TextInput(attrs={"autofocus": True, "autocomplete": "organization"}),
    )
    school_type = forms.ChoiceField(
        label="School type",
        choices=Institution.Type.choices,
        initial=Institution.Type.COMBINED,
    )
    owner_name = forms.CharField(
        label="Your full name",
        max_length=255,
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    owner_email = forms.EmailField(
        label="Your email",
        help_text="You will sign in with this address once your school is approved.",
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    owner_phone = forms.CharField(
        label="Your phone number",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"autocomplete": "tel"}),
    )
    password1 = forms.CharField(
        label="Password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    password2 = forms.CharField(
        label="Confirm password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean_owner_email(self):
        email = self.cleaned_data["owner_email"]
        with auth_lookup_context():
            existing = (
                User.objects.select_related("institution")
                .filter(email__iexact=email)
                .only("id", "institution__status")
                .first()
            )
            if existing is not None:
                raise forms.ValidationError(
                    duplicate_registration_email_message(existing.institution.status)
                )
        return email

    def clean_school_name(self):
        name = self.cleaned_data["school_name"].strip()
        return name

    def clean(self):
        cleaned = super().clean()
        password1 = cleaned.get("password1")
        password2 = cleaned.get("password2")

        if password1 and password2 and password1 != password2:
            self.add_error("password2", "The two passwords do not match.")
        elif password1:
            candidate = User(
                email=cleaned.get("owner_email") or "",
                full_name=cleaned.get("owner_name") or "",
            )
            try:
                password_validation.validate_password(password1, candidate)
            except forms.ValidationError as error:
                self.add_error("password1", error)
        return cleaned


class InstitutionLoginForm(AccessibleFormMixin, AuthenticationForm):
    """Login for institution users."""

    username = forms.EmailField(
        label="Email",
        widget=forms.EmailInput(attrs={"autofocus": True, "autocomplete": "email"}),
    )

    blocked_institution = None

    STATUS_HEADINGS = {
        Institution.Status.PENDING: "Registration under review",
        Institution.Status.REJECTED: "Registration not approved",
        Institution.Status.SUSPENDED: "School account suspended",
    }

    STATUS_MESSAGES = {
        Institution.Status.PENDING: (
            "Your school's registration is still under review. "
            "We'll email you as soon as it's approved."
        ),
        Institution.Status.REJECTED: (
            "Your school's registration was not approved. "
            "Please contact AdminPilot support if you think this is a mistake."
        ),
        Institution.Status.SUSPENDED: (
            "Your school's account is currently suspended. "
            "Please contact AdminPilot support."
        ),
    }

    def confirm_login_allowed(self, user):
        if not isinstance(user, User):
            raise forms.ValidationError(
                self.error_messages["invalid_login"],
                code="invalid_login",
                params={"username": self.username_field.verbose_name},
            )

        institution = user.institution
        if institution.status != Institution.Status.APPROVED:
            base_message = self.STATUS_MESSAGES.get(
                institution.status,
                "Your school's account is not active. "
                "Please contact AdminPilot support.",
            )
            reason = (
                (institution.review_note or "").strip()
                if institution.status == Institution.Status.REJECTED
                else ""
            )
            self.blocked_institution = {
                "status": institution.status,
                "heading": self.STATUS_HEADINGS.get(
                    institution.status, "School account not active"
                ),
                "message": base_message,
                "reason": reason,
            }
            if reason:
                message = (
                    f"Your school's registration was not approved. "
                    f"Reason: {reason} "
                    f"Please contact AdminPilot support if you think this is a mistake."
                )
            else:
                message = base_message
            raise forms.ValidationError(
                message,
                code="institution_not_approved",
            )

        if not user.is_active:
            raise forms.ValidationError(
                "This account is not active. Please contact your school's "
                "AdminPilot Owner.",
                code="inactive",
            )


class UserInviteForm(AccessibleFormMixin, forms.Form):
    """Owner invites a new staff account (Administrator, Bursar, or Staff/Teacher). CR-003."""

    ROLE_CHOICES = (
        (User.Role.ADMINISTRATOR, "Administrator"),
        (User.Role.BURSAR, "Bursar"),
        (User.Role.STAFF, "Teacher / Staff"),
    )

    full_name = forms.CharField(
        label="Full name",
        max_length=255,
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    email = forms.EmailField(
        label="Email address",
        help_text="The staff member will use this email to sign in.",
    )
    role = forms.ChoiceField(
        label="Role",
        choices=ROLE_CHOICES,
        help_text="Administrator has full management access; Bursar has financial access; Teacher/Staff takes attendance.",
    )

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        with auth_lookup_context():
            if User.objects.filter(email__iexact=email).exists():
                raise forms.ValidationError(
                    "An account with this email address already exists."
                )
        return email


class InstitutionPasswordResetForm(AccessibleFormMixin, PasswordResetForm):
    """Only active users belonging to approved, active institutions get reset emails."""

    def get_users(self, email):
        with auth_lookup_context():
            candidates = list(
                User.objects.select_related("institution").filter(
                    email__iexact=email,
                    is_active=True,
                )
            )
        for user in candidates:
            if user.has_usable_password() and user.institution.is_active_tenant:
                yield user


class InstitutionPasswordChangeForm(AccessibleFormMixin, PasswordChangeForm):
    """Accessible password change form for logged-in school staff."""


class RegistrationVerifyCodeForm(AccessibleFormMixin, forms.Form):
    """6-digit email verification code step during school registration."""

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

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            raise forms.ValidationError("Enter the 6-digit numeric verification code.")
        return code


class InstitutionPasswordResetCodeRequestForm(AccessibleFormMixin, forms.Form):
    """Request a 6-digit password reset verification code."""

    email = forms.EmailField(
        label="Email address",
        widget=forms.EmailInput(attrs={"autofocus": True, "autocomplete": "email"}),
    )


class InstitutionPasswordResetVerifyForm(AccessibleFormMixin, forms.Form):
    """Verify a 6-digit OTP and set a new password."""

    email = forms.EmailField(
        label="Email address",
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


class UserAcceptInviteForm(AccessibleFormMixin, forms.Form):
    """Password creation form for invited staff accepting setup link."""

    password1 = forms.CharField(
        label="Create password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    password2 = forms.CharField(
        label="Confirm password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean(self):
        cleaned = super().clean()
        password1 = cleaned.get("password1")
        password2 = cleaned.get("password2")

        if password1 and password2 and password1 != password2:
            self.add_error("password2", "The two passwords do not match.")
        elif password1 and self.user:
            try:
                password_validation.validate_password(password1, self.user)
            except forms.ValidationError as error:
                self.add_error("password1", error)
        return cleaned


class UserUpdateForm(AccessibleFormMixin, forms.ModelForm):
    """Owner edits a staff member's role or active status."""

    ROLE_CHOICES = (
        (User.Role.ADMINISTRATOR, "Administrator"),
        (User.Role.BURSAR, "Bursar"),
        (User.Role.STAFF, "Teacher / Staff"),
    )

    role = forms.ChoiceField(
        label="Role",
        choices=ROLE_CHOICES,
    )
    is_active = forms.BooleanField(
        label="Account Active",
        required=False,
        help_text="Uncheck to disable this staff member's access.",
    )

    class Meta:
        model = User
        fields = ("role", "is_active")

    def clean_role(self):
        role = self.cleaned_data.get("role")
        if self.instance.is_owner and role != User.Role.OWNER:
            raise forms.ValidationError("The Owner's role cannot be changed.")
        return role


class DirectTeacherCreateForm(AccessibleFormMixin, forms.Form):
    """Directly create an active Staff member (Form Teacher) with an instant password."""

    full_name = forms.CharField(
        label="Teacher Full Name",
        max_length=255,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Grace Adebayo", "autofocus": True}),
    )
    email = forms.EmailField(
        label="Email Address",
        widget=forms.EmailInput(attrs={"placeholder": "teacher@school.com"}),
        help_text="Login username for the teacher.",
    )
    phone = forms.CharField(
        label="Phone Number",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "08012345678"}),
    )
    password = forms.CharField(
        label="Initial Password",
        max_length=128,
        widget=forms.TextInput(attrs={"placeholder": "Enter an initial password", "autocomplete": "new-password"}),
        help_text="Give this temporary password to the teacher to sign in.",
    )
    assigned_class = forms.ModelChoiceField(
        label="Assign as Form Teacher (Optional)",
        queryset=None,
        required=False,
        empty_label="— Do not assign to a class yet —",
    )

    def __init__(self, *args, institution_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.institution_id = institution_id
        if institution_id:
            from academic.models import Class
            self.fields["assigned_class"].queryset = Class.unscoped.filter(
                institution_id=institution_id,
                status="active",
            ).order_by("order", "name")

    def clean_full_name(self):
        name = (self.cleaned_data.get("full_name") or "").strip()
        if not name:
            raise forms.ValidationError("Enter the teacher's full name.")
        return name

    def clean_password(self):
        password = self.cleaned_data.get("password") or ""
        password_validation.validate_password(password)
        return password

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        with auth_lookup_context():
            if User.objects.filter(email__iexact=email).exists():
                raise forms.ValidationError(
                    "An account with this email address already exists."
                )
        return email


class InstitutionPasswordResetForm(AccessibleFormMixin, PasswordResetForm):
    """Only active users belonging to approved, active institutions get reset emails."""

    def get_users(self, email):
        with auth_lookup_context():
            candidates = list(
                User.objects.select_related("institution").filter(
                    email__iexact=email,
                    is_active=True,
                )
            )
        for user in candidates:
            if user.has_usable_password() and user.institution.is_active_tenant:
                yield user


class InstitutionPasswordChangeForm(AccessibleFormMixin, PasswordChangeForm):
    """Accessible password change form for logged-in school staff."""


class RegistrationVerifyCodeForm(AccessibleFormMixin, forms.Form):
    """6-digit email verification code step during school registration."""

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

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            raise forms.ValidationError("Enter the 6-digit numeric verification code.")
        return code


class InstitutionPasswordResetCodeRequestForm(AccessibleFormMixin, forms.Form):
    """Request a 6-digit password reset verification code."""

    email = forms.EmailField(
        label="Email address",
        widget=forms.EmailInput(attrs={"autofocus": True, "autocomplete": "email"}),
    )


class InstitutionPasswordResetVerifyForm(AccessibleFormMixin, forms.Form):
    """Verify a 6-digit OTP and set a new password."""

    email = forms.EmailField(
        label="Email address",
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
