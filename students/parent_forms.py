"""Forms for the Parents Directory."""

from django import forms

from core.forms import AccessibleFormMixin


class ParentForm(AccessibleFormMixin, forms.Form):
    full_name = forms.CharField(
        label="Parent / Guardian name",
        max_length=150,
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    phone = forms.CharField(
        label="Phone number",
        max_length=32,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 0803 123 4567"}),
    )
    email = forms.EmailField(
        label="Email address (optional)",
        required=False,
    )
    address = forms.CharField(
        label="Home address (optional)",
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    notes = forms.CharField(
        label="Notes (optional)",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    sync_to_children = forms.BooleanField(
        label="Also update linked students' guardian contact details",
        required=False,
        initial=False,
    )

    def clean_full_name(self):
        value = (self.cleaned_data.get("full_name") or "").strip()
        if not value:
            raise forms.ValidationError("Enter the parent or guardian's name.")
        return value
