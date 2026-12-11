from django import forms
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.forms import CheckboxSelectMultiple
from django.utils.translation import gettext_lazy as _
from django_tagulous.forms import TagField

from core.models import DecisionsAgent, Filter, OpenAIAgent
from utils.decisions_client import DEFAULT_QUESTION_ID
from utils.modelAdmin_utils import (
    format_filter_agent_label,
    get_filter_agent_choices,
)

_DECISION_THRESHOLD_FIELDS = frozenset(
    {
        "decision_threshold",
        "decision_score_threshold",
        "decision_positive_choice",
    }
)


class FilterForm(forms.ModelForm):
    agent = forms.ChoiceField(
        required=False,
        label=_("AI Agent"),
        help_text=_("Select a valid OpenAI or Decisions agent for AI filtering."),
    )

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
            "decisions_agent",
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
        self._resolved_agent_ids = None
        self._caches_invalidated = False

        # Keep the filter's current agent selectable while it is being
        # re-validated, or saving the filter would silently unset it.
        agent_choices = [
            ("", _("Select a valid AI agent..."))
        ] + get_filter_agent_choices()
        existing_values = {val for val, _label in agent_choices}

        if self.instance.pk:
            current_value = None
            current_label = None
            if self.instance.decisions_agent_id:
                ct_id = ContentType.objects.get_for_model(DecisionsAgent).id
                current_value = f"{ct_id}:{self.instance.decisions_agent_id}"
                if current_value not in existing_values:
                    current_obj = self.instance.decisions_agent
                    current_label = format_filter_agent_label(
                        DecisionsAgent,
                        current_obj.name if current_obj is not None else current_value,
                    )
            elif self.instance.agent_id:
                ct_id = ContentType.objects.get_for_model(OpenAIAgent).id
                current_value = f"{ct_id}:{self.instance.agent_id}"
                if current_value not in existing_values:
                    current_obj = self.instance.agent
                    current_label = format_filter_agent_label(
                        OpenAIAgent,
                        current_obj.name if current_obj is not None else current_value,
                    )

            if current_value is not None:
                if current_label is not None:
                    agent_choices.append((current_value, current_label))
                self.fields["agent"].initial = current_value

            self.fields["target_field"].initial = [
                name
                for name, _label in self.FIELD_CHOICES
                if getattr(self.instance, f"filter_{name}")
            ]

        self.fields["agent"].choices = agent_choices

    def _field_omitted(self, name: str) -> bool:
        return self.add_prefix(name) not in self.data

    def clean_agent(self):
        value = (self.cleaned_data.get("agent") or "").strip()
        if not value:
            self._resolved_agent_ids = (None, None)
            return ""

        parts = value.split(":", 1)
        if len(parts) != 2:
            raise forms.ValidationError(_("Invalid AI agent selection."))
        try:
            ct_id = int(parts[0])
            obj_id = int(parts[1])
        except ValueError as exc:
            raise forms.ValidationError(_("Invalid AI agent selection.")) from exc

        openai_ct_id = ContentType.objects.get_for_model(OpenAIAgent).id
        decisions_ct_id = ContentType.objects.get_for_model(DecisionsAgent).id

        if ct_id == openai_ct_id:
            if not OpenAIAgent.objects.filter(pk=obj_id).exists():
                raise forms.ValidationError(_("Selected OpenAI agent does not exist."))
            self._resolved_agent_ids = (obj_id, None)
            return value
        if ct_id == decisions_ct_id:
            if not DecisionsAgent.objects.filter(pk=obj_id).exists():
                raise forms.ValidationError(
                    _("Selected Decisions agent does not exist.")
                )
            self._resolved_agent_ids = (None, obj_id)
            return value

        raise forms.ValidationError(
            _("Filter agent must be an OpenAI or Decisions agent.")
        )

    def _apply_agent_selection(self, instance):
        if self._resolved_agent_ids is not None:
            openai_id, decisions_id = self._resolved_agent_ids
            instance.agent_id = openai_id
            instance.decisions_agent_id = decisions_id

    def clean_decision_question_type(self):
        value = self.cleaned_data.get("decision_question_type")
        if self._field_omitted("decision_question_type"):
            return (
                self.instance.decision_question_type
                if self.instance.pk is not None
                else Filter.DECISION_NOUL
            )
        return value or Filter.DECISION_NOUL

    def clean_decision_question_id(self):
        value = self.cleaned_data.get("decision_question_id")
        if self._field_omitted("decision_question_id"):
            return (
                self.instance.decision_question_id
                if self.instance.pk is not None
                else DEFAULT_QUESTION_ID
            )
        return value or DEFAULT_QUESTION_ID

    def clean_decision_threshold(self):
        value = self.cleaned_data.get("decision_threshold")
        if self._field_omitted("decision_threshold"):
            return (
                self.instance.decision_threshold
                if self.instance.pk is not None
                else 0.5
            )
        return value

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

    def _post_clean(self):
        # Populate the selected FK before Model.full_clean() runs so
        # Filter.clean() validates decision_* rules against the submitted agent.
        self._apply_agent_selection(self.instance)
        super()._post_clean()

    @transaction.atomic
    def _save_m2m(self):
        super()._save_m2m()
        if self.cleaned_data.get("reevaluate_existing") and not getattr(
            self, "_reevaluated", False
        ):
            self.instance.clear_ai_filter_cache_results()
            self._reevaluated = True
        elif (
            self.instance.decisions_agent_id
            and not getattr(self, "_reevaluated", False)
            and (set(self.changed_data) & _DECISION_THRESHOLD_FIELDS)
        ):
            if self.instance.reapply_decision_threshold() > 0:
                self._caches_invalidated = True

    @transaction.atomic
    def save(self, commit=True):
        instance = super(FilterForm, self).save(commit=False)

        self._apply_agent_selection(instance)
        self._process_target_field(instance)

        if commit:
            instance.save()
            self._save_m2m()

        return instance
