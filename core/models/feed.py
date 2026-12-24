import os
import uuid
from config import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _
from django.core.validators import MinValueValidator, MaxValueValidator
from utils.text_handler import cap_log_bytes


class Feed(models.Model):
    name = models.CharField(
        max_length=255, blank=True, null=True, verbose_name=_("Name")
    )
    subtitle = models.CharField(
        max_length=255, blank=True, null=True, verbose_name=_("Subtitle")
    )
    slug = models.SlugField(
        _("URL Slug"),
        max_length=255,
        unique=True,
        blank=True,
        null=True,
    )
    link = models.URLField(
        _("Link"),
        blank=True,
        null=True,
    )
    author = models.CharField(
        _("Author"),
        max_length=255,
        blank=True,
        null=True,
    )
    language = models.CharField(
        _("Language"),
        max_length=255,
        blank=True,
        null=True,
    )
    pubdate = models.DateTimeField(
        _("Pubdate"),
        blank=True,
        null=True,
    )
    updated = models.DateTimeField(
        _("Updated"),
        blank=True,
        null=True,
    )
    feed_url = models.URLField(_("Feed URL"), max_length=1000)
    fetch_status = models.BooleanField(
        _("Fetch Status"),
        null=True,
        editable=False,
    )

    update_frequency = models.IntegerField(
        _("Update Frequency"),
        default=30,
        help_text=_("Minutes"),
    )
    max_posts = models.IntegerField(
        _("Max Posts"),
        default=int(os.getenv("default_max_posts", 20)),
        help_text=_("Max number of posts to be fetched"),
    )

    fetch_article = models.BooleanField(
        _("Fetch Original Article"),
        default=False,
        help_text=_("Fetch original article from the website."),
    )

    TRANSLATION_DISPLAY_CHOICES = [
        (0, _("Only Translation")),
        (1, _("Translation | Original")),
        (2, _("Original | Translation")),
    ]
    translation_display = models.IntegerField(
        _("Translation Display"), default=0, choices=TRANSLATION_DISPLAY_CHOICES
    )  # 0: Only Translation, 1: Translation || Original, 2: Original || Translation

    target_language = models.CharField(
        _("Language"),
        choices=settings.TRANSLATION_LANGUAGES,
        max_length=50,
        default=settings.DEFAULT_TARGET_LANGUAGE,
    )
    translate_title = models.BooleanField(_("Translate Title"), default=False)
    translate_content = models.BooleanField(_("Translate Content"), default=False)
    summary = models.BooleanField(_("Summary"), default=False)

    translation_status = models.BooleanField(
        _("Translation Status"),
        null=True,
        editable=False,
    )
    translation_started_at = models.DateTimeField(
        _("Translation Started At"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "Set whenever translation_status enters the in-progress (None) "
            "state, so a crashed run can be told apart from a live one."
        ),
    )

    translator_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="translator",
    )
    translator_object_id = models.PositiveIntegerField(
        null=True, blank=True, default=None
    )
    translator = GenericForeignKey("translator_content_type", "translator_object_id")

    summarizer = models.ForeignKey(
        "OpenAIAgent",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        related_name="feeds_as_summarizer",
        verbose_name=_("Summarizer"),
        help_text=_("Select a valid OpenAI agent for summarization"),
    )

    summary_detail = models.FloatField(
        _("Summary Detail"),
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        default=0.0,
        blank=True,
        null=True,
        help_text=_(
            "Level of detail of summaries of longer articles. 0: Normal, 1: Most detailed (cost more tokens)"
        ),
    )
    filters = models.ManyToManyField(
        "Filter",
        blank=True,
        related_name="feeds",
        verbose_name=_("Filters"),
        help_text=_("Filters to apply to the feed entries"),
    )

    additional_prompt = models.TextField(
        _("Additional Prompt"),
        default=None,
        blank=True,
        null=True,
        help_text=_("Additional Prompt for translation and summary"),
    )
    tags = models.ManyToManyField(
        "Tag", blank=True, related_name="feeds", verbose_name=_("Tags")
    )

    total_tokens = models.IntegerField(_("Tokens Cost"), default=0)
    total_characters = models.IntegerField(_("Characters Cost"), default=0)

    last_translate = models.DateTimeField(
        _("Last translate"),
        blank=True,
        null=True,
        editable=False,
        help_text=_("Last time the feed was translated"),
    )

    last_fetch = models.DateTimeField(
        _("Last Fetch(UTC)"),
        default=None,
        blank=True,
        null=True,
        editable=False,
        help_text=_("Last time the feed was fetched"),
    )
    etag = models.CharField(
        max_length=255,
        default="",
        editable=False,
        null=True,
        blank=True,
    )

    log = models.TextField(
        _("Log"),
        default="",
        blank=True,
        null=True,
        help_text=_("Log for the feed, useful for debugging"),
    )

    def __str__(self):
        return self.feed_url

    class Meta:
        verbose_name = _("Feed")
        verbose_name_plural = _("Feeds")
        constraints = [
            models.UniqueConstraint(
                fields=["feed_url", "target_language"], name="unique_feed_lang"
            )
        ]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{self.feed_url}:{self.target_language}:{settings.SECRET_KEY}",
            ).hex

        # Snap up to the nearest cron bucket; values beyond the largest
        # bucket would match no scheduled frequency and never update at all.
        thresholds = [5, 15, 30, 60, 1440, 10080]
        for threshold in thresholds:
            if self.update_frequency <= threshold:
                self.update_frequency = threshold
                break
        else:
            self.update_frequency = thresholds[-1]

        if self.log:
            self.log = cap_log_bytes(self.log, 2048)

        if not self.translator_content_type_id:
            self.translator_content_type_id = None
            self.translator_object_id = None
        if not self.summarizer_id:
            self.summarizer_id = None

        super(Feed, self).save(*args, **kwargs)

    def get_translation_display(self):
        return dict(self.TRANSLATION_DISPLAY_CHOICES)[self.translation_display]

    @property
    def filtered_entries(self):
        queryset = self.entries.all()
        filters = list(self.filters.all())
        if any(
            f.filter_method in (f.AI_ONLY, f.BOTH) and f.has_ai_agent for f in filters
        ):
            recent_ids = queryset.order_by("-pubdate", "-pk").values("pk")[:max(0, self.max_posts)]
            queryset = queryset.filter(pk__in=recent_ids)
        for filter_obj in filters:
            queryset = filter_obj.apply_filter(queryset)
        return queryset

    @property
    def processable_entries(self):
        """Entries worth fetching, translating and summarising.

        Leaves out what a ``skip_processing`` filter hides anyway. Recomputed
        on every run, so editing or removing the filter needs no cleanup.
        """
        queryset = self.entries.all()
        for filter_obj in self.filters.all():
            if (
                filter_obj.skip_processing
                and filter_obj.filter_method != filter_obj.AI_ONLY
            ):
                queryset = filter_obj.apply_keywords_filter(queryset)
        return queryset


@receiver(pre_delete, sender=Feed)
def _invalidate_caches_on_feed_delete(sender, instance: Feed, **kwargs):
    """Invalidate feed and merged tag caches before M2M rows are cascade-deleted."""
    from core.models.filter import bump_cache_versions_on_commit

    targets = [
        ("rss", instance.pk),
        *(("tag", tag_pk) for tag_pk in instance.tags.values_list("pk", flat=True)),
    ]
    bump_cache_versions_on_commit(targets)
