"""Forms for Staff Directory profiles."""

from django import forms

from core.forms import AccessibleFormMixin
from timetable.models import Subject

from .models import StaffProfile, default_working_days

WORKING_DAY_CHOICES = (
    ("0", "Monday"),
    ("1", "Tuesday"),
    ("2", "Wednesday"),
    ("3", "Thursday"),
    ("4", "Friday"),
    ("5", "Saturday"),
)


class StaffProfileForm(AccessibleFormMixin, forms.Form):
    full_name = forms.CharField(
        label="Full name",
        max_length=255,
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    job_title = forms.CharField(
        label="Job title / position",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Mathematics Teacher, Receptionist"}),
    )
    staff_type = forms.ChoiceField(
        label="Staff type",
        choices=StaffProfile.StaffType.choices,
        initial=StaffProfile.StaffType.TEACHING,
    )
    employment_type = forms.ChoiceField(
        label="Employment type",
        choices=StaffProfile.EmploymentType.choices,
        initial=StaffProfile.EmploymentType.FULL_TIME,
    )
    email = forms.EmailField(label="Email (optional)", required=False)
    phone = forms.CharField(label="Phone (optional)", max_length=32, required=False)
    working_days = forms.MultipleChoiceField(
        label="Scheduled working days",
        choices=WORKING_DAY_CHOICES,
        initial=[str(d) for d in default_working_days()],
        widget=forms.CheckboxSelectMultiple,
        help_text="Days this staff member is not scheduled will default to 'Off Day' and won't hurt their attendance rate.",
    )
    subjects = forms.ModelMultipleChoiceField(
        label="Subjects taught (optional)",
        queryset=Subject.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    is_active = forms.BooleanField(label="Active staff member", required=False, initial=True)
    notes = forms.CharField(
        label="Notes (optional)",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, institution_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution_id:
            self.fields["subjects"].queryset = Subject.unscoped.filter(
                institution_id=institution_id, is_active=True
            ).order_by("name")

    def clean_full_name(self):
        value = (self.cleaned_data.get("full_name") or "").strip()
        if not value:
            raise forms.ValidationError("Enter the staff member's full name.")
        return value
