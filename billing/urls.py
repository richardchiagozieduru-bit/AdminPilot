"""
Billing URLs.

Mounted at the root (AdminPilot/urls.py), so the paths here match
docs/03_Views_and_Endpoints.md verbatim: /fee-structures/, /payments/,
/receipts/, and the student-scoped credit view.
"""

from django.urls import path

from . import family_views, views

app_name = "billing"

urlpatterns = [
    # Master Fee Packages (Blueprints & Multi-Class Assignment)
    path(
        "fee-structures/packages/",
        views.MasterPackageListView.as_view(),
        name="package_list",
    ),
    path(
        "fee-structures/packages/add/",
        views.MasterPackageCreateView.as_view(),
        name="package_create",
    ),
    path(
        "fee-structures/packages/<int:pk>/edit/",
        views.MasterPackageUpdateView.as_view(),
        name="package_edit",
    ),
    path(
        "fee-structures/packages/<int:pk>/delete/",
        views.MasterPackageDeleteView.as_view(),
        name="package_delete",
    ),
    path(
        "fee-structures/packages/apply/",
        views.ApplyPackageToClassesView.as_view(),
        name="package_apply",
    ),
    path(
        "fee-structures/packages/<int:pk>/apply/",
        views.ApplyPackageToClassesView.as_view(),
        name="package_apply_single",
    ),
    path(
        "fee-structures/<int:pk>/save-as-package/",
        views.FeeStructureSaveAsPackageView.as_view(),
        name="fee_structure_save_as_package",
    ),
    # Fee Structures
    path(
        "fee-structures/",
        views.FeeStructureListView.as_view(),
        name="fee_structure_list",
    ),
    path(
        "fee-structures/add/",
        views.FeeStructureCreateView.as_view(),
        name="fee_structure_create",
    ),
    path(
        "fee-structures/<int:pk>/",
        views.FeeStructureDetailView.as_view(),
        name="fee_structure_detail",
    ),
    path(
        "fee-structures/<int:pk>/edit/",
        views.FeeStructureUpdateView.as_view(),
        name="fee_structure_edit",
    ),
    path(
        "fee-structures/<int:pk>/delete/",
        views.FeeStructureDeleteView.as_view(),
        name="fee_structure_delete",
    ),
    path(
        "fee-structures/<int:pk>/toggle-lock/",
        views.FeeStructureToggleLockView.as_view(),
        name="fee_structure_toggle_lock",
    ),
    path(
        "fee-structures/<int:pk>/assignments/",
        views.FeeAssignmentListView.as_view(),
        name="fee_assignment_list",
    ),
    path(
        "fee-structures/<int:pk>/sync-assignments/",
        views.FeeStructureSyncAssignmentsView.as_view(),
        name="fee_structure_sync_assignments",
    ),
    # Fee Assignments & Individual Student Packages
    path(
        "fee-assignments/<int:pk>/adjust/",
        views.FeeAssignmentAdjustView.as_view(),
        name="fee_assignment_adjust",
    ),
    path(
        "fee-assignments/<int:pk>/customize/",
        views.StudentFeePackageCustomizeView.as_view(),
        name="fee_assignment_customize",
    ),
    path(
        "students/<int:student_id>/fee-package/create/",
        views.StudentFeePackageCustomizeView.as_view(),
        name="student_fee_package_create",
    ),
    path(
        "fee-assignments/<int:pk>/apply-credit/",
        views.StudentCreditApplyView.as_view(is_assignment_route=True),
        name="fee_assignment_apply_credit",
    ),
    # Payments
    path(
        "payments/",
        views.PaymentListView.as_view(),
        name="payment_list",
    ),
    path(
        "payments/export/",
        views.PaymentExportCSVView.as_view(),
        name="payment_export_csv",
    ),
    path(
        "payments/add/",
        views.PaymentCreateView.as_view(),
        name="payment_create",
    ),
    path(
        "payments/<int:pk>/",
        views.PaymentDetailView.as_view(),
        name="payment_detail",
    ),
    path(
        "payments/<int:pk>/reverse/",
        views.PaymentReverseView.as_view(),
        name="payment_reverse",
    ),
    # Student Credit
    path(
        "students/<int:pk>/credit/",
        views.StudentCreditView.as_view(),
        name="student_credit",
    ),
    path(
        "students/<int:pk>/credit/apply/",
        views.StudentCreditApplyView.as_view(),
        name="student_credit_apply",
    ),
    # Family Payments (Lump-sum sibling splits)
    path(
        "family-payments/",
        family_views.FamilyPaymentListView.as_view(),
        name="family_payment_list",
    ),
    path(
        "family-payments/add/",
        family_views.FamilyPaymentCreateView.as_view(),
        name="family_payment_create",
    ),
    path(
        "parents/<int:parent_id>/family-payment/",
        family_views.FamilyPaymentCreateView.as_view(),
        name="parent_family_payment_create",
    ),
    path(
        "family-payments/<int:pk>/",
        family_views.FamilyPaymentDetailView.as_view(),
        name="family_payment_detail",
    ),
    path(
        "family-payments/<int:pk>/receipt/",
        family_views.FamilyPaymentReceiptView.as_view(),
        name="family_payment_receipt",
    ),
    path(
        "family-payments/<int:pk>/reverse/",
        family_views.FamilyPaymentReverseView.as_view(),
        name="family_payment_reverse",
    ),
    # Receipts
    path(
        "receipts/<int:pk>/",
        views.ReceiptDetailView.as_view(),
        name="receipt_detail",
    ),
]

