from django import forms
from django.utils import timezone

from academic.models import Class, ClassStatus, Session, Term
from students.models import Gender

from .models import ApplicationStatus

NON_ENROLLED_STATUS_CHOICES = [
    (value, label)
    for value, label in ApplicationStatus.choices
    if value != ApplicationStatus.ENROLLED
]


class ApplicationForm(forms.Form):
    first_name = forms.CharField(max_length=100)
    middle_name = forms.CharField(max_length=100, required=False)
    last_name = forms.CharField(max_length=100)
    gender = forms.ChoiceField(choices=Gender.choices)
    date_of_birth = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    previous_school = forms.CharField(max_length=150, required=False)
    previous_class = forms.CharField(max_length=64, required=False)

    father_name = forms.CharField(max_length=100, required=False)
    mother_name = forms.CharField(max_length=100, required=False)
    guardian_name = forms.CharField(max_length=100)
    guardian_phone = forms.CharField(max_length=20)
    guardian_email = forms.EmailField(required=False)
    address = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}), required=False)

    target_class = forms.ModelChoiceField(queryset=Class.objects.none())
    session = forms.ModelChoiceField(queryset=Session.objects.none())
    application_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
        initial=timezone.localdate,
    )
    documents_checklist = forms.CharField(
        max_length=255,
        required=False,
        help_text="e.g. Birth certificate, Last report card, Passport photo",
    )
    notes = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), required=False)

    def __init__(self, *args, institution_id, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target_class"].queryset = Class.objects.filter(
            institution_id=institution_id, status=ClassStatus.ACTIVE
        ).order_by("order", "name")
        sessions_qs = Session.objects.filter(institution_id=institution_id).order_by(
            "-start_date", "-id"
        )
        self.fields["session"].queryset = sessions_qs
        if not self.is_bound and "session" not in self.initial:
            current_session = sessions_qs.filter(is_current=True).first()
            if current_session:
                self.initial["session"] = current_session.pk


class ApplicationStatusForm(forms.Form):
    status = forms.ChoiceField(choices=NON_ENROLLED_STATUS_CHOICES)
    assessment_score = forms.CharField(
        max_length=64,
        required=False,
        help_text="Optional entrance test / assessment score (e.g. 78/100)",
    )
    interview_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    decision_notes = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
    )


class ConvertToStudentForm(forms.Form):
    klass = forms.ModelChoiceField(label="Class to Enroll In", queryset=Class.objects.none())
    session = forms.ModelChoiceField(queryset=Session.objects.none())
    term = forms.ModelChoiceField(queryset=Term.objects.none())
    date_of_admission = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
        initial=timezone.localdate,
    )
    assign_active_fee = forms.BooleanField(
        required=False,
        initial=True,
        label="Auto-assign the active fee package for this class/term (if no specific package is chosen below)",
    )
    fee_structure = forms.ModelChoiceField(
        queryset=Class.objects.none(),
        required=False,
        empty_label="— Use class default / auto-assign —",
        label="Specific Fee Package (optional)",
    )

    def __init__(self, *args, institution_id, application, **kwargs):
        from billing.models import FeeStructure

        super().__init__(*args, **kwargs)
        self.fields["klass"].queryset = Class.objects.filter(
            institution_id=institution_id, status=ClassStatus.ACTIVE
        ).order_by("order", "name")
        sessions_qs = Session.objects.filter(institution_id=institution_id).order_by(
            "-start_date", "-id"
        )
        self.fields["session"].queryset = sessions_qs
        terms_qs = (
            Term.objects.filter(institution_id=institution_id)
            .select_related("session")
            .order_by("-session__start_date", "start_date", "id")
        )
        self.fields["term"].queryset = terms_qs
        self.fields["fee_structure"].queryset = (
            FeeStructure.objects.filter(institution_id=institution_id, is_active=True)
            .select_related("klass", "session", "term")
            .order_by("-created_at")
        )
        if not self.is_bound:
            self.initial.setdefault("klass", application.target_class_id)
            self.initial.setdefault("session", application.session_id)
            current_term = (
                terms_qs.filter(session_id=application.session_id, is_current=True).first()
                or terms_qs.filter(session_id=application.session_id).first()
            )
            if current_term:
                self.initial.setdefault("term", current_term.pk)

    def clean(self):
        cleaned = super().clean()
        session = cleaned.get("session")
        term = cleaned.get("term")
        if session and term and term.session_id != session.pk:
            self.add_error("term", "Selected term does not belong to the chosen session.")
        return cleaned
