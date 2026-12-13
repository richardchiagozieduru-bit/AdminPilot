"""
Row-Level Security for attendance tables.

Adds the existing fn_TenantAccessPredicate filter and block predicates to the
two new attendance tables. Because SQL Server only allows one Security Policy
per schema, we must ALTER the existing TenantIsolationPolicy rather than
creating a new one.

The reverse drops the predicates from these tables but leaves the policy and
predicate functions intact (they still protect all other tenant tables).
"""

from django.db import connection, migrations

ATTENDANCE_TABLES = [
    "class_attendance_registers",
    "attendance_records",
]


def build_add_predicates():
    """ALTER the existing policy to add predicates for attendance tables."""
    statements = []
    for table in ATTENDANCE_TABLES:
        statements.append(
            f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
            f"ADD FILTER PREDICATE dbo.fn_TenantAccessPredicate(institution_id) "
            f"ON dbo.{table};"
        )
        statements.append(
            f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
            f"ADD BLOCK PREDICATE dbo.fn_TenantAccessPredicate(institution_id) "
            f"ON dbo.{table} AFTER INSERT;"
        )
        statements.append(
            f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
            f"ADD BLOCK PREDICATE dbo.fn_TenantAccessPredicate(institution_id) "
            f"ON dbo.{table} AFTER UPDATE;"
        )
    return statements


def build_drop_predicates():
    """Remove the attendance predicates from the policy."""
    statements = []
    for table in ATTENDANCE_TABLES:
        statements.append(
            f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
            f"DROP FILTER PREDICATE ON dbo.{table};"
        )
        statements.append(
            f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
            f"DROP BLOCK PREDICATE ON dbo.{table} AFTER INSERT;"
        )
        statements.append(
            f"ALTER SECURITY POLICY dbo.TenantIsolationPolicy "
            f"DROP BLOCK PREDICATE ON dbo.{table} AFTER UPDATE;"
        )
    return statements


def apply_rls(apps, schema_editor):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for table in ATTENDANCE_TABLES:
                cursor.execute(
                    f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;\n'
                    f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;\n'
                    f'DROP POLICY IF EXISTS tenant_isolation_{table} ON "{table}";\n'
                    f'CREATE POLICY tenant_isolation_{table} ON "{table}"\n'
                    f"    FOR ALL\n"
                    f"    USING (institution_id = NULLIF(current_setting('app.institution_id', true), '')::bigint)\n"
                    f"    WITH CHECK (institution_id = NULLIF(current_setting('app.institution_id', true), '')::bigint);"
                )
    elif connection.vendor == "microsoft":
        with connection.cursor() as cursor:
            for stmt in build_add_predicates():
                cursor.execute(stmt)


def revert_rls(apps, schema_editor):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for table in ATTENDANCE_TABLES:
                cursor.execute(
                    f'DROP POLICY IF EXISTS tenant_isolation_{table} ON "{table}";\n'
                    f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;\n'
                    f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;'
                )
    elif connection.vendor == "microsoft":
        with connection.cursor() as cursor:
            for stmt in build_drop_predicates():
                cursor.execute(stmt)


class Migration(migrations.Migration):

    dependencies = [
        ("attendance", "0001_initial"),
        # The RLS policy must already exist before we can ALTER it.
        ("core", "0002_tenant_rls"),
    ]

    operations = [
        migrations.RunPython(apply_rls, revert_rls),
    ]
