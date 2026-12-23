"""
Registration and user invitation services.

Handles atomic institution registration and owner creation, staff user invites
(CR-003 manual setup link generation), account activation, and role/status updates.
"""

import re
import unicodedata

from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from core.middleware import institution_db_context
from core.models import Institution
from core.services import write_audit_log

from .models import User


def _derive_code(name, existing_codes):
    ascii_name = (
        unicodedata.normalize("NFKD", name or "")
        .encode("ascii", "ignore")
        .decode("ascii")
        .upper()
    )
    cleaned_words = [
        re.sub(r"[^A-Z0-9]", "", w) for w in ascii_name.split()
    ]
    words = [w for w in cleaned_words if w]
    base = "".join(w[0] for w in words[:3]) if words else ""
    if len(base) < 3:
        base = re.sub(r"[^A-Z0-9]", "", ascii_name)[:4]
    if len(base) < 2:
        base = "SCH"
    base = base[:12]

    if base not in existing_codes:
        return base
    for suffix in range(2, 1000):
        candidate = f"{base}{suffix}"
        if candidate not in existing_codes:
            return candidate
    raise RuntimeError(f"Could not derive a unique institution code from {name!r}.")


@transaction.atomic
def register_institution(
    *,
    school_name,
    school_type,
    owner_name,
    owner_email,
    owner_phone,
    password=None,
    password_hash=None,
):
    if not password and not password_hash:
        raise ValueError("Either password or password_hash is required.")

    existing_codes = set(Institution.objects.values_list("code", flat=True))

    institution = Institution.objects.create(
        name=school_name,
        code=_derive_code(school_name, existing_codes),
        type=school_type,
        status=Institution.Status.PENDING,
        email=owner_email,
        phone=owner_phone,
    )

    with institution_db_context(institution.pk):
        owner = User.objects.create_owner(
            email=owner_email,
            institution=institution,
            password=None if password_hash else password,
            full_name=owner_name,
            phone=owner_phone,
        )
        if password_hash:
            owner.password = password_hash
            owner.save(update_fields=["password"])

    return institution


# --------------------------------------------------------------------------- #
# Staff User Management (CR-003)
# --------------------------------------------------------------------------- #
@transaction.atomic
def invite_user(
    *, institution_id, full_name, email, role, actor, ip_address=None
):
    """Invite a new Administrator or Bursar staff member. CR-003.

    Creates an unactivated User (`is_active=False`). Returns (user, uidb64, token)
    so the view can render the setup link for manual sharing.
    """
    institution = Institution.objects.get(pk=institution_id)

    with institution_db_context(institution_id):
        user = User.objects.create_user(
            email=email,
            institution=institution,
            role=role,
            full_name=full_name,
            password=None,  # Unusable password until link accepted
            is_active=False,
        )

    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="user.invited",
        summary=f"Invited {full_name} ({email}) as {role}",
        target_type="User",
        target_id=str(user.pk),
        detail={"email": email, "role": role},
        ip_address=ip_address,
    )

    return user, uidb64, token


@transaction.atomic
def activate_invited_user(*, user, password, ip_address=None):
    """Activate an invited staff member's account with their chosen password."""
    with institution_db_context(user.institution_id):
        user.set_password(password)
        user.is_active = True
        user.save(update_fields=["password", "is_active"])

        write_audit_log(
            institution_id=user.institution_id,
            actor=user,
            action="user.activated",
            summary=f"Activated account for {user.full_name}",
            target_type="User",
            target_id=str(user.pk),
            ip_address=ip_address,
        )
    return user


@transaction.atomic
def update_user_role_and_status(
    *, user, role, is_active, actor, ip_address=None
):
    """Update a staff member's role or toggle active status (Owner only)."""
    if user.is_owner:
        raise ValidationError("The Owner's role or status cannot be changed.")

    old_role = user.role
    old_status = user.is_active
    if old_role == role and old_status == is_active:
        return user

    with institution_db_context(user.institution_id):
        user.role = role
        user.is_active = is_active
        user.save(update_fields=["role", "is_active"])

        action = "user.disabled" if (old_status and not is_active) else "user.updated"
        write_audit_log(
            institution_id=user.institution_id,
            actor=actor,
            action=action,
            summary=f"Updated {user.full_name}'s account (role: {role}, active: {is_active})",
            target_type="User",
            target_id=str(user.pk),
            detail={
                "old_role": old_role,
                "new_role": role,
                "old_status": old_status,
                "new_status": is_active,
            },
            ip_address=ip_address,
        )
    return user


@transaction.atomic
def create_direct_staff_user(
    *,
    institution_id,
    full_name,
    email,
    phone="",
    password,
    role=User.Role.STAFF,
    assigned_class=None,
    actor,
    ip_address=None,
):
    """Directly create and activate a staff user (e.g. Form Teacher).

    Optionally binds the user to an assigned Class as its form_teacher.
    """
    institution = Institution.objects.get(pk=institution_id)

    with institution_db_context(institution_id):
        user = User.objects.create_user(
            email=email,
            institution=institution,
            role=role,
            full_name=full_name,
            phone=phone,
            password=password,
            is_active=True,
        )

        if assigned_class:
            assigned_class.form_teacher = user
            assigned_class.save(update_fields=["form_teacher"])

        summary = f"Directly created {role} user {full_name} ({email})"
        if assigned_class:
            summary += f" and assigned as Form Teacher for {assigned_class.name}"

        write_audit_log(
            institution_id=institution_id,
            actor=actor,
            action="user.created",
            summary=summary,
            target_type="User",
            target_id=str(user.pk),
            detail={
                "email": email,
                "role": role,
                "assigned_class_id": assigned_class.pk if assigned_class else None,
            },
            ip_address=ip_address,
        )

    return user


@transaction.atomic
def delete_staff_user(*, user, actor, ip_address=None):
    """Permanently delete a non-Owner staff account while preserving school records.

    Every FK referencing accounts.User across the schema uses on_delete=SET_NULL,
    so receipts, payments, attendance, and audit logs survive with their actor
    cleared while the staff member's email address is freed.
    """
    from core.models import EmailVerificationCode

    if user.institution_id != actor.institution_id:
        raise ValidationError("You can only delete users within your own school.")
    if user.is_owner:
        raise ValidationError("The Owner account cannot be deleted here.")
    if user.pk == actor.pk:
        raise ValidationError("You cannot delete your own account.")

    inst_id = user.institution_id
    user_pk = user.pk
    full_name = user.full_name
    email = user.email
    role = user.role

    with institution_db_context(inst_id):
        if email:
            EmailVerificationCode.objects.filter(email__iexact=email).delete()
        user.delete()
        write_audit_log(
            institution_id=inst_id,
            actor=actor,
            action="user.deleted",
            summary=f"Deleted staff account {full_name} ({email})",
            target_type="User",
            target_id=str(user_pk),
            detail={"email": email, "role": role},
            ip_address=ip_address,
        )
    return {"full_name": full_name, "email": email, "role": role}
