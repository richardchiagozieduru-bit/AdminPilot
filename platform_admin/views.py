"""
Super Admin views.

Every view here runs with tenant context explicitly cleared
(no_institution_context). A Super Admin has no institution, so if a
tenant-scoped query ever appears in this app it returns zero rows rather than
inheriting whatever institution was stamped last on the pooled connection.
That is the structural half of docs/02_Database.md's checklist item 5; the
other half is the import list in platform_admin/services.py.
"""

import logging
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth import password_validation, views as auth_views
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme, urlsafe_base64_decode
from django.views.decorators.cache import never_cache
from django.views.generic import FormView, ListView, TemplateView, View

from core.emails import (
    send_institution_approved_email,
    send_institution_rejected_email,
    send_institution_suspended_email,
    send_institution_unsuspended_email,
    send_verification_code_email,
)
from core.models import EmailVerificationCode, Institution
from core.otp import (
    OTP_TTL_MINUTES,
    CooldownError,
    get_resend_cooldown_remaining,
    issue_verification_code,
    session_cooldown_remaining,
    verify_verification_code,
)
from core.tenant import no_institution_context

from .forms import (
    FeedbackStatusForm,
    PlatformLoginForm,
    PlatformPasswordResetForm,
    PlatformPasswordResetVerifyForm,
    PlatformSetPasswordForm,
    RejectInstitutionForm,
)
from .models import FeedbackSubmission, PlatformUser
from .services import (
    ApprovalError,
    approve_institution,
    reject_institution,
    reopen_institution,
    suspend_institution,
    unsuspend_institution,
)

logger = logging.getLogger(__name__)

_INTERNAL_PLATFORM_RESET_TOKEN = "_platform_password_reset_token"


def _safe_redirect_url(request, candidate, fallback_name):
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return str(reverse_lazy(fallback_name))


class PlatformLoginView(auth_views.LoginView):
    """`/platform/login/` (CR-004).

    Its own URL and form so a non-tenant account never passes through
    tenant-resolution code. TenantContextMiddleware still runs, and correctly
    resolves a PlatformUser to no institution — a Super Admin session leaves
    SESSION_CONTEXT unstamped, which is what makes every tenant table return
    zero rows for them at the database level.
    """

    template_name = "platform_admin/login.html"
    authentication_form = PlatformLoginForm
    next_page = reverse_lazy("platform_admin:institution_list")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and isinstance(request.user, PlatformUser):
            return redirect(self.get_success_url())
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        candidate = self.request.POST.get("next") or self.request.GET.get("next")
        return _safe_redirect_url(
            self.request, candidate, "platform_admin:institution_list"
        )


class PlatformLogoutView(auth_views.LogoutView):
    next_page = reverse_lazy("platform_admin:login")


_PLATFORM_RESET_EMAIL_SESSION_KEY = "_platform_password_reset_email"
_PLATFORM_RESET_SENT_AT_SESSION_KEY = "_platform_password_reset_sent_at"


class PlatformPasswordResetView(FormView):
    """`/platform/password-reset/` — Send 6-digit OTP for a PlatformUser."""

    template_name = "platform_admin/password_reset.html"
    form_class = PlatformPasswordResetForm
    success_url = reverse_lazy("platform_admin:password_reset_verify")

    def dispatch(self, request, *args, **kwargs):
        with no_institution_context():
            return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        email = form.cleaned_data["email"].strip().lower()
        form.save(request=self.request)
        self.request.session[_PLATFORM_RESET_EMAIL_SESSION_KEY] = email
        self.request.session[_PLATFORM_RESET_SENT_AT_SESSION_KEY] = (
            timezone.now().timestamp()
        )
        messages.info(
            self.request,
            "If an active platform account matches that email, "
            "a 6-digit verification code has been sent.",
        )
        return super().form_valid(form)


class PlatformPasswordResetVerifyView(FormView):
    """`/platform/password-reset/verify/` — Verify 6-digit OTP and reset PlatformUser password."""

    template_name = "platform_admin/password_reset_verify.html"
    form_class = PlatformPasswordResetVerifyForm
    success_url = reverse_lazy("platform_admin:password_reset_complete")

    def dispatch(self, request, *args, **kwargs):
        with no_institution_context():
            return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        session_email = self.request.session.get(_PLATFORM_RESET_EMAIL_SESSION_KEY, "")
        if session_email:
            initial["email"] = session_email
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        reset_email = self.request.session.get(_PLATFORM_RESET_EMAIL_SESSION_KEY, "")
        context["reset_email"] = reset_email
        context["resend_cooldown_seconds"] = max(
            get_resend_cooldown_remaining(
                reset_email, EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET
            ),
            session_cooldown_remaining(
                self.request.session.get(_PLATFORM_RESET_SENT_AT_SESSION_KEY)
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
            EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET,
            code,
            consume=False,
        )
        if not ok:
            form.add_error("code", err_msg)
            return self.form_invalid(form)

        user = PlatformUser.objects.filter(email__iexact=email, is_active=True).first()
        if user is None or not user.has_usable_password():
            form.add_error("code", "Invalid or expired verification code.")
            return self.form_invalid(form)

        try:
            password_validation.validate_password(new_password, user=user)
        except ValidationError as error:
            form.add_error("new_password1", error)
            return self.form_invalid(form)

        ok, err_msg = verify_verification_code(
            email,
            EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET,
            code,
            consume=True,
        )
        if not ok:
            form.add_error("code", err_msg)
            return self.form_invalid(form)

        user.set_password(new_password)
        user.save(update_fields=["password"])
        self.request.session.pop(_PLATFORM_RESET_EMAIL_SESSION_KEY, None)
        self.request.session.pop(_PLATFORM_RESET_SENT_AT_SESSION_KEY, None)
        return super().form_valid(form)


class PlatformPasswordResetResendView(View):
    """POST `/platform/password-reset/verify/resend/` — Resend platform OTP."""

    def post(self, request):
        with no_institution_context():
            email = (
                request.session.get(_PLATFORM_RESET_EMAIL_SESSION_KEY) or ""
            ).strip().lower()
            if not email:
                return redirect("platform_admin:password_reset")

            user = PlatformUser.objects.filter(
                email__iexact=email, is_active=True
            ).first()
            if user is not None and user.has_usable_password():
                try:
                    _, code = issue_verification_code(
                        email,
                        EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET,
                        enforce_cooldown=True,
                    )
                except CooldownError as exc:
                    messages.error(request, str(exc))
                    return redirect("platform_admin:password_reset_verify")
                send_verification_code_email(
                    email=user.email,
                    code=code,
                    purpose=EmailVerificationCode.Purpose.PLATFORM_PASSWORD_RESET,
                    recipient_name=user.full_name,
                )
            else:
                remaining = session_cooldown_remaining(
                    request.session.get(_PLATFORM_RESET_SENT_AT_SESSION_KEY)
                )
                if remaining > 0:
                    messages.error(
                        request,
                        f"Please wait {remaining} seconds before requesting a new code.",
                    )
                    return redirect("platform_admin:password_reset_verify")

            request.session[_PLATFORM_RESET_SENT_AT_SESSION_KEY] = (
                timezone.now().timestamp()
            )
            messages.info(
                request,
                "If an active platform account matches that email, a new verification code has been sent.",
            )
            return redirect("platform_admin:password_reset_verify")


class PlatformPasswordResetDoneView(TemplateView):
    template_name = "platform_admin/password_reset_done.html"


@method_decorator(never_cache, name="dispatch")
class PlatformPasswordResetConfirmView(FormView):
    """`/platform/password-reset/confirm/<uidb64>/<token>/` — Set new PlatformUser password."""

    template_name = "platform_admin/password_reset_confirm.html"
    form_class = PlatformSetPasswordForm
    success_url = reverse_lazy("platform_admin:password_reset_complete")
    reset_url_token = "set-password"

    def dispatch(self, request, *args, **kwargs):
        with no_institution_context():
            self.target_user = self._get_user(kwargs.get("uidb64"))
            self.validlink = False

            if self.target_user is not None:
                token = kwargs.get("token")
                if token == self.reset_url_token:
                    session_token = request.session.get(_INTERNAL_PLATFORM_RESET_TOKEN)
                    if default_token_generator.check_token(
                        self.target_user, session_token
                    ):
                        self.validlink = True
                        return super().dispatch(request, *args, **kwargs)
                else:
                    if default_token_generator.check_token(self.target_user, token):
                        request.session[_INTERNAL_PLATFORM_RESET_TOKEN] = token
                        redirect_url = request.path.replace(token, self.reset_url_token)
                        return redirect(redirect_url)

            return self.render_to_response(self.get_context_data(form=None))

    def _get_user(self, uidb64):
        try:
            uid = urlsafe_base64_decode(uidb64).decode()
            user = PlatformUser.objects.get(pk=uid, is_active=True)
        except (TypeError, ValueError, OverflowError, ValidationError, PlatformUser.DoesNotExist):
            return None
        return user

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.target_user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["validlink"] = self.validlink
        return context

    def form_valid(self, form):
        form.save()
        self.request.session.pop(_INTERNAL_PLATFORM_RESET_TOKEN, None)
        return super().form_valid(form)


class PlatformPasswordResetCompleteView(TemplateView):
    template_name = "platform_admin/password_reset_complete.html"


class SuperAdminRequiredMixin:
    """Authenticated as a PlatformUser, with tenant context cleared.

    isinstance rather than a role check: Super Admin is a separate model, not a
    privileged role value (docs/02_Database.md), so this is the only honest
    test. An institution Owner holding a valid session fails it.
    """

    def dispatch(self, request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            login_url = reverse("platform_admin:login")
            next_path = quote(request.get_full_path(), safe="/")
            return redirect(f"{login_url}?next={next_path}")
        if not isinstance(user, PlatformUser):
            raise PermissionDenied("Platform access requires a Super Admin account.")

        # Belt and braces over the middleware: any tenant-scoped query reachable
        # from a platform view returns nothing, whatever the connection was
        # stamped with before.
        with no_institution_context():
            return super().dispatch(request, *args, **kwargs)


class PendingInstitutionsListView(SuperAdminRequiredMixin, ListView):
    """`/platform/institutions/` — registrations by status.

    Institution carries no institution_id and is not bound to the tenant
    Security Policy, so listing every row here is not a cross-tenant read; it
    is the platform's own customer list. No student, fee, or payment column is
    reachable from this queryset.
    """

    template_name = "platform_admin/institution_list.html"
    context_object_name = "institutions"
    paginate_by = 50

    def get_queryset(self):
        queryset = Institution.objects.select_related("reviewed_by").only(
            "id", "name", "code", "type", "status", "email", "phone",
            "created_at", "reviewed_at", "review_note", "reviewed_by",
        )
        status = self.request.GET.get("status", Institution.Status.PENDING)
        if status in Institution.Status.values:
            queryset = queryset.filter(status=status)
        elif status != "all":
            # Unrecognised filter falls back to pending rather than showing
            # everything — the review queue is the point of the screen.
            queryset = queryset.filter(status=Institution.Status.PENDING)
        return queryset.order_by("created_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_status"] = self.request.GET.get(
            "status", Institution.Status.PENDING
        )
        context["status_choices"] = Institution.Status.choices
        context["reject_form"] = RejectInstitutionForm()
        context["pending_count"] = Institution.objects.filter(
            status=Institution.Status.PENDING
        ).count()
        return context


class ApproveInstitutionView(SuperAdminRequiredMixin, View):
    """POST `/platform/institutions/<id>/approve/`.

    POST-only: approval is a state change, so it must not be reachable by a
    prefetched link or a crawler following a GET.
    """

    def post(self, request, pk):
        institution = get_object_or_404(Institution, pk=pk)
        try:
            approve_institution(institution, reviewer=request.user)
        except ApprovalError as error:
            messages.error(request, str(error))
        except DatabaseError:
            logger.exception("Approving institution %s failed", pk)
            messages.error(
                request, "Something went wrong approving this school. Please retry."
            )
        else:
            send_institution_approved_email(institution, request=request)
            messages.success(
                request,
                f"{institution.name} approved. Their Owner can now sign in.",
            )
        return redirect(self.success_url(request))

    def success_url(self, request):
        return _safe_redirect_url(
            request, request.POST.get("next"), "platform_admin:institution_list"
        )


class RejectInstitutionView(SuperAdminRequiredMixin, View):
    """POST `/platform/institutions/<id>/reject/`, reason required."""

    def post(self, request, pk):
        institution = get_object_or_404(Institution, pk=pk)
        form = RejectInstitutionForm(request.POST)

        if not form.is_valid():
            messages.error(
                request,
                "A reason is required to reject a registration — "
                "it's shown to the applicant.",
            )
            return redirect("platform_admin:institution_list")

        try:
            reject_institution(
                institution,
                reviewer=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ApprovalError as error:
            messages.error(request, str(error))
        except DatabaseError:
            logger.exception("Rejecting institution %s failed", pk)
            messages.error(
                request, "Something went wrong rejecting this school. Please retry."
            )
        else:
            send_institution_rejected_email(
                institution,
                reason=form.cleaned_data["reason"],
                request=request,
            )
            messages.success(request, f"{institution.name} rejected.")
        return redirect("platform_admin:institution_list")


class ReopenInstitutionView(SuperAdminRequiredMixin, View):
    """POST `/platform/institutions/<id>/reopen/` — rejected → pending."""

    def post(self, request, pk):
        institution = get_object_or_404(Institution, pk=pk)
        try:
            reopen_institution(institution, reviewer=request.user)
        except ApprovalError as error:
            messages.error(request, str(error))
        except DatabaseError:
            logger.exception("Reopening institution %s failed", pk)
            messages.error(
                request, "Something went wrong reopening this school. Please retry."
            )
        else:
            messages.success(
                request,
                f"{institution.name} moved back to Pending review. You can now approve or reject it.",
            )
        return redirect(
            _safe_redirect_url(
                request, request.POST.get("next"), "platform_admin:institution_list"
            )
        )


class SuspendInstitutionView(SuperAdminRequiredMixin, View):
    """POST `/platform/institutions/<id>/suspend/` — approved → suspended."""

    def post(self, request, pk):
        institution = get_object_or_404(Institution, pk=pk)
        form = RejectInstitutionForm(request.POST)
        if not form.is_valid():
            messages.error(request, "A reason is required to suspend a school account.")
            return redirect(f"{reverse('platform_admin:institution_list')}?status=approved")

        try:
            suspend_institution(
                institution,
                reviewer=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ApprovalError as error:
            messages.error(request, str(error))
        except DatabaseError:
            logger.exception("Suspending institution %s failed", pk)
            messages.error(
                request, "Something went wrong suspending this school. Please retry."
            )
        else:
            send_institution_suspended_email(
                institution,
                reason=form.cleaned_data["reason"],
                request=request,
            )
            messages.success(
                request,
                f"{institution.name} suspended. All users are locked out until restored.",
            )
        return redirect(f"{reverse('platform_admin:institution_list')}?status=suspended")


class UnsuspendInstitutionView(SuperAdminRequiredMixin, View):
    """POST `/platform/institutions/<id>/unsuspend/` — suspended → approved."""

    def post(self, request, pk):
        institution = get_object_or_404(Institution, pk=pk)
        try:
            unsuspend_institution(institution, reviewer=request.user)
        except ApprovalError as error:
            messages.error(request, str(error))
        except DatabaseError:
            logger.exception("Unsuspending institution %s failed", pk)
            messages.error(
                request, "Something went wrong restoring this school. Please retry."
            )
        else:
            send_institution_unsuspended_email(institution, request=request)
            messages.success(
                request,
                f"{institution.name} restored. Users can sign in again.",
            )
        return redirect(f"{reverse('platform_admin:institution_list')}?status=approved")


class FeedbackListView(SuperAdminRequiredMixin, ListView):
    """`/platform/feedback/` — Super Admin inbox for complaints and feedback."""

    template_name = "platform_admin/feedback_list.html"
    context_object_name = "submissions"
    paginate_by = 50

    def get_queryset(self):
        queryset = FeedbackSubmission.objects.select_related("institution", "handled_by")
        status = self.request.GET.get("status", FeedbackSubmission.Status.OPEN)
        if status in FeedbackSubmission.Status.values:
            queryset = queryset.filter(status=status)
        elif status != "all":
            queryset = queryset.filter(status=FeedbackSubmission.Status.OPEN)

        category = self.request.GET.get("category", "")
        if category in FeedbackSubmission.Category.values:
            queryset = queryset.filter(category=category)
        return queryset.order_by("-created_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        active_status = self.request.GET.get("status", FeedbackSubmission.Status.OPEN)
        if (
            active_status not in FeedbackSubmission.Status.values
            and active_status != "all"
        ):
            active_status = FeedbackSubmission.Status.OPEN
        active_category = self.request.GET.get("category", "")
        if active_category not in FeedbackSubmission.Category.values:
            active_category = ""
        context["active_status"] = active_status
        context["active_category"] = active_category
        context["status_choices"] = FeedbackSubmission.Status.choices
        context["category_choices"] = FeedbackSubmission.Category.choices
        context["open_count"] = FeedbackSubmission.objects.filter(
            status=FeedbackSubmission.Status.OPEN
        ).count()
        return context


class FeedbackUpdateView(SuperAdminRequiredMixin, View):
    """POST `/platform/feedback/<id>/update/` — Update feedback triage status/note."""

    def post(self, request, pk):
        submission = get_object_or_404(FeedbackSubmission, pk=pk)
        form = FeedbackStatusForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Please select a valid feedback status.")
        else:
            submission.status = form.cleaned_data["status"]
            submission.admin_note = form.cleaned_data["admin_note"].strip()
            submission.handled_by = request.user
            submission.handled_at = timezone.now()
            submission.save(
                update_fields=[
                    "status",
                    "admin_note",
                    "handled_by",
                    "handled_at",
                    "updated_at",
                ]
            )
            messages.success(
                request,
                f"Feedback '{submission.subject}' marked as {submission.get_status_display()}.",
            )
        return redirect(
            _safe_redirect_url(
                request, request.POST.get("next"), "platform_admin:feedback_list"
            )
        )
