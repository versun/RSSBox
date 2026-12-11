import json
import logging

import httpx
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import DatabaseError, models, transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from django_tagulous.models import TagField

from config import settings
from utils import text_handler
from utils.decisions_client import (
    DEFAULT_CHOICE_INSTRUCTIONS,
    DEFAULT_NOUL_CRITERIA_FALSE,
    DEFAULT_NOUL_CRITERIA_TRUE,
    DEFAULT_QUESTION_ID,
    DEFAULT_SCORE_INSTRUCTIONS,
    QUESTION_TYPE_CHOICE,
    QUESTION_TYPE_NOUL,
    QUESTION_TYPE_SCORE,
    VALID_QUESTION_TYPES,
    is_real_number,
    validate_choice_criteria,
    validate_finite_float,
    validate_instructions_template,
    validate_question_id,
    validate_score_criteria,
    validate_state_template,
)

logger = logging.getLogger(__name__)

# How long a failed/pending AI filter decision is trusted before retrying.
# Prevents every request (or every cache miss) from calling the provider again.
AI_FILTER_RETRY_SECONDS = 300

# Prefix for the per-(scope, key) feed/tag output invalidation counters.
_CACHE_VERSIONS_KEY = "rssbox_cache_version"


class Filter(models.Model):
    INCLUDE = True
    EXCLUDE = False
    OPERATION_CHOICES = (
        (INCLUDE, _("Include - Only show items containing these keywords")),
        (EXCLUDE, _("Exclude - Hide items containing these keywords")),
    )
    KEYWORD_ONLY = 0
    AI_ONLY = 1
    BOTH = 2
    FILTER_METHOD_CHOICES = (
        (KEYWORD_ONLY, _("Keyword Only")),
        (AI_ONLY, _("AI Only")),
        (BOTH, _("Both Keyword and AI (First Keyword, then AI)")),
    )

    DECISION_NOUL = QUESTION_TYPE_NOUL
    DECISION_CHOICE = QUESTION_TYPE_CHOICE
    DECISION_SCORE = QUESTION_TYPE_SCORE
    DECISION_QUESTION_TYPE_CHOICES = (
        (DECISION_NOUL, _("Yes / No probability (noul)")),
        (DECISION_CHOICE, _("Multiple choice (choice)")),
        (DECISION_SCORE, _("Ordered rubric score (score)")),
    )

    name = models.CharField(
        _("Name"),
        max_length=255,
        blank=True,
        null=True,
    )
    keywords = TagField(
        verbose_name=_("Keywords"),
        blank=True,
        help_text=_("Keywords to filter entries. "),
    )

    agent = models.ForeignKey(
        "OpenAIAgent",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="filters",
        verbose_name=_("AI Agent"),
        help_text=_("Select a valid OpenAI agent for filtering"),
    )
    decisions_agent = models.ForeignKey(
        "DecisionsAgent",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="filters",
        verbose_name=_("Decisions Agent"),
        help_text=_(
            "Select a valid Decisions (System One) agent for filtering "
            "(mutually exclusive with OpenAI Agent)"
        ),
    )
    filter_prompt = models.TextField(
        _("Filter Prompt"),
        blank=True,
        null=True,
        default=settings.default_filter_prompt,
        help_text=_(
            "Instructions for the AI agent. For Decisions (noul) agents, "
            "true means keep/pass; leaving the default OpenAI prompt unchanged "
            "automatically uses the built-in positive Decisions prompt."
        ),
    )
    decision_question_type = models.CharField(
        _("Question Type"),
        max_length=16,
        choices=DECISION_QUESTION_TYPE_CHOICES,
        blank=True,
        default=DECISION_NOUL,
        help_text=_("System One question type used by Decisions Agent."),
    )
    decision_question_id = models.CharField(
        _("Question ID"),
        max_length=64,
        blank=True,
        default=DEFAULT_QUESTION_ID,
        help_text=_(
            "Wire-level question key sent to the Decisions API "
            "(defaults to 'filter_decision')."
        ),
    )
    decision_criteria_true = models.TextField(
        _("Criteria: True (noul)"),
        blank=True,
        default="",
        help_text=_(
            "Optional description of when an entry should pass (used by noul)."
        ),
    )
    decision_criteria_false = models.TextField(
        _("Criteria: False (noul)"),
        blank=True,
        default="",
        help_text=_(
            "Optional description of when an entry should be blocked (used by noul)."
        ),
    )
    decision_criteria_json = models.JSONField(
        _("Criteria JSON (choice / score)"),
        null=True,
        blank=True,
        default=None,
        help_text=_(
            'For choice: JSON object {"keep": "...", "drop": "..."} or list of options. '
            'For score: ordered JSON list of rubric levels, e.g. ["Low", "Medium", "High"].'
        ),
    )
    decision_threshold = models.FloatField(
        _("Pass Threshold (noul / choice)"),
        null=True,
        blank=True,
        default=0.5,
        help_text=_(
            "Minimum probability (0.0 to 1.0) required to pass. Required for noul; "
            "optional for choice (when set, compares P(positive choice) >= threshold; "
            "when blank, passes when the top choice matches Positive Choice)."
        ),
    )
    decision_positive_choice = models.CharField(
        _("Positive Choice (choice)"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("Option key from Criteria JSON that marks an entry as passed."),
    )
    decision_score_threshold = models.FloatField(
        _("Score Threshold (score)"),
        null=True,
        blank=True,
        default=None,
        help_text=_(
            "Minimum score required to pass (required when Question Type is score)."
        ),
    )
    decision_state_template = models.TextField(
        _("State Template"),
        blank=True,
        default="",
        help_text=_(
            "Optional template for the decision state. Supports {text}, {link}, "
            "{original_title}, {original_content}, {translated_title}, {translated_content}. "
            "Leave blank to send selected entry fields directly."
        ),
    )
    decision_instructions_template = models.TextField(
        _("Instructions Template"),
        blank=True,
        default="",
        help_text=_(
            "Optional wrapper template around Filter Prompt. Must include {instruction} if set."
        ),
    )

    filter_method = models.PositiveSmallIntegerField(
        _("Filter Method"),
        choices=FILTER_METHOD_CHOICES,
        default=KEYWORD_ONLY,
        help_text=_("Choose which filtering method to apply"),
    )
    operation = models.BooleanField(
        choices=OPERATION_CHOICES,
        default=EXCLUDE,
        help_text=_("Action to take on matching keywords."),
    )

    filter_original_title = models.BooleanField(
        default=True,
        help_text="Apply filter to the original title of the entry.",
    )
    filter_original_content = models.BooleanField(
        default=True,
        help_text="Apply filter to the content of the entry.",
    )
    filter_translated_title = models.BooleanField(
        default=False,
        help_text="Apply filter to the translated title of the entry.",
    )
    filter_translated_content = models.BooleanField(
        default=False,
        help_text="Apply filter to the translated content of the entry.",
    )
    filter_link = models.BooleanField(
        default=False,
        help_text="Apply filter to the link (URL) of the entry.",
    )
    skip_processing = models.BooleanField(
        _("Skip translation and summary"),
        default=False,
        help_text=_(
            "Entries hidden by the keywords of this filter are also left out of "
            "article fetching, translation and summary, so they cost nothing. "
            "Only applies to filters attached to a feed; a tag that does not "
            "apply feed filters still lists these entries, untranslated."
        ),
    )
    total_tokens = models.PositiveIntegerField(_("Tokens Cost"), default=0)

    def __str__(self):
        return f"{self.name}"

    class Meta:
        verbose_name = _("Filter")
        verbose_name_plural = _("Filter")
        constraints = [
            models.CheckConstraint(
                condition=~(
                    models.Q(agent__isnull=False)
                    & models.Q(decisions_agent__isnull=False)
                ),
                name="filter_single_ai_agent",
            ),
        ]

    @property
    def has_ai_agent(self) -> bool:
        return bool(self.agent_id or self.decisions_agent_id)

    @property
    def active_ai_agent(self):
        if self.decisions_agent_id:
            return self.decisions_agent
        return self.agent

    def clean(self):
        super().clean()
        errors = {}

        if self.agent_id and self.decisions_agent_id:
            errors["decisions_agent"] = _(
                "Choose either an OpenAI Agent or a Decisions Agent, not both."
            )

        qtype = (self.decision_question_type or self.DECISION_NOUL).strip()
        if qtype not in VALID_QUESTION_TYPES:
            errors["decision_question_type"] = _("Invalid decision question type.")
        else:
            self.decision_question_type = qtype

        try:
            self.decision_question_id = validate_question_id(self.decision_question_id)
        except ValueError as exc:
            errors["decision_question_id"] = str(exc)

        if self.decision_threshold is None:
            if self.decisions_agent_id and qtype == self.DECISION_NOUL:
                errors["decision_threshold"] = _(
                    "Pass threshold is required for noul questions."
                )
        else:
            try:
                self.decision_threshold = validate_finite_float(
                    self.decision_threshold,
                    field_name="Pass threshold",
                    min_value=0.0,
                    max_value=1.0,
                )
            except ValueError as exc:
                errors["decision_threshold"] = str(exc)

        if self.decision_score_threshold is not None:
            try:
                self.decision_score_threshold = validate_finite_float(
                    self.decision_score_threshold,
                    field_name="Score threshold",
                    min_value=0.0,
                    min_exclusive=True,
                )
            except ValueError as exc:
                errors["decision_score_threshold"] = str(exc)

        try:
            validate_state_template(self.decision_state_template)
        except ValueError as exc:
            errors["decision_state_template"] = str(exc)

        try:
            validate_instructions_template(self.decision_instructions_template)
        except ValueError as exc:
            errors["decision_instructions_template"] = str(exc)

        if self.decisions_agent_id:
            if qtype == self.DECISION_CHOICE:
                try:
                    normalized_choice = validate_choice_criteria(
                        self.decision_criteria_json
                    )
                except ValueError as exc:
                    errors["decision_criteria_json"] = str(exc)
                    normalized_choice = None

                pos = (self.decision_positive_choice or "").strip()
                self.decision_positive_choice = pos
                if not pos:
                    errors["decision_positive_choice"] = _(
                        "Positive choice is required when Question Type is choice."
                    )
                elif normalized_choice is not None and pos not in normalized_choice:
                    errors["decision_positive_choice"] = _(
                        "Positive choice must match one of the option keys in Criteria JSON."
                    )
            elif qtype == self.DECISION_SCORE:
                try:
                    normalized_rubric = validate_score_criteria(
                        self.decision_criteria_json
                    )
                except ValueError as exc:
                    errors["decision_criteria_json"] = str(exc)
                    normalized_rubric = None

                if self.decision_score_threshold is None:
                    errors["decision_score_threshold"] = _(
                        "Score threshold is required when Question Type is score."
                    )
                elif (
                    normalized_rubric is not None
                    and "decision_score_threshold" not in errors
                    and self.decision_score_threshold > float(len(normalized_rubric))
                ):
                    errors["decision_score_threshold"] = _(
                        "Score threshold must be at most the number of rubric levels (%(max)d)."
                    ) % {"max": len(normalized_rubric)}

        if errors:
            raise ValidationError(errors)

    def _resolve_decisions_prompt_and_criteria(self, question_type: str):
        """Resolve prompt and noul criteria with safe question-type defaults.

        ``settings.default_filter_prompt`` is written with negative exclusion
        wording ("Discard if...") for OpenAI chat completions. When a filter
        uses a DecisionsAgent and leaves ``filter_prompt`` blank or unchanged
        at that OpenAI default, substitute a neutral/positive prompt matched to
        ``question_type`` (``noul``, ``choice``, or ``score``).
        """
        raw_prompt = (
            (self.filter_prompt or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        )
        default_openai_prompt = (
            (settings.default_filter_prompt or "")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .strip()
        )
        if not raw_prompt or raw_prompt == default_openai_prompt:
            if question_type == self.DECISION_CHOICE:
                prompt = DEFAULT_CHOICE_INSTRUCTIONS
            elif question_type == self.DECISION_SCORE:
                prompt = DEFAULT_SCORE_INSTRUCTIONS
            else:
                prompt = settings.default_decisions_filter_prompt
        else:
            prompt = self.filter_prompt

        criteria_true = (self.decision_criteria_true or "").strip()
        criteria_false = (self.decision_criteria_false or "").strip()
        if (
            question_type == self.DECISION_NOUL
            and not criteria_true
            and not criteria_false
        ):
            criteria_true = DEFAULT_NOUL_CRITERIA_TRUE
            criteria_false = DEFAULT_NOUL_CRITERIA_FALSE
        return prompt, criteria_true, criteria_false

    def _resolve_cached_decision(self, result):
        """Derive effective pass/block from a stored FilterResult without calling the API.

        For DecisionsAgent filters, changing threshold / score_threshold / positive_choice
        re-evaluates previously scored entries at zero API cost as long as the stored
        result was produced by the same question type.
        """
        if (
            self.decisions_agent_id
            and result.question_type
            and result.question_type == self.decision_question_type
        ):
            if (
                self.decision_question_type == self.DECISION_NOUL
                and is_real_number(result.score)
                and is_real_number(self.decision_threshold)
            ):
                return float(result.score) >= float(self.decision_threshold)
            if (
                self.decision_question_type == self.DECISION_SCORE
                and is_real_number(result.score)
                and is_real_number(self.decision_score_threshold)
            ):
                return float(result.score) >= float(self.decision_score_threshold)
            if (
                self.decision_question_type == self.DECISION_CHOICE
                and self.decision_positive_choice
            ):
                probs = (
                    result.probabilities
                    if isinstance(result.probabilities, dict)
                    else None
                )
                if is_real_number(self.decision_threshold):
                    if probs and self.decision_positive_choice in probs:
                        candidate = probs[self.decision_positive_choice]
                        if is_real_number(candidate):
                            return float(candidate) >= float(self.decision_threshold)
                    if (
                        probs is None
                        and is_real_number(result.score)
                        and result.choice == self.decision_positive_choice
                    ):
                        return float(result.score) >= float(self.decision_threshold)
                elif result.choice:
                    return result.choice == self.decision_positive_choice
        return result.passed

    def reapply_decision_threshold(self) -> int:
        """Sync persisted ``FilterResult.passed`` from stored score/choice at zero API cost.

        Uses ``QuerySet.update()`` / ``bulk_update()`` so ``last_updated`` is preserved
        and no API re-evaluation is triggered.
        """
        if not self.pk or not self.decisions_agent_id:
            return 0

        updated = 0
        base_qs = FilterResult.objects.filter(
            filter=self, question_type=self.decision_question_type
        )
        if self.decision_question_type == self.DECISION_NOUL and is_real_number(
            self.decision_threshold
        ):
            scored = base_qs.filter(score__isnull=False)
            updated += (
                scored.filter(score__gte=self.decision_threshold)
                .exclude(passed=True)
                .update(passed=True)
            )
            updated += (
                scored.filter(score__lt=self.decision_threshold)
                .exclude(passed=False)
                .update(passed=False)
            )
        elif self.decision_question_type == self.DECISION_SCORE and is_real_number(
            self.decision_score_threshold
        ):
            scored = base_qs.filter(score__isnull=False)
            updated += (
                scored.filter(score__gte=self.decision_score_threshold)
                .exclude(passed=True)
                .update(passed=True)
            )
            updated += (
                scored.filter(score__lt=self.decision_score_threshold)
                .exclude(passed=False)
                .update(passed=False)
            )
        elif (
            self.decision_question_type == self.DECISION_CHOICE
            and self.decision_positive_choice
        ):
            to_update = []
            for row in base_qs.only(
                "id", "passed", "score", "choice", "probabilities", "question_type"
            ):
                new_passed = self._resolve_cached_decision(row)
                if isinstance(row.probabilities, dict):
                    cand = row.probabilities.get(self.decision_positive_choice)
                    new_score = float(cand) if is_real_number(cand) else None
                elif row.choice == self.decision_positive_choice:
                    new_score = row.score
                else:
                    new_score = None
                if new_passed != row.passed or new_score != row.score:
                    row.passed = new_passed
                    row.score = new_score
                    to_update.append(row)
            if to_update:
                FilterResult.objects.bulk_update(to_update, ["passed", "score"])
                updated += len(to_update)
        if updated > 0:
            self.invalidate_related_caches()
        return updated

    def apply_keywords_filter(self, queryset):
        """
        应用过滤器到查询集，检查文本内容是否包含标签关键词
        :param queryset: 要过滤的查询集
        :return: 过滤后的查询集
        """
        keywords = self.keywords.values_list("name", flat=True)

        if not keywords:
            return queryset.none() if self.operation == self.INCLUDE else queryset

        # 构建查询条件：内容包含任何关键词
        # uicontains (core/lookups.py) folds Unicode case; SQLite LIKE only folds ASCII.
        query = models.Q()
        for keyword in keywords:
            if self.filter_link:
                query |= models.Q(link__uicontains=keyword)
            if self.filter_original_title:
                query |= models.Q(original_title__uicontains=keyword)
            if self.filter_original_content:
                query |= models.Q(original_content__uicontains=keyword)
            if self.filter_translated_title:
                query |= models.Q(translated_title__uicontains=keyword)
            if self.filter_translated_content:
                query |= models.Q(translated_content__uicontains=keyword)

        if self.operation == self.INCLUDE:
            # 包含模式：只显示包含任何关键词的内容
            return queryset.filter(query).distinct()
        else:
            # 排除模式：隐藏包含任何关键词的内容
            return queryset.exclude(query).distinct()

    def _evaluate_with_ai(self, entry, result, *, http_client=None):
        """Ask the AI about one entry; on failure keep the previous decision.

        A short-lived marker per FilterResult version suppresses further provider
        calls while an evaluation is running or after it failed, so feed cache
        misses cannot trigger a retry storm. A successful save bumps
        last_updated, so the marker never needs to be deleted.
        """
        previous_decision = self._resolve_cached_decision(result)
        marker = f"ai_filter_retry_{result.pk}_{result.last_updated.timestamp()}"
        if not cache.add(marker, 1, timeout=AI_FILTER_RETRY_SECONDS):
            return previous_decision, 0

        try:
            # 缺失字段按空字符串处理，单个坏条目不能拖垮整个 feed
            json_data = {}
            if self.filter_link:
                json_data["link"] = entry.link or ""
            if self.filter_original_title:
                json_data["original_title"] = entry.original_title or ""
            if self.filter_original_content:
                json_data["original_content"] = text_handler.clean_content(
                    entry.original_content
                )
            if self.filter_translated_title:
                json_data["translated_title"] = entry.translated_title or ""
            if self.filter_translated_content:
                json_data["translated_content"] = text_handler.clean_content(
                    entry.translated_content
                )

            text_payload = json.dumps(json_data, ensure_ascii=False)

            if self.decisions_agent_id:
                qtype = self.decision_question_type or self.DECISION_NOUL
                prompt, criteria_true, criteria_false = (
                    self._resolve_decisions_prompt_and_criteria(qtype)
                )
                filter_results = self.decisions_agent.filter(
                    text=text_payload,
                    system_prompt=prompt,
                    fields=json_data,
                    question_type=qtype,
                    question_id=self.decision_question_id or DEFAULT_QUESTION_ID,
                    criteria_true=criteria_true,
                    criteria_false=criteria_false,
                    criteria_json=self.decision_criteria_json,
                    threshold=self.decision_threshold,
                    positive_choice=self.decision_positive_choice,
                    score_threshold=self.decision_score_threshold,
                    state_template=self.decision_state_template,
                    instructions_template=self.decision_instructions_template,
                    http_client=http_client,
                )
                passed = filter_results["passed"]
                tokens = filter_results["tokens"]
                score = filter_results.get("score")
                choice = filter_results.get("choice") or ""
                probabilities = filter_results.get("probabilities")
                question_type = qtype
            else:
                prompt = self.filter_prompt or settings.default_filter_prompt
                filter_results = self.agent.filter(
                    text=text_payload,
                    # filter_prompt is nullable; the agent expects a string.
                    system_prompt=prompt,
                )
                passed = filter_results["passed"]
                tokens = filter_results["tokens"]
                score = None
                choice = ""
                probabilities = None
                question_type = ""
        except Exception as exc:
            logger.warning(
                "AI filter %s failed for entry %s; keeping previous decision %s: %s",
                self.pk,
                entry.pk,
                previous_decision,
                exc,
            )
            # A failed call (e.g. truncated reply) may still have been billed.
            return previous_decision, getattr(exc, "tokens_used", 0)

        prev_state = (
            result.passed,
            result.score,
            result.choice,
            result.probabilities,
            result.question_type,
        )
        result.passed = passed
        result.score = score
        result.choice = choice
        result.probabilities = probabilities
        result.question_type = question_type
        try:
            result.save(
                update_fields=[
                    "passed",
                    "score",
                    "choice",
                    "probabilities",
                    "question_type",
                    "last_updated",
                ]
            )
        except DatabaseError as exc:
            (
                result.passed,
                result.score,
                result.choice,
                result.probabilities,
                result.question_type,
            ) = prev_state
            exc.tokens_used = tokens
            exc.evaluated_passed = passed
            raise
        return passed, tokens

    def apply_ai_filter(self, queryset):
        """
        应用AI过滤器到查询集，使用AI代理处理内容
        :param queryset: 要过滤的查询集
        :return: 过滤后的查询集
        """
        if not self.has_ai_agent:
            # No agent configured: fail open like an AI failure instead of
            # silently hiding every entry behind an unconfigured filter.
            return queryset, 0

        entries = list(queryset)
        passed_ids = []
        tokens = 0
        http_client = None
        try:
            for idx, entry in enumerate(entries):
                # 尝试获取缓存结果
                result, _ = FilterResult.objects.get_or_create(filter=self, entry=entry)
                passed = self._resolve_cached_decision(result)

                # 新建的结果 passed 为 None，同样会触发评估
                if self.needs_re_evaluation(result, entry):
                    if self.decisions_agent_id and http_client is None:
                        http_client = httpx.Client(follow_redirects=False)
                    try:
                        passed, used_tokens = self._evaluate_with_ai(
                            entry, result, http_client=http_client
                        )
                    except DatabaseError as exc:
                        tokens += getattr(exc, "tokens_used", 0)
                        logger.warning(
                            "AI filter %s stopped after persistence failure on entry %s: %s",
                            self.pk,
                            entry.pk,
                            exc,
                        )
                        if getattr(exc, "evaluated_passed", passed) is not False:
                            passed_ids.append(entry.id)
                        passed_ids.extend(
                            remaining.id for remaining in entries[idx + 1 :]
                        )
                        break
                    tokens += used_tokens

                # Undecided entries (evaluation pending or failed) fail open;
                # only an explicit AI rejection hides an entry.
                if passed is not False:
                    passed_ids.append(entry.id)
        finally:
            if http_client is not None:
                http_client.close()

        # 过滤出通过的项目
        return queryset.filter(id__in=passed_ids), tokens

    def apply_filter(self, queryset):
        tokens = 0
        # 优先尝试使用关键字过滤
        if self.filter_method in [self.KEYWORD_ONLY, self.BOTH]:
            queryset = self.apply_keywords_filter(queryset)

        # 检查是否需要AI过滤（未配置 agent 时 apply_ai_filter 直接放行）
        if self.filter_method in [self.AI_ONLY, self.BOTH]:
            queryset, tokens = self.apply_ai_filter(queryset)

        if tokens > 0:
            # Persist only the counter so a concurrent admin edit of e.g. the
            # prompt or method is not clobbered by a full-object save.
            Filter.objects.filter(pk=self.pk).update(
                total_tokens=models.F("total_tokens") + tokens
            )
            self.total_tokens += tokens

        return queryset

    def needs_re_evaluation(self, result, entry):
        """未评估过，或条目内容在上次评估后更新过"""
        return result.passed is None or bool(
            entry.updated and entry.updated > result.last_updated
        )

    def invalidate_related_caches(self):
        """Orphan rendered caches for feeds and tags that depend on this filter."""
        if self.pk is None:
            return
        from core.models.tag import Tag

        # Snapshot affected PKs now (important for pre_delete before M2M rows
        # are cascade-deleted) and bump after commit so concurrent readers
        # cannot cache pre-commit DB state under the new version key.
        targets = [("rss", pk) for pk in self.feeds.values_list("pk", flat=True)]
        # Tags that use this filter directly, or through a feed's filters.
        tag_pks = (
            Tag.objects.filter(
                models.Q(filters=self)
                | models.Q(apply_feed_filters=True, feeds__filters=self)
            )
            .values_list("pk", flat=True)
            .distinct()
        )
        targets.extend(("tag", pk) for pk in tag_pks)
        bump_cache_versions_on_commit(targets)

    def clear_ai_filter_cache_results(self):
        """
        清除与此过滤器相关的所有缓存结果
        """
        FilterResult.objects.filter(filter=self).delete()
        logger.debug(f"Cleared cache for filter {self.name}")
        # Deleting decisions changes what filtered feeds/tags output; orphan
        # the rendered caches so they are regenerated on the next request
        # instead of waiting out their TTL (up to a day/week).
        self.invalidate_related_caches()


@receiver(pre_delete, sender=Filter)
def _invalidate_caches_on_filter_delete(sender, instance: Filter, **kwargs):
    """Invalidate dependent feed/tag caches before M2M rows are cascade-deleted."""
    instance.invalidate_related_caches()


def _cache_version_key(scope: str, key) -> str:
    return f"{_CACHE_VERSIONS_KEY}:{scope}:{key}"


def cache_version(scope: str, key) -> int:
    """Current invalidation version for e.g. scope='rss', key=feed.pk."""
    try:
        return int(cache.get(_cache_version_key(scope, key)) or 0)
    except Exception:
        return 0


def bump_cache_version(scope: str, key) -> None:
    """Invalidate every ``cache_<scope>_<key>_*`` entry, across processes.

    One counter per scope:key bumped with the backend's atomic ``incr``
    (Redis INCR, locmem lock), so concurrent bumps by the web and CLI
    processes cannot overwrite each other the way a read-modify-write
    on a shared dict would.
    """
    vkey = _cache_version_key(scope, key)
    try:
        if not cache.add(vkey, 1, timeout=None):
            cache.incr(vkey)
    except Exception:
        logger.warning(
            "Could not bump cache invalidation version for %s:%s",
            scope,
            key,
        )


def bump_cache_versions_on_commit(targets) -> None:
    """Schedule ``bump_cache_version`` for each ``(scope, key)`` after commit.

    Outside a transaction this executes immediately; inside ``atomic()``
    (such as Django admin POSTs and ``Model.delete()``) it defers until the
    DB changes are committed and visible to other connections, preventing a
    concurrent reader from caching stale rows under the new version key.
    """
    items = tuple(dict.fromkeys(targets))
    if not items:
        return

    def _bump():
        for scope, key in items:
            bump_cache_version(scope, key)

    transaction.on_commit(_bump)


class FilterResult(models.Model):
    filter = models.ForeignKey(Filter, on_delete=models.CASCADE, related_name="results")
    entry = models.ForeignKey(
        "Entry", on_delete=models.CASCADE, related_name="filter_results"
    )
    passed = models.BooleanField(
        _("Passed Filter"), blank=True, default=None, null=True
    )  # 是否通过过滤
    score = models.FloatField(_("Decision Score"), blank=True, default=None, null=True)
    choice = models.CharField(
        _("Decision Choice"), max_length=255, blank=True, default=""
    )
    probabilities = models.JSONField(
        _("Decision Probabilities"), blank=True, default=None, null=True
    )
    question_type = models.CharField(
        _("Question Type"), max_length=16, blank=True, default=""
    )
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("filter", "entry")]
        indexes = [models.Index(fields=["filter", "entry", "passed"])]
