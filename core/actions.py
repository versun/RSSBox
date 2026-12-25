import logging
import time
from email.utils import format_datetime
from django.utils import timezone

from django.contrib import admin, messages
from django.contrib.contenttypes.models import ContentType
from django.shortcuts import render, redirect
from django.http import HttpResponse
from django.db import IntegrityError, transaction
from django.utils.translation import gettext_lazy as _, ngettext
from django.conf import settings
from lxml import etree
from utils.modelAdmin_utils import (
    TRANSLATOR_AGENT_MODELS,
    get_translator_agent_choices,
)
from core.admin import core_admin_site
from core.models import (
    EntryTaskState,
    Feed,
    Filter,
    OpenAIAgent,
    Tag,
    TranslationChunkCache,
)
from core.tasks.task_manager import task_manager
from core.tasks.utils import reset_entry_task_states_queryset
from .management.commands.feed_updater import update_multiple_feeds
from core.cache import cache_tag
from core.models.filter import bump_cache_version

logger = logging.getLogger(__name__)


def _bump_feed_and_tag_caches(feed) -> None:
    bump_cache_version("rss", feed.pk)
    for tag_pk in feed.tags.values_list("pk", flat=True):
        bump_cache_version("tag", tag_pk)


def _notify_user(modeladmin, request, message, level=messages.INFO) -> None:
    if modeladmin is not None and request is not None:
        modeladmin.message_user(request, message, level=level, fail_silently=True)


@admin.action(description=_("Clean translated content"), permissions=["change"])
def clean_translated_content(modeladmin, request, queryset):
    for feed in queryset:
        # 更新该feed下所有entry的翻译相关字段为None或空字符串
        feed.entries.all().update(translated_title=None, translated_content=None)
        EntryTaskState.objects.filter(
            entry__feed=feed,
            stage__in=[EntryTaskState.STAGE_TITLE, EntryTaskState.STAGE_CONTENT],
        ).delete()
        TranslationChunkCache.objects.filter(
            entry__feed=feed,
            stage__in=[EntryTaskState.STAGE_TITLE, EntryTaskState.STAGE_CONTENT],
        ).delete()
        # Cleared translations change the rendered feed immediately; bump
        # so readers don't wait out the cache TTL for the original-only
        # output (and the tag merges that contain these entries).
        _bump_feed_and_tag_caches(feed)
    modeladmin.message_user(
        request,
        _("Successfully cleaned translated content for selected feeds."),
        messages.SUCCESS,
    )


@admin.action(description=_("Clean ai summary"), permissions=["change"])
def clean_ai_summary(modeladmin, request, queryset):
    for feed in queryset:
        feed.entries.all().update(ai_summary=None)
        EntryTaskState.objects.filter(
            entry__feed=feed,
            stage=EntryTaskState.STAGE_SUMMARY,
        ).delete()
        TranslationChunkCache.objects.filter(
            entry__feed=feed,
            stage=EntryTaskState.STAGE_SUMMARY,
        ).delete()
        _bump_feed_and_tag_caches(feed)
    modeladmin.message_user(
        request,
        _("Successfully cleaned ai summary for selected feeds."),
        messages.SUCCESS,
    )


@admin.action(description=_("Clean filter results"), permissions=["change"])
def clean_filter_results(modeladmin, request, queryset):
    for filter in queryset:
        filter.clear_ai_filter_cache_results()

    modeladmin.message_user(
        request,
        _("Successfully cleaned all filter results for selected filters."),
        messages.SUCCESS,
    )


def _generate_opml_feed(title_prefix, queryset, get_feed_url_func, filename_prefix):
    """
    生成OPML文件的通用函数

    Args:
        title_prefix (str): OPML标题前缀
        queryset (QuerySet): 要导出的数据集合
        get_feed_url_func (function): 获取feed URL的函数
        filename_prefix (str): 导出文件名前缀

    Returns:
        HttpResponse: 包含OPML文件的响应或错误响应
    """
    try:
        # 创建根元素 <opml> 并设置版本
        root = etree.Element("opml", version="2.0")

        # 创建头部 <head>
        head = etree.SubElement(root, "head")
        etree.SubElement(head, "title").text = f"{title_prefix} | RSSBox"
        etree.SubElement(head, "dateCreated").text = format_datetime(timezone.now())
        etree.SubElement(head, "ownerName").text = "RSSBox"

        # 创建主体 <body>
        body = etree.SubElement(root, "body")

        # 按分类组织订阅源
        categories = {}
        for feed in queryset:
            feed_tags = list(feed.tags.all()) or [
                None
            ]  # 如果没有tag，用None表示默认分类

            for tag in feed_tags:
                tag_name = tag.name if tag else "uncategorized"

                # 获取或创建分类大纲
                if tag_name not in categories:
                    tag_outline = etree.SubElement(
                        body, "outline", text=tag_name, title=tag_name
                    )
                    categories[tag_name] = tag_outline
                else:
                    tag_outline = categories[tag_name]

                # 获取feed URL
                feed_url = get_feed_url_func(feed)

                # 确保所有字段都是字符串，防止None值导致lxml错误
                feed_name = feed.name or "Untitled Feed"
                feed_url = feed_url or ""

                # 添加feed条目
                etree.SubElement(
                    tag_outline,
                    "outline",
                    {
                        "title": feed_name,
                        "text": feed_name,
                        "type": "rss",
                        "xmlUrl": feed_url,
                        "htmlUrl": feed_url,
                    },
                )

        # 生成XML内容
        xml_content = etree.tostring(
            root, encoding="utf-8", xml_declaration=True, pretty_print=True
        )

        # 创建HTTP响应
        response = HttpResponse(xml_content, content_type="application/xml")
        response["Content-Disposition"] = (
            f'attachment; filename="{filename_prefix}_feeds_from_rssbox.opml"'
        )
        return response

    except Exception as e:
        logger.error("OPML export error: %s", str(e), exc_info=True)
        return HttpResponse("An error occurred during OPML export", status=500)


@admin.action(description=_("Export selected original feeds as OPML"))
def export_original_feed_as_opml(modeladmin, request, queryset):
    """导出原始订阅源为OPML文件"""
    return _generate_opml_feed(
        title_prefix="Original Feeds",
        queryset=queryset,
        get_feed_url_func=lambda feed: feed.feed_url,
        filename_prefix="original",
    )


@admin.action(description=_("Export selected translated feeds as OPML"))
def export_translated_feed_as_opml(modeladmin, request, queryset):
    """导出翻译后的订阅源为OPML文件"""
    return _generate_opml_feed(
        title_prefix="Translated Feeds",
        queryset=queryset,
        get_feed_url_func=lambda feed: f"{settings.SITE_URL.rstrip('/')}/rss/{feed.slug}",
        filename_prefix="translated",
    )


@admin.action(description=_("Force update"), permissions=["change"])
def feed_force_update(modeladmin, request, queryset):
    logger.info("Call feed_force_update: %s", queryset)

    feeds = list(queryset)
    if not feeds:
        return

    with transaction.atomic():
        now = timezone.now()
        for instance in feeds:
            instance.fetch_status = None
            instance.translation_status = None
            instance.translation_started_at = now
            # Write back only the reset fields: a full save would clobber a
            # concurrent worker's token billing or log lines with the stale
            # in-memory copy this request loaded moments ago.
            instance.save(
                update_fields=[
                    "fetch_status",
                    "translation_status",
                    "translation_started_at",
                ]
            )
        # Manual force-update clears backoff/auto-pause so pending entries
        # can be retried, while respecting explicitly paused entries and
        # keeping chunk resume caches intact.
        reset_entry_task_states_queryset(
            EntryTaskState.objects.filter(entry__feed_id__in=[f.pk for f in feeds]),
            include_manual_pause=False,
            exclude_succeeded=True,
        )

    task_manager.submit_task(
        f"force_update_feeds_{time.time_ns()}", update_multiple_feeds, feeds
    )
    _notify_user(
        modeladmin,
        request,
        ngettext(
            "Queued %(count)d feed for update.",
            "Queued %(count)d feeds for update.",
            len(feeds),
        )
        % {"count": len(feeds)},
        messages.SUCCESS,
    )


@admin.action(description=_("Recombine related feeds."), permissions=["change"])
def tag_force_update(modeladmin, request, queryset):
    logger.info("Call tag_force_update: %s", queryset)

    tags = list(queryset)
    if not tags:
        return

    now = timezone.now()
    with transaction.atomic():
        for instance in tags:
            instance.last_updated = now
            instance.save(update_fields=["last_updated"])

    # Bump cache versions and submit workers only after the DB update commits.
    for instance in tags:
        bump_cache_version("tag", instance.pk)
        task_manager.submit_task(
            f"force_update_tag_{instance.slug}_xml",
            cache_tag,
            instance.slug,
            "t",
            "xml",
        )
        task_manager.submit_task(
            f"force_update_tag_{instance.slug}_json",
            cache_tag,
            instance.slug,
            "t",
            "json",
        )
    _notify_user(
        modeladmin,
        request,
        ngettext(
            "Queued %(count)d tag for update.",
            "Queued %(count)d tags for update.",
            len(tags),
        )
        % {"count": len(tags)},
        messages.SUCCESS,
    )


_UPDATE_FREQUENCY_CHOICES = (
    (5, "5 min"),
    (15, "15 min"),
    (30, "30 min"),
    (60, "hourly"),
    (1440, "daily"),
    (10080, "weekly"),
)
_VALID_UPDATE_FREQUENCIES = frozenset(val for val, _ in _UPDATE_FREQUENCY_CHOICES)


def _batch_bool(value):
    return value == "True"


def _batch_update_frequency(value):
    frequency = int(value)
    if frequency not in _VALID_UPDATE_FREQUENCIES:
        raise ValueError(
            f"update frequency must be one of {sorted(_VALID_UPDATE_FREQUENCIES)}"
        )
    return frequency


def _batch_summary_detail(value):
    detail = float(value)
    if not 0 <= detail <= 1:
        raise ValueError("summary detail must be between 0 and 1")
    return detail


def _batch_max_posts(value):
    max_posts = int(value)
    if max_posts < 0:
        raise ValueError("max posts must not be negative")
    return max_posts


# field -> (POST key holding the new value, parser)
_BATCH_SIMPLE_FIELDS = {
    "update_frequency": ("update_frequency_value", _batch_update_frequency),
    "max_posts": ("max_posts_value", _batch_max_posts),
    "target_language": ("target_language_value", str),
    "translation_display": ("translation_display_value", int),
    "summary_detail": ("summary_detail_value", _batch_summary_detail),
    "additional_prompt": ("additional_prompt_value", str),
    "fetch_article": ("fetch_article", _batch_bool),
    "translate_title": ("translate_title", _batch_bool),
    "translate_content": ("translate_content", _batch_bool),
    "summary": ("summary", _batch_bool),
}


_M2M_MODE_ALIASES = {
    "Keep": "Keep",
    "Replace": "Replace",
    "True": "Replace",
    "Change": "Replace",
    "Add": "Add",
    "Remove": "Remove",
    "Clear": "Clear",
}


def _parse_m2m_mode(post_data, field_name: str) -> str:
    raw_mode = post_data.get(field_name, "Keep")
    mode = _M2M_MODE_ALIASES.get(raw_mode)
    if mode is None:
        raise ValueError(f"Invalid {field_name} mode: {raw_mode}")
    return mode


def _apply_feed_batch_modify(post_data, queryset):
    def wants(field):
        return post_data.get(field, "Keep") != "Keep"

    update_fields = {}
    changed_field_count = 0
    for field, (value_field, parse) in _BATCH_SIMPLE_FIELDS.items():
        value = post_data.get(value_field)
        # An empty additional prompt is how the prompt gets cleared.
        if wants(field) and (value or field == "additional_prompt"):
            update_fields[field] = parse(value or "")
            changed_field_count += 1

    if wants("translator") and post_data.get("translator_value"):
        content_type_id, object_id = map(int, post_data["translator_value"].split(":"))
        allowed_translator_models = {
            ContentType.objects.get_for_model(model).id: model
            for model in TRANSLATOR_AGENT_MODELS
        }
        translator_model = allowed_translator_models.get(content_type_id)
        if translator_model is None:
            raise ValueError(
                "Selected translator is not a valid translator agent type."
            )
        if not translator_model.objects.filter(pk=object_id).exists():
            raise ValueError("Selected translator agent does not exist.")
        update_fields["translator_content_type_id"] = content_type_id
        update_fields["translator_object_id"] = object_id
        changed_field_count += 1

    if wants("summarizer") and post_data.get("summarizer_value"):
        update_fields["summarizer_id"] = int(post_data["summarizer_value"])
        changed_field_count += 1

    tags_mode = _parse_m2m_mode(post_data, "tags")
    tag_ids = (
        [int(pk) for pk in post_data.getlist("tags_value")]
        if tags_mode in ("Replace", "Add", "Remove")
        else []
    )
    apply_tags = tags_mode == "Clear" or bool(tag_ids)
    if apply_tags:
        changed_field_count += 1

    filter_mode = _parse_m2m_mode(post_data, "filter")
    filter_ids = (
        [int(pk) for pk in post_data.getlist("filter_value")]
        if filter_mode in ("Replace", "Add", "Remove")
        else []
    )
    apply_filters = filter_mode == "Clear" or bool(filter_ids)
    if apply_filters:
        changed_field_count += 1

    # Materialize selected feed PKs up front: the changelist queryset may be
    # filtered on a column or M2M being modified (e.g. tags or translate_title),
    # so re-evaluating queryset after mutations would silently drop feeds from
    # later updates and cache invalidation.
    feed_ids = list(queryset.values_list("pk", flat=True))
    if not feed_ids:
        return [], 0, 0
    target_qs = Feed.objects.filter(pk__in=feed_ids)
    feeds = list(target_qs)

    bump_targets: list[tuple[str, int]] = []

    if apply_tags:
        for feed in feeds:
            if tags_mode == "Replace":
                # The feeds leaving a tag change that tag's merged feed too —
                # bump old and new tags.
                affected_tag_pks = set(feed.tags.values_list("pk", flat=True)) | set(
                    tag_ids
                )
                feed.tags.set(tag_ids)
                bump_targets.extend(("tag", tag_pk) for tag_pk in affected_tag_pks)
            elif tags_mode == "Add":
                feed.tags.add(*tag_ids)
                bump_targets.extend(("tag", tag_pk) for tag_pk in tag_ids)
            elif tags_mode == "Remove":
                existing_tag_pks = set(feed.tags.values_list("pk", flat=True))
                removed_tag_pks = existing_tag_pks & set(tag_ids)
                feed.tags.remove(*tag_ids)
                bump_targets.extend(("tag", tag_pk) for tag_pk in removed_tag_pks)
            elif tags_mode == "Clear":
                old_tag_pks = set(feed.tags.values_list("pk", flat=True))
                feed.tags.clear()
                bump_targets.extend(("tag", tag_pk) for tag_pk in old_tag_pks)

    if apply_filters:
        for feed in feeds:
            if filter_mode == "Replace":
                feed.filters.set(filter_ids)
            elif filter_mode == "Add":
                feed.filters.add(*filter_ids)
            elif filter_mode == "Remove":
                feed.filters.remove(*filter_ids)
            elif filter_mode == "Clear":
                feed.filters.clear()
            bump_targets.append(("rss", feed.pk))
            bump_targets.extend(
                ("tag", tag_pk)
                for tag_pk in feed.tags.filter(
                    apply_feed_filters=True
                ).values_list("pk", flat=True)
            )

    if update_fields:
        target_qs.update(**update_fields)
        # These fields change what the rendered feeds output (display
        # mode, post window, translation options, frequency/TTL), so
        # the same invalidation as tag/filter reassignment applies.
        for feed in feeds:
            bump_targets.append(("rss", feed.pk))
            bump_targets.extend(
                ("tag", tag_pk) for tag_pk in feed.tags.values_list("pk", flat=True)
            )

    return list(dict.fromkeys(bump_targets)), len(feeds), changed_field_count


@admin.action(description=_("Batch modification"), permissions=["change"])
def feed_batch_modify(modeladmin, request, queryset):
    if "apply" in request.POST:
        logger.info("Apply feed_batch_modify")
        try:
            # All or nothing: a bad value must not leave half of the
            # requested changes applied, and cache versions only bump
            # after the transaction commits cleanly.
            with transaction.atomic():
                bump_targets, feed_count, changed_field_count = (
                    _apply_feed_batch_modify(request.POST, queryset)
                )
        except (ValueError, IntegrityError) as e:
            _notify_user(
                modeladmin,
                request,
                _("Batch modification failed, nothing was changed: %(error)s")
                % {"error": e},
                messages.ERROR,
            )
        else:
            for scope, key in bump_targets:
                bump_cache_version(scope, key)
            if changed_field_count == 0 or feed_count == 0:
                _notify_user(
                    modeladmin,
                    request,
                    _("No fields were modified."),
                    messages.INFO,
                )
            else:
                fields_label = ngettext(
                    "%(count)d field", "%(count)d fields", changed_field_count
                ) % {"count": changed_field_count}
                feeds_label = ngettext(
                    "%(count)d feed", "%(count)d feeds", feed_count
                ) % {"count": feed_count}
                _notify_user(
                    modeladmin,
                    request,
                    _("Successfully updated %(fields)s for %(feeds)s.")
                    % {"fields": fields_label, "feeds": feeds_label},
                    messages.SUCCESS,
                )
        return redirect(request.get_full_path())

    translator_choices = get_translator_agent_choices()
    # 为 summarizer 提供直接的选择项，格式为 (id, name)
    summary_engine_choices = [
        (str(agent.id), agent.name) for agent in OpenAIAgent.objects.filter(valid=True)
    ]
    filter_choices = [(f"{filter.id}", filter.name) for filter in Filter.objects.all()]
    tags_choices = [(f"{tag.id}", tag.name) for tag in Tag.objects.all()]
    return render(
        request,
        "admin/feed_batch_modify.html",
        context={
            **core_admin_site.each_context(request),
            "title": _("Batch modification"),
            "items": queryset,
            "translator_choices": translator_choices,
            "target_language_choices": settings.TRANSLATION_LANGUAGES,
            "summary_engine_choices": summary_engine_choices,
            "filter_choices": filter_choices,
            "tags_choices": tags_choices,
            "update_frequency_choices": list(_UPDATE_FREQUENCY_CHOICES),
        },
    )
