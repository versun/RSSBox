import hashlib
import logging
from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, transaction
from django.db.models import F
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _

from core.admin import core_admin_site
from core.management.commands.feed_updater import _try_acquire_feed_lock
from core.models import Entry, EntryTaskState, Feed, TranslationChunkCache
from core.models.filter import bump_cache_version, bump_cache_versions_on_commit
from core.tasks.summarize_feeds import summarize_feed
from core.tasks.task_manager import task_manager
from core.tasks.translate_feeds import translate_feed
from core.tasks.utils import (
    entry_stage_done_q,
    record_entry_stage_success,
    reset_entry_task_states,
    reset_entry_task_states_queryset,
)

logger = logging.getLogger(__name__)

# Causal execution order within a single per-feed lock:
# content may fetch full article text and invalidate ai_summary, so summary
# must always run after content.
_STAGE_ORDER = (
    EntryTaskState.STAGE_TITLE,
    EntryTaskState.STAGE_CONTENT,
    EntryTaskState.STAGE_SUMMARY,
)


def _feed_has_unpaused_pending_work(feed: Feed) -> bool:
    """True when the feed window still has unfinished, non-paused entries."""
    window_entries = list(
        feed.processable_entries.order_by("-pubdate", "-id")[
            : max(0, feed.max_posts)
        ].only(
            "pk",
            "original_title",
            "translated_title",
            "original_content",
            "translated_content",
            "ai_summary",
        )
    )
    if not window_entries:
        return False

    window_ids = [e.pk for e in window_entries]
    paused_pairs = set(
        EntryTaskState.objects.filter(
            entry_id__in=window_ids,
            status=EntryTaskState.STATUS_PAUSED,
        ).values_list("entry_id", "stage")
    )

    for entry in window_entries:
        if (
            feed.translate_title
            and not entry.translated_title
            and (entry.original_title or "").strip()
            and (entry.pk, EntryTaskState.STAGE_TITLE) not in paused_pairs
        ):
            return True
        if (
            feed.translate_content
            and not entry.translated_content
            and (entry.original_content or feed.fetch_article)
            and (entry.pk, EntryTaskState.STAGE_CONTENT) not in paused_pairs
        ):
            return True
        if (
            feed.summary
            and entry.ai_summary is None
            and (entry.pk, EntryTaskState.STAGE_SUMMARY) not in paused_pairs
        ):
            return True
    return False


def retry_feed_entry_stages(
    feed_id: int, stage_entries: dict[str, list[int]]
) -> bool:
    """Worker entrypoint for retrying one or more stages of a feed sequentially
    under a single per-feed lock in causal order (title -> content -> summary)."""
    close_old_connections()
    feed_lock = None
    try:
        feed = Feed.objects.filter(pk=feed_id).first()
        if feed is None:
            logger.warning("Skip single-entry retry: feed %s not found", feed_id)
            return False

        feed_lock = _try_acquire_feed_lock(feed)
        if feed_lock is None:
            logger.info(
                "Skipping single-entry retry for feed %s: another process "
                "is already updating this feed",
                feed_id,
            )
            return False

        original_log = feed.log
        original_status = feed.translation_status
        saved = False
        all_ok = True
        ran_any = False

        for stage in _STAGE_ORDER:
            entry_ids = stage_entries.get(stage)
            if not entry_ids:
                continue
            sorted_ids = sorted(set(entry_ids))
            if stage in (EntryTaskState.STAGE_TITLE, EntryTaskState.STAGE_CONTENT):
                ran_any = True
                stage_saved = bool(
                    translate_feed(feed, target_field=stage, entry_ids=sorted_ids)
                )
                saved = saved or stage_saved
                if feed.translation_status is False:
                    all_ok = False
            elif stage == EntryTaskState.STAGE_SUMMARY and feed.summarizer:
                pending_ids = list(
                    Entry.objects.filter(
                        pk__in=sorted_ids, feed=feed, ai_summary__isnull=True
                    ).values_list("pk", flat=True)
                )
                if pending_ids:
                    ran_any = True
                    stage_ok = summarize_feed(
                        feed,
                        min_chunk_size=feed.summarizer.min_size(),
                        max_chunk_size=feed.summarizer.max_size(),
                        max_context_tokens=feed.summarizer.max_tokens,
                        entry_ids=pending_ids,
                    )
                    if not stage_ok:
                        all_ok = False
                    stage_saved = Entry.objects.filter(
                        pk__in=pending_ids, ai_summary__isnull=False
                    ).exists()
                    saved = saved or stage_saved

        update_fields = []
        if saved:
            feed.last_translate = timezone.now()
            update_fields.append("last_translate")

        if ran_any:
            if not all_ok:
                new_status = False
            elif (
                feed.translate_title or feed.translate_content or feed.summary
            ) and not _feed_has_unpaused_pending_work(feed):
                new_status = True
            else:
                new_status = original_status
            if new_status != original_status:
                feed.translation_status = new_status
                update_fields.append("translation_status")
            else:
                # Restore original in-memory value if translate_feed mutated it
                # without us intending to persist a change.
                feed.translation_status = original_status

        if feed.log != original_log:
            update_fields.append("log")
        if update_fields:
            feed.save(update_fields=update_fields)

        if saved:
            bump_cache_version("rss", feed.pk)
            for tag_pk in feed.tags.values_list("pk", flat=True):
                bump_cache_version("tag", tag_pk)
        return saved
    finally:
        if feed_lock is not None:
            feed_lock.close()
        close_old_connections()


def retry_single_entry_stage(feed_id: int, entry_ids: list[int], stage: str) -> bool:
    """Single-stage convenience wrapper around ``retry_feed_entry_stages``."""
    return retry_feed_entry_stages(feed_id, {stage: entry_ids})


@admin.action(description=_("Pause selected entry tasks"), permissions=["change"])
def pause_entry_tasks(modeladmin, request, queryset):
    updated = queryset.update(
        status=EntryTaskState.STATUS_PAUSED,
        paused_manually=True,
        next_retry_at=None,
        updated_at=timezone.now(),
    )
    modeladmin.message_user(
        request,
        _("Paused %(count)d entry task(s).") % {"count": updated},
        messages.SUCCESS,
    )


@admin.action(
    description=_("Resume selected entry tasks (reset retry budget)"),
    permissions=["change"],
)
def resume_entry_tasks(modeladmin, request, queryset):
    updated = reset_entry_task_states_queryset(queryset, include_manual_pause=True)
    modeladmin.message_user(
        request,
        _("Resumed %(count)d entry task(s). They will run on the next cycle.")
        % {"count": updated},
        messages.SUCCESS,
    )


@admin.action(description=_("Retry selected entry tasks now"), permissions=["change"])
def retry_entry_tasks_now(modeladmin, request, queryset):
    ids = list(queryset.values_list("pk", flat=True))
    if not ids:
        return
    selected = EntryTaskState.objects.filter(pk__in=ids)
    reset_entry_task_states_queryset(selected, include_manual_pause=True)
    # Stages that already have results were just marked succeeded; don't
    # spend a worker on them.
    items = list(selected.exclude(entry_stage_done_q()).select_related("entry__feed"))
    if not items:
        return

    # Group by feed_id (matching the per-feed flock granularity) so retrying
    # multiple stages of the same feed runs sequentially under one lock instead
    # of racing on the non-blocking flock and silently dropping sibling stages.
    grouped_by_feed: dict[int, dict[str, list[int]]] = {}
    for item in items:
        stage_map = grouped_by_feed.setdefault(item.entry.feed_id, {})
        stage_map.setdefault(item.stage, []).append(item.entry_id)

    submissions: list[tuple[str, int, dict[str, list[int]]]] = []
    for feed_id, stage_map in grouped_by_feed.items():
        normalized = {
            stage: sorted(set(stage_map[stage]))
            for stage in _STAGE_ORDER
            if stage in stage_map
        }
        sig_parts = [
            f"{stage}:{','.join(map(str, eids))}"
            for stage, eids in normalized.items()
        ]
        sig = "|".join(sig_parts)
        digest = hashlib.sha256(sig.encode()).hexdigest()[:12]
        task_name = f"retry_feed_entries_{feed_id}_{digest}"
        submissions.append((task_name, feed_id, normalized))

    def _submit_all():
        for task_name, feed_id, normalized in submissions:
            task_manager.submit_task(
                task_name, retry_feed_entry_stages, feed_id, normalized
            )

    transaction.on_commit(_submit_all)

    modeladmin.message_user(
        request,
        _("Submitted immediate retry for %(count)d entry task(s).")
        % {"count": len(items)},
        messages.SUCCESS,
    )


class EntryTaskStateAdmin(admin.ModelAdmin):
    list_display = [
        "entry_link",
        "feed_link",
        "stage",
        "status",
        "attempt_count",
        "last_error_type",
        "next_retry_at",
        "estimated_unbilled_tokens",
        "paused_manually",
        "updated_at",
    ]
    list_filter = [
        "status",
        "stage",
        "last_error_type",
        "paused_manually",
        "entry__feed",
    ]
    search_fields = [
        "entry__original_title",
        "entry__link",
        "entry__feed__name",
        "last_error",
    ]
    readonly_fields = [
        "entry",
        "stage",
        "attempt_count",
        "last_error_type",
        "last_error",
        "last_attempt_at",
        "estimated_unbilled_tokens",
        "updated_at",
    ]
    actions = [pause_entry_tasks, resume_entry_tasks, retry_entry_tasks_now]
    list_select_related = ["entry", "entry__feed"]
    list_per_page = 30

    def has_add_permission(self, request):
        return False

    @admin.display(description=_("Entry"), ordering="entry__original_title")
    def entry_link(self, obj):
        title = obj.entry.original_title or f"Entry #{obj.entry_id}"
        link = (obj.entry.link or "").strip()
        if link.startswith(("http://", "https://")):
            return format_html(
                "<a href='{}' target='_blank' rel='noopener noreferrer'>#{} {}</a>",
                link,
                obj.entry_id,
                title[:80],
            )
        return f"#{obj.entry_id} {title[:80]}"

    @admin.display(description=_("Feed"), ordering="entry__feed__name")
    def feed_link(self, obj):
        feed = obj.entry.feed
        url = reverse("admin:core_feed_change", args=[feed.pk])
        return format_html("<a href='{}'>{}</a>", url, feed.name or feed.feed_url)


core_admin_site.register(EntryTaskState, EntryTaskStateAdmin)


_STAGE_FIELDS = {
    EntryTaskState.STAGE_TITLE: "translated_title",
    EntryTaskState.STAGE_CONTENT: "translated_content",
    EntryTaskState.STAGE_SUMMARY: "ai_summary",
}


def _bump_feed_caches(feeds) -> None:
    targets = []
    for feed in feeds:
        targets.append(("rss", feed.pk))
        targets.extend(("tag", pk) for pk in feed.tags.values_list("pk", flat=True))
    bump_cache_versions_on_commit(targets)


def _redoable_stages(feed: Feed) -> list[str]:
    """Stages the pipeline would run again for this feed.

    A result whose stage is off (or has no engine) is never rebuilt, so a
    redo must leave it alone: a digest entry keeps its whole body in
    ``ai_summary`` while its feed runs no stage at all.
    """
    has_translator = feed.translator is not None
    enabled = {
        EntryTaskState.STAGE_TITLE: feed.translate_title and has_translator,
        EntryTaskState.STAGE_CONTENT: feed.translate_content and has_translator,
        EntryTaskState.STAGE_SUMMARY: feed.summary and feed.summarizer_id is not None,
    }
    return [stage for stage in _STAGE_ORDER if enabled[stage]]


def _redo_plan(queryset) -> tuple[list[tuple[Feed, list[int], list[str]]], int]:
    """Group the selection per feed; count the entries nothing would rebuild."""
    entry_ids_by_feed: dict[int, list[int]] = {}
    for entry_id, feed_id in queryset.values_list("pk", "feed_id"):
        entry_ids_by_feed.setdefault(feed_id, []).append(entry_id)

    plan = []
    skipped = 0
    for feed in Feed.objects.filter(pk__in=entry_ids_by_feed).order_by("name", "pk"):
        selected_ids = entry_ids_by_feed[feed.pk]
        stages = _redoable_stages(feed)
        # Workers only pick up processable entries; the rest would stay empty.
        entry_ids = (
            sorted(
                feed.processable_entries.filter(pk__in=selected_ids).values_list(
                    "pk", flat=True
                )
            )
            if stages
            else []
        )
        skipped += len(selected_ids) - len(entry_ids)
        if entry_ids:
            plan.append((feed, entry_ids, stages))
    return plan, skipped


def _clear_for_redo(plan) -> None:
    now = timezone.now()
    with transaction.atomic():
        for _feed, entry_ids, stages in plan:
            rows = Entry.objects.filter(pk__in=entry_ids)
            if EntryTaskState.STAGE_CONTENT in stages:
                # Only the content stage fetches articles, so only it may
                # discard one. The feed summary is the upstream text still
                # stored; the next feed fetch brings the real payload back.
                fetched = rows.filter(article_fetched=True)
                fetched.exclude(original_summary__isnull=True).exclude(
                    original_summary=""
                ).update(original_content=F("original_summary"), updated=now)
                fetched.update(
                    source_hash=Entry.SOURCE_HASH_UNKNOWN, article_fetched=False
                )
            rows.update(**{_STAGE_FIELDS[stage]: None for stage in stages})
            EntryTaskState.objects.filter(
                entry_id__in=entry_ids, stage__in=stages
            ).delete()
            TranslationChunkCache.objects.filter(
                entry_id__in=entry_ids, stage__in=stages
            ).delete()


@admin.action(
    description=_("Clear translations and redo selected entries"),
    permissions=["change"],
)
def redo_entries(modeladmin, request, queryset):
    """Clear what each feed's enabled stages produced and queue them again."""
    plan, skipped = _redo_plan(queryset)

    if request.POST.get("post") != "yes":
        stage_labels = dict(EntryTaskState.STAGE_CHOICES)
        context = {
            **modeladmin.admin_site.each_context(request),
            "title": _("Are you sure?"),
            "opts": modeladmin.model._meta,
            "groups": [
                {
                    "feed": feed.name or feed.feed_url,
                    "count": len(entry_ids),
                    "stages": [stage_labels[stage] for stage in stages],
                }
                for feed, entry_ids, stages in plan
            ],
            "skipped": skipped,
            "selected_ids": list(queryset.values_list("pk", flat=True)),
            "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(
            request, "admin/core/entry/redo_confirmation.html", context
        )

    if plan:
        _clear_for_redo(plan)

        submissions = []
        for feed, entry_ids, stages in plan:
            signature = f"{','.join(stages)}:{','.join(map(str, entry_ids))}"
            digest = hashlib.sha256(signature.encode()).hexdigest()[:12]
            submissions.append(
                (
                    f"redo_feed_entries_{feed.pk}_{digest}",
                    feed.pk,
                    {stage: entry_ids for stage in stages},
                )
            )

        def _submit_all():
            for task_name, feed_id, stage_entries in submissions:
                task_manager.submit_task(
                    task_name, retry_feed_entry_stages, feed_id, stage_entries
                )

        transaction.on_commit(_submit_all)
        _bump_feed_caches([feed for feed, _entry_ids, _stages in plan])

    redone = sum(len(entry_ids) for _feed, entry_ids, _stages in plan)
    if redone:
        modeladmin.message_user(
            request,
            _("Reset %(count)d entries and submitted them for reprocessing.")
            % {"count": redone},
            messages.SUCCESS,
        )
    if skipped:
        modeladmin.message_user(
            request,
            _(
                "Left %(count)d entries untouched: no enabled stage of their "
                "feed would process them again."
            )
            % {"count": skipped},
            messages.WARNING,
        )


class _NormalizedCharField(forms.CharField):
    """CharField that normalizes browser CRLF line endings without stripping.

    HTML ``<textarea>`` submissions always encode newlines as ``\\r\\n`` while
    database rows store ``\\n``. Normalizing in ``to_python`` keeps untouched
    multi-line fields out of ``form.changed_data`` so ``save_model`` never
    overwrites concurrent worker columns.
    """

    def to_python(self, value):
        value = super().to_python(value)
        if value:
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        return value


class EntryCorrectionForm(forms.ModelForm):
    # Rows written before the rejection feature can hold titles far beyond
    # the model's max_length=255 (SQLite never enforced it). Validating that
    # limit here would reject the whole correction while the over-long value
    # merely passes through unchanged, making such entries impossible to fix.
    # strip=False on all three: the form's default stripping would make an
    # untouched value whose only difference is trailing whitespace look
    # changed, and a correction should store exactly what was typed. The
    # whitespace-only clearing logic lives in save_model either way.
    translated_title = _NormalizedCharField(required=False, strip=False)
    translated_content = _NormalizedCharField(
        required=False, strip=False, widget=forms.Textarea
    )
    ai_summary = _NormalizedCharField(
        required=False, strip=False, widget=forms.Textarea
    )

    class Meta:
        model = Entry
        fields = ["translated_title", "translated_content", "ai_summary"]

    def _get_validation_exclusions(self):
        # A ModelForm also re-validates the instance in _post_clean, where
        # the model field's own max_length validator would fire regardless
        # of the relaxed form field above.
        exclusions = super()._get_validation_exclusions()
        exclusions.add("translated_title")
        return exclusions


class EntryAdmin(admin.ModelAdmin):
    form = EntryCorrectionForm
    list_display = [
        "entry_title",
        "translated_title_short",
        "feed_link",
        "has_translated_content",
        "has_summary",
        "article_fetched",
        "pubdate",
    ]
    list_filter = ["article_fetched", "feed"]
    search_fields = ["original_title", "translated_title", "link"]
    fields = [
        "feed",
        "link",
        "pubdate",
        "original_title",
        "translated_title",
        "original_content",
        "translated_content",
        "original_summary",
        "ai_summary",
        "article_fetched",
    ]
    readonly_fields = [
        "feed",
        "link",
        "pubdate",
        "original_title",
        "original_content",
        "original_summary",
        "article_fetched",
    ]
    actions = [redo_entries]
    list_select_related = ["feed"]
    list_per_page = 30
    ordering = ["-pubdate", "-id"]

    def has_add_permission(self, request):
        return False

    # Do not override has_delete_permission to False: Django's get_deleted_objects
    # checks it on registered related models during cascade deletion, which would
    # block even superusers from deleting a Feed that has Entry rows. Instead,
    # block direct deletion on EntryAdmin itself.
    def delete_view(self, request, object_id, extra_context=None):
        raise PermissionDenied

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        context["show_delete"] = False
        return super().render_change_form(
            request, context, add=add, change=change, form_url=form_url, obj=obj
        )

    def save_model(self, request, obj, form, change):
        changed = [
            field for field in _STAGE_FIELDS.values() if field in form.changed_data
        ]
        if not changed:
            return
        # An emptied (or whitespace-only) field means "redo this stage", which
        # workers only do for NULL summaries.
        for field in changed:
            if not (getattr(obj, field) or "").strip():
                setattr(obj, field, None)
        # A worker may be writing the other columns of this row right now.
        obj.save(update_fields=changed)
        for stage, field in _STAGE_FIELDS.items():
            if field not in changed:
                continue
            if getattr(obj, field):
                record_entry_stage_success(obj, stage)
            else:
                reset_entry_task_states(
                    [obj.pk], stages=[stage], include_manual_pause=True
                )
        _bump_feed_caches([obj.feed])

    @admin.display(description=_("Entry"), ordering="original_title")
    def entry_title(self, obj):
        return Truncator(obj.original_title or f"Entry #{obj.pk}").chars(80)

    @admin.display(description=_("Translated title"), ordering="translated_title")
    def translated_title_short(self, obj):
        return Truncator(obj.translated_title or "").chars(80)

    @admin.display(description=_("Feed"), ordering="feed__name")
    def feed_link(self, obj):
        url = reverse("admin:core_feed_change", args=[obj.feed_id])
        return format_html(
            "<a href='{}'>{}</a>", url, obj.feed.name or obj.feed.feed_url
        )

    @admin.display(description=_("Content translated"), boolean=True)
    def has_translated_content(self, obj):
        return bool(obj.translated_content)

    @admin.display(description=_("Summarized"), boolean=True)
    def has_summary(self, obj):
        return obj.ai_summary is not None


core_admin_site.register(Entry, EntryAdmin)
