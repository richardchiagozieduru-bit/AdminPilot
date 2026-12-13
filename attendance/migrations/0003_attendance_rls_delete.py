"""
Add BEFORE DELETE Row-Level Security block predicates for attendance tables,
guarded for non-Microsoft database backends.
"""

from django.db import connection, migrations

ATTENDANCE_TABLES = (
    "class_attendance_registers",
    "attendance_records",
)


def apply_rls_delete(apps, schema_editor):
    if connection.vendor != "microsoft":
        return

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM sys.security_policies WHERE name = 'TenantIsolationPolicy'"
        )
        if not cursor.fetchone():
            return

        for table in ATTENDANCE_TABLES:
            cursor.execute(
                f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
                f"ADD BLOCK PREDICATE dbo.fn_TenantAccessPredicate(institution_id) "
                f"ON dbo.{table} BEFORE DELETE;"
            )


def revert_rls_delete(apps, schema_editor):
    if connection.vendor != "microsoft":
        return

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM sys.security_policies WHERE name = 'TenantIsolationPolicy'"
        )
        if not cursor.fetchone():
            return

        for table in ATTENDANCE_TABLES:
            cursor.execute(
                f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
                f"DROP BLOCK PREDICATE ON dbo.{table} BEFORE DELETE;"
            )


class Migration(migrations.Migration):

    dependencies = [
        ("attendance", "0002_attendance_rls"),
        ("core", "0002_tenant_rls"),
    ]

    operations = [
        migrations.RunPython(apply_rls_delete, revert_rls_delete),
    ]

