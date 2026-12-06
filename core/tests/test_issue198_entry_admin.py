"""Issue #198: one admin entry point to inspect, correct and redo an entry."""

from unittest.mock import patch

import feedparser
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.admin.entry_admin import retry_feed_entry_stages
from core.models import (
    Entry,
    EntryTaskState,
    Feed,
    Filter,
    OpenAIAgent,
    TranslationChunkCache,
)
from core.models.filter import _cache_version_key
from core.tasks.fetch_feeds import _process_feed_entries, _source_hash
from django.core.cache import cache

RSS_SUMMARY = "<p>Chuck Baldwin is glad Trump lost.</p>"


class EntryAdminTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser("admin", "a@b.c", "pw")
        self.client.force_login(user)
        agent = OpenAIAgent.objects.create(name="a", api_key="k", model="m")
        self.feed = Feed.objects.create(
            name="Mises",
            feed_url="https://mises.org/feed",
            translator=agent,
            summarizer=agent,
            translate_title=True,
            translate_content=True,
            summary=False,
            fetch_article=True,
        )
        self.entry = Entry.objects.create(
            feed=self.feed,
            guid="1",
            link="https://mises.org/notes-margin/1",
            original_title="Did Republicans Learn Their Lesson?",
            translated_title="A long English essay that is not a title. " * 40,
            original_content="<p>Recommended articles from the sidebar.</p>",
            translated_content="<p>侧栏里的推荐文章。</p>",
            original_summary=RSS_SUMMARY,
            ai_summary="旧摘要",
            article_fetched=True,
            pubdate=timezone.now(),
        )
        self.other = Entry.objects.create(
            feed=self.feed,
            guid="2",
            link="https://mises.org/wire/2",
            original_title="Other",
            translated_title="其他",
            original_content="<p>Other</p>",
            translated_content="<p>其他</p>",
            pubdate=timezone.now(),
        )
        self.change_url = reverse("admin:core_entry_change", args=[self.entry.pk])
        self.list_url = reverse("admin:core_entry_changelist")

    def _version(self):
        return cache.get(_cache_version_key("rss", self.feed.pk))

    def test_entries_are_listed_and_searchable_without_a_task_row(self):
        self.assertFalse(EntryTaskState.objects.exists())
        response = self.client.get(self.list_url, {"q": "notes-margin"})
        self.assertContains(response, "Did Republicans Learn Their Lesson?")
        self.assertNotContains(response, ">Other<")
        self.assertEqual(self.client.get(self.change_url).status_code, 200)

    def test_entries_cannot_be_added_or_deleted(self):
        self.assertEqual(self.client.get(reverse("admin:core_entry_add")).status_code, 403)
        delete_url = reverse("admin:core_entry_delete", args=[self.entry.pk])
        self.assertEqual(self.client.post(delete_url, {"post": "yes"}).status_code, 403)
        self.assertTrue(Entry.objects.filter(pk=self.entry.pk).exists())
        change_page = self.client.get(self.change_url)
        self.assertNotContains(change_page, "deletelink")

    def test_feed_with_entries_can_still_be_deleted_in_admin(self):
        """Blocking direct Entry deletion must not break cascading Feed deletion."""
        feed_delete_url = reverse("admin:core_feed_delete", args=[self.feed.pk])
        confirm = self.client.get(feed_delete_url)
        self.assertEqual(confirm.status_code, 200)
        self.assertNotContains(confirm, "permission to delete")

        response = self.client.post(feed_delete_url, {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Feed.objects.filter(pk=self.feed.pk).exists())
        self.assertFalse(Entry.objects.filter(pk=self.entry.pk).exists())

    def test_whitespace_only_edit_clears_field_and_resets_stage(self):
        EntryTaskState.objects.create(
            entry=self.entry, stage="summary", status="paused", attempt_count=3
        )
        self.client.post(
            self.change_url,
            {
                "translated_title": self.entry.translated_title,
                "translated_content": self.entry.translated_content,
                "ai_summary": "   \n  ",
            },
        )
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.ai_summary)
        state = EntryTaskState.objects.get(entry=self.entry, stage="summary")
        self.assertEqual(state.status, EntryTaskState.STATUS_PENDING)

    def test_manual_correction_is_saved_and_closes_the_failed_task(self):
        EntryTaskState.objects.create(
            entry=self.entry, stage="title", status="paused", attempt_count=3
        )
        before = self._version()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.change_url,
                {
                    "translated_title": "共和党人吸取教训了吗？",
                    "translated_content": self.entry.translated_content,
                    "ai_summary": self.entry.ai_summary,
                },
            )
        self.assertEqual(response.status_code, 302)

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_title, "共和党人吸取教训了吗？")
        # Source fields are read-only: a correction never touches them.
        self.assertEqual(self.entry.original_title, "Did Republicans Learn Their Lesson?")
        self.assertEqual(self.entry.translated_content, "<p>侧栏里的推荐文章。</p>")
        state = EntryTaskState.objects.get(entry=self.entry, stage="title")
        self.assertEqual(state.status, EntryTaskState.STATUS_SUCCEEDED)
        self.assertNotEqual(self._version(), before)

    def test_emptying_a_field_queues_that_stage_again(self):
        EntryTaskState.objects.create(
            entry=self.entry, stage="summary", status="paused", attempt_count=3
        )
        self.client.post(
            self.change_url,
            {
                "translated_title": "标题",
                "translated_content": self.entry.translated_content,
                "ai_summary": "",
            },
        )
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.ai_summary)
        state = EntryTaskState.objects.get(entry=self.entry, stage="summary")
        self.assertEqual(state.status, EntryTaskState.STATUS_PENDING)
        self.assertEqual(state.attempt_count, 0)

    def test_correction_writes_only_the_edited_column(self):
        # A worker may save another column of the same row meanwhile.
        with patch.object(Entry, "save", autospec=True) as save:
            self.client.post(
                self.change_url,
                {
                    "translated_title": "共和党人吸取教训了吗？",
                    "translated_content": self.entry.translated_content,
                    "ai_summary": self.entry.ai_summary,
                },
            )
        save.assert_called_once()
        self.assertEqual(save.call_args.kwargs, {"update_fields": ["translated_title"]})

    def test_saving_without_changes_touches_nothing(self):
        before = self._version()
        with patch.object(Entry, "save", autospec=True) as save:
            self.client.post(
                self.change_url,
                {
                    "translated_title": self.entry.translated_title,
                    "translated_content": self.entry.translated_content,
                    "ai_summary": self.entry.ai_summary,
                },
            )
        save.assert_not_called()
        self.assertEqual(self._version(), before)

    def test_multiline_textarea_crlf_does_not_mark_untouched_columns_changed(self):
        """Browsers submit textarea newlines as CRLF; untouched LF columns
        must not enter update_fields or overwrite concurrent worker writes."""
        Entry.objects.filter(pk=self.entry.pk).update(
            translated_content="<p>第一段</p>\n<p>第二段</p>",
            ai_summary="摘要第一行\n摘要第二行",
        )
        self.entry.refresh_from_db()

        with patch.object(Entry, "save", autospec=True) as save:
            self.client.post(
                self.change_url,
                {
                    "translated_title": "共和党人吸取教训了吗？",
                    "translated_content": "<p>第一段</p>\r\n<p>第二段</p>",
                    "ai_summary": "摘要第一行\r\n摘要第二行",
                },
            )
        save.assert_called_once()
        self.assertEqual(save.call_args.kwargs, {"update_fields": ["translated_title"]})

        with patch.object(Entry, "save", autospec=True) as save:
            self.client.post(
                self.change_url,
                {
                    "translated_title": self.entry.translated_title,
                    "translated_content": "<p>第一段</p>\r\n<p>第二段</p>",
                    "ai_summary": "摘要第一行\r\n摘要第二行",
                },
            )
        save.assert_not_called()

    def _redo(self, pks, confirm=True):
        data = {"action": "redo_entries", "_selected_action": pks}
        if confirm:
            data["post"] = "yes"
        with (
            patch("core.admin.entry_admin.task_manager.submit_task") as submit,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.response = self.client.post(self.list_url, data, follow=confirm)
        return submit

    def _messages(self):
        return [str(m) for m in self.response.context["messages"]]

    def test_redo_asks_for_confirmation_first(self):
        submit = self._redo([self.entry.pk], confirm=False)

        self.assertEqual(self.response.status_code, 200)
        self.assertContains(self.response, "Mises")
        self.assertContains(self.response, "Title, Content")
        self.assertContains(self.response, 'name="post" value="yes"')
        self.assertContains(
            self.response, f'name="_selected_action" value="{self.entry.pk}"'
        )
        submit.assert_not_called()
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_content, "<p>侧栏里的推荐文章。</p>")
        self.assertTrue(self.entry.article_fetched)

    def test_redo_needs_the_change_permission(self):
        viewer = get_user_model().objects.create_user("viewer", password="pw")
        viewer.is_staff = True
        viewer.save()
        viewer.user_permissions.add(Permission.objects.get(codename="view_entry"))
        self.client.force_login(viewer)

        submit = self._redo([self.entry.pk])

        submit.assert_not_called()
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_content, "<p>侧栏里的推荐文章。</p>")

    def test_redo_restores_the_feed_body_and_clears_the_enabled_stages(self):
        EntryTaskState.objects.create(
            entry=self.entry, stage="content", status="paused", paused_manually=True
        )
        TranslationChunkCache.objects.create(
            entry=self.entry, stage="content", cache_key="k1", translated_text="x"
        )
        before = self._version()

        submit = self._redo([self.entry.pk])

        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.translated_title)
        self.assertIsNone(self.entry.translated_content)
        self.assertFalse(self.entry.article_fetched)
        self.assertEqual(self.entry.original_content, RSS_SUMMARY)
        self.assertEqual(self.entry.source_hash, Entry.SOURCE_HASH_UNKNOWN)
        self.assertFalse(EntryTaskState.objects.filter(entry=self.entry).exists())
        self.assertFalse(TranslationChunkCache.objects.filter(entry=self.entry).exists())
        self.assertNotEqual(self._version(), before)
        # The feed does not summarise: nothing would write the summary back.
        self.assertEqual(self.entry.ai_summary, "旧摘要")

        submit.assert_called_once()
        self.assertEqual(
            submit.call_args.args[1:],
            (
                retry_feed_entry_stages,
                self.feed.pk,
                {"title": [self.entry.pk], "content": [self.entry.pk]},
            ),
        )
        self.assertEqual(len(self._messages()), 1)
        self.assertIn("Reset 1 entries", self._messages()[0])

        self.other.refresh_from_db()
        self.assertEqual(self.other.translated_title, "其他")
        self.assertEqual(self.other.translated_content, "<p>其他</p>")

    def test_redo_keeps_the_body_of_an_entry_that_never_fetched_an_article(self):
        Entry.objects.filter(pk=self.other.pk).update(source_hash="abc")
        self._redo([self.other.pk])
        self.other.refresh_from_db()
        self.assertEqual(self.other.original_content, "<p>Other</p>")
        self.assertEqual(self.other.source_hash, "abc")
        self.assertIsNone(self.other.translated_content)

    def test_redo_leaves_entries_no_stage_would_rebuild(self):
        # A digest entry: its whole body is the summary, its feed runs nothing.
        digest_feed = Feed.objects.create(
            name="Digest",
            feed_url="https://example.com/digest",
            translate_title=False,
            translate_content=False,
            summary=False,
        )
        digest_entry = Entry.objects.create(
            feed=digest_feed,
            guid="d1",
            link="https://example.com/digest/1",
            original_title="Daily digest",
            original_content="<p>digest</p>",
            ai_summary="<p>The digest body.</p>",
            pubdate=timezone.now(),
        )

        submit = self._redo([digest_entry.pk, self.entry.pk])

        digest_entry.refresh_from_db()
        self.assertEqual(digest_entry.ai_summary, "<p>The digest body.</p>")
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args[2], self.feed.pk)
        messages = self._messages()
        self.assertEqual(len(messages), 2)
        self.assertIn("Left 1 entries untouched", messages[1])

    def test_redo_leaves_a_stage_without_an_engine(self):
        Feed.objects.filter(pk=self.feed.pk).update(
            translator_content_type=None, translator_object_id=None, summary=True
        )

        submit = self._redo([self.entry.pk])

        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_content, "<p>侧栏里的推荐文章。</p>")
        self.assertTrue(self.entry.article_fetched)
        self.assertIsNone(self.entry.ai_summary)
        self.assertEqual(
            submit.call_args.args[3], {"summary": [self.entry.pk]}
        )

    def test_redo_leaves_entries_a_filter_keeps_out_of_processing(self):
        flt = Filter.objects.create(
            name="rule",
            skip_processing=True,
            filter_link=True,
            filter_original_title=False,
            filter_original_content=False,
        )
        flt.keywords = "notes-margin"
        flt.save()
        self.feed.filters.add(flt)

        submit = self._redo([self.entry.pk])

        submit.assert_not_called()
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_content, "<p>侧栏里的推荐文章。</p>")
        self.assertIn("Left 1 entries untouched", self._messages()[0])


class RedoneBodyIsRestoredByTheNextFetchTests(TestCase):
    """A redo can only put the feed summary back; the fetch owns the payload."""

    PAYLOAD = "<p>The complete body the publisher serves.</p>"

    def setUp(self):
        self.feed = Feed.objects.create(
            name="F", feed_url="https://example.com/f.xml", fetch_article=True
        )
        self.entry = Entry.objects.create(
            feed=self.feed,
            guid="g1",
            link="https://example.com/g1",
            original_title="Title",
            original_content=RSS_SUMMARY,
            original_summary=RSS_SUMMARY,
            source_hash=Entry.SOURCE_HASH_UNKNOWN,
            pubdate=timezone.now(),
        )

    def _refetch(self):
        item = feedparser.FeedParserDict(
            id="g1",
            link="https://example.com/g1",
            title="Title",
            summary=RSS_SUMMARY,
            content=[feedparser.FeedParserDict(value=self.PAYLOAD)],
        )
        _process_feed_entries(self.feed, [item])
        self.entry.refresh_from_db()

    def test_the_payload_comes_back_and_stale_results_are_cleared(self):
        Entry.objects.filter(pk=self.entry.pk).update(translated_content="摘要的译文")

        self._refetch()

        self.assertEqual(self.entry.original_content, self.PAYLOAD)
        self.assertEqual(self.entry.source_hash, _source_hash(self.PAYLOAD))
        self.assertIsNone(self.entry.translated_content)

        Entry.objects.filter(pk=self.entry.pk).update(translated_content="正文的译文")
        self._refetch()
        self.assertEqual(self.entry.translated_content, "正文的译文")

    def test_an_article_fetched_again_is_kept(self):
        Entry.objects.filter(pk=self.entry.pk).update(
            original_content="<p>Full article.</p>",
            translated_content="全文的译文",
            article_fetched=True,
        )

        self._refetch()

        self.assertEqual(self.entry.original_content, "<p>Full article.</p>")
        self.assertEqual(self.entry.translated_content, "全文的译文")
        self.assertTrue(self.entry.article_fetched)
        self.assertEqual(self.entry.source_hash, _source_hash(self.PAYLOAD))
