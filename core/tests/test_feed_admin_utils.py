import time
from django.test import SimpleTestCase, TestCase
from django.utils.safestring import SafeString

from utils.modelAdmin_utils import render_log, status_icon
from core.cache import generate_atom_feed
from core.tasks.fetch_feeds import convert_struct_time_to_datetime
from core.models import Feed


class AdminUtilsTests(SimpleTestCase):
    """Unit tests for admin utility functions."""

    def test_status_icon_states(self):
        """Test status_icon for different states."""
        # Test loading state
        self.assertIn("icon-loading.svg", str(status_icon(None)))

        # Test success state
        html = status_icon(True)
        self.assertIsInstance(html, SafeString)
        self.assertIn("icon-yes.svg", str(html))

        # Test error state
        self.assertIn("icon-no.svg", str(status_icon(False)))

    def test_log_keeps_line_breaks_and_escapes_everything_else(self):
        html = render_log(
            "12:00 Fetch Completed <br>"
            "12:01 Error processing entry https://e.com/?a=1&b=2: "
            "Rejected title: <img src=x onerror=alert(1)><BR/>"
            "12:02 Error for '<script>alert(2)</script>'\n"
            "12:03 Done\n"
        )

        self.assertIsInstance(html, SafeString)
        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn("&lt;script&gt;alert(2)&lt;/script&gt;", html)
        self.assertIn("a=1&amp;b=2", html)
        self.assertEqual(html.count("<br>"), 3)
        self.assertIn("12:03 Done", html)

    def test_missing_log_renders_an_empty_block(self):
        for log in (None, ""):
            html = render_log(log)
            self.assertIn("<summary>show</summary>", html)
            self.assertNotIn("None", html)
            self.assertNotIn("<br>", html)


class FeedActionUtilityTests(TestCase):
    """Tests for feed action utility functions."""

    def test_utility_functions(self):
        """Test convert_struct_time_to_datetime and generate_atom_feed."""
        # Test time conversion
        struct_t = time.gmtime(0)
        dt = convert_struct_time_to_datetime(struct_t)
        self.assertEqual(int(dt.timestamp()), 0)
        self.assertIsNone(convert_struct_time_to_datetime(None))

        # Test atom feed generation
        feed = Feed.objects.create(feed_url="https://example.com/rss.xml", name="Test")
        xml = generate_atom_feed(feed, feed_type="o")
        self.assertIsInstance(xml, str)
        self.assertTrue(xml.startswith("<?xml"))
        self.assertIn(str(feed.id), xml)
