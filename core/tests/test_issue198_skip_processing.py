"""Issue #198: a filter can keep entries out of fetching, translation and summary.

Until now filters only ran when a feed was rendered, so an entry the user had
excluded was still fetched, translated and summarised first.
"""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.admin.entry_admin import _feed_has_unpaused_pending_work
from core.forms import FilterForm
from core.models import Entry, EntryTaskState, Feed, Filter, OpenAIAgent
from core.tasks.summarize_feeds import summarize_feed
from core.tasks.translate_feeds import translate_feed

BODY = "<p>" + "Central banks raised interest rates again this quarter. " * 12 + "</p>"


class SkipProcessingTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key", model="m", max_tokens=5000
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            target_language="Chinese Simplified",
            translate_title=True,
            translate_content=True,
            fetch_article=True,
            summary=True,
        )
        self.feed.translator = self.agent
        self.feed.summarizer = self.agent
        self.feed.save()
        now = timezone.now()
        self.video = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/Videos/weekly-show",
            original_title="Weekly show",
            original_content=BODY,
            pubdate=now,
        )
        self.article = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/articles/rates",
            original_title="Rates rise again",
            original_content=BODY,
            pubdate=now,
        )

    def _filter(self, *keywords, skip=True, **fields):
        fields.setdefault("filter_link", True)
        fields.setdefault("filter_original_title", False)
        fields.setdefault("filter_original_content", False)
        flt = Filter.objects.create(name="rule", skip_processing=skip, **fields)
        for keyword in keywords:
            flt.keywords.add(keyword)
        self.feed.filters.add(flt)
        return flt

    def _run_pipeline(self, entry_ids=None):
        """Run every stage; return the links fetched and the texts sent to the AI."""
        fetched, sent = [], []

        def fetch(link):
            fetched.append(link)
            return ""

        def translate(agent, text, *args, **kwargs):
            sent.append(text)
            return {"text": "译文", "tokens": 10}

        def summarize(agent, text, *args, **kwargs):
            sent.append(text)
            return {"text": "摘要", "tokens": 10}

        with (
            patch("core.tasks.translate_feeds._fetch_article_content", fetch),
            patch.object(OpenAIAgent, "translate", translate),
            patch.object(OpenAIAgent, "summarize", summarize),
        ):
            translate_feed(self.feed, target_field="title", entry_ids=entry_ids)
            translate_feed(self.feed, target_field="content", entry_ids=entry_ids)
            summarize_feed(self.feed, entry_ids=entry_ids)
        return fetched, sent

    def _assert_untouched(self, entry):
        entry.refresh_from_db()
        self.assertIsNone(entry.translated_title)
        self.assertIsNone(entry.translated_content)
        self.assertIsNone(entry.ai_summary)
        self.assertFalse(EntryTaskState.objects.filter(entry=entry).exists())

    def test_link_match_costs_no_fetch_and_no_ai_call(self):
        self._filter("/videos/")

        fetched, sent = self._run_pipeline()

        self.assertEqual(fetched, [self.article.link])
        self.assertTrue(sent)
        self.assertFalse([text for text in sent if "Weekly show" in text])
        self._assert_untouched(self.video)
        # The rest of the feed is processed as before.
        self.article.refresh_from_db()
        self.assertEqual(self.article.translated_title, "译文")
        self.assertTrue(self.article.translated_content)
        self.assertEqual(self.article.ai_summary, "摘要")
        self.assertTrue(self.feed.translation_status)

    def test_filter_without_the_option_still_only_hides_at_output(self):
        self._filter("/videos/", skip=False)

        fetched, _ = self._run_pipeline()

        self.assertCountEqual(fetched, [self.video.link, self.article.link])
        self.video.refresh_from_db()
        self.assertEqual(self.video.translated_title, "译文")
        self.assertEqual(
            list(self.feed.filtered_entries.values_list("pk", flat=True)),
            [self.article.pk],
        )

    def test_manual_retry_of_a_skipped_entry_does_nothing(self):
        self._filter("/videos/")

        fetched, sent = self._run_pipeline(entry_ids=[self.video.pk])

        self.assertEqual((fetched, sent), ([], []))
        self._assert_untouched(self.video)

    def test_removing_the_rule_resumes_processing(self):
        flt = self._filter("/videos/")
        self._run_pipeline()
        self._assert_untouched(self.video)

        self.feed.filters.remove(flt)
        fetched, _ = self._run_pipeline()

        self.assertEqual(fetched, [self.video.link])
        self.video.refresh_from_db()
        self.assertEqual(self.video.translated_title, "译文")
        self.assertEqual(self.video.ai_summary, "摘要")

    def test_include_rule_skips_everything_it_does_not_show(self):
        self._filter("/articles/", operation=Filter.INCLUDE)

        fetched, _ = self._run_pipeline()

        self.assertEqual(fetched, [self.article.link])
        self._assert_untouched(self.video)

    def test_original_title_can_decide_too(self):
        self._filter("weekly", filter_link=False, filter_original_title=True)

        fetched, _ = self._run_pipeline()

        self.assertEqual(fetched, [self.article.link])
        self._assert_untouched(self.video)

    def test_ai_only_filter_never_skips(self):
        self._filter("/videos/", filter_method=Filter.AI_ONLY)

        fetched, _ = self._run_pipeline()

        self.assertCountEqual(fetched, [self.video.link, self.article.link])

    def test_ai_filter_on_the_link_is_given_the_link(self):
        flt = self._filter(filter_method=Filter.AI_ONLY, skip=False)
        flt.agent = self.agent
        flt.save()
        cache.clear()
        self.addCleanup(cache.clear)
        payloads = []

        def decide(agent, text, system_prompt):
            payloads.append(json.loads(text))
            return {"passed": "/Videos/" not in text, "tokens": 5}

        with patch.object(OpenAIAgent, "filter", decide):
            shown = list(self.feed.filtered_entries.values_list("pk", flat=True))

        self.assertCountEqual(
            payloads, [{"link": self.video.link}, {"link": self.article.link}]
        )
        self.assertEqual(shown, [self.article.pk])

    def test_skipped_entry_is_not_pending_work(self):
        Entry.objects.filter(pk=self.article.pk).update(
            translated_title="译文", translated_content="<p>译文</p>", ai_summary="摘要"
        )
        self.assertTrue(_feed_has_unpaused_pending_work(self.feed))

        self._filter("/videos/")

        self.assertFalse(_feed_has_unpaused_pending_work(self.feed))


class SkipProcessingFormTests(TestCase):
    def _form(self, instance=None, **overrides):
        data = {
            "name": "rule",
            "operation": Filter.EXCLUDE,
            "filter_method": Filter.KEYWORD_ONLY,
            "target_field": ["link"],
            "keywords": "/videos/",
            "total_tokens": 0,
            "skip_processing": "on",
        }
        data.update(overrides)
        return FilterForm(data=data, instance=instance)

    def test_link_target_and_option_are_saved_and_shown_again(self):
        form = self._form()
        self.assertTrue(form.is_valid(), form.errors)
        flt = form.save()

        flt.refresh_from_db()
        self.assertTrue(flt.filter_link)
        self.assertFalse(flt.filter_original_title)
        self.assertTrue(flt.skip_processing)
        shown = FilterForm(instance=flt).fields["target_field"].initial
        self.assertEqual(shown, ["link"])

    def test_existing_filters_keep_their_meaning(self):
        flt = Filter.objects.create(name="old")
        self.assertFalse(flt.filter_link)
        self.assertFalse(flt.skip_processing)

    def test_option_needs_keywords(self):
        form = self._form(filter_method=Filter.AI_ONLY)
        self.assertFalse(form.is_valid())
        self.assertIn("skip_processing", form.errors)

    def test_option_rejects_translated_target_fields(self):
        form = self._form(target_field=["link", "translated_title"])
        self.assertFalse(form.is_valid())
        self.assertIn("skip_processing", form.errors)

        # Without the option the same targets stay legal.
        form = self._form(
            target_field=["link", "translated_title"], skip_processing=""
        )
        self.assertTrue(form.is_valid(), form.errors)


class SkipProcessingAdminTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser("admin", "a@b.c", "pw")
        self.client.force_login(user)

    def test_admin_page_offers_and_saves_the_new_fields(self):
        url = reverse("admin:core_filter_add")
        page = self.client.get(url)
        self.assertContains(page, 'name="skip_processing"')
        self.assertContains(page, 'value="link"')

        response = self.client.post(
            url,
            {
                "name": "no videos",
                "operation": "False",
                "filter_method": Filter.KEYWORD_ONLY,
                "target_field": ["link"],
                "keywords": "/videos/",
                "skip_processing": "on",
                "filter_prompt": "",
            },
        )

        self.assertEqual(response.status_code, 302, response.content[:2000])
        flt = Filter.objects.get(name="no videos")
        self.assertTrue(flt.filter_link and flt.skip_processing)
        self.assertEqual(list(flt.keywords.values_list("name", flat=True)), ["/videos/"])
