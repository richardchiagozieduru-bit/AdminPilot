"""
Tests for Priority 4 — Family Payments:
  - Multi-child full & partial lump-sum splits
  - Option A advance credit when a split exceeds a child's balance
  - Validation guards (mismatch, empty, zero/negative, credit method, wrong parent)
  - Individual reversal blocked for family-linked payments; atomic family reversal works
  - Parent merge safely re-points FamilyPayments without ProtectedError
  - Role gating (Owner/Admin/Bursar allowed; Staff 403)
  - Cross-tenant isolation + PostgreSQL RLS policy check
"""

import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from academic.models import Class, ClassStatus, Session, Term
from accounts.models import User
from accounts.services import register_institution
from core.middleware import set_database_session_context
from core.models import AuditLog, Institution
from core.tenant import institution_context
from core.tests.school import ApprovedSchoolTestCase
from platform_admin.models import PlatformUser
from platform_admin.services import approve_institution
from students.models import Parent, Student, StudentEnrollment, StudentStatus
from students.parent_services import merge_parents

from .family_services import record_family_payment, reverse_family_payment
from .models import (
    CreditTransaction,
    FamilyPayment,
    Payment,
    PaymentItemAllocation,
    PaymentMethod,
    PaymentStatus,
    StudentFeeAssignment,
)
from .services import create_fee_structure, reverse_payment


class FamilyPaymentRLSTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inst_a = Institution.objects.create(
            name="Alpha Family", code="ALPHAFP", status=Institution.Status.APPROVED
        )
        cls.inst_b = Institution.objects.create(
            name="Beta Family", code="BETAFP", status=Institution.Status.APPROVED
        )
        for inst, tag in ((cls.inst_a, "A"), (cls.inst_b, "B")):
            with institution_context(inst.pk):
                set_database_session_context(inst.pk)
                parent = Parent.objects.create(institution=inst, full_name=f"Parent {tag}")
                FamilyPayment.objects.create(
                    institution=inst,
                    parent=parent,
                    receipt_number=f"FAM-{tag}-2026-000001",
                    total_amount=Decimal("50000.00"),
                    payment_date=datetime.date(2026, 10, 1),
                    method=PaymentMethod.TRANSFER,
                )
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)

    def test_rls_enabled_and_forced_on_family_payments(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL-only RLS check")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.relrowsecurity, c.relforcerowsecurity "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = 'family_payments';"
            )
            row = cursor.fetchone()
        self.assertEqual(row, (True, True))

    def test_cross_tenant_family_payment_read_blocked(self):
        set_database_session_context(self.inst_a.pk)
        self.assertEqual(
            list(FamilyPayment.unscoped.values_list("receipt_number", flat=True)),
            ["FAM-A-2026-000001"],
        )
        set_database_session_context(self.inst_b.pk)
        self.assertEqual(
            list(FamilyPayment.unscoped.values_list("receipt_number", flat=True)),
            ["FAM-B-2026-000001"],
        )


class FamilyPaymentTests(ApprovedSchoolTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.inst = cls.institution
        with institution_context(cls.inst.pk):
            set_database_session_context(cls.inst.pk)
            cls.owner = User.objects.get(email=cls.OWNER_EMAIL)
            cls.bursar = User.objects.create_user(
                institution=cls.inst,
                email="bursar@family.test",
                password="correct-horse-9",
                full_name="Bursar One",
                role=User.Role.BURSAR,
                is_active=True,
            )
            cls.staff = User.objects.create_user(
                institution=cls.inst,
                email="teacher@family.test",
                password="correct-horse-9",
                full_name="Teacher One",
                role=User.Role.STAFF,
                is_active=True,
            )
            cls.session = Session.objects.create(
                institution=cls.inst,
                name="2026/2027",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2027, 7, 31),
                is_current=True,
            )
            cls.term = Term.objects.create(
                institution=cls.inst,
                session=cls.session,
                name="First Term",
                start_date=datetime.date(2026, 9, 1),
                end_date=datetime.date(2026, 12, 15),
                is_current=True,
            )
            cls.jss1 = Class.objects.create(
                institution=cls.inst, name="JSS 1", order=1, status=ClassStatus.ACTIVE
            )
            cls.ss2 = Class.objects.create(
                institution=cls.inst, name="SS 2", order=5, status=ClassStatus.ACTIVE
            )
            cls.parent = Parent.objects.create(
                institution=cls.inst,
                full_name="Mrs. Okafor",
                phone="08031234567",
                normalized_phone="08031234567",
                email="okafor@example.com",
            )
            cls.other_parent = Parent.objects.create(
                institution=cls.inst,
                full_name="Mr. Musa",
                phone="08039998888",
                normalized_phone="08039998888",
            )
            cls.child1 = Student.objects.create(
                institution=cls.inst,
                parent=cls.parent,
                first_name="Ada",
                last_name="Okafor",
                gender="female",
                date_of_birth=datetime.date(2014, 5, 10),
                guardian_name="Mrs. Okafor",
                guardian_phone="08031234567",
                admission_number="FTA-001",
                status=StudentStatus.ACTIVE,
            )
            cls.child2 = Student.objects.create(
                institution=cls.inst,
                parent=cls.parent,
                first_name="Chidi",
                last_name="Okafor",
                gender="male",
                date_of_birth=datetime.date(2010, 8, 22),
                guardian_name="Mrs. Okafor",
                guardian_phone="08031234567",
                admission_number="FTA-002",
                status=StudentStatus.ACTIVE,
            )
            cls.other_child = Student.objects.create(
                institution=cls.inst,
                parent=cls.other_parent,
                first_name="Ali",
                last_name="Musa",
                gender="male",
                date_of_birth=datetime.date(2013, 3, 14),
                guardian_name="Mr. Musa",
                guardian_phone="08039998888",
                admission_number="FTA-003",
                status=StudentStatus.ACTIVE,
            )
            StudentEnrollment.objects.create(
                institution=cls.inst,
                student=cls.child1,
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                enrolled_by=cls.owner,
            )
            StudentEnrollment.objects.create(
                institution=cls.inst,
                student=cls.child2,
                klass=cls.ss2,
                session=cls.session,
                term=cls.term,
                enrolled_by=cls.owner,
            )
            StudentEnrollment.objects.create(
                institution=cls.inst,
                student=cls.other_child,
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                enrolled_by=cls.owner,
            )
            cls.fs_jss1 = create_fee_structure(
                institution_id=cls.inst.pk,
                name="JSS 1 Term 1 Fees",
                klass=cls.jss1,
                session=cls.session,
                term=cls.term,
                items=[
                    {"name": "Tuition", "amount": Decimal("80000.00"), "is_mandatory": True},
                    {"name": "PTA", "amount": Decimal("20000.00"), "is_mandatory": True},
                ],
                actor=cls.owner,
            )
            cls.fs_ss2 = create_fee_structure(
                institution_id=cls.inst.pk,
                name="SS 2 Term 1 Fees",
                klass=cls.ss2,
                session=cls.session,
                term=cls.term,
                items=[
                    {"name": "Tuition", "amount": Decimal("120000.00"), "is_mandatory": True},
                    {"name": "Exam Fee", "amount": Decimal("30000.00"), "is_mandatory": True},
                ],
                actor=cls.owner,
            )
            cls.a1 = StudentFeeAssignment.objects.get(student=cls.child1, fee_structure=cls.fs_jss1)
            cls.a2 = StudentFeeAssignment.objects.get(student=cls.child2, fee_structure=cls.fs_ss2)
            cls.a_other = StudentFeeAssignment.objects.get(
                student=cls.other_child, fee_structure=cls.fs_jss1
            )

        # Second tenant for isolation checks
        cls.inst_b = register_institution(
            school_name="Other Family School",
            school_type=Institution.Type.SECONDARY,
            owner_name="Owner B",
            owner_email="owner@otherfamily.test",
            owner_phone="08022222222",
            password="correct-horse-9",
        )
        approve_institution(cls.inst_b, cls.reviewer)
        set_database_session_context(None)

    def tearDown(self):
        set_database_session_context(None)
        super().tearDown()

    def _login(self, email):
        self.client.logout()
        self.sign_in_with(email)

    def test_full_multi_child_split_creates_family_and_child_records(self):
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            fp = record_family_payment(
                institution_id=self.inst.pk,
                parent=self.parent,
                total_amount=Decimal("250000.00"),
                payment_date=datetime.date(2026, 10, 1),
                method=PaymentMethod.TRANSFER,
                reference="NIP/20261001/1234",
                splits=[
                    {"assignment": self.a1, "amount": Decimal("100000.00")},
                    {"assignment": self.a2, "amount": Decimal("150000.00")},
                ],
                actor=self.bursar,
            )
            self.assertTrue(fp.receipt_number.startswith(f"FAM-{self.inst.code}-"))
            self.assertEqual(fp.child_payments.count(), 2)
            self.assertEqual(self.a1.outstanding_balance, Decimal("0.00"))
            self.assertEqual(self.a2.outstanding_balance, Decimal("0.00"))
            self.fs_jss1.refresh_from_db()
            self.fs_ss2.refresh_from_db()
            self.assertTrue(self.fs_jss1.locked)
            self.assertTrue(self.fs_ss2.locked)
            self.assertTrue(
                AuditLog.unscoped.filter(
                    institution=self.inst,
                    action="family_payment.recorded",
                    target_id=str(fp.pk),
                ).exists()
            )

    def test_option_a_overpayment_creates_advance_credit_and_reverses_cleanly(self):
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            fp = record_family_payment(
                institution_id=self.inst.pk,
                parent=self.parent,
                total_amount=Decimal("290000.00"),
                payment_date=datetime.date(2026, 10, 2),
                method=PaymentMethod.TRANSFER,
                splits=[
                    # a1 owes 100k -> 40k extra becomes Advance Credit on child1
                    {"assignment": self.a1, "amount": Decimal("140000.00")},
                    # a2 owes 150k -> paid in full
                    {"assignment": self.a2, "amount": Decimal("150000.00")},
                ],
                actor=self.owner,
            )
            self.child1.refresh_from_db()
            self.child2.refresh_from_db()
            self.assertEqual(self.a1.outstanding_balance, Decimal("0.00"))
            self.assertEqual(self.a2.outstanding_balance, Decimal("0.00"))
            self.assertEqual(self.child1.credit_balance, Decimal("40000.00"))
            self.assertEqual(self.child2.credit_balance, Decimal("0.00"))

            p1 = Payment.objects.get(family_payment=fp, assignment=self.a1)
            self.assertTrue(
                PaymentItemAllocation.objects.filter(
                    payment=p1,
                    fee_item__isnull=True,
                    student_fee_item__isnull=True,
                    amount=Decimal("40000.00"),
                ).exists()
            )
            self.assertTrue(
                CreditTransaction.objects.filter(
                    source_payment=p1, amount=Decimal("40000.00")
                ).exists()
            )

            # Single child reversal must be blocked
            with self.assertRaises(ValidationError):
                reverse_payment(payment=p1, reason="Trying piecemeal", actor=self.owner)

            # Atomic family reversal reverses both children and removes the 40k credit
            reverse_family_payment(
                family_payment=fp,
                reason="Transfer bounced",
                actor=self.owner,
            )
            fp.refresh_from_db()
            self.child1.refresh_from_db()
            self.assertEqual(fp.status, PaymentStatus.REVERSED)
            self.assertEqual(fp.child_payments.filter(status=PaymentStatus.ACTIVE).count(), 0)
            self.assertEqual(self.child1.credit_balance, Decimal("0.00"))
            self.assertEqual(self.a1.outstanding_balance, Decimal("100000.00"))
            self.assertEqual(self.a2.outstanding_balance, Decimal("150000.00"))
            self.assertTrue(
                AuditLog.unscoped.filter(
                    institution=self.inst,
                    action="family_payment.reversed",
                    target_id=str(fp.pk),
                ).exists()
            )

    def test_partial_split_and_validation_guards(self):
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            # Mismatched total vs splits
            with self.assertRaises(ValidationError):
                record_family_payment(
                    institution_id=self.inst.pk,
                    parent=self.parent,
                    total_amount=Decimal("100000.00"),
                    payment_date=datetime.date(2026, 10, 3),
                    method=PaymentMethod.CASH,
                    splits=[{"assignment": self.a1, "amount": Decimal("50000.00")}],
                    actor=self.owner,
                )

            # Empty splits
            with self.assertRaises(ValidationError):
                record_family_payment(
                    institution_id=self.inst.pk,
                    parent=self.parent,
                    total_amount=Decimal("50000.00"),
                    payment_date=datetime.date(2026, 10, 3),
                    method=PaymentMethod.CASH,
                    splits=[],
                    actor=self.owner,
                )

            # Credit method rejected
            with self.assertRaises(ValidationError):
                record_family_payment(
                    institution_id=self.inst.pk,
                    parent=self.parent,
                    total_amount=Decimal("50000.00"),
                    payment_date=datetime.date(2026, 10, 3),
                    method=PaymentMethod.CREDIT,
                    splits=[{"assignment": self.a1, "amount": Decimal("50000.00")}],
                    actor=self.owner,
                )

            # Assignment belonging to a different parent rejected
            with self.assertRaises(ValidationError):
                record_family_payment(
                    institution_id=self.inst.pk,
                    parent=self.parent,
                    total_amount=Decimal("50000.00"),
                    payment_date=datetime.date(2026, 10, 3),
                    method=PaymentMethod.TRANSFER,
                    splits=[{"assignment": self.a_other, "amount": Decimal("50000.00")}],
                    actor=self.owner,
                )

            # Valid partial split
            fp = record_family_payment(
                institution_id=self.inst.pk,
                parent=self.parent,
                total_amount=Decimal("120000.00"),
                payment_date=datetime.date(2026, 10, 3),
                method=PaymentMethod.POS,
                splits=[
                    {"assignment": self.a1, "amount": Decimal("50000.00")},
                    {"assignment": self.a2, "amount": Decimal("70000.00")},
                ],
                actor=self.bursar,
            )
            self.assertEqual(fp.total_amount, Decimal("120000.00"))
            self.assertEqual(self.a1.outstanding_balance, Decimal("50000.00"))
            self.assertEqual(self.a2.outstanding_balance, Decimal("80000.00"))

    def test_merge_parents_repoints_family_payments(self):
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            dup_parent = Parent.objects.create(
                institution=self.inst,
                full_name="Mrs Okafor Dup",
                phone="08031110000",
                normalized_phone="08031110000",
            )
            child_dup = Student.objects.create(
                institution=self.inst,
                parent=dup_parent,
                first_name="Tobi",
                last_name="Okafor",
                gender="male",
                date_of_birth=datetime.date(2015, 1, 20),
                guardian_name="Mrs Okafor Dup",
                guardian_phone="08031110000",
                admission_number="FTA-DUP",
                status=StudentStatus.ACTIVE,
            )
            StudentEnrollment.objects.create(
                institution=self.inst,
                student=child_dup,
                klass=self.jss1,
                session=self.session,
                term=self.term,
                enrolled_by=self.owner,
            )
            a_dup = StudentFeeAssignment.objects.create(
                institution=self.inst,
                student=child_dup,
                fee_structure=self.fs_jss1,
                amount_due=Decimal("100000.00"),
            )
            fp = record_family_payment(
                institution_id=self.inst.pk,
                parent=dup_parent,
                total_amount=Decimal("50000.00"),
                payment_date=datetime.date(2026, 10, 4),
                method=PaymentMethod.CASH,
                splits=[{"assignment": a_dup, "amount": Decimal("50000.00")}],
                actor=self.owner,
            )

            merge_parents(
                institution_id=self.inst.pk,
                source_parent=dup_parent,
                target_parent=self.parent,
                actor=self.owner,
            )
            fp.refresh_from_db()
            self.assertEqual(fp.parent_id, self.parent.pk)
            self.assertFalse(Parent.objects.filter(pk=dup_parent.pk).exists())

    def test_views_permissions_and_tenant_isolation(self):
        # Bursar sees Record Family Payment button on Parent detail and can submit via POST
        self._login("bursar@family.test")
        parent_resp = self.client.get(reverse("parents:detail", args=[self.parent.pk]))
        self.assertEqual(parent_resp.status_code, 200)
        self.assertContains(parent_resp, "Record Family Payment")

        post_resp = self.client.post(
            reverse("billing:parent_family_payment_create", args=[self.parent.pk]),
            {
                "parent_id": str(self.parent.pk),
                "total_amount": "150000.00",
                "payment_date": "2026-10-05",
                "method": "transfer",
                "reference": "TXN-BURSAR-01",
                f"split_{self.a1.pk}": "60000.00",
                f"split_{self.a2.pk}": "90000.00",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        with institution_context(self.inst.pk):
            set_database_session_context(self.inst.pk)
            fp = FamilyPayment.objects.get(reference="TXN-BURSAR-01")
        set_database_session_context(None)

        self.assertRedirects(
            post_resp, reverse("billing:family_payment_receipt", args=[fp.pk])
        )
        self.assertEqual(
            self.client.get(reverse("billing:family_payment_list")).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("billing:family_payment_detail", args=[fp.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("billing:family_payment_receipt", args=[fp.pk])).status_code,
            200,
        )

        # Staff (Teacher) gets 403 everywhere
        self._login("teacher@family.test")
        for url in (
            reverse("billing:family_payment_list"),
            reverse("billing:family_payment_create"),
            reverse("billing:parent_family_payment_create", args=[self.parent.pk]),
            reverse("billing:family_payment_detail", args=[fp.pk]),
            reverse("billing:family_payment_receipt", args=[fp.pk]),
            reverse("billing:family_payment_reverse", args=[fp.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 403, f"Expected 403 for {url}")

        # Tenant B cannot view Tenant A's family payment
        self._login("owner@otherfamily.test")
        self.assertEqual(
            self.client.get(reverse("billing:family_payment_detail", args=[fp.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(reverse("billing:family_payment_receipt", args=[fp.pk])).status_code,
            404,
        )
