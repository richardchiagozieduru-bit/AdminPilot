"""
Auth, registration, and user management views.

Everything here is either public/token-gated or Owner-only staff management.
"""

import logging

from django.contrib import messages
from django.contrib.auth import login, password_validation, views as auth_views
from django.contrib.auth.hashers import make_password
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlsafe_base64_decode
from django.views.generic import FormView, ListView, TemplateView, View

from core.emails import (
    send_new_school_superadmin_alert,
    send_staff_invite_email,
    send_verification_code_email,
)
from core.middleware import auth_lookup_context, institution_db_context
from core.mixins import RoleRequiredMixin
from core.models import EmailVerificationCode
from core.otp import (
    OTP_TTL_MINUTES,
    CooldownError,
    get_resend_cooldown_remaining,
    issue_verification_code,
    session_cooldown_remaining,
    verify_verification_code,
)
from core.services import write_audit_log

from .forms import (
    DirectTeacherCreateForm,
    InstitutionLoginForm,
    InstitutionPasswordChangeForm,
    InstitutionPasswordResetCodeRequestForm,
    InstitutionPasswordResetForm,
    InstitutionPasswordResetVerifyForm,
    InstitutionRegistrationForm,
    RegistrationVerifyCodeForm,
    UserAcceptInviteForm,
    UserInviteForm,
    UserUpdateForm,
    duplicate_registration_email_message,
)
from .models import User
from .services import (
    activate_invited_user,
    create_direct_staff_user,
    delete_staff_user,
    invite_user,
    register_institution,
    update_user_role_and_status,
)

logger = logging.getLogger(__name__)


_PENDING_REGISTRATION_SESSION_KEY = "_pending_registration"
_PASSWORD_RESET_EMAIL_SESSION_KEY = "_password_reset_email"
_PASSWORD_RESET_SENT_AT_SESSION_KEY = "_password_reset_sent_at"


class InstitutionRegisterView(FormView):
    """Public self-serve registration: Step 1 stores details in session & emails 6-digit OTP."""

    template_name = "accounts/register.html"
    form_class = InstitutionRegistrationForm
    success_url = reverse_lazy("accounts:register_verify")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("core:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        data = form.cleaned_data
        email = data["owner_email"].strip().lower()
        self.request.session[_PENDING_REGISTRATION_SESSION_KEY] = {
            "school_name": data["school_name"],
            "school_type": data["school_type"],
            "owner_name": data["owner_name"],
            "owner_email": email,
            "owner_phone": data["owner_phone"],
            "password_hash": make_password(data["password1"]),
        }
        _, code = issue_verification_code(
            email, EmailVerificationCode.Purpose.REGISTRATION
        )
        send_verification_code_email(
            email=email,
            code=code,
            purpose=EmailVerificationCode.Purpose.REGISTRATION,
            recipient_name=data["owner_name"],
        )
        messages.info(
            self.request,
            f"We sent a 6-digit verification code to {email}. Enter it below to finish registering.",
        )
        return super().form_valid(form)


class RegistrationVerifyView(FormView):
    """Public self-serve registration: Step 2 verifies 6-digit OTP and creates the school."""

    template_name = "accounts/register_verify.html"
    form_class = RegistrationVerifyCodeForm
    success_url = reverse_lazy("accounts:register_pending")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("core:dashboard")
        self.pending = request.session.get(_PENDING_REGISTRATION_SESSION_KEY)
        if not self.pending or not self.pending.get("owner_email"):
            messages.info(request, "Start by filling out your school's registration form.")
            return redirect("accounts:register")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["pending_email"] = self.pending["owner_email"]
        context["school_name"] = self.pending["school_name"]
        context["resend_cooldown_seconds"] = get_resend_cooldown_remaining(
            self.pending["owner_email"],
            EmailVerificationCode.Purpose.REGISTRATION,
        )
        context["otp_ttl_minutes"] = OTP_TTL_MINUTES
        return context

    def form_valid(self, form):
        email = self.pending["owner_email"]
        code = form.cleaned_data["code"]
        ok, err_msg = verify_verification_code(
            email,
            EmailVerificationCode.Purpose.REGISTRATION,
            code,
            consume=False,
        )
        if not ok:
            form.add_error("code", err_msg)
            return self.form_invalid(form)

        with auth_lookup_context():
            existing = (
                User.objects.select_related("institution")
                .filter(email__iexact=email)
                .only("id", "institution__status")
                .first()
            )
            if existing is not None:
                self.request.session.pop(_PENDING_REGISTRATION_SESSION_KEY, None)
                messages.error(
                    self.request,
                    duplicate_registration_email_message(existing.institution.status),
                )
                return redirect("accounts:register")

        ok, err_msg = verify_verification_code(
            email,
            EmailVerificationCode.Purpose.REGISTRATION,
            code,
            consume=True,
        )
        if not ok:
            form.add_error("code", err_msg)
            return self.form_invalid(form)

        try:
            institution = register_institution(
                school_name=self.pending["school_name"],
                school_type=self.pending["school_type"],
                owner_name=self.pending["owner_name"],
                owner_email=email,
                owner_phone=self.pending["owner_phone"],
                password_hash=self.pending["password_hash"],
            )
        except DatabaseError:
            logger.exception("Institution registration failed")
            form.add_error(
                None,
                "Something went wrong creating your school's account. "
                "Please try again.",
            )
            return self.form_invalid(form)

        self.request.session.pop(_PENDING_REGISTRATION_SESSION_KEY, None)
        send_new_school_superadmin_alert(
            institution,
            owner_name=self.pending["owner_name"],
            request=self.request,
        )
        return super().form_valid(form)


class RegistrationResendCodeView(View):
    """POST `/register/verify/resend/` — Resend 6-digit registration OTP with cooldown."""

    def post(self, request):
        pending = request.session.get(_PENDING_REGISTRATION_SESSION_KEY)
        if not pending or not pending.get("owner_email"):
            return redirect("accounts:register")
        email = pending["owner_email"]
        try:
            _, code = issue_verification_code(
                email,
                EmailVerificationCode.Purpose.REGISTRATION,
                enforce_cooldown=True,
            )
        except CooldownError as exc:
            messages.error(request, str(exc))
        else:
            send_verification_code_email(
                email=email,
                code=code,
                purpose=EmailVerificationCode.Purpose.REGISTRATION,
                recipient_name=pending.get("owner_name", ""),
            )
            messages.success(request, f"A new verification code was sent to {email}.")
        return redirect("accounts:register_verify")


class RegistrationPendingView(TemplateView):
    template_name = "accounts/register_pending.html"


class InstitutionLoginView(auth_views.LoginView):
    template_name = "accounts/login.html"
    authentication_form = InstitutionLoginForm
    redirect_authenticated_user = False

    def form_valid(self, form):
        with institution_db_context(form.get_user().institution_id):
            return super().form_valid(form)

    def get_default_redirect_url(self):
        user = self.request.user
        if getattr(user, "role", None) == "Staff":
            from academic.models import Class, ClassStatus
            my_class = Class.unscoped.filter(
                institution_id=user.institution_id,
                form_teacher=user,
                status=ClassStatus.ACTIVE,
            ).first()
            if my_class:
                return reverse("attendance:class_register", kwargs={"class_id": my_class.pk})
            return reverse("attendance:dashboard")
        return super().get_default_redirect_url()


class InstitutionLogoutView(auth_views.LogoutView):
    next_page = reverse_lazy("accounts:login")


class InstitutionPasswordResetView(FormView):
    """`/password-reset/` — Send 6-digit OTP for active users in approved institutions."""

    template_name = "accounts/password_reset.html"
    form_class = InstitutionPasswordResetCodeRequestForm
    success_url = reverse_lazy("accounts:password_reset_verify")

    def form_valid(self, form):
        email = form.cleaned_data["email"].strip().lower()
        with auth_lookup_context():
            candidates = list(
                User.objects.select_related("institution").filter(
                    email__iexact=email,
                    is_active=True,
                )
            )
        for user in candidates:
            if user.has_usable_password() and user.institution.is_active_tenant:
                _, code = issue_verification_code(
                    email, EmailVerificationCode.Purpose.PASSWORD_RESET
                )
                send_verification_code_email(
                    email=user.email,
                    code=code,
                    purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
                    recipient_name=user.full_name,
                )
        self.request.session[_PASSWORD_RESET_EMAIL_SESSION_KEY] = email
        self.request.session[_PASSWORD_RESET_SENT_AT_SESSION_KEY] = (
            timezone.now().timestamp()
        )
        messages.info(
            self.request,
            "If an active account in an approved school matches that email, "
            "a 6-digit verification code has been sent.",
        )
        return super().form_valid(form)


class InstitutionPasswordResetVerifyView(FormView):
    """`/password-reset/verify/` — Verify 6-digit OTP and set a new password."""

    template_name = "accounts/password_reset_verify.html"
    form_class = InstitutionPasswordResetVerifyForm
    success_url = reverse_lazy("accounts:password_reset_complete")

    def get_initial(self):
        initial = super().get_initial()
        session_email = self.request.session.get(_PASSWORD_RESET_EMAIL_SESSION_KEY, "")
        if session_email:
            initial["email"] = session_email
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        reset_email = self.request.session.get(_PASSWORD_RESET_EMAIL_SESSION_KEY, "")
        context["reset_email"] = reset_email
        context["resend_cooldown_seconds"] = max(
            get_resend_cooldown_remaining(
                reset_email, EmailVerificationCode.Purpose.PASSWORD_RESET
            ),
            session_cooldown_remaining(
                self.request.session.get(_PASSWORD_RESET_SENT_AT_SESSION_KEY)
            ),
        )
        context["otp_ttl_minutes"] = OTP_TTL_MINUTES
        return context

    def form_valid(self, form):
        email = form.cleaned_data["email"].strip().lower()
        code = form.cleaned_data["code"]
        new_password = form.cleaned_data["new_password1"]

        ok, err_msg = verify_verification_code(
            email,
            EmailVerificationCode.Purpose.PASSWORD_RESET,
            code,
            consume=False,
        )
        if not ok:
            form.add_error("code", err_msg)
            return self.form_invalid(form)

        with auth_lookup_context():
            user = (
                User.objects.select_related("institution")
                .filter(email__iexact=email, is_active=True)
                .first()
            )
        if (
            user is None
            or not user.has_usable_password()
            or not user.institution.is_active_tenant
        ):
            form.add_error("code", "Invalid or expired verification code.")
            return self.form_invalid(form)

        try:
            password_validation.validate_password(new_password, user=user)
        except ValidationError as error:
            form.add_error("new_password1", error)
            return self.form_invalid(form)

        with institution_db_context(user.institution_id):
            ok, err_msg = verify_verification_code(
                email,
                EmailVerificationCode.Purpose.PASSWORD_RESET,
                code,
                consume=True,
            )
            if not ok:
                form.add_error("code", err_msg)
                return self.form_invalid(form)
            user.set_password(new_password)
            user.save(update_fields=["password"])
            write_audit_log(
                institution_id=user.institution_id,
                actor=user,
                action="user.password_reset",
                summary=f"Reset password for {user.full_name}",
                target_type="User",
                target_id=str(user.pk),
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )

        self.request.session.pop(_PASSWORD_RESET_EMAIL_SESSION_KEY, None)
        self.request.session.pop(_PASSWORD_RESET_SENT_AT_SESSION_KEY, None)
        return super().form_valid(form)


class InstitutionPasswordResetResendView(View):
    """POST `/password-reset/verify/resend/` — Resend school password reset OTP."""

    def post(self, request):
        email = (request.session.get(_PASSWORD_RESET_EMAIL_SESSION_KEY) or "").strip().lower()
        if not email:
            return redirect("accounts:password_reset")

        with auth_lookup_context():
            user = (
                User.objects.select_related("institution")
                .filter(email__iexact=email, is_active=True)
                .first()
            )
        if (
            user is not None
            and user.has_usable_password()
            and user.institution.is_active_tenant
        ):
            try:
                _, code = issue_verification_code(
                    email,
                    EmailVerificationCode.Purpose.PASSWORD_RESET,
                    enforce_cooldown=True,
                )
            except CooldownError as exc:
                messages.error(request, str(exc))
                return redirect("accounts:password_reset_verify")
            send_verification_code_email(
                email=user.email,
                code=code,
                purpose=EmailVerificationCode.Purpose.PASSWORD_RESET,
                recipient_name=user.full_name,
            )
        else:
            remaining = session_cooldown_remaining(
                request.session.get(_PASSWORD_RESET_SENT_AT_SESSION_KEY)
            )
            if remaining > 0:
                messages.error(
                    request,
                    f"Please wait {remaining} seconds before requesting a new code.",
                )
                return redirect("accounts:password_reset_verify")

        request.session[_PASSWORD_RESET_SENT_AT_SESSION_KEY] = timezone.now().timestamp()
        messages.info(
            request,
            "If an active account matches that email, a new verification code has been sent.",
        )
        return redirect("accounts:password_reset_verify")


class InstitutionPasswordResetDoneView(auth_views.PasswordResetDoneView):
    template_name = "accounts/password_reset_done.html"


class InstitutionPasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("accounts:password_reset_complete")

    def dispatch(self, request, *args, **kwargs):
        with auth_lookup_context():
            return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        with institution_db_context(self.user.institution_id):
            response = super().form_valid(form)
            write_audit_log(
                institution_id=self.user.institution_id,
                actor=self.user,
                action="user.password_reset",
                summary=f"Reset password for {self.user.full_name}",
                target_type="User",
                target_id=str(self.user.pk),
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
            return response


class InstitutionPasswordResetCompleteView(auth_views.PasswordResetCompleteView):
    template_name = "accounts/password_reset_complete.html"


class InstitutionPasswordChangeView(LoginRequiredMixin, auth_views.PasswordChangeView):
    """`/settings/password/` — Authenticated school users change their own password."""

    login_url = reverse_lazy("accounts:login")
    template_name = "accounts/password_change.html"
    form_class = InstitutionPasswordChangeForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not isinstance(request.user, User) or not request.user.can_sign_in:
            raise PermissionDenied("Active institution account required.")
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        if getattr(self.request.user, "role", None) == User.Role.STAFF:
            return str(reverse_lazy("attendance:dashboard"))
        return str(reverse_lazy("core:dashboard"))

    def form_valid(self, form):
        with institution_db_context(self.request.user.institution_id):
            response = super().form_valid(form)
            write_audit_log(
                institution_id=self.request.user.institution_id,
                actor=self.request.user,
                action="user.password_changed",
                summary=f"Changed password for {self.request.user.full_name}",
                target_type="User",
                target_id=str(self.request.user.pk),
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
        messages.success(self.request, "Your password has been updated.")
        return response


# --------------------------------------------------------------------------- #
# Staff User Management Views (Owner Only, module "users")
# --------------------------------------------------------------------------- #
class UserListView(RoleRequiredMixin, ListView):
    """`/settings/users/` — Owner only."""

    model = User
    template_name = "accounts/user_list.html"
    context_object_name = "staff_members"
    module = "users"
    paginate_by = 50

    def get_queryset(self):
        return User.objects.filter(
            institution_id=self.request.institution_id
        ).order_by("role", "full_name")

    def get_context_data(self, **kwargs):
        from academic.models import Class, ClassStatus

        context = super().get_context_data(**kwargs)
        context["classes"] = Class.objects.filter(
            institution_id=self.request.institution_id,
            status=ClassStatus.ACTIVE,
        ).order_by("order", "name")
        return context


class UserInviteView(RoleRequiredMixin, FormView):
    """`/settings/users/invite/` — Owner invites staff, generating setup link (CR-003)."""

    template_name = "accounts/user_invite.html"
    form_class = UserInviteForm
    module = "users"
    module_action = "manage"

    def form_valid(self, form):
        try:
            user, uidb64, token = invite_user(
                institution_id=self.request.institution_id,
                full_name=form.cleaned_data["full_name"],
                email=form.cleaned_data["email"],
                role=form.cleaned_data["role"],
                actor=self.request.user,
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
            accept_url = self.request.build_absolute_uri(
                reverse_lazy(
                    "accounts:user_accept_invite",
                    kwargs={"uidb64": uidb64, "token": token},
                )
            )
            send_staff_invite_email(
                user,
                accept_url=accept_url,
                inviter_name=self.request.user.full_name,
            )
            messages.success(
                self.request,
                f"Invitation created for {user.full_name} ({user.role}).",
            )
            return self.render_to_response(
                self.get_context_data(
                    form=form,
                    setup_link=accept_url,
                    invited_user=user,
                )
            )
        except Exception:
            logger.exception("Failed to invite user")
            form.add_error(None, "Something went wrong generating the invite.")
            return self.form_invalid(form)


class UserAcceptInviteView(FormView):
    """`/settings/users/accept/<uidb64>/<token>/` — Public setup page for invited staff."""

    template_name = "accounts/user_accept_invite.html"
    form_class = UserAcceptInviteForm

    def dispatch(self, request, *args, **kwargs):
        self.target_user = self._get_user(kwargs.get("uidb64"), kwargs.get("token"))
        if not self.target_user:
            messages.error(request, "This invitation link is invalid or has expired.")
            return redirect("accounts:login")
        return super().dispatch(request, *args, **kwargs)

    def _get_user(self, uidb64, token):
        try:
            with auth_lookup_context():
                uid = urlsafe_base64_decode(uidb64).decode()
                user = User.objects.select_related("institution").get(pk=uid)
                if (
                    not user.is_active
                    and user.institution.is_active_tenant
                    and default_token_generator.check_token(user, token)
                ):
                    return user
        except Exception:
            pass
        return None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.target_user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["target_user"] = self.target_user
        return context

    def form_valid(self, form):
        password = form.cleaned_data["password1"]
        user = activate_invited_user(
            user=self.target_user,
            password=password,
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        with institution_db_context(user.institution_id):
            login(self.request, user, backend="accounts.backends.InstitutionUserBackend")
        messages.success(self.request, f"Welcome to AdminPilot, {user.full_name}!")
        return redirect("core:dashboard")


class UserUpdateView(RoleRequiredMixin, FormView):
    """`/settings/users/<id>/edit/` — Owner edits staff role/status."""

    template_name = "accounts/user_form.html"
    form_class = UserUpdateForm
    module = "users"
    module_action = "manage"

    def check_access(self, request):
        blocked = super().check_access(request)
        if blocked is not None:
            return blocked
        self.target_user = get_object_or_404(
            User.objects.filter(institution_id=request.institution_id),
            pk=self.kwargs["pk"],
        )
        if self.target_user.is_owner:
            raise PermissionDenied("The Owner account cannot be edited.")
        return None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["instance"] = self.target_user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["target_user"] = self.target_user
        return context

    def form_valid(self, form):
        try:
            update_user_role_and_status(
                user=self.target_user,
                role=form.cleaned_data["role"],
                is_active=form.cleaned_data["is_active"],
                actor=self.request.user,
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
            messages.success(
                self.request,
                f"Updated {self.target_user.full_name}'s account.",
            )
            return redirect("accounts:user_list")
        except Exception:
            logger.exception("Failed to update user")
            form.add_error(None, "Something went wrong updating the user.")
            return self.form_invalid(form)


class UserDeleteView(RoleRequiredMixin, View):
    """POST `/settings/users/<id>/delete/` — Owner deletes a non-Owner staff user."""

    module = "users"
    module_action = "manage"

    def post(self, request, pk):
        target_user = get_object_or_404(
            User.objects.filter(institution_id=request.institution_id),
            pk=pk,
        )
        if target_user.is_owner or target_user.pk == request.user.pk:
            raise PermissionDenied("This account cannot be deleted here.")
        try:
            info = delete_staff_user(
                user=target_user,
                actor=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        except ValidationError as exc:
            messages.error(request, exc.message if hasattr(exc, "message") else str(exc))
            return redirect("accounts:user_edit", pk=pk)
        except DatabaseError:
            logger.exception("Failed to delete staff user %s", pk)
            messages.error(request, "Something went wrong deleting this staff account.")
            return redirect("accounts:user_edit", pk=pk)

        messages.success(
            request,
            f'Deleted staff account {info["full_name"]} ({info["email"]}). '
            "Past receipts, payments, and audit logs have been preserved, and the email is now free.",
        )
        return redirect("accounts:user_list")


class DirectTeacherCreateView(RoleRequiredMixin, FormView):
    """`/settings/users/direct-create/` — Directly create an active teacher/staff account.

    Accessible to Owner (module="users", module_action="manage").
    Supports both standard HTML form post and AJAX/JSON requests (for modals).
    """

    template_name = "accounts/direct_teacher_create.html"
    form_class = DirectTeacherCreateForm
    module = "users"
    module_action = "manage"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["institution_id"] = self.request.institution_id
        return kwargs

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            user = create_direct_staff_user(
                institution_id=self.request.institution_id,
                full_name=data["full_name"],
                email=data["email"],
                phone=data.get("phone", ""),
                password=data["password"],
                role=User.Role.STAFF,
                assigned_class=data.get("assigned_class"),
                actor=self.request.user,
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
        except Exception:
            logger.exception("Failed to create direct staff user")
            if (
                self.request.headers.get("x-requested-with") == "XMLHttpRequest"
                or self.request.content_type == "application/json"
            ):
                return JsonResponse(
                    {"status": "error", "message": "Failed to create teacher account."},
                    status=500,
                )
            form.add_error(None, "Something went wrong creating the teacher account.")
            return self.form_invalid(form)

        if (
            self.request.headers.get("x-requested-with") == "XMLHttpRequest"
            or self.request.content_type == "application/json"
        ):
            assigned_cls = data.get("assigned_class")
            return JsonResponse({
                "status": "ok",
                "user_id": user.pk,
                "full_name": user.full_name,
                "email": user.email,
                "assigned_class_id": assigned_cls.pk if assigned_cls else None,
                "assigned_class_name": assigned_cls.name if assigned_cls else None,
            })

        assigned_cls = data.get("assigned_class")
        msg = f"Teacher account created for {user.full_name} ({user.email}). Temporary password: {data['password']}"
        if assigned_cls:
            msg += f" — Assigned to {assigned_cls.name}."
        messages.success(self.request, msg)

        next_url = self.request.GET.get("next") or self.request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return redirect(next_url)
        return redirect("accounts:user_list")

    def form_invalid(self, form):
        if (
            self.request.headers.get("x-requested-with") == "XMLHttpRequest"
            or self.request.content_type == "application/json"
        ):
            errors = {
                field: [e["message"] for e in err_list]
                for field, err_list in form.errors.get_json_data().items()
            }
            return JsonResponse({"status": "error", "errors": errors}, status=400)
        return super().form_invalid(form)
