import re

from django.utils.html import format_html, format_html_join, mark_safe
from django.urls import reverse
from django.contrib.contenttypes.models import ContentType
from core.models import OpenAIAgent, DeepLAgent, LibreTranslateAgent, TestAgent
from core.models.decisions_agent import DecisionsAgent


AGENT_MODELS = [OpenAIAgent, DeepLAgent, LibreTranslateAgent, TestAgent, DecisionsAgent]
TRANSLATOR_AGENT_MODELS = [OpenAIAgent, DeepLAgent, LibreTranslateAgent, TestAgent]
FILTER_AGENT_MODELS = [OpenAIAgent, DecisionsAgent]


def _agent_choices_for(models):
    choices = []
    for model in models:
        content_type_id = ContentType.objects.get_for_model(model).id
        for obj_id, obj_name in model.objects.filter(valid=True).values_list("id", "name"):
            choices.append((f"{content_type_id}:{obj_id}", obj_name))
    return choices


def get_translator_agent_choices():
    return _agent_choices_for(TRANSLATOR_AGENT_MODELS)


def get_filter_agent_choices():
    return _agent_choices_for(FILTER_AGENT_MODELS)


def get_all_agent_choices():
    return get_translator_agent_choices()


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
