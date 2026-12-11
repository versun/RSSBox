from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from django.utils.html import format_html
from core.models import Filter
from core.forms import FilterForm
from core.admin import core_admin_site
from core.actions import clean_filter_results
from utils.modelAdmin_utils import format_number

# FilterForm fields that affect which entries pass a filter without needing
# reevaluate_existing (which already clears decisions and invalidates caches).
_FILTER_OUTPUT_FIELDS = frozenset(
    {
        "keywords",
        "operation",
        "filter_method",
        "target_field",
        "agent",
        "filter_prompt",
        "decision_question_type",
        "decision_question_id",
        "decision_criteria_true",
        "decision_criteria_false",
        "decision_criteria_json",
        "decision_threshold",
        "decision_positive_choice",
        "decision_score_threshold",
        "decision_state_template",
        "decision_instructions_template",
    }
)


class FilterAdmin(admin.ModelAdmin):
    change_form_template = "admin/change_form_with_tabs.html"
    list_display = ("name", "filter_method", "operation", "tokens_info")
    search_fields = ("name", "keywords__name")
    readonly_fields = ("tokens_info",)
    form = FilterForm
    actions = [clean_filter_results]
    fieldsets = (
        (
            _("Filter Information"),
            {
                "fields": (
                    "name",
                    "filter_method",
                    "target_field",
                )
            },
        ),
        (
            _("Keywords"),
            {
                "fields": (
                    "keywords",
                    "operation",
                    "skip_processing",
                )
            },
        ),
        (
            _("AI"),
            {
                "fields": (
                    "agent",
                    "filter_prompt",
                    "reevaluate_existing",
                    "tokens_info",
                )
            },
        ),
        (
            _("Decisions"),
            {
                "description": _(
                    "These rules apply only when a Decisions (System One) agent "
                    "is selected as the AI Agent."
                ),
                "fields": (
                    "decision_question_type",
                    "decision_question_id",
                    "decision_threshold",
                    "decision_criteria_true",
                    "decision_criteria_false",
                    "decision_criteria_json",
                    "decision_positive_choice",
                    "decision_score_threshold",
                    "decision_state_template",
                    "decision_instructions_template",
                ),
            },
        ),
    )

    def save_related(self, request, form, formsets, change):
        # Keywords M2M (and optional reevaluate_existing) run inside super();
        # if reevaluate_existing didn't already invalidate caches, bump them
        # for any rule change so rendered feeds don't stay stale until TTL.
        super().save_related(request, form, formsets, change)
        if (
            not change
            or getattr(form, "_reevaluated", False) is True
            or getattr(form, "_caches_invalidated", False) is True
        ):
            return
        changed = set(getattr(form, "changed_data", ()) or ())
        if changed & _FILTER_OUTPUT_FIELDS:
            form.instance.invalidate_related_caches()

    @admin.display(description=_("Tokens Info"))
    def tokens_info(self, obj):
        return format_html("<span>{}</span>", format_number(obj.total_tokens))


core_admin_site.register(Filter, FilterAdmin)
