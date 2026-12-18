"""Forms for timetable Excel upload, slot editing, bell schedule, and term copy."""

from django import forms

from academic.models import Session, Term
from accounts.models import User
from core.forms import AccessibleFormMixin

from .models import Subject, TimetableEntry, TimetableImportBatch


class TimetableUploadForm(AccessibleFormMixin, forms.Form):
    session = forms.ModelChoiceField(label="Academic Session", queryset=Session.objects.none())
    term = forms.ModelChoiceField(label="Term", queryset=Term.objects.none())
    replace_mode = forms.ChoiceField(
        label="When publishing",
        choices=TimetableImportBatch.ReplaceMode.choices,
        initial=TimetableImportBatch.ReplaceMode.MATCHED_CLASSES,
    )
    file = forms.FileField(
        label="Timetable Excel file (.xlsx)",
        help_text="Upload the filled template (or any .xlsx with class-named worksheets). Max 5 MB.",
    )

    def __init__(self, *args, institution_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution_id:
            self.fields["session"].queryset = Session.unscoped.filter(
                institution_id=institution_id
            ).order_by("-is_current", "-start_date")
            self.fields["term"].queryset = Term.unscoped.filter(
                institution_id=institution_id
            ).select_related("session").order_by("-is_current", "-start_date")

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        name = (getattr(uploaded, "name", "") or "").lower()
        if not name.endswith(".xlsx"):
            raise forms.ValidationError("Please upload an Excel (.xlsx) file.")
        if uploaded.size > 5 * 1024 * 1024:
            raise forms.ValidationError("File size must not exceed 5 MB.")
        return uploaded

    def clean(self):
        cleaned = super().clean()
        session = cleaned.get("session")
        term = cleaned.get("term")
        if session and term and term.session_id != session.pk:
            self.add_error("term", "Selected term does not belong to the selected session.")
        return cleaned


class TimetableSlotForm(AccessibleFormMixin, forms.Form):
    entry_type = forms.ChoiceField(
        label="Slot type",
        choices=TimetableEntry.EntryType.choices,
        initial=TimetableEntry.EntryType.LESSON,
    )
    subject = forms.ModelChoiceField(
        label="Subject",
        queryset=Subject.objects.none(),
        required=False,
        empty_label="— Select subject —",
    )
    new_subject_name = forms.CharField(
        label="Or add new subject",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Civic Education"}),
    )
    custom_label = forms.CharField(
        label="Activity label",
        max_length=120,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Sports, Assembly, Fellowship"}),
    )
    teacher = forms.ModelChoiceField(
        label="Teacher (staff account)",
        queryset=User.objects.none(),
        required=False,
        empty_label="— Optional —",
    )
    teacher_name = forms.CharField(
        label="Or teacher name (text)",
        max_length=120,
        required=False,
        help_text="Used when a part-time teacher doesn't have an AdminPilot login yet.",
    )
    room_name = forms.CharField(
        label="Room (optional)",
        max_length=80,
        required=False,
    )
    notes = forms.CharField(
        label="Notes (optional)",
        max_length=255,
        required=False,
    )

    def __init__(self, *args, institution_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution_id:
            self.fields["subject"].queryset = Subject.unscoped.filter(
                institution_id=institution_id, is_active=True
            ).order_by("name")
            self.fields["teacher"].queryset = User.objects.filter(
                institution_id=institution_id, is_active=True
            ).order_by("full_name")

    def clean(self):
        cleaned = super().clean()
        etype = cleaned.get("entry_type")
        if etype == TimetableEntry.EntryType.LESSON:
            if not cleaned.get("subject") and not (cleaned.get("new_subject_name") or "").strip():
                self.add_error("subject", "Select a subject or enter a new subject name.")
        elif etype == TimetableEntry.EntryType.ACTIVITY:
            if not (cleaned.get("custom_label") or "").strip():
                self.add_error("custom_label", "Enter a label for this activity (e.g. Sports).")
        return cleaned


class PeriodSlotForm(AccessibleFormMixin, forms.Form):
    order = forms.IntegerField(label="Order", min_value=1, max_value=30)
    label = forms.CharField(
        label="Period label",
        max_length=60,
        widget=forms.TextInput(attrs={"placeholder": "e.g. P1, Break, Lunch"}),
    )
    start_time = forms.CharField(
        label="Start time",
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 8:00"}),
    )
    end_time = forms.CharField(
        label="End time",
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 8:40"}),
    )
    is_break = forms.BooleanField(label="Break / non-teaching slot", required=False)


class SubjectCreateForm(AccessibleFormMixin, forms.Form):
    name = forms.CharField(
        label="Subject name",
        max_length=100,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Mathematics"}),
    )
    code = forms.CharField(
        label="Short code (optional)",
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. MTH"}),
    )


class CopyTimetableForm(AccessibleFormMixin, forms.Form):
    source_term = forms.ModelChoiceField(label="Copy from term", queryset=Term.objects.none())
    target_term = forms.ModelChoiceField(label="Copy into term", queryset=Term.objects.none())

    def __init__(self, *args, institution_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution_id:
            qs = Term.unscoped.filter(institution_id=institution_id).select_related("session").order_by("-is_current", "-start_date")
            self.fields["source_term"].queryset = qs
            self.fields["target_term"].queryset = qs

    def clean(self):
        cleaned = super().clean()
        src = cleaned.get("source_term")
        dst = cleaned.get("target_term")
        if src and dst and src.pk == dst.pk:
            self.add_error("target_term", "Choose a different target term.")
        return cleaned
