"""
Row-Level Security for staff directory and staff attendance tables.

Enables and forces PostgreSQL Row-Level Security on `staff_profiles`,
`staff_subjects`, and `staff_attendance_records`, with SQL Server fallback
matching timetable/migrations/0002_timetable_rls.py.
"""

from django.db import connection, migrations

STAFF_TABLES = [
    "staff_profiles",
    "staff_subjects",
    "staff_attendance_records",
]


def build_add_predicates():
    statements = []
    for table in STAFF_TABLES:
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
    statements = []
    for table in STAFF_TABLES:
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
            for table in STAFF_TABLES:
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
            for table in STAFF_TABLES:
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
        ("staff", "0001_initial"),
        ("core", "0002_tenant_rls"),
    ]

    operations = [
        migrations.RunPython(apply_rls, revert_rls),
    ]
