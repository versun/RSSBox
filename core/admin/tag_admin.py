from urllib.parse import quote
from django.contrib import admin
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from core.models import Tag
from core.admin import core_admin_site
from core.actions import tag_force_update
from utils.modelAdmin_utils import render_change_links


class TagAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "show_url",
        "show_filters",
        "last_updated",
    )
    search_fields = ["name", "slug"]
    readonly_fields = ["total_tokens", "last_updated", "etag", "show_url"]
    autocomplete_fields = [
        "filters",
    ]
    fields = ["name", "filters", "apply_feed_filters", "show_url", "last_updated"]
    actions = [tag_force_update]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("filters")

    def save_related(self, request, form, formsets, change):
        # The tag's filters M2M is written here; a tag whose filter set
        # changed renders a different merged feed, so its rendered cache
        # must be invalidated (apply_feed_filters bumps itself in Tag.save).
        super().save_related(request, form, formsets, change)
        if change and "filters" in (getattr(form, "changed_data", None) or ()):
            from core.models.filter import bump_cache_versions_on_commit

            bump_cache_versions_on_commit([("tag", form.instance.pk)])

    @admin.display(description=_("Filters"))
    def show_filters(self, obj):
        return render_change_links(obj.filters.all(), "admin:core_filter_change")

    @admin.display(description="URL")
    def show_url(self, obj):
        if obj.pk:
            slug = quote(obj.slug or "")
            return format_html(
                "<a href='{0}' target='_blank'>rss</a> | <a href='{1}' target='_blank'>json</a> | <a href='{2}' target='_blank'>preview</a>",
                f"/rss/tag/{slug}",
                f"/rss/tag/json/{slug}",
                f"/rss/tag/{slug}?format=html",
            )
        else:
            return "-"


core_admin_site.register(Tag, TagAdmin)
