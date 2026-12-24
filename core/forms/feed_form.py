from django import forms
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from core.models import Feed, OpenAIAgent
from utils.modelAdmin_utils import (
    TRANSLATOR_AGENT_MODELS,
    build_agent_selector_help_text,
    get_translator_agent_choices,
)


class FeedForm(forms.ModelForm):
    # 自定义字段，使用ChoiceField生成下拉菜单
    translator_option = forms.ChoiceField(
        choices=(),
        required=False,
        help_text=_("Select a valid agent for translation"),
        label=_("Translator"),
    )
    simple_update_frequency = forms.ChoiceField(
        choices=(
            [
                (5, "5 min"),
                (15, "15 min"),
                (30, "30 min"),
                (60, _("hourly")),
                (1440, _("daily")),
                (10080, _("weekly")),
            ]
        ),
        required=False,
        help_text=_("Select a valid update frequency"),
        label=_("Update Frequency"),
        initial=60,
    )
    # 直接使用三个独立的布尔字段，简单清晰
    translate_title = forms.BooleanField(
        required=False,
        label=_("Translate Title"),
    )
    translate_content = forms.BooleanField(
        required=False,
        label=_("Translate Content"),
    )
    summary = forms.BooleanField(
        required=False,
        label=_("Generate Summary"),
    )

    class Meta:
        model = Feed
        exclude = ["fetch_status", "translation_status", "translator"]

    def __init__(self, *args, **kwargs):
        super(FeedForm, self).__init__(*args, **kwargs)
        instance = self.instance

        # An agent is not valid while it is being re-validated (or after it
        # failed). The feed's current agents must stay selectable, or simply
        # saving the feed in that window would silently unset them.
        agent_choices = get_translator_agent_choices()
        has_valid_translator = bool(agent_choices)
        if instance.translator_content_type_id and instance.translator_object_id:
            current = (
                f"{instance.translator_content_type_id}:{instance.translator_object_id}"
            )
            self.fields["translator_option"].initial = current
            translator = instance.translator
            if translator and current not in dict(agent_choices):
                agent_choices.append((current, translator.name))
        self.fields["translator_option"].choices = [
            ("", _("Select a valid agent..."))
        ] + agent_choices
        self.fields["translator_option"].help_text = build_agent_selector_help_text(
            self.fields["translator_option"].help_text,
            TRANSLATOR_AGENT_MODELS,
            has_valid_agent=has_valid_translator,
        )

        if "summarizer" in self.fields:
            self.fields["summarizer"].queryset = OpenAIAgent.objects.filter(
                Q(valid=True) | Q(pk=instance.summarizer_id)
            )
            self.fields["summarizer"].empty_label = _("Select a valid OpenAI agent...")
            self.fields["summarizer"].help_text = build_agent_selector_help_text(
                self.fields["summarizer"].help_text,
                [OpenAIAgent],
            )

        self.fields["name"].widget.attrs.update(
            {
                "placeholder": _("Optional, default use the feed title"),
            }
        )

        self.fields["slug"].widget.attrs.update(
            {
                "placeholder": _("Optional, default use the random slug"),
            }
        )

        if instance.pk and instance.update_frequency:
            self.fields["simple_update_frequency"].initial = instance.update_frequency

    def clean(self):
        cleaned_data = super().clean()
        translate_title = cleaned_data.get("translate_title")
        translate_content = cleaned_data.get("translate_content")
        translator_option = cleaned_data.get("translator_option")
        summary = cleaned_data.get("summary")
        summarizer = cleaned_data.get("summarizer")

        if (translate_title or translate_content) and not translator_option:
            self.add_error(
                "translator_option",
                _(
                    "Select a translator agent when Translate Title or Translate Content is enabled."
                ),
            )

        if summary and not summarizer:
            self.add_error(
                "summarizer",
                _(
                    "Select an OpenAI summarizer agent when Generate Summary is enabled."
                ),
            )

        return cleaned_data

    def _process_translator(self, instance):
        if self.cleaned_data["translator_option"]:
            content_type_id, object_id = map(
                int, self.cleaned_data["translator_option"].split(":")
            )
            instance.translator_content_type_id = content_type_id
            instance.translator_object_id = object_id
        else:
            instance.translator_content_type_id = None
            instance.translator_object_id = None

    def _process_update_frequency(self, instance):
        if self.cleaned_data["simple_update_frequency"]:
            instance.update_frequency = int(
                self.cleaned_data["simple_update_frequency"]
            )
        else:
            instance.update_frequency = 60

    # 重写save方法，以处理自定义字段的数据
    @transaction.atomic
    def save(self, commit=True):
        instance = super(FeedForm, self).save(commit=False)

        self._process_translator(instance)
        self._process_update_frequency(instance)

        if commit:
            instance.save()

        return instance
