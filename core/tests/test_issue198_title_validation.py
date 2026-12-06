"""Issue #198: a title "translation" that cannot be a title is never saved."""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from core.models import Entry, EntryTaskState, Feed, OpenAIAgent
from core.tasks.translate_feeds import translate_feed
from core.tasks.utils import title_rejection_reason

QUESTION = "Could Prediction Markets Have Prevented the Iraq War?"
ESSAY = (
    "Prediction markets aggregate dispersed information into a single price. "
    "Whether they could have prevented the war depends on several factors. "
) * 20


class TitleRejectionReasonTests(SimpleTestCase):
    def test_answer_instead_of_translation_is_rejected(self):
        self.assertEqual(
            title_rejection_reason(QUESTION, ESSAY, "Chinese Simplified"),
            "suspicious_expansion",
        )
        self.assertEqual(
            title_rejection_reason(QUESTION, "这是一个很长的回答。" * 60, "Chinese Simplified"),
            "suspicious_expansion",
        )

    def test_wrong_script_is_rejected(self):
        self.assertEqual(
            title_rejection_reason(
                QUESTION,
                "No, prediction markets could not have prevented it.",
                "Chinese Simplified",
            ),
            "target_script_mismatch",
        )

    def test_real_translations_pass(self):
        cases = [
            (QUESTION, "预测市场本可以阻止伊拉克战争吗？", "Chinese Simplified"),
            (QUESTION, "予測市場はイラク戦争を防げたか？", "Japanese"),
            (QUESTION, "Могли ли рынки предсказаний предотвратить войну?", "Russian"),
            (QUESTION, "Hätten Prognosemärkte den Irakkrieg verhindern können?", "German"),
            ("预测市场能阻止战争吗？", "Could prediction markets have stopped the war?", "English"),
            ("AI", "人工智能（Artificial Intelligence）的最新进展综述", "Chinese Simplified"),
        ]
        for source, candidate, language in cases:
            with self.subTest(candidate=candidate):
                self.assertIsNone(title_rejection_reason(source, candidate, language))

    def test_untranslatable_title_returned_unchanged_passes(self):
        title = "OpenAI DevDay 2026 Keynote Livestream"
        self.assertIsNone(title_rejection_reason(title, title, "Chinese Simplified"))
        self.assertIsNone(
            title_rejection_reason(title, f" {title}\n", "Chinese Simplified")
        )

    def test_unchanged_title_with_normalised_punctuation_passes(self):
        self.assertIsNone(
            title_rejection_reason(
                "OpenAI DevDay 2026 – Keynote Livestream",
                "OpenAI DevDay 2026 - Keynote Livestream.",
                "Chinese Simplified",
            )
        )

    def test_short_latin_output_is_not_judged(self):
        self.assertIsNone(
            title_rejection_reason("iPhone 18 Pro", "iPhone 18 Pro Max", "Korean")
        )


class TitleValidationPipelineTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key", model="m", max_tokens=5000
        )
        self.feed = Feed.objects.create(
            name="F",
            feed_url="https://example.com/f.xml",
            target_language="Chinese Simplified",
            translate_title=True,
        )
        self.feed.translator = self.agent
        self.feed.save()
        self.entry = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/1",
            original_title=QUESTION,
            pubdate=timezone.now(),
        )

    def _run(self, text, tokens=40):
        with patch.object(
            OpenAIAgent, "translate", return_value={"text": text, "tokens": tokens}
        ) as translate:
            saved = translate_feed(self.feed, target_field="title")
        return saved, translate

    def test_rejected_title_is_not_saved_and_is_billed_once(self):
        saved, translate = self._run(ESSAY)

        self.assertEqual(saved, 0)
        # One paid call per round: the rejection is not replayed in-round.
        self.assertEqual(translate.call_count, 1)
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.translated_title)
        self.assertFalse(self.feed.translation_status)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_tokens, 40)

        state = EntryTaskState.objects.get(entry=self.entry, stage="title")
        self.assertEqual(state.status, EntryTaskState.STATUS_FAILED)
        self.assertEqual(state.last_error_type, "invalid_output")
        self.assertIn("suspicious_expansion", state.last_error)
        self.assertIn(ESSAY[:50], state.last_error)

    def test_rejected_title_from_a_character_billed_engine_is_billed(self):
        with patch.object(
            OpenAIAgent, "translate", return_value={"text": ESSAY, "characters": 53}
        ):
            translate_feed(self.feed, target_field="title")

        self.assertEqual(self.feed.total_characters, 53)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_characters, 53)
        self.assertEqual(self.feed.total_tokens, 0)

    def test_rejected_text_is_escaped_in_the_admin_log(self):
        from core.admin import core_admin_site
        from core.admin.feed_admin import FeedAdmin

        payload = "<img src=x onerror=alert(1)>"
        self._run(payload + " " + ESSAY)

        self.assertIn(payload, self.feed.log)
        html = FeedAdmin(Feed, core_admin_site).show_log(self.feed)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)

    def test_rejected_title_backs_off_instead_of_paying_every_cycle(self):
        self._run(ESSAY)
        saved, translate = self._run(ESSAY)

        self.assertEqual(saved, 0)
        translate.assert_not_called()
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_tokens, 40)

    @override_settings(ENTRY_RETRY_BASE_DELAY_SECONDS=0, ENTRY_MAX_RETRY_ATTEMPTS=3)
    def test_repeated_rejection_pauses_the_entry(self):
        for _ in range(3):
            self._run(ESSAY)
        state = EntryTaskState.objects.get(entry=self.entry, stage="title")
        self.assertEqual(state.status, EntryTaskState.STATUS_PAUSED)

        saved, translate = self._run(ESSAY)
        translate.assert_not_called()
        # A paused entry no longer keeps the feed in the failed state.
        self.assertTrue(self.feed.translation_status)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_tokens, 120)

    @override_settings(ENTRY_RETRY_BASE_DELAY_SECONDS=0)
    def test_valid_title_after_rejection_is_saved(self):
        self._run(ESSAY)
        saved, _ = self._run("预测市场本可以阻止伊拉克战争吗？", tokens=25)

        self.assertEqual(saved, 1)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.translated_title, "预测市场本可以阻止伊拉克战争吗？")
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.total_tokens, 65)
        state = EntryTaskState.objects.get(entry=self.entry, stage="title")
        self.assertEqual(state.status, EntryTaskState.STATUS_SUCCEEDED)
