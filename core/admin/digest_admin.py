import logging
from django.contrib import admin
from django.db import transaction
from django.db.models import Q
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django import forms
from django.contrib import messages
from core.models.digest import Digest
from core.models.agent import OpenAIAgent
from core.admin.admin_site import core_admin_site
from core.tasks.generate_digests import DigestGenerator
from core.tasks.task_manager import task_manager
from utils.modelAdmin_utils import (
    build_agent_selector_help_text,
    render_change_links,
    render_log,
    status_icon,
)

logger = logging.getLogger(__name__)


class PublishDaysWidget(forms.MultipleChoiceField):
    """Custom widget for selecting publish days using checkboxes."""

    def __init__(self, *args, **kwargs):
        choices = [
            ("monday", _("Monday")),
            ("tuesday", _("Tuesday")),
            ("wednesday", _("Wednesday")),
            ("thursday", _("Thursday")),
            ("friday", _("Friday")),
            ("saturday", _("Saturday")),
            ("sunday", _("Sunday")),
        ]
        kwargs["choices"] = choices
        kwargs["widget"] = forms.CheckboxSelectMultiple
        kwargs["required"] = False
        super().__init__(*args, **kwargs)

    def prepare_value(self, value):
        """Convert JSON list to list of selected values."""
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            # Handle legacy comma-separated string format
            return [day.strip().lower() for day in value.split(",") if day.strip()]
        return value

    def clean(self, value):
        """Validated days, in weekday order."""
        selected = set(super().clean(value))
        return [day for day, _label in self.choices if day in selected]

    def has_changed(self, initial, data):
        """Override has_changed to handle list comparison properly."""
        if initial is None:
            initial = []
        elif isinstance(initial, str):
            # Handle legacy comma-separated string format
            initial = self.prepare_value(initial)

        if data is None:
            data = []

        # Ensure both are lists for comparison
        if not isinstance(initial, list):
            initial = list(initial) if initial else []
        if not isinstance(data, list):
            data = list(data) if data else []

        # Convert to sets for comparison (order doesn't matter)
        initial_set = set(str(x) for x in initial)
        data_set = set(str(x) for x in data)

        return initial_set != data_set


class DigestAdminForm(forms.ModelForm):
    """Custom form for Digest admin to restrict summarizer choices."""

    publish_days = PublishDaysWidget(
        label=_("Publish Days"),
        help_text=_("Select which days of the week this digest should be published"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only valid agents, plus the current one: it is not valid while it
        # is being re-validated, and must not be unset by saving the digest.
        if "summarizer" in self.fields:
            self.fields["summarizer"].queryset = OpenAIAgent.objects.filter(
                Q(valid=True) | Q(pk=self.instance.summarizer_id)
            )
            self.fields["summarizer"].empty_label = _("Select a valid OpenAI agent...")
            self.fields["summarizer"].help_text = build_agent_selector_help_text(
                self.fields["summarizer"].help_text,
                [OpenAIAgent],
            )

    class Meta:
        model = Digest
        fields = "__all__"


@admin.register(Digest, site=core_admin_site)
class DigestAdmin(admin.ModelAdmin):
    """
    Admin interface for Digest model.

    Provides comprehensive management of AI digest configurations including
    tag selection, AI agent assignment, and prompt customization.
    """

    change_form_template = "admin/change_form_with_tabs.html"
    form = DigestAdminForm
    autocomplete_fields = ["tags"]

    list_display = [
        "name",
        "show_url",
        "generation_status",
        "publish_days_display",
        "show_tags",
        "last_generated",
    ]

    list_filter = [
        "is_active",
        "status",
        "days_range",
        "created_at",
        "last_generated",
    ]

    search_fields = [
        "name",
        "slug",
        "description",
        "tags__name",
    ]

    fieldsets = (
        (
            _("Basic Information"),
            {
                "fields": (
                    "name",
                    "slug",
                    "description",
                    "is_active",
                    "show_log",
                )
            },
        ),
        (
            _("Content Configuration"),
            {
                "fields": (
                    "tags",
                    "target_language",
                    "days_range",
                )
            },
        ),
        (
            _("Publishing Schedule"),
            {
                "fields": ("publish_days",),
            },
        ),
        (
            _("Agent Configuration"),
            {
                "fields": (
                    "summarizer",
                    "prompt",
                ),
            },
        ),
        (
            _("Status"),
            {
                "fields": (
                    "status",
                    "last_generated",
                    "total_tokens",
                ),
            },
        ),
    )

    readonly_fields = [
        "status",
        "last_generated",
        "created_at",
        "updated_at",
        "total_tokens",
        "show_log",
    ]

    actions = ["generate_digest_action"]

    @admin.display(description=_("Status"))
    def generation_status(self, obj):
        """Display generation status with visual indicator."""
        if not obj.is_active:
            return "⏸️"
        return status_icon(obj.status)

    generation_status.admin_order_field = "status"

    @admin.display(description=_("Log"))
    def show_log(self, obj):
        return render_log(obj.log)

    @admin.display(description=_("URL"))
    def show_url(self, obj):
        """Display URL with link."""
        return format_html(
            '<a href="/rss/digest/{0}" target="_blank">rss</a> | <a href="/rss/digest/json/{0}" target="_blank">json</a> | <a href="/rss/digest/{0}?format=html" target="_blank">preview</a>',
            obj.slug,
        )

    @admin.display(description=_("tags"))
    def show_tags(self, obj):
        return render_change_links(obj.tags.all(), "admin:core_tag_change", "#")

    @admin.display(description=_("Publish Days"))
    def publish_days_display(self, obj):
        """Display publish days as abbreviated weekday names."""
        days = obj.get_publish_days_list()
        if not days:
            return _("No days selected")

        return ", ".join(day[:3] for day in days)

    @admin.action(
        description=_("Generate selected Digests"), permissions=["change"]
    )
    def generate_digest_action(self, request, queryset):
        """Generate digests for selected items."""
        # Only process active digests
        active_digests = queryset.filter(is_active=True)

        if not active_digests:
            self.message_user(
                request,
                _("No active digests selected. Only active digests can be generated."),
                level=messages.WARNING,
            )
            return

        success_count = 0
        error_count = 0

        for digest in active_digests:
            try:
                digest.status = None
                digest.save(update_fields=["status"])
                self._submit_generation(digest, force=True)
                success_count += 1

            except Exception as e:
                Digest.objects.filter(pk=digest.pk).update(status=False)
                digest.status = False
                error_count += 1
                self.message_user(
                    request,
                    _("Failed to generate digest '{}': {}").format(digest.name, str(e)),
                    level=messages.ERROR,
                )

        if success_count > 0:
            self.message_user(
                request,
                _("Successfully started generation for {} digest(s).").format(
                    success_count
                ),
                level=messages.SUCCESS,
            )

        if error_count > 0:
            self.message_user(
                request,
                _("Failed to generate {} digest(s).").format(error_count),
                level=messages.ERROR,
            )

    def get_queryset(self, request):
        """Optimize queryset with select_related/prefetch_related for better performance."""
        return (
            super()
            .get_queryset(request)
            .select_related("summarizer")
            .prefetch_related("tags")
        )

    def save_related(self, request, form, formsets, change):
        # The digest's tags M2M is written here; any config change means the
        # next generated digest (and the cached digest feed) differs, so the
        # rendered digest cache must be invalidated.
        super().save_related(request, form, formsets, change)
        if change and getattr(form, "changed_data", ()):
            # The public digest feed no longer syncs on GET, so copy a new
            # name/description/language to the existing feed row here.
            form.instance.sync_digest_feed()
            from core.models.filter import bump_cache_versions_on_commit

            bump_cache_versions_on_commit([("digest", form.instance.pk)])

    def response_add(self, request, obj, post_url_continue=None):
        # The first generation is started here rather than in save_model: the
        # tags M2M is only written by save_related, and an AI call must not
        # run inside the request's open transaction.
        if obj.is_active:
            digest_id = obj.pk

            def submit_initial_generation():
                try:
                    self._submit_generation(obj)
                except Exception as e:
                    logger.error(
                        "Failed to submit initial generation for digest %s: %s",
                        digest_id,
                        e,
                    )
                    Digest.objects.filter(pk=digest_id).update(status=False)

            transaction.on_commit(submit_initial_generation)
            self.message_user(
                request,
                _("Digest '{}' created successfully. Generation started.").format(
                    obj.name
                ),
                level=messages.SUCCESS,
            )
        return super().response_add(request, obj, post_url_continue)

    @staticmethod
    def _submit_generation(digest, force=False):
        return task_manager.submit_task(
            f"digest_generation_{digest.id}",
            DigestGenerator(digest).generate,
            force=force,
        )
