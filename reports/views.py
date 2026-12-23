"""
Reports and Data Export views.

Module permissions:
  - Reports: Owner, Administrator, Bursar (full access per docs/04_Permission_Matrix.md)
  - Data Export: Owner only (writes audit log action='data.exported' per docs/03_Views_and_Endpoints.md)
"""

import logging

from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404
from django.views.generic import TemplateView, View

from academic.models import Class, ClassStatus, Session, Term
from billing.models import PaymentMethod
from core.mixins import RoleRequiredMixin, TenantScopedQuerysetMixin
from core.services import write_audit_log
from reports.export import (
    generate_class_summary_csv,
    generate_fee_intelligence_csv,
    generate_income_csv,
    generate_outstanding_fees_csv,
    generate_payment_export_csv,
    generate_student_payment_history_csv,
    generate_student_roster_csv,
)
from reports.services import (
    get_class_summary_data,
    get_fee_intelligence_data,
    get_income_report_data,
    get_outstanding_fees_data,
    get_student_payment_history_data,
)
from students.models import Student

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Reports Hub
# --------------------------------------------------------------------------- #
class ReportsHubView(RoleRequiredMixin, TemplateView):
    """`/reports/` — central hub linking to all reports and data export."""

    template_name = "reports/reports_hub.html"
    module = "reports"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_export"] = self.request.user.is_owner
        return context


# --------------------------------------------------------------------------- #
# Income Report
# --------------------------------------------------------------------------- #
class IncomeReportView(RoleRequiredMixin, TemplateView):
    """`/reports/income/` — date/period filterable income report."""

    template_name = "reports/income_report.html"
    module = "reports"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        period = self.request.GET.get("period", "term")
        date_from = self.request.GET.get("date_from", "")
        date_to = self.request.GET.get("date_to", "")
        term_id = self.request.GET.get("term_id", "")

        data = get_income_report_data(
            institution_id=self.request.institution_id,
            period=period,
            date_from=date_from if date_from else None,
            date_to=date_to if date_to else None,
            term_id=term_id if term_id else None,
        )

        paginator = Paginator(data["payments"], 25)
        page_number = self.request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        context["report"] = data
        context["page_obj"] = page_obj
        context["is_paginated"] = page_obj.has_other_pages()
        context["terms"] = Term.unscoped.filter(
            institution_id=self.request.institution_id
        ).order_by("session__start_date", "start_date")
        context["selected_period"] = period
        context["selected_date_from"] = date_from
        context["selected_date_to"] = date_to
        context["selected_term_id"] = term_id
        return context


class IncomeReportExportView(RoleRequiredMixin, View):
    """`/reports/income/export/?format=csv` — Income CSV export."""

    module = "reports"

    def get(self, request, *args, **kwargs):
        period = request.GET.get("period", "term")
        date_from = request.GET.get("date_from", "")
        date_to = request.GET.get("date_to", "")
        term_id = request.GET.get("term_id", "")

        data = get_income_report_data(
            institution_id=request.institution_id,
            period=period,
            date_from=date_from if date_from else None,
            date_to=date_to if date_to else None,
            term_id=term_id if term_id else None,
        )
        return generate_income_csv(data)


# --------------------------------------------------------------------------- #
# Outstanding Fees Report
# --------------------------------------------------------------------------- #
class OutstandingFeesReportView(RoleRequiredMixin, TemplateView):
    """`/reports/outstanding-fees/` — filterable outstanding fees report."""

    template_name = "reports/outstanding_fees_report.html"
    module = "reports"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        class_id = self.request.GET.get("class_id", "")
        term_id = self.request.GET.get("term_id", "")

        data = get_outstanding_fees_data(
            institution_id=self.request.institution_id,
            class_id=class_id if class_id else None,
            term_id=term_id if term_id else None,
        )

        paginator = Paginator(data["assignments"], 25)
        page_number = self.request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        context["report"] = data
        context["page_obj"] = page_obj
        context["is_paginated"] = page_obj.has_other_pages()
        context["selected_class_id"] = class_id
        context["selected_term_id"] = term_id
        context["classes"] = Class.unscoped.filter(
            institution_id=self.request.institution_id,
            status=ClassStatus.ACTIVE,
        ).order_by("order", "name")
        context["terms"] = Term.unscoped.filter(
            institution_id=self.request.institution_id
        ).order_by("session__start_date", "start_date")
        return context


class OutstandingFeesExportView(RoleRequiredMixin, View):
    """`/reports/outstanding-fees/export/?format=csv` — Outstanding fees CSV export."""

    module = "reports"

    def get(self, request, *args, **kwargs):
        class_id = request.GET.get("class_id", "")
        term_id = request.GET.get("term_id", "")

        data = get_outstanding_fees_data(
            institution_id=request.institution_id,
            class_id=class_id if class_id else None,
            term_id=term_id if term_id else None,
        )
        return generate_outstanding_fees_csv(data)


# --------------------------------------------------------------------------- #
# Student Payment History Report
# --------------------------------------------------------------------------- #
class StudentPaymentHistoryReportView(RoleRequiredMixin, TemplateView):
    """`/reports/student/<id>/payment-history/` — single student billing statement."""

    template_name = "reports/student_payment_history_report.html"
    module = "reports"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student_id = self.kwargs["pk"]
        data = get_student_payment_history_data(
            institution_id=self.request.institution_id,
            student_id=student_id,
        )
        context["report"] = data
        return context


class StudentPaymentHistoryExportView(RoleRequiredMixin, View):
    """`/reports/student/<id>/payment-history/export/?format=csv`."""

    module = "reports"

    def get(self, request, *args, **kwargs):
        student_id = kwargs["pk"]
        data = get_student_payment_history_data(
            institution_id=request.institution_id,
            student_id=student_id,
        )
        return generate_student_payment_history_csv(data)


# --------------------------------------------------------------------------- #
# Class Summary Report
# --------------------------------------------------------------------------- #
class ClassSummaryReportView(RoleRequiredMixin, TemplateView):
    """`/reports/class-summary/` — billing summary table per class."""

    template_name = "reports/class_summary_report.html"
    module = "reports"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        class_id = self.request.GET.get("class_id", "")
        term_id = self.request.GET.get("term_id", "")

        data = get_class_summary_data(
            institution_id=self.request.institution_id,
            class_id=class_id if class_id else None,
            term_id=term_id if term_id else None,
        )

        context["report"] = data
        context["classes"] = Class.unscoped.filter(
            institution_id=self.request.institution_id,
            status=ClassStatus.ACTIVE,
        ).order_by("order", "name")
        context["terms"] = Term.unscoped.filter(
            institution_id=self.request.institution_id
        ).order_by("session__start_date", "start_date")
        context["selected_class_id"] = class_id
        context["selected_term_id"] = term_id
        return context


class ClassSummaryExportView(RoleRequiredMixin, View):
    """`/reports/class-summary/export/?format=csv`."""

    module = "reports"

    def get(self, request, *args, **kwargs):
        class_id = request.GET.get("class_id", "")
        term_id = request.GET.get("term_id", "")

        data = get_class_summary_data(
            institution_id=request.institution_id,
            class_id=class_id if class_id else None,
            term_id=term_id if term_id else None,
        )
        return generate_class_summary_csv(data)


# --------------------------------------------------------------------------- #
# Data Export (Owner Only)
# --------------------------------------------------------------------------- #
class StudentExportView(RoleRequiredMixin, View):
    """`/export/students/` — Full student roster export (Owner only)."""

    module = "data_export"
    module_action = "manage"

    def get(self, request, *args, **kwargs):
        write_audit_log(
            institution_id=request.institution_id,
            actor=request.user,
            action="data.exported",
            summary="Exported full student roster CSV",
            target_type="DataExport",
            target_id=str(request.institution_id),
            detail={"type": "students"},
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        return generate_student_roster_csv(request.institution_id)


class PaymentExportView(RoleRequiredMixin, View):
    """`/export/payments/?date_from=&date_to=` — Full payment history export (Owner only)."""

    module = "data_export"
    module_action = "manage"

    def get(self, request, *args, **kwargs):
        date_from = request.GET.get("date_from", "")
        date_to = request.GET.get("date_to", "")

        write_audit_log(
            institution_id=request.institution_id,
            actor=request.user,
            action="data.exported",
            summary="Exported payment history CSV",
            target_type="DataExport",
            target_id=str(request.institution_id),
            detail={"type": "payments", "date_from": date_from, "date_to": date_to},
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        return generate_payment_export_csv(
            request.institution_id,
            date_from=date_from if date_from else None,
            date_to=date_to if date_to else None,
        )


class FullArchiveExportView(RoleRequiredMixin, View):
    """`/export/archive/` — Full school .zip backup export (Owner only)."""

    module = "data_export"
    module_action = "manage"

    def get(self, request, *args, **kwargs):
        from reports.archive import generate_full_school_archive_zip

        write_audit_log(
            institution_id=request.institution_id,
            actor=request.user,
            action="data.exported",
            summary="Exported full school archive (.zip)",
            target_type="DataExport",
            target_id=str(request.institution_id),
            detail={"type": "full_archive_zip"},
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        return generate_full_school_archive_zip(request.institution_id)


# --------------------------------------------------------------------------- #
# Fee Intelligence & Payment Analytics
# --------------------------------------------------------------------------- #
def _extract_fee_intelligence_filters(request, institution_id, all_terms=None):
    """Parse and normalize Fee Intelligence query params consistently across HTML & CSV."""
    if all_terms is None:
        all_terms = Term.objects.filter(institution_id=institution_id).order_by(
            "-session__start_date", "-start_date"
        )

    fee_item_name = request.GET.get("fee_item_name", "").strip() or None
    raw_class_id = request.GET.get("class_id", "").strip()
    class_id = raw_class_id if raw_class_id.isdigit() else None
    raw_session_id = request.GET.get("session_id", "").strip()
    session_id = raw_session_id if raw_session_id.isdigit() else None
    raw_term_id = request.GET.get("term_id", "").strip()
    status_filter = request.GET.get("status", "all").strip() or "all"
    method = request.GET.get("method", "").strip() or None
    date_from = request.GET.get("date_from", "").strip() or None
    date_to = request.GET.get("date_to", "").strip() or None
    student_query = request.GET.get("q", "").strip() or None

    if raw_term_id == "all":
        term_id = None
        selected_term_id = "all"
    elif raw_term_id and raw_term_id.isdigit():
        term_id = raw_term_id
        selected_term_id = raw_term_id
    elif session_id:
        # Filtering by session without pinning a specific term inspects all terms in that session
        term_id = None
        selected_term_id = "all"
    else:
        current_term = all_terms.filter(is_current=True).first()
        if current_term:
            term_id = str(current_term.pk)
            selected_term_id = term_id
        else:
            term_id = None
            selected_term_id = "all"

    return {
        "fee_item_name": fee_item_name,
        "class_id": class_id,
        "session_id": session_id,
        "term_id": term_id,
        "selected_term_id": selected_term_id,
        "status_filter": status_filter,
        "method": method,
        "date_from": date_from,
        "date_to": date_to,
        "student_query": student_query,
    }


class FeeIntelligenceReportView(RoleRequiredMixin, TemplateView):
    """`/reports/fee-intelligence/` — Item-level fee analytics and defaulter tracking."""

    template_name = "reports/fee_intelligence.html"
    module = "reports"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        institution_id = self.request.institution_id

        # Classes, Sessions, Terms, and Payment Methods for filter dropdowns
        context["classes"] = Class.objects.filter(
            institution_id=institution_id, status=ClassStatus.ACTIVE
        ).order_by("order", "name")
        context["sessions"] = Session.objects.filter(
            institution_id=institution_id
        ).order_by("-start_date")
        all_terms = (
            Term.objects.filter(institution_id=institution_id)
            .select_related("session")
            .order_by("-session__start_date", "-start_date")
        )
        context["terms"] = all_terms
        context["payment_methods"] = PaymentMethod.choices

        filters = _extract_fee_intelligence_filters(
            self.request, institution_id, all_terms=all_terms
        )

        data = get_fee_intelligence_data(
            institution_id=institution_id,
            fee_item_name=filters["fee_item_name"],
            class_id=filters["class_id"],
            session_id=filters["session_id"],
            term_id=filters["term_id"],
            status_filter=filters["status_filter"],
            date_from=filters["date_from"],
            date_to=filters["date_to"],
            method=filters["method"],
            student_query=filters["student_query"],
        )

        all_rows = data["student_rows"]
        paginator = Paginator(all_rows, 50)
        page_obj = paginator.get_page(self.request.GET.get("page", 1))

        context.update(data)
        context["page_obj"] = page_obj
        context["paginator"] = paginator
        context["student_rows_total"] = len(all_rows)
        context["selected_class_id"] = str(filters["class_id"]) if filters["class_id"] else ""
        context["selected_session_id"] = str(filters["session_id"]) if filters["session_id"] else ""
        context["selected_term_id"] = filters["selected_term_id"]
        context["selected_status"] = filters["status_filter"]
        context["selected_method"] = filters["method"] or ""
        context["date_from"] = filters["date_from"] or ""
        context["date_to"] = filters["date_to"] or ""
        context["student_query"] = filters["student_query"] or ""

        # Build querystring for export & pagination preserving filters
        params = self.request.GET.copy()
        params.pop("page", None)
        if not params.get("fee_item_name") and data.get("selected_item_name"):
            params["fee_item_name"] = data["selected_item_name"]
        if not params.get("term_id"):
            params["term_id"] = filters["selected_term_id"]
        qs = params.urlencode()
        context["export_querystring"] = qs
        context["filter_querystring"] = qs

        return context


class FeeIntelligenceExportView(RoleRequiredMixin, View):
    """`/reports/fee-intelligence/export/` — CSV export for fee item analytics."""

    module = "reports"

    def get(self, request, *args, **kwargs):
        institution_id = request.institution_id
        filters = _extract_fee_intelligence_filters(request, institution_id)

        data = get_fee_intelligence_data(
            institution_id=institution_id,
            fee_item_name=filters["fee_item_name"],
            class_id=filters["class_id"],
            session_id=filters["session_id"],
            term_id=filters["term_id"],
            status_filter=filters["status_filter"],
            date_from=filters["date_from"],
            date_to=filters["date_to"],
            method=filters["method"],
            student_query=filters["student_query"],
        )

        write_audit_log(
            institution_id=institution_id,
            actor=request.user,
            action="report.exported",
            summary=f"Exported Fee Intelligence CSV for {data.get('selected_item_name', 'item')}",
            target_type="Report",
            target_id=data.get("selected_item_name", ""),
            detail={
                "report": "fee_intelligence",
                "fee_item": data.get("selected_item_name"),
                "status": filters["status_filter"],
                "class_id": filters["class_id"],
                "session_id": filters["session_id"],
                "term_id": filters["term_id"],
                "method": filters["method"],
                "date_from": filters["date_from"],
                "date_to": filters["date_to"],
                "student_query": filters["student_query"],
            },
            ip_address=request.META.get("REMOTE_ADDR"),
        )

        return generate_fee_intelligence_csv(data)
