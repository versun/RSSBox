from django import forms
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from core.models import Filter, OpenAIAgent
from django_tagulous.forms import TagField
from django.forms import CheckboxSelectMultiple


class FilterForm(forms.ModelForm):
    FIELD_CHOICES = (
        ("link", _("Link")),
        ("original_title", _("Original Title")),
        ("original_content", _("Original Content")),
        ("translated_title", _("Translated Title")),
        ("translated_content", _("Translated Content")),
    )
    keywords = TagField(required=False)
    reevaluate_existing = forms.BooleanField(
        required=False,
        initial=False,
        label=_("Reevaluate existing articles"),
        help_text=_(
            "Leave unchecked to keep saved AI decisions. Checking this clears decisions "
            "for every feed and tag using this filter. Their next refresh evaluates recent "
            "articles again and may use substantial AI quota across multiple feeds."
        ),
    )

    class Meta:
        model = Filter
        exclude = [
            "filter_link",
            "filter_original_title",
            "filter_original_content",
            "filter_translated_title",
            "filter_translated_content",
        ]

    target_field = forms.MultipleChoiceField(
        widget=CheckboxSelectMultiple,
        choices=FIELD_CHOICES,
        required=True,
        label=_("Target Field"),
    )

    def __init__(self, *args, **kwargs):
        super(FilterForm, self).__init__(*args, **kwargs)

        # Keep the filter's current agent selectable while it is being
        # re-validated, or saving the filter would silently unset it.
        if "agent" in self.fields:
            self.fields["agent"].queryset = OpenAIAgent.objects.filter(
                Q(valid=True) | Q(pk=self.instance.agent_id)
            )
            self.fields["agent"].empty_label = _("Select a valid OpenAI agent...")

        if self.instance.pk:
            self.fields["target_field"].initial = [
                name
                for name, _label in self.FIELD_CHOICES
                if getattr(self.instance, f"filter_{name}")
            ]

    def _process_target_field(self, instance):
        selected_fields = self.cleaned_data.get("target_field", [])
        for name, _label in self.FIELD_CHOICES:
            setattr(instance, f"filter_{name}", name in selected_fields)

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("skip_processing"):
            if cleaned_data.get("filter_method") == Filter.AI_ONLY:
                self.add_error(
                    "skip_processing",
                    _(
                        "Only keywords can skip processing; "
                        "choose a method that uses them."
                    ),
                )
            # A translated field is empty until the entry is processed, so an
            # Include filter on it would skip every entry forever.
            if any(
                field.startswith("translated_")
                for field in cleaned_data.get("target_field") or []
            ):
                self.add_error(
                    "skip_processing",
                    _(
                        "Skipping is decided before translation; "
                        "untick the translated target fields."
                    ),
                )
        return cleaned_data

    @transaction.atomic
    def _save_m2m(self):
        super()._save_m2m()
        if self.cleaned_data.get("reevaluate_existing") and not getattr(self, "_reevaluated", False):
            self.instance.clear_ai_filter_cache_results()
            self._reevaluated = True

    @transaction.atomic
    def save(self, commit=True):
        instance = super(FilterForm, self).save(commit=False)

        self._process_target_field(instance)

        if commit:
            instance.save()
            self._save_m2m()

        return instance
