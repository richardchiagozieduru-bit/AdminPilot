"""
Row-Level Security for master_fee_packages, master_fee_package_items,
and student_fee_items tables.
Binds to TenantIsolationPolicy with fn_TenantAccessPredicate.
"""

from django.db import connection, migrations

TABLES = (
    "master_fee_packages",
    "master_fee_package_items",
    "student_fee_items",
)


def apply_rls(apps, schema_editor):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for table in TABLES:
                cursor.execute(
                    f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;\n'
                    f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;\n'
                    f'DROP POLICY IF EXISTS tenant_isolation_{table} ON "{table}";\n'
                    f'CREATE POLICY tenant_isolation_{table} ON "{table}"\n'
                    f"    FOR ALL\n"
                    f"    USING (institution_id = NULLIF(current_setting('app.institution_id', true), '')::bigint)\n"
                    f"    WITH CHECK (institution_id = NULLIF(current_setting('app.institution_id', true), '')::bigint);"
                )
        return
    if connection.vendor != "microsoft":
        return

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM sys.security_policies WHERE name = 'TenantIsolationPolicy'"
        )
        if not cursor.fetchone():
            return

        clauses = []
        for table in TABLES:
            clauses.extend(
                [
                    f"ADD FILTER PREDICATE dbo.fn_TenantAccessPredicate(institution_id) ON dbo.{table}",
                    f"ADD BLOCK PREDICATE dbo.fn_TenantAccessPredicate(institution_id) ON dbo.{table} AFTER INSERT",
                    f"ADD BLOCK PREDICATE dbo.fn_TenantAccessPredicate(institution_id) ON dbo.{table} AFTER UPDATE",
                    f"ADD BLOCK PREDICATE dbo.fn_TenantAccessPredicate(institution_id) ON dbo.{table} BEFORE DELETE",
                ]
            )
        cursor.execute(
            "ALTER SECURITY POLICY dbo.TenantIsolationPolicy\n"
            + ",\n".join(clauses)
            + ";"
        )


def revert_rls(apps, schema_editor):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for table in TABLES:
                cursor.execute(
                    f'DROP POLICY IF EXISTS tenant_isolation_{table} ON "{table}";\n'
                    f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;\n'
                    f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;'
                )
        return
    if connection.vendor != "microsoft":
        return

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM sys.security_policies WHERE name = 'TenantIsolationPolicy'"
        )
        if not cursor.fetchone():
            return

        clauses = []
        for table in TABLES:
            clauses.extend(
                [
                    f"DROP FILTER PREDICATE ON dbo.{table}",
                    f"DROP BLOCK PREDICATE ON dbo.{table} AFTER INSERT",
                    f"DROP BLOCK PREDICATE ON dbo.{table} AFTER UPDATE",
                    f"DROP BLOCK PREDICATE ON dbo.{table} BEFORE DELETE",
                ]
            )
        cursor.execute(
            "ALTER SECURITY POLICY dbo.TenantIsolationPolicy\n"
            + ",\n".join(clauses)
            + ";"
        )


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0008_reconcile_reversed_credit_payments"),
        ("core", "0002_tenant_rls"),
    ]

    operations = [
        migrations.RunPython(apply_rls, revert_rls),
    ]

