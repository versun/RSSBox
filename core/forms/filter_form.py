from django import forms
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django.contrib.contenttypes.models import ContentType
from core.models import Filter
from utils.modelAdmin_utils import get_filter_agent_choices
from django_tagulous.forms import TagField
from django.forms import CheckboxSelectMultiple


class FilterForm(forms.ModelForm):
    agent = forms.ChoiceField(required=False, label=_("AI Agent"))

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
            "agent",
            "agent_content_type",
            "agent_object_id",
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

        agent_choices = [("", _("Select a valid AI agent..."))] + get_filter_agent_choices()
        if self.instance.pk and self.instance.has_ai_agent:
            current_value = f"{self.instance.agent_content_type_id}:{self.instance.agent_object_id}"
            if current_value not in dict(agent_choices):
                current_agent = self.instance.agent
                label = current_agent.name if current_agent is not None else current_value
                agent_choices.append((current_value, label))
            self.fields["agent"].initial = current_value
        self.fields["agent"].choices = agent_choices

        if self.instance.pk:
            self.fields["target_field"].initial = [
                name
                for name, _label in self.FIELD_CHOICES
                if getattr(self.instance, f"filter_{name}")
            ]

    def _process_agent(self, instance):
        value = self.cleaned_data.get("agent") or ""
        if not value:
            instance.agent_content_type_id = None
            instance.agent_object_id = None
            return
        content_type_id, object_id = map(int, value.split(":"))
        instance.agent_content_type_id = content_type_id
        instance.agent_object_id = object_id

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

        self._process_agent(instance)
        self._process_target_field(instance)

        if commit:
            instance.save()
            self._save_m2m()

        return instance
