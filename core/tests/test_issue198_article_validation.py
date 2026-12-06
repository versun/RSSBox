"""Issue #198: a fetched page that is not the feed item never replaces it."""

from pathlib import Path
from unittest.mock import patch

import newspaper
from django.test import TestCase
from django.utils import timezone

from core.models import Entry, Feed, OpenAIAgent
from core.tasks.translate_feeds import _article_matches_entry, translate_feed

FIXTURE = Path(__file__).parent / "fixtures" / "mises_notes_margin.html"
URL = "https://mises.org/notes-margin/did-republicans-learn-their-lesson"
TITLE = "Did Republicans Learn Their Lesson?"
RSS_BODY = (
    "<p>Chuck Baldwin is glad Trump lost. But he probably will learn nothing "
    "from the election. He's remain \"Israel First, America Last.\"</p>"
)

ARTICLE_BODY = (
    "Central banks around the world raised interest rates again this quarter. "
    "Economists warn that inflation expectations remain unanchored, and that "
    "monetary tightening will slow housing construction well into next year. "
) * 6
ARTICLE_PAGE = f"""<html><head><title>Rates</title></head><body>
<nav><a href="/">Home</a><a href="/about">About</a></nav>
<article><h1>Central Banks Raise Rates Again</h1>
{"".join(f"<p>{ARTICLE_BODY}</p>" for _ in range(3))}
</article>
<footer><p>Copyright</p></footer></body></html>"""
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


class ArticleMatchesEntryTests(TestCase):
    def _entry(self, title, content, summary=""):
        return Entry(original_title=title, original_content=content, original_summary=summary)

    def test_unrelated_text_is_rejected(self):
        entry = self._entry(TITLE, RSS_BODY)
        blurb = (
            "<p>The Mises Institute is a non-profit organization that exists to "
            "promote teaching and research in the Austrian School of economics.</p>"
        )
        self.assertFalse(_article_matches_entry(entry, blurb))

    def test_full_text_of_the_teaser_is_accepted(self):
        entry = self._entry("Central Banks Raise Rates Again", ARTICLE_TEASER)
        self.assertTrue(_article_matches_entry(entry, f"<p>{ARTICLE_BODY}</p>"))

    def test_addresses_in_an_aggregator_item_do_not_count_against_the_page(self):
        entry = self._entry(
            "Show HN: Pgrust – a Postgres rewrite in Rust that passes the regression tests",
            '<p>Article URL: <a href="https://github.com/malisper/pgrust">'
            "https://github.com/malisper/pgrust</a></p>"
            '<p>Comments URL: <a href="https://news.ycombinator.com/item?id=44000000">'
            "https://news.ycombinator.com/item?id=44000000</a></p>"
            "<p>Points: 231</p><p># Comments: 87</p>",
        )
        readme = (
            "<p>pgrust is an experimental rewrite of PostgreSQL in Rust. It currently "
            "passes most of the upstream regression suite and reuses the on-disk "
            "format, so an existing data directory opens without a dump and restore.</p>"
        )
        self.assertTrue(_article_matches_entry(entry, readme))

    def test_a_page_carrying_the_title_is_accepted_despite_a_boilerplate_body(self):
        boilerplate = (
            "<p>Submitted by a reader to the weekly newsletter. Discuss this story, "
            "vote for your favourite links and browse the archive of earlier issues. "
            "Sponsored listings appear between community picks every Thursday.</p>"
        )
        entry = self._entry("Central Banks Raise Interest Rates Again", boilerplate)
        self.assertTrue(_article_matches_entry(entry, f"<p>{ARTICLE_BODY}</p>"))
        # The same body next to a page that ignores the title is still rejected.
        self.assertFalse(
            _article_matches_entry(
                entry,
                "<p>The Mises Institute is a non-profit organization that exists to "
                "promote teaching and research in the Austrian School of economics.</p>",
            )
        )

    def test_feed_item_with_too_little_text_is_not_judged(self):
        entry = self._entry("Blockade Iran?", "")
        self.assertTrue(_article_matches_entry(entry, "<p>Anything at all.</p>"))

    def test_unspaced_scripts_are_compared_by_character_pairs(self):
        entry = self._entry(
            "央行再次加息", "<p>全球央行本季度再次加息，经济学家警告通胀预期仍未稳定。</p>"
        )
        self.assertTrue(
            _article_matches_entry(
                entry,
                "<p>本季度全球多家央行再次加息。多位经济学家警告说，通胀预期仍未稳定，"
                "货币紧缩将拖累明年的住房建设。</p>",
            )
        )
        self.assertFalse(
            _article_matches_entry(
                entry, "<p>本研究所是一家非营利机构，致力于推广奥地利学派的教学与研究。</p>"
            )
        )


class FetchedArticleValidationTests(TestCase):
    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name="Agent", api_key="key", model="m", max_tokens=5000
        )
        self.feed = Feed.objects.create(
            name="Mises",
            feed_url="https://mises.org/feed",
            target_language="Chinese Simplified",
            translate_content=True,
            fetch_article=True,
        )
        self.feed.translator = self.agent
        self.feed.save()

    def _entry(self, link, title, body):
        return Entry.objects.create(
            feed=self.feed,
            link=link,
            original_title=title,
            translated_title="已有标题",
            original_content=body,
            original_summary=body,
            pubdate=timezone.now(),
        )

    def _translate(self):
        with patch.object(
            OpenAIAgent, "translate", return_value={"text": "<p>译文</p>", "tokens": 30}
        ) as translate:
            translate_feed(self.feed, target_field="content")
        return translate

    def test_real_page_whose_extraction_is_a_sidebar_keeps_the_feed_body(self):
        entry = self._entry(URL, TITLE, RSS_BODY)
        html = FIXTURE.read_text(encoding="utf-8")

        # Guard the premise: the extractor really does pick the wrong region.
        article = newspaper.Article(URL)
        article.download(input_html=html)
        article.parse()
        self.assertNotIn("Chuck Baldwin", article.text)
        self.assertGreater(len(article.text), 500)

        with _parse_offline(html):
            translate = self._translate()

        entry.refresh_from_db()
        self.assertEqual(entry.original_content, RSS_BODY)
        self.assertFalse(entry.article_fetched)
        self.assertEqual(entry.translated_title, "已有标题")
        self.assertEqual(entry.translated_content, "<p>译文</p>")
        translate.assert_called_once()
        self.assertIn("Chuck Baldwin", translate.call_args.kwargs["text"])
        self.assertIn("does not match the feed item", self.feed.log)

    def test_ordinary_article_still_replaces_the_teaser(self):
        entry = self._entry(
            "https://example.com/rates", "Central Banks Raise Rates Again", ARTICLE_TEASER
        )

        with _parse_offline(ARTICLE_PAGE):
            translate = self._translate()

        entry.refresh_from_db()
        self.assertTrue(entry.article_fetched)
        self.assertIn("monetary tightening", entry.original_content)
        self.assertGreater(len(entry.original_content), len(ARTICLE_TEASER))
        self.assertIn("monetary tightening", translate.call_args.kwargs["text"])
        self.assertNotIn("does not match", self.feed.log)
