"""Regressions found in the 2026-12 review pass.

* a fetched article that replaces the body must reset the content stage's
  retry budget, the same way a changed RSS payload does;
* billing spent usage to an object without a character counter must not
  lose the token billing and chunk-cache zeroing along with it;
* DeepL must answer an unsupported language without exception machinery;
* an empty-text retry result must carry its chunk-cache keys exactly like
  its tokens, or the cached chunks get billed twice;
* pipeline logs are persisted through bulk writes that bypass the models'
  save()-time truncation, so append_log itself must cap their growth.
"""

from datetime import timedelta
from unittest.mock import patch

import newspaper
from django.test import TestCase
from django.utils import timezone

from core.models import (
    DeepLAgent,
    Digest,
    Entry,
    EntryTaskState,
    Feed,
    OpenAIAgent,
    TranslationChunkCache,
)
from core.tasks.translate_feeds import translate_feed
from core.tasks.utils import append_log, auto_retry, record_spent_tokens

ARTICLE_BODY = (
    "Central banks around the world raised interest rates again this quarter. "
    "Economists warn that inflation expectations remain unanchored, and that "
    "monetary tightening will slow housing construction well into next year. "
) * 6
ARTICLE_PAGE = f"""<html><head><title>Rates</title></head><body>
<article><h1>Central Banks Raise Rates Again</h1>
{"".join(f"<p>{ARTICLE_BODY}</p>" for _ in range(3))}
</article></body></html>"""
ARTICLE_TEASER = (
    "<p>Central banks raised interest rates again, and economists warn that "
    "inflation expectations remain unanchored while housing construction slows.</p>"
)


def _parse_offline(html):
    def download(link, user_agent):
        article = newspaper.Article(link)
        article.download(input_html=html)
        article.parse()
        return article

    return patch("core.tasks.translate_feeds._download_article", side_effect=download)


class ContentResetOnFetchedBodyTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key", model="m", max_tokens=5000
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            target_language="Chinese Simplified",
            translate_content=True,
            fetch_article=True,
        )
        self.feed.translator = self.agent
        self.feed.save()
        self.entry = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/rates",
            original_title="Central Banks Raise Rates Again",
            original_content=ARTICLE_TEASER,
            original_summary=ARTICLE_TEASER,
            pubdate=timezone.now(),
        )

    def test_fetched_body_replacement_restarts_the_content_retry_budget(self):
        # Two failures on the old body, backoff already expired: one more
        # failure on the *new* body must count as attempt 1, not as the
        # third (budget-exhausting, auto-pausing) strike on the old one.
        state = EntryTaskState.objects.create(
            entry=self.entry,
            stage=EntryTaskState.STAGE_CONTENT,
            status=EntryTaskState.STATUS_FAILED,
            attempt_count=2,
            next_retry_at=timezone.now() - timedelta(minutes=1),
        )
        with _parse_offline(ARTICLE_PAGE), patch.object(
            OpenAIAgent, "translate", side_effect=RuntimeError("boom")
        ):
            translate_feed(self.feed, target_field="content")

        state.refresh_from_db()
        self.assertEqual(state.attempt_count, 1)
        self.assertEqual(state.status, EntryTaskState.STATUS_FAILED)

    def test_summary_state_is_still_reset_on_body_replacement(self):
        summary_state = EntryTaskState.objects.create(
            entry=self.entry,
            stage=EntryTaskState.STAGE_SUMMARY,
            status=EntryTaskState.STATUS_FAILED,
            attempt_count=2,
            next_retry_at=timezone.now() - timedelta(minutes=1),
        )
        with _parse_offline(ARTICLE_PAGE), patch.object(
            OpenAIAgent,
            "translate",
            return_value={"text": "<p>译文</p>", "tokens": 30},
        ):
            translate_feed(self.feed, target_field="content")

        summary_state.refresh_from_db()
        self.assertEqual(summary_state.status, EntryTaskState.STATUS_PENDING)
        self.assertEqual(summary_state.attempt_count, 0)


class RecordSpentTokensTests(TestCase):
    def test_characters_on_a_characterless_owner_do_not_sink_the_billing(self):
        summarizer = OpenAIAgent.objects.create(
            name="SumAgent", api_key="key", model="m", max_tokens=5000
        )
        digest = Digest.objects.create(
            name="D", target_language="Chinese Simplified", summarizer=summarizer
        )
        chunk = TranslationChunkCache.objects.create(
            cache_key="a" * 64,
            stage="summary",
            translated_text="x",
            tokens=40,
        )
        error = RuntimeError("failed after paying")
        error.tokens_used = 100
        error.characters_used = 500
        error.billed_cache_keys = (chunk.cache_key,)

        record_spent_tokens(digest, error)

        digest.refresh_from_db()
        chunk.refresh_from_db()
        # Tokens are billed and the chunk balance is zeroed even though the
        # digest has nowhere to store the character count.
        self.assertEqual(digest.total_tokens, 100)
        self.assertEqual(chunk.tokens, 0)

    def test_characters_bill_normally_on_a_feed(self):
        feed = Feed.objects.create(
            name="F2",
            feed_url="https://example.com/f2.xml",
            target_language="Chinese Simplified",
        )
        error = RuntimeError("failed after paying")
        error.tokens_used = 7
        error.characters_used = 500

        record_spent_tokens(feed, error)

        feed.refresh_from_db()
        self.assertEqual(feed.total_tokens, 7)
        self.assertEqual(feed.total_characters, 500)


class DeepLUnsupportedLanguageTests(TestCase):
    def test_unsupported_language_returns_empty_text_without_raising(self):
        agent = DeepLAgent(name="deepl", api_key="key")
        result = agent.translate("hello", "Klingon")
        self.assertEqual(result["text"], "")
        self.assertEqual(result["characters"], len("hello"))


class AutoRetryEmptyResultBillingTests(TestCase):
    def test_empty_result_still_carries_its_chunk_cache_keys(self):
        # A chunked call can come back with no usable text after some chunks
        # were already cached and paid for. Those keys must reach the final
        # error exactly like the tokens do: dropping them leaves the cache
        # rows' unbilled balance in place, and the next run's reuse of the
        # cached chunks bills those tokens a second time.
        attempts = []

        def flaky():
            attempts.append(1)
            if len(attempts) == 1:
                return {"text": "", "tokens": 12, "billed_cache_keys": ["k1"]}
            raise RuntimeError("upstream gave up")

        with self.assertRaises(RuntimeError) as ctx:
            auto_retry(flaky, max_retries=2, require_text=True)

        self.assertEqual(ctx.exception.tokens_used, 12)
        self.assertEqual(tuple(ctx.exception.billed_cache_keys), ("k1",))

    def test_empty_result_keys_merge_into_a_later_success(self):
        attempts = []

        def flaky():
            attempts.append(1)
            if len(attempts) == 1:
                return {"text": "", "tokens": 12, "billed_cache_keys": ["k1"]}
            return {"text": "done", "tokens": 5, "billed_cache_keys": ["k2"]}

        result = auto_retry(flaky, max_retries=2, require_text=True)

        self.assertEqual(result["tokens"], 17)
        self.assertEqual(result["billed_cache_keys"], ["k1", "k2"])


class AppendLogTests(TestCase):
    def test_log_is_tail_capped_in_bytes(self):
        feed = Feed.objects.create(
            name="F3",
            feed_url="https://example.com/f3.xml",
            target_language="Chinese Simplified",
        )
        line = "x" * 100 + "<br>"
        for _ in range(50):
            append_log(feed, line)
        self.assertLessEqual(len(feed.log.encode("utf-8")), 2048)
        self.assertTrue(feed.log.endswith(line))

    def test_multibyte_content_never_produces_invalid_unicode(self):
        feed = Feed.objects.create(
            name="F4",
            feed_url="https://example.com/f4.xml",
            target_language="Chinese Simplified",
        )
        # 3 bytes per character: a naive char-slice either overshoots the
        # byte budget or, cut byte-wise, splits a sequence. The result must
        # stay within budget and valid.
        append_log(feed, "汉" * 2048)
        self.assertLessEqual(len(feed.log.encode("utf-8")), 2048)
        feed.save()  # must not raise on the persisted value

    def test_none_log_is_tolerated(self):
        feed = Feed(name="F5", feed_url="https://example.com/f5.xml", log=None)
        append_log(feed, "first")
        self.assertEqual(feed.log, "first")


class ModelLogTruncationTests(TestCase):
    """The models' own save() truncation measured bytes but sliced characters."""

    def test_feed_log_multibyte_stays_within_byte_budget(self):
        # 3 bytes per char: 1000 chars = 3000 bytes. A char-wise [-2048:]
        # slice keeps all 1000 chars (3000 bytes), overshooting the cap.
        feed = Feed.objects.create(
            feed_url="https://example.com/mb.xml", log="汉" * 1000
        )
        feed.refresh_from_db()
        encoded = feed.log.encode("utf-8")
        self.assertLessEqual(len(encoded), 2048)
        self.assertTrue(feed.log.endswith("汉" * 100))

    def test_digest_log_multibyte_stays_within_byte_budget(self):
        summarizer = OpenAIAgent.objects.create(
            name="SumAgent2", api_key="key", model="m", max_tokens=5000
        )
        digest = Digest.objects.create(
            name="D2",
            target_language="Chinese Simplified",
            summarizer=summarizer,
            log="汉" * 2000,
        )
        digest.refresh_from_db()
        encoded = digest.log.encode("utf-8")
        self.assertLessEqual(len(encoded), 4096)
        self.assertTrue(digest.log.endswith("汉" * 100))


class FrequencyClampTests(TestCase):
    def test_frequency_above_the_largest_bucket_snaps_down_to_it(self):
        # Cron only knows the six fixed frequencies; a larger value used to
        # survive save() untouched and the feed simply never updated.
        feed = Feed.objects.create(
            feed_url="https://example.com/slow.xml", update_frequency=20000
        )
        self.assertEqual(feed.update_frequency, 10080)


class PubdatePreservationTests(TestCase):
    def test_pubdate_survives_a_payload_that_drops_it(self):
        import time as time_module

        from core.tasks.fetch_feeds import _process_feed_entries

        feed = Feed.objects.create(
            feed_url="https://example.com/pub.xml", max_posts=20
        )
        published = time_module.struct_time((2024, 5, 1, 12, 0, 0, 2, 122, 0))
        first_payload = [
            {
                "id": "guid-1",
                "link": "https://example.com/a",
                "title": "A",
                "summary": "first body",
                "published_parsed": published,
            }
        ]
        _process_feed_entries(feed, first_payload)
        entry = feed.entries.get()
        self.assertIsNotNone(entry.pubdate)

        # The publisher re-serves the same item without <published>: the
        # stored pubdate must survive, exactly like ``updated`` already does.
        second_payload = [
            {
                "id": "guid-1",
                "link": "https://example.com/a",
                "title": "A",
                "summary": "first body",
            }
        ]
        _process_feed_entries(feed, second_payload)
        entry.refresh_from_db()
        self.assertIsNotNone(entry.pubdate)
        self.assertEqual(entry.pubdate.year, 2024)


class LibreTranslateGetRequestTests(TestCase):
    def test_get_parameters_ride_in_the_query_string(self):
        import json as jsonlib

        from core.models import LibreTranslateAgent

        agent = LibreTranslateAgent(
            name="LT", server_url="https://libre.example.com", api_key="secret"
        )
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return jsonlib.dumps([]).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["data"] = req.data
            return FakeResponse()

        with patch("core.models.agent.request.urlopen", side_effect=fake_urlopen):
            agent._api_languages()

        self.assertIn("api_key=secret", captured["url"])
        self.assertIsNone(captured["data"])


class ManualFetchBytesTests(TestCase):
    def test_feedparser_receives_bytes_not_decoded_text(self):
        import io
        from unittest import mock

        from core.tasks.fetch_feeds import manual_fetch_feed

        response = mock.Mock(status_code=200)
        response.content = "<rss></rss>".encode("utf-8")
        client = mock.MagicMock()
        client.get.return_value = response
        client_cls = mock.MagicMock()
        client_cls.return_value.__enter__.return_value = client

        with patch("httpx.Client", client_cls), patch(
            "core.tasks.fetch_feeds.feedparser.parse"
        ) as mock_parse:
            mock_parse.return_value = type(
                "F", (), {"bozo": False, "entries": ["x"], "get": lambda s, *a: None}
            )()
            manual_fetch_feed("https://example.com/rss")

        payload = mock_parse.call_args[0][0]
        self.assertIsInstance(payload, (bytes, io.BufferedIOBase))
