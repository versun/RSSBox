"""Regression tests for the P2 review fixes.

Covers: digest merge accounting/empty-digest guard (P2-1), persistence-error
short-circuiting (P2-2), chunk-level retry accounting (P2-3), summary_detail
tolerance and chunk-size clamping (P2-4), stale-translation invalidation on
fetch_article (P2-5), filter prompt fallback and counter save (P2-7), digest
summary token attribution and per-entry checkpointing (P2-8), and the CLI
propagating per-feed failures (P2-9).
"""

import io
from concurrent.futures import Future
from datetime import timedelta
from unittest.mock import MagicMock, Mock, patch

from django.test import TestCase
from django.utils import timezone

from core.management.commands import feed_updater as cmd
from core.models import Digest, Entry, Feed, Filter, FilterResult, OpenAIAgent, Tag
from core.tasks.generate_digests import DigestGenerator, _ensure_entries_have_summaries
from core.tasks.summarize_feeds import _summarize_entry, summarize_feed
from core.tasks.translate_feeds import translate_feed
from core.tasks.utils import PersistError, auto_retry


# ---------------------------------------------------------------------------
# P2-1: digest merge accounting + empty/all-failed guards
# ---------------------------------------------------------------------------


class DigestMergeAccountingTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Digest agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="News", feed_url="https://example.com/n.xml", summarizer=self.agent
        )
        self.tag = Tag.objects.create(name="Daily")
        self.feed.tags.add(self.tag)
        self.entry = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/a",
            original_title="Article",
            ai_summary="Existing summary",
            pubdate=timezone.now(),
        )
        self.digest = Digest.objects.create(
            name="Daily digest",
            summarizer=self.agent,
            target_language="English",
            days_range=1,
        )
        self.digest.tags.add(self.tag)

    def test_merge_tokens_are_counted(self):
        """The merge call's tokens must be added to digest.total_tokens."""
        responses = [
            {"text": "chunk digest 1", "tokens": 10},
            {"text": "chunk digest 2", "tokens": 10},
            {"text": "merged digest", "tokens": 7},
        ]
        with (
            patch.object(
                DigestGenerator,
                "build_prompt",
                return_value=(["articles-1", "articles-2"], "prompt", {}),
            ),
            patch.object(
                OpenAIAgent, "digester", side_effect=responses
            ) as digester,
        ):
            result = DigestGenerator(self.digest).generate()

        self.assertTrue(result["success"])
        self.digest.refresh_from_db()
        # 10 + 10 (chunks) + 7 (merge) = 27
        self.assertEqual(self.digest.total_tokens, 27)
        self.assertEqual(digester.call_count, 3)

    def test_all_chunks_failed_does_not_index_error(self):
        """When every chunk digester call returns empty text, the digest must
        fail cleanly instead of IndexError on digests_list[0]."""
        with (
            patch.object(
                DigestGenerator,
                "build_prompt",
                return_value=(["articles"], "prompt", {}),
            ),
            patch.object(
                OpenAIAgent,
                "digester",
                return_value={"text": "", "tokens": 5},
            ),
        ):
            result = DigestGenerator(self.digest).generate()

        self.assertFalse(result["success"])
        self.assertIn("All digest chunks failed", result["error"])
        self.digest.refresh_from_db()
        self.assertFalse(self.digest.status)
        # Failed digest must not create an entry.
        self.assertEqual(self.digest.get_digest_feed().entries.count(), 0)

    def test_empty_merge_text_is_a_failure(self):
        """A merge that returns empty text must not be published as ''."""
        responses = [
            {"text": "chunk digest 1", "tokens": 10},
            {"text": "chunk digest 2", "tokens": 10},
            {"text": "   ", "tokens": 7},  # merge returned whitespace
        ]
        with (
            patch.object(
                DigestGenerator,
                "build_prompt",
                return_value=(["a1", "a2"], "prompt", {}),
            ),
            patch.object(OpenAIAgent, "digester", side_effect=responses),
        ):
            result = DigestGenerator(self.digest).generate()

        self.assertFalse(result["success"])
        self.assertIn("empty", result["error"].lower())
        self.assertEqual(self.digest.get_digest_feed().entries.count(), 0)


# ---------------------------------------------------------------------------
# P2-2: persistence errors abort the pipeline
# ---------------------------------------------------------------------------


class PersistenceErrorTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            summarizer=self.agent,
            translate_title=True,
        )
        self.e1 = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/1",
            original_title="A1",
            original_content="c1",
        )
        self.e2 = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/2",
            original_title="A2",
            original_content="c2",
        )

    def test_database_error_stops_translation_before_next_ai_call(self):
        """If the per-entry save hits a DatabaseError, the feed aborts instead
        of paying for the next entry's translation."""
        from django.db import DatabaseError

        calls = []

        def fake_translate(**kwargs):
            calls.append(1)
            return {"text": "translated", "tokens": 5, "characters": 5}

        with (
            patch.object(OpenAIAgent, "translate", side_effect=fake_translate),
            patch.object(Entry, "save", side_effect=DatabaseError("locked")),
        ):
            translate_feed(self.feed, target_field="title")

        self.assertEqual(len(calls), 1)
        self.assertFalse(self.feed.translation_status)

    def test_persist_error_stops_summary_before_next_ai_call(self):
        """Same abort semantics for the summary pipeline."""
        self.feed.summary = True
        self.feed.save()

        calls = []

        def fake_summarize(**kwargs):
            calls.append(1)
            return {"text": "summary", "tokens": 5}

        with (
            patch.object(OpenAIAgent, "summarize", side_effect=fake_summarize),
            patch(
                "core.tasks.summarize_feeds._save_progress",
                side_effect=PersistError("db gone"),
            ),
        ):
            completed = summarize_feed(self.feed)

        self.assertFalse(completed)
        self.assertEqual(len(calls), 1)

    def test_auto_retry_does_not_retry_persistence_errors(self):
        """auto_retry must not retry PersistError: the DB is down, retrying
        just burns quota."""
        calls = []

        def always_fail(**kwargs):
            calls.append(1)
            raise PersistError("db gone")

        with self.assertRaises(PersistError):
            auto_retry(always_fail, max_retries=3, text="x")

        self.assertEqual(len(calls), 1)


# ---------------------------------------------------------------------------
# P2-3: chunk-level retry does not replay completed chunks
# ---------------------------------------------------------------------------


class ChunkRetryTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Chunk agent", api_key="key", model="m", max_tokens=600
        )
        self.client = MagicMock()
        self.client.with_options.return_value = self.client
        self.create = self.client.chat.completions.create
        init = patch.object(OpenAIAgent, "_init", return_value=self.client)
        init.start()
        self.addCleanup(init.stop)

    @staticmethod
    def _resp(text="ok", tokens=5):
        return Mock(
            choices=[
                Mock(finish_reason="stop", message=Mock(content=text))
            ],
            usage=Mock(total_tokens=tokens),
        )

    def test_one_flaky_chunk_retries_once_not_whole_text(self):
        """A single failing chunk must retry that chunk once, not replay the
        entire multi-chunk completion."""
        token_calls = []

        def token_count(text):
            token_calls.append(text)
            if text == "long text":
                return 2000
            if text == "system":
                return 50
            return 10

        with (
            patch("core.models.agent.get_token_count", side_effect=token_count),
            patch(
                "core.models.agent.adaptive_chunking",
                return_value=["chunk one", "chunk two"],
            ),
        ):
            # First chunk succeeds, second chunk's first attempt fails, its
            # retry succeeds.
            self.create.side_effect = [
                self._resp("one"),
                RuntimeError("flaky"),
                self._resp("two"),
            ]
            result = self.agent.completions("long text", system_prompt="system")

        self.assertEqual(result["text"], "one two")
        # 3 provider calls total (chunk1 ok, chunk2 fail, chunk2 retry)
        self.assertEqual(self.create.call_count, 3)

    def test_completed_chunks_are_not_replayed_on_later_chunk_failure(self):
        """If chunk 2 keeps failing, chunk 1's provider call is not replayed."""
        call_texts = []

        def token_count(text):
            if text == "long text":
                return 2000
            if text == "system":
                return 50
            return 10

        def capture(messages, **kwargs):
            call_texts.append(messages[-1]["content"])
            if "chunk two" in messages[-1]["content"]:
                raise RuntimeError("chunk two down")
            return self._resp("one")

        with (
            patch("core.models.agent.get_token_count", side_effect=token_count),
            patch(
                "core.models.agent.adaptive_chunking",
                return_value=["chunk one", "chunk two"],
            ),
        ):
            self.create.side_effect = capture
            with self.assertRaises(RuntimeError):
                self.agent.completions("long text", system_prompt="system")

        # chunk one called once; chunk two tried twice then gave up.
        self.assertEqual(call_texts.count("chunk one"), 1)
        self.assertEqual(call_texts.count("chunk two"), 2)

    def test_chunked_failure_is_not_retried_by_auto_retry(self):
        """auto_retry must not replay a chunked completion: that would pay
        for the already-succeeded chunks again."""
        calls = []

        def chunked_fail(**kwargs):
            calls.append(1)
            err = RuntimeError("chunk failed twice")
            err.is_chunked_failure = True
            raise err

        with self.assertRaises(RuntimeError):
            auto_retry(chunked_fail, max_retries=3, text="x")

        self.assertEqual(len(calls), 1)


# ---------------------------------------------------------------------------
# P2-4: summary_detail tolerance + chunk-size clamping
# ---------------------------------------------------------------------------


class SummaryConfigToleranceTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="S agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F", feed_url="https://example.com/s.xml", summarizer=self.agent
        )
        self.entry = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/e",
            original_title="T",
            original_content="content",
        )

    def test_summary_detail_none_does_not_crash(self):
        self.feed.summary_detail = None
        self.feed.save()
        with patch("core.tasks.summarize_feeds.auto_retry") as r:
            r.return_value = {"text": "s", "tokens": 3}
            self.assertTrue(summarize_feed(self.feed))
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.ai_summary, "s")

    def test_zero_chunk_limits_do_not_divide_by_zero(self):
        """A summarizer with max_tokens=0 must not produce ZeroDivisionError
        inside _summarize_entry."""
        agent0 = OpenAIAgent.objects.create(
            name="Zero agent", api_key="key", max_tokens=0
        )
        with patch("core.tasks.summarize_feeds.auto_retry") as r:
            r.return_value = {"text": "s", "tokens": 3}
            summary, tokens = _summarize_entry(
                entry=self.entry,
                summarizer=agent0,
                target_language="English",
                min_chunk_size=agent0.min_size(),
                max_chunk_size=agent0.max_size(),
                summarize_recursively=True,
                max_context_chunks=4,
                max_context_tokens=agent0.max_tokens,
                chunk_delimiter=".",
                max_chunks_per_entry=20,
                summary_detail=0.0,
            )
        self.assertEqual(summary, "s")

    def test_only_the_newest_max_posts_entries_are_summarized(self):
        """Older entries outside the max_posts window must never be paid for,
        even once everything inside the window already has a summary."""
        self.feed.max_posts = 2
        self.feed.save()
        now = timezone.now()
        self.entry.pubdate = now
        self.entry.save()
        newer = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/newer",
            original_content="content",
            pubdate=now - timedelta(hours=1),
        )
        old = [
            Entry.objects.create(
                feed=self.feed,
                link=f"https://example.com/old{i}",
                original_content="content",
                pubdate=now - timedelta(days=i + 1),
            )
            for i in range(3)
        ]
        with patch("core.tasks.summarize_feeds.auto_retry") as r:
            r.return_value = {"text": "s", "tokens": 3}
            self.assertTrue(summarize_feed(self.feed))
            self.assertTrue(summarize_feed(self.feed))
        self.assertEqual(r.call_count, 2)
        for entry in (self.entry, newer):
            entry.refresh_from_db()
            self.assertEqual(entry.ai_summary, "s")
        for entry in old:
            entry.refresh_from_db()
            self.assertIsNone(entry.ai_summary)


# ---------------------------------------------------------------------------
# P2-5: fetch_article invalidates stale translation
# ---------------------------------------------------------------------------


class StaleTranslationTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="T agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/t.xml",
            translator=self.agent,
            translate_content=True,
            fetch_article=True,
        )
        self.entry = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/e",
            original_title="T",
            original_content="old source",
            translated_content="old translation",
        )

    def test_changed_source_is_picked_up_when_untranslated(self):
        """Only an entry that still lacks a translation triggers a fetch;
        a changed source then replaces original_content and bumps updated."""
        self.entry.translated_content = None
        self.entry.save(update_fields=["translated_content"])
        old_updated = self.entry.updated
        with (
            patch(
                "core.tasks.translate_feeds._fetch_article_content",
                return_value="new source",
            ),
            patch.object(
                OpenAIAgent,
                "translate",
                return_value={"text": "new translation", "tokens": 7, "characters": 9},
            ) as provider,
        ):
            translate_feed(self.feed, target_field="content")

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.original_content, "new source")
        self.assertEqual(self.entry.translated_content, "new translation")
        provider.assert_called_once()
        self.assertNotEqual(self.entry.updated, old_updated)

    def test_unchanged_source_keeps_translation_and_skips_ai(self):
        """If fetch_article returns the same source, the checkpoint still
        holds: no provider call, no save."""
        with (
            patch(
                "core.tasks.translate_feeds._fetch_article_content",
                return_value="old source",
            ),
            patch.object(OpenAIAgent, "translate", autospec=True) as provider,
        ):
            translate_feed(self.feed, target_field="content")

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_content, "old translation")
        provider.assert_not_called()

    def test_translated_entry_is_not_refetched(self):
        """A completed original/translation pair is kept as is; fetch_article
        must not be fetched again just to find cosmetic page changes."""
        with (
            patch(
                "core.tasks.translate_feeds._fetch_article_content"
            ) as fetcher,
            patch.object(OpenAIAgent, "translate", autospec=True) as provider,
        ):
            translate_feed(self.feed, target_field="content")

        fetcher.assert_not_called()
        provider.assert_not_called()
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_content, "old translation")


class TimestampPreservationTests(TestCase):
    """Translating must not clobber the publisher's ``updated`` timestamp."""

    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="T agent", api_key="key"
        )
        self.old_stamp = timezone.now() - timedelta(days=10)

    def _entry(self, feed, **kwargs):
        entry = Entry.objects.create(feed=feed, link="https://example.com/e",
                                     original_title="Title", **kwargs)
        # ``updated`` is auto_now; backdate it to the source's real stamp.
        Entry.objects.filter(pk=entry.pk).update(updated=self.old_stamp)
        entry.refresh_from_db()
        return entry

    def test_title_translation_keeps_source_timestamp(self):
        feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_title=True,
        )
        entry = self._entry(feed)
        with patch.object(
            OpenAIAgent,
            "translate",
            return_value={"text": "译文", "tokens": 3, "characters": 3},
        ):
            translate_feed(feed, target_field="title")

        entry.refresh_from_db()
        self.assertEqual(entry.translated_title, "译文")
        self.assertEqual(entry.updated, self.old_stamp)

    def test_content_translation_keeps_source_timestamp(self):
        feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_content=True,
        )
        entry = self._entry(feed, original_content="body")
        with patch.object(
            OpenAIAgent,
            "translate",
            return_value={"text": "正文译文", "tokens": 3, "characters": 3},
        ):
            translate_feed(feed, target_field="content")

        entry.refresh_from_db()
        self.assertEqual(entry.translated_content, "正文译文")
        self.assertEqual(entry.updated, self.old_stamp)


class DeletedEntryHandlingTests(TestCase):
    """An entry deleted mid-run is a per-entry skip, not a feed abort."""

    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="T agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_title=True,
        )
        self.e1 = Entry.objects.create(
            feed=self.feed, link="https://example.com/1", original_title="A1"
        )
        self.e2 = Entry.objects.create(
            feed=self.feed, link="https://example.com/2", original_title="A2"
        )

    def test_entry_deleted_during_save_skips_to_next_entry(self):
        from django.db import DatabaseError

        tokens_before = self.feed.total_tokens
        e1_pk = self.e1.pk

        real_save = Entry.save

        def dispatch(self_entry, **kwargs):
            # What a concurrent admin "reprocess" looks like from this
            # connection: the update_fields save matches 0 rows.
            if self_entry.pk == e1_pk:
                raise DatabaseError(
                    "Save with update_fields did not affect any rows."
                )
            return real_save(self_entry, **kwargs)

        with (
            patch.object(
                OpenAIAgent,
                "translate",
                return_value={"text": "t", "tokens": 5, "characters": 1},
            ) as provider,
            patch.object(Entry, "save", dispatch),
        ):
            saved = translate_feed(self.feed, target_field="title")

        self.assertEqual(provider.call_count, 2)
        self.assertEqual(saved, 1)
        self.assertTrue(self.feed.translation_status)
        # The paid call for the deleted entry is still billed.
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_tokens, tokens_before + 10)
        self.e2.refresh_from_db()
        self.assertEqual(self.e2.translated_title, "t")

    def test_deleted_entry_does_not_fail_the_feed(self):
        Entry.objects.filter(pk=self.e1.pk).delete()

        with patch.object(
            OpenAIAgent,
            "translate",
            return_value={"text": "t", "tokens": 5, "characters": 1},
        ):
            translate_feed(self.feed, target_field="title")

        self.assertTrue(self.feed.translation_status)


class PersistErrorBillingTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_title=True,
        )
        Entry.objects.create(
            feed=self.feed, link="https://example.com/1", original_title="A1"
        )

    def test_persist_error_bills_the_paid_translation(self):
        """When the save fails for a real DB reason, the tokens that were
        already paid still land on feed.total_tokens."""
        from django.db import DatabaseError

        with (
            patch.object(
                OpenAIAgent,
                "translate",
                return_value={"text": "t", "tokens": 7, "characters": 1},
            ),
            patch.object(
                Entry, "save", side_effect=DatabaseError("disk full")
            ),
        ):
            translate_feed(self.feed, target_field="title")

        self.assertFalse(self.feed.translation_status)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_tokens, 7)


# ---------------------------------------------------------------------------
# P2-7: filter prompt fallback + token counter save
# ---------------------------------------------------------------------------


class FilterFallbackTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="F agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F", feed_url="https://example.com/f.xml"
        )
        self.entry = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/e",
            original_title="T",
            pubdate=timezone.now(),
        )

    def test_none_filter_prompt_uses_default(self):
        rule = Filter.objects.create(
            name="r",
            agent=self.agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt=None,
        )
        with patch.object(
            OpenAIAgent, "filter", return_value={"passed": True, "tokens": 3}
        ) as ai:
            rule.apply_filter(Entry.objects.all())

        self.assertEqual(
            ai.call_args.kwargs["system_prompt"], __import__("config.settings", fromlist=["default_filter_prompt"]).default_filter_prompt
        )

    def test_blocked_result_still_counts_tokens(self):
        rule = Filter.objects.create(
            name="r2",
            agent=self.agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="p",
        )
        with patch.object(
            OpenAIAgent, "filter", return_value={"passed": False, "tokens": 9}
        ):
            rule.apply_filter(Entry.objects.all())

        rule.refresh_from_db()
        self.assertEqual(rule.total_tokens, 9)
        # And the FilterResult actually persisted the blocked decision.
        self.assertFalse(rule.results.get(entry=self.entry).passed)


# ---------------------------------------------------------------------------
# P2-8: digest summary token attribution + per-entry checkpoint
# ---------------------------------------------------------------------------


class DigestSummaryAttributionTests(TestCase):
    def setUp(self):
        self.feed_agent = OpenAIAgent.objects.create(
            name="Feed agent", api_key="key"
        )
        self.digest_agent = OpenAIAgent.objects.create(
            name="Digest agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            summarizer=self.feed_agent,
        )
        self.tag = Tag.objects.create(name="T")
        self.feed.tags.add(self.tag)
        self.digest = Digest.objects.create(
            name="D",
            summarizer=self.digest_agent,
            target_language="English",
            days_range=1,
        )
        self.digest.tags.add(self.tag)

    def test_tokens_go_to_the_feed_that_paid_them(self):
        """Summaries made with the feed's own summarizer bill the feed, not
        the digest."""
        for i in range(6):  # > old BATCH_SIZE of 5
            Entry.objects.create(
                feed=self.feed,
                link=f"https://example.com/{i}",
                original_title=f"T{i}",
                pubdate=timezone.now() - timedelta(minutes=5),
            )

        with patch(
            "core.tasks.summarize_feeds._summarize_entry",
            return_value=("summary", 10),
        ):
            _ensure_entries_have_summaries(self.digest)

        self.feed.refresh_from_db()
        self.digest.refresh_from_db()
        # All 6 entries used the feed's summarizer -> billed to the feed.
        self.assertEqual(self.feed.total_tokens, 60)
        self.assertEqual(self.digest.total_tokens, 0)

    def test_fallback_summarizer_bills_the_digest(self):
        """Entries whose feed has no summarizer bill the digest's."""
        self.feed.summarizer = None
        self.feed.save()
        Entry.objects.create(
            feed=self.feed,
            link="https://example.com/0",
            original_title="T0",
            pubdate=timezone.now() - timedelta(minutes=5),
        )

        with patch(
            "core.tasks.summarize_feeds._summarize_entry",
            return_value=("summary", 7),
        ):
            _ensure_entries_have_summaries(self.digest)

        self.feed.refresh_from_db()
        self.digest.refresh_from_db()
        self.assertEqual(self.digest.total_tokens, 7)
        self.assertEqual(self.feed.total_tokens, 0)

    def test_late_failure_keeps_earlier_saved_summaries(self):
        """The per-entry checkpoint means a failure on entry N cannot lose
        the summaries already saved for entries 1..N-1."""
        entries = [
            Entry.objects.create(
                feed=self.feed,
                link=f"https://example.com/{i}",
                original_title=f"T{i}",
                pubdate=timezone.now() - timedelta(minutes=5),
            )
            for i in range(4)
        ]

        def summarize(entry, **kwargs):
            if entry.pk == entries[3].pk:
                raise RuntimeError("provider down")
            return "summary", 5

        with patch(
            "core.tasks.summarize_feeds._summarize_entry", side_effect=summarize
        ):
            failed = _ensure_entries_have_summaries(self.digest)

        self.assertEqual(failed, [entries[3].pk])
        for entry in entries[:3]:
            entry.refresh_from_db()
            self.assertEqual(entry.ai_summary, "summary")
        entries[3].refresh_from_db()
        self.assertIsNone(entries[3].ai_summary)

    def test_persistence_failure_aborts_digest_summaries(self):
        """A DatabaseError on the per-entry save must stop the loop instead
        of paying for the next entry's summary."""
        from django.db import DatabaseError

        entries = [
            Entry.objects.create(
                feed=self.feed,
                link=f"https://example.com/{i}",
                original_title=f"T{i}",
                pubdate=timezone.now() - timedelta(minutes=5),
            )
            for i in range(3)
        ]
        calls = []

        def summarize(entry, **kwargs):
            calls.append(entry.pk)
            return "summary", 5

        with (
            patch(
                "core.tasks.summarize_feeds._summarize_entry",
                side_effect=summarize,
            ),
            patch.object(
                Entry, "save", side_effect=DatabaseError("locked")
            ),
        ):
            failed = _ensure_entries_have_summaries(self.digest)

        # The first entry whose save failed aborts the loop; entries 2/3
        # were never paid for.
        self.assertEqual(len(calls), 1)
        self.assertEqual(failed, calls)


# ---------------------------------------------------------------------------
# P2-9: per-feed failures surface to the CLI
# ---------------------------------------------------------------------------


class CLIFailurePropagationTests(TestCase):
    def test_failed_feed_returns_false_and_exits_2(self):
        """update_multiple_feeds must return False and the command must exit
        non-zero when a feed's AI pipeline reports failure."""
        feed = Mock()
        feed.name = "Feed 1"
        feed.slug = "feed-1"
        feed.tags.values_list.return_value = []

        future = Future()
        future.set_running_or_notify_cancel()
        future.set_result(False)

        with (
            patch.object(cmd, "task_manager") as tm,
            patch.object(cmd, "wait", return_value=([future], [])),
            patch.object(cmd, "cache_rss"),
            patch.object(cmd, "cache_tag"),
            patch.object(cmd, "Tag") as tag_model,
        ):
            tm.submit_task.return_value = future
            tag_model.objects.filter.return_value = []
            ok = cmd.update_multiple_feeds([feed])

        self.assertFalse(ok)

    def test_command_exits_2_on_feed_failure(self):
        """Command.handle exits with code 2 when update_feeds_for_frequency
        reports failed feeds."""
        command = cmd.Command(stdout=io.StringIO(), stderr=io.StringIO())
        with (
            patch("core.management.commands.feed_updater.fcntl"),
            patch("core.management.commands.feed_updater.open"),
            patch.object(
                cmd, "update_feeds_for_frequency", return_value=False
            ),
            self.assertRaises(SystemExit) as ctx,
        ):
            command.handle(frequency="hourly")

        self.assertEqual(ctx.exception.code, 2)

    def test_command_exits_0_on_clean_success(self):
        stdout = io.StringIO()
        command = cmd.Command(stdout=stdout, stderr=io.StringIO())
        with (
            patch("core.management.commands.feed_updater.fcntl"),
            patch("core.management.commands.feed_updater.open"),
            patch.object(
                cmd, "update_feeds_for_frequency", return_value=True
            ),
        ):
            command.handle(frequency="hourly")
        self.assertIn("Successfully", stdout.getvalue())


# ---------------------------------------------------------------------------
# Review round: partial-success timestamps and filter-failure billing
# ---------------------------------------------------------------------------


class LastTranslateTests(TestCase):
    """last_translate drives the translated feed's ETag/Last-Modified, so it
    must advance on partial success too."""

    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_title=True,
        )
        Entry.objects.create(
            feed=self.feed, link="https://example.com/1", original_title="A1"
        )
        Entry.objects.create(
            feed=self.feed, link="https://example.com/2", original_title="A2"
        )

    def test_partial_success_still_bumps_last_translate(self):
        outcomes = iter(
            [
                {"text": "t", "tokens": 1, "characters": 1},
                RuntimeError("provider down"),
            ]
        )

        def fake_translate(**kwargs):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(
            OpenAIAgent, "translate", side_effect=fake_translate
        ):
            from core.tasks.translate_feeds import handle_feeds_translation

            handle_feeds_translation([self.feed], target_field="title")

        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translation_status)
        self.assertIsNotNone(self.feed.last_translate)

    def test_failed_run_without_saves_keeps_last_translate_null(self):
        with patch.object(
            OpenAIAgent,
            "translate",
            side_effect=RuntimeError("provider down"),
        ):
            from core.tasks.translate_feeds import handle_feeds_translation

            handle_feeds_translation([self.feed], target_field="title")

        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translation_status)
        self.assertIsNone(self.feed.last_translate)


class FilterFailureBillingTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="F agent", api_key="key"
        )
        self.entry = Entry.objects.create(
            feed=Feed.objects.create(
                name="F", feed_url="https://example.com/f.xml"
            ),
            link="https://example.com/e",
            original_title="T",
            pubdate=timezone.now(),
        )

    def test_failed_filter_call_still_counts_spent_tokens(self):
        """A truncated/failed completion already reported tokens_used; those
        tokens must land on Filter.total_tokens even though the call failed."""
        rule = Filter.objects.create(
            name="r",
            agent=self.agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="p",
        )
        error = RuntimeError("truncated response")
        error.tokens_used = 4

        with patch.object(OpenAIAgent, "filter", side_effect=error):
            rule.apply_filter(Entry.objects.all())

        rule.refresh_from_db()
        self.assertEqual(rule.total_tokens, 4)


# ---------------------------------------------------------------------------
# Plan B: translation_started_at — stale "in progress" detection
# ---------------------------------------------------------------------------


class StaleTranslationStatusTests(TestCase):
    """A translation_status=None that outlives its run (crash/kill) must not
    leave the feed serving an error forever."""

    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_title=True,
        )
        Entry.objects.create(
            feed=self.feed, link="https://example.com/1", original_title="A1"
        )

    def _run_cache(self):
        from django.core.cache import cache as django_cache
        from core.cache import cache_rss

        # The same feed slug is reused across this class; clear its cached
        # output so each scenario starts from a miss.
        django_cache.clear()
        with patch("core.cache.generate_atom_feed", return_value="ATOM"):
            return cache_rss(self.feed.slug, feed_type="t", format="xml")

    def test_fresh_in_progress_status_returns_old_cache(self):
        """A recently started run still short-circuits to the cache."""
        Feed.objects.filter(pk=self.feed.pk).update(
            translation_status=None,
            translation_started_at=timezone.now(),
        )
        with patch("core.cache.generate_atom_feed") as gen:
            result = self._run_cache()
        gen.assert_not_called()
        self.assertIsNone(result)
        # Status stays None — the run may still be alive.
        self.feed.refresh_from_db()
        self.assertIsNone(self.feed.translation_status)

    def test_stale_in_progress_status_resets_and_generates(self):
        """A None status older than the grace period is treated as a crashed
        run: it resets to False and generates the feed with what exists."""
        stale_time = timezone.now() - timedelta(hours=3)
        Feed.objects.filter(pk=self.feed.pk).update(
            translation_status=None,
            translation_started_at=stale_time,
            last_translate=stale_time,
        )
        result = self._run_cache()
        self.assertEqual(result, "ATOM")
        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translation_status)
        # The released partial results get a fresh ETag via last_translate.
        self.assertGreater(self.feed.last_translate, stale_time)

    def test_stale_status_without_timestamp_uses_last_translate(self):
        """Rows predating the column (started_at NULL) fall back to
        last_translate as the activity timestamp."""
        Feed.objects.filter(pk=self.feed.pk).update(
            translation_status=None,
            translation_started_at=None,
            last_translate=timezone.now() - timedelta(hours=3),
        )
        result = self._run_cache()
        self.assertEqual(result, "ATOM")
        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translation_status)

    def test_none_status_with_no_timestamps_is_stale(self):
        Feed.objects.filter(pk=self.feed.pk).update(
            translation_status=None,
            translation_started_at=None,
            last_translate=None,
            last_fetch=None,
        )
        result = self._run_cache()
        self.assertEqual(result, "ATOM")
        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translation_status)


class TranslationStartedAtLifecycleTests(TestCase):
    """started_at is stamped on entry into the in-progress state and cleared
    when the run finishes, whatever the outcome."""

    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key"
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            translator=self.agent,
            translate_title=True,
        )
        Entry.objects.create(
            feed=self.feed, link="https://example.com/1", original_title="A1"
        )

    def test_successful_run_stamps_then_clears_started_at(self):
        from core.tasks.translate_feeds import handle_feeds_translation

        with patch.object(
            OpenAIAgent,
            "translate",
            return_value={"text": "t", "tokens": 1, "characters": 1},
        ):
            handle_feeds_translation([self.feed], target_field="title")

        self.feed.refresh_from_db()
        self.assertTrue(self.feed.translation_status)
        self.assertIsNone(self.feed.translation_started_at)

    def test_failed_run_clears_started_at(self):
        from core.tasks.translate_feeds import handle_feeds_translation

        with patch.object(
            OpenAIAgent,
            "translate",
            side_effect=RuntimeError("provider down"),
        ):
            handle_feeds_translation([self.feed], target_field="title")

        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translation_status)
        self.assertIsNone(self.feed.translation_started_at)

    def test_update_single_feed_does_not_count_stale_none_as_success(self):
        """is True replaces is not False: a None status (crashed prior run)
        must make the feed update report failure, not silently pass."""
        self.feed.translation_status = None
        with (
            patch.object(cmd, "handle_single_feed_fetch"),
            patch.object(
                cmd,
                "handle_feeds_translation",
                side_effect=lambda feeds, target_field: None,
            ),
        ):
            result = cmd.update_single_feed(self.feed)
        self.assertFalse(result)
