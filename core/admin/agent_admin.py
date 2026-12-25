import logging
from django.apps import apps
from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _
from django.conf import settings
from django.db import transaction, close_old_connections
from core.models.agent import OpenAIAgent, DeepLAgent, LibreTranslateAgent, TestAgent
from core.models.decisions_agent import DecisionsAgent
from core.forms import DecisionsAgentForm, OpenAIAgentForm
from utils.modelAdmin_utils import render_log, status_icon
from core.admin import core_admin_site
from core.tasks.task_manager import task_manager

logger = logging.getLogger(__name__)


def validate_agent_by_id(model_label: str, agent_id: int):
    """
    Validate agent in worker thread by reloading from DB.
    Avoid sharing request-thread model instances with background threads.
    """
    close_old_connections()
    try:
        model = apps.get_model(model_label)
        agent = model.objects.filter(pk=agent_id).first()
        if agent is None:
            logger.warning(
                "Skip validate task because agent not found: %s#%s",
                model_label,
                agent_id,
            )
            return False

        return agent.validate()
    finally:
        close_old_connections()


class AgentAdmin(admin.ModelAdmin):
    def save_model(self, request, obj, form, change):
        logger.info("Call save_model: %s", obj)

        obj.valid = None
        obj.save()

        model_label = obj._meta.label_lower
        agent_id = obj.id
        # Ids repeat across the agent tables, and task_manager drops a task
        # whose name is already pending.
        task_name = f"validate_agent_{model_label}_{agent_id}"

        def submit_validation_task():
            try:
                task_manager.submit_task(
                    task_name, validate_agent_by_id, model_label, agent_id
                )
            except Exception as e:
                logger.error("Error in agent: %s", e)
                obj.__class__.objects.filter(pk=agent_id).update(valid=False)

        transaction.on_commit(submit_validation_task)
        self.message_user(
            request,
            _(
                "Agent '%(name)s' was saved. Validation is running in the background; "
                "it will appear in the selectors for its supported capabilities once validation succeeds."
            )
            % {"name": obj.name},
            level=messages.INFO,
            fail_silently=True,
        )

    def is_valid(self, obj):
        return status_icon(obj.valid)

    is_valid.short_description = "Valid"

    def masked_api_key(self, obj):
        api_key = obj.api_key if hasattr(obj, "api_key") else obj.token
        if api_key:
            return f"{api_key[:3]}...{api_key[-3:]}"
        return ""

    masked_api_key.short_description = "API Key"

    @admin.display(description=_("Log"))
    def show_log(self, obj):
        return render_log(obj.log)


class OpenAIAgentAdmin(AgentAdmin):
    form = OpenAIAgentForm
    change_form_template = "admin/change_form_with_tabs.html"
    list_display = [
        "name",
        "is_valid",
        "masked_api_key",
        "model",
        "show_max_tokens",
        "base_url",
    ]
    readonly_fields = ["show_log", "show_max_tokens"]
    fieldsets = (
        (
            _("Model Information"),
            {"fields": ("name", "api_key", "base_url", "model", "show_log")},
        ),
        (
            _("Prompts"),
            {
                "fields": (
                    "title_translate_prompt",
                    "content_translate_prompt",
                    "summary_prompt",
                )
            },
        ),
        (
            _("Advanced"),
            {
                "fields": (
                    "advanced_params",
                    "custom_headers",
                    "rate_limit_rpm",
                    "max_tokens",
                    "max_chunk_tokens",
                    "request_timeout",
                    "merge_system_prompt",
                )
            },
        ),
    )

    @admin.display(description=_("Max Tokens"))
    def show_max_tokens(self, obj):
        if obj.max_tokens == 0:
            return "Detecting..."
        return obj.max_tokens


class DeepLAgentAdmin(AgentAdmin):
    fields = ["name", "api_key", "server_url", "proxy", "max_characters", "show_log"]
    list_display = [
        "name",
        "is_valid",
        "masked_api_key",
        "server_url",
        "proxy",
        "max_characters",
    ]
    readonly_fields = ["show_log"]


class LibreTranslateAgentAdmin(AgentAdmin):
    fields = ["name", "api_key", "server_url", "max_characters", "show_log"]
    list_display = [
        "name",
        "is_valid",
        "masked_api_key",
        "server_url",
        "max_characters",
    ]
    readonly_fields = ["show_log"]


class TestAgentAdmin(AgentAdmin):
    fields = ["name", "translated_text", "max_characters", "max_tokens", "interval"]
    list_display = [
        "name",
        "is_valid",
        "translated_text",
        "max_characters",
        "max_tokens",
        "interval",
    ]
    readonly_fields = ["show_log"]


class DecisionsAgentAdmin(AgentAdmin):
    form = DecisionsAgentForm
    change_form_template = "admin/change_form_with_tabs.html"
    list_display = [
        "name",
        "is_valid",
        "masked_api_key",
        "model",
        "base_url",
        "endpoint_path",
    ]
    readonly_fields = ["show_log"]
    fieldsets = (
        (
            _("Model Information"),
            {
                "description": _(
                    "Decisions agents connect to System One / Decisions APIs and are "
                    "used exclusively by Filters (not translation, summary, or digest)."
                ),
                "fields": (
                    "name",
                    "api_key",
                    "base_url",
                    "endpoint_path",
                    "model",
                    "show_log",
                ),
            },
        ),
        (
            _("Advanced"),
            {
                "fields": (
                    "extra_params",
                    "custom_headers",
                    "max_state_chars",
                    "rate_limit_rpm",
                    "request_timeout",
                )
            },
        ),
    )


core_admin_site.register(OpenAIAgent, OpenAIAgentAdmin)
core_admin_site.register(DecisionsAgent, DecisionsAgentAdmin)
core_admin_site.register(DeepLAgent, DeepLAgentAdmin)
core_admin_site.register(LibreTranslateAgent, LibreTranslateAgentAdmin)

if settings.DEBUG:
    core_admin_site.register(TestAgent, TestAgentAdmin)
