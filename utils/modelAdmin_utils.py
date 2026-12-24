import re

from django.utils.html import format_html, format_html_join, mark_safe
from django.utils.translation import gettext_lazy as _
from django.urls import reverse
from django.contrib.contenttypes.models import ContentType
from core.models import (
    DeepLAgent,
    DecisionsAgent,
    LibreTranslateAgent,
    OpenAIAgent,
    TestAgent,
)


AGENT_MODELS = [OpenAIAgent, DecisionsAgent, DeepLAgent, LibreTranslateAgent, TestAgent]
TRANSLATOR_AGENT_MODELS = [OpenAIAgent, DeepLAgent, LibreTranslateAgent, TestAgent]
FILTER_AGENT_MODELS = [OpenAIAgent, DecisionsAgent]

_FILTER_AGENT_PREFIXES = {
    OpenAIAgent: "OpenAI",
    DecisionsAgent: "Decisions",
}


def get_agent_capabilities(model):
    """Return localized capability labels supported by an agent model."""
    capabilities = []
    if model in TRANSLATOR_AGENT_MODELS:
        capabilities.append(_("Translation"))
    if model is OpenAIAgent:
        capabilities.append(_("Summarization"))
        capabilities.append(_("Digests"))
    if model in FILTER_AGENT_MODELS:
        capabilities.append(_("Filtering"))
    return capabilities


def build_agent_selector_help_text(base_help_text, models, has_valid_agent=None):
    """Append an inline onboarding or validation-status link when no valid agent exists."""
    if has_valid_agent is None:
        has_valid_agent = any(
            model.objects.filter(valid=True).exists() for model in models
        )
    if has_valid_agent:
        return base_help_text

    has_any_agent = any(model.objects.exists() for model in models)
    if has_any_agent:
        notice = format_html(
            '{} <a href="{}">{}</a>.',
            _("Existing matching agents are still validating or invalid."),
            reverse("admin:agent_list"),
            _("Check agent status"),
        )
    else:
        notice = format_html(
            '{} <a href="{}">{}</a>.',
            _("No valid matching agent is configured yet."),
            reverse("admin:agent_add"),
            _("Add an agent"),
        )

    if base_help_text:
        return format_html("{} {}", base_help_text, notice)
    return notice


def _agent_choices_for_models(models):
    return [
        (f"{ContentType.objects.get_for_model(model).id}:{obj_id}", obj_name)
        for model in models
        for obj_id, obj_name in model.objects.filter(valid=True).values_list(
            "id", "name"
        )
    ]


def get_all_agent_choices():
    """Choices ("<content_type_id>:<object_id>", name) for every valid agent."""
    return _agent_choices_for_models(AGENT_MODELS)


def get_translator_agent_choices():
    """Choices ("<content_type_id>:<object_id>", name) for valid translator agents."""
    return _agent_choices_for_models(TRANSLATOR_AGENT_MODELS)


def format_filter_agent_label(model, name: str) -> str:
    prefix = _FILTER_AGENT_PREFIXES.get(model, model._meta.verbose_name)
    return f"[{prefix}] {name}"


def get_filter_agent_choices():
    """Choices ("<content_type_id>:<object_id>", "[Type] name") for valid filter agents."""
    return [
        (
            f"{ContentType.objects.get_for_model(model).id}:{obj_id}",
            format_filter_agent_label(model, obj_name),
        )
        for model in FILTER_AGENT_MODELS
        for obj_id, obj_name in model.objects.filter(valid=True).values_list(
            "id", "name"
        )
    ]


def format_number(n):
    """Compact count for change lists: 999, 1.5K, 2M."""
    if n < 1000:
        return str(n)
    if n < 1000000:
        return f"{n / 1000:.1f}K".replace(".0K", "K")
    return f"{n / 1000000:.1f}M".replace(".0M", "M")


def render_change_links(objects, url_name, prefix=""):
    """One escaped change-page link per object, "-" when there is none."""
    links = format_html_join(
        mark_safe("<br>"),
        "<a href='{}'>{}{}</a>",
        ((reverse(url_name, args=[obj.pk]), prefix, obj.name) for obj in objects),
    )
    return links or "-"


_LOG_LINE_BREAK = re.compile(r"<br\s*/?>|\n", re.IGNORECASE)


def render_log(log):
    """Collapsible log for a change list.

    Log lines quote feed items, URLs and provider replies, so everything
    between the line breaks the writers add is escaped.
    """
    lines = [line.strip() for line in _LOG_LINE_BREAK.split(log or "")]
    return format_html(
        """
        <details>
            <summary>show</summary>
            <div style="max-height: 200px; overflow: auto;">
                {0}
            </div>
        </details>
        """,
        format_html_join(mark_safe("<br>"), "{}", ((line,) for line in lines if line)),
    )


_STATUS_ICONS = {
    None: mark_safe("<img src='/static/img/icon-loading.svg' alt='In Progress'>"),
    True: mark_safe("<img src='/static/admin/img/icon-yes.svg' alt='Succeed'>"),
    False: mark_safe("<img src='/static/admin/img/icon-no.svg' alt='Error'>"),
}


def status_icon(status):
    return _STATUS_ICONS.get(status)
