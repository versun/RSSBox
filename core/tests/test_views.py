from django.test import TestCase, RequestFactory
from django.http import Http404, JsonResponse
from unittest.mock import patch, MagicMock
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.urls import reverse
from django.contrib.messages.storage.fallback import FallbackStorage
import io
import json

from ..models import Feed, Tag
from ..views import rss, tag as tag_view, import_opml, _make_response


class ViewsTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.feed = Feed.objects.create(
            name="Test Feed", feed_url="https://example.com/rss.xml", slug="test-feed"
        )
        self.tag = Tag.objects.create(name="Test Tag", slug="test-tag")

    def _create_opml_file(self, content, filename="test.opml"):
        """Helper method to create OPML file for testing."""
        return InMemoryUploadedFile(
            file=io.BytesIO(content.encode("utf-8")),
            field_name="opml_file",
            name=filename,
            content_type="application/xml",
            size=len(content),
            charset="utf-8",
        )

    def _setup_request_with_messages(self, request):
        """Helper method to setup request with messages."""
        setattr(request, "session", "session")
        messages = FallbackStorage(request)
        setattr(request, "_messages", messages)
        return messages

    @patch("core.views.cache_rss")
    def test_rss_feed_view_found(self, mock_cache_rss):
        """Test the rss view when the feed is found."""
        mock_cache_rss.return_value = (
            "<rss><channel><title>Test Feed</title></channel></rss>"
        )

        request = self.factory.get(f"/rss/{self.feed.slug}")
        response = rss(request, self.feed.slug)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/xml; charset=utf-8")
        mock_cache_rss.assert_called_once_with(self.feed.slug, "t", "xml")

    def test_rss_feed_view_not_found(self):
        """Test the rss view when the feed is not found."""
        request = self.factory.get("/rss/non-existent-slug")
        response = rss(request, "non-existent-slug")
        self.assertEqual(response.status_code, 404)

    @patch("core.views.cache_tag")
    def test_tag_view_found(self, mock_cache_tag):
        """Test the tag view when the tag is found."""
        mock_cache_tag.return_value = (
            "<rss><channel><title>Tag Feed</title></channel></rss>"
        )

        request = self.factory.get(f"/tag/{self.tag.slug}")
        response = tag_view(request, self.tag.slug)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/xml; charset=utf-8")
        mock_cache_tag.assert_called_once_with(self.tag.slug, "t", "xml")

    def test_tag_view_not_found(self):
        """Test the tag view when the tag is not found."""
        request = self.factory.get("/tag/non-existent-tag")
        response = tag_view(request, "non-existent-tag")
        self.assertEqual(response.status_code, 404)

    @patch("core.views.cache_tag")
    def test_tag_view_chinese_slug(self, mock_cache_tag):
        """Test tag view with Chinese slug."""
        chinese_tag = Tag.objects.create(name="深度学习")
        mock_cache_tag.return_value = "<rss><channel><title>Deep Learning</title></channel></rss>"

        request = self.factory.get(f"/tag/{chinese_tag.slug}")
        response = tag_view(request, chinese_tag.slug)

        self.assertEqual(response.status_code, 200)
        self.assertIn("filename*=utf-8''%E6%B7%B1%E5%BA%A6%E5%AD%A6%E4%B9%A0.xml", response["Content-Disposition"])
        mock_cache_tag.assert_called_once_with(chinese_tag.slug, "t", "xml")

    def test_make_response_content_disposition(self):
        """Test _make_response sets Content-Disposition header correctly."""
        # ASCII filename
        resp_ascii = _make_response("<feed/>", "tech")
        self.assertEqual(resp_ascii["Content-Disposition"], 'inline; filename="tech.xml"')

        # Unicode filename
        resp_unicode = _make_response("<feed/>", "人工智能")
        self.assertEqual(
            resp_unicode["Content-Disposition"],
            "inline; filename*=utf-8''%E4%BA%BA%E5%B7%A5%E6%99%BA%E8%83%BD.xml",
        )

    def test_import_opml_success(self):
        """Test the import_opml view with a valid OPML file."""
        opml_content = """
        <opml version="2.0">
            <body>
                <outline text="Feed 1" title="Feed 1" type="rss" xmlUrl="http://example.com/feed1.xml" />
            </body>
        </opml>
        """
        opml_file = self._create_opml_file(opml_content, "feeds.opml")
        request = self.factory.post("/fake-url", {"opml_file": opml_file})
        messages = self._setup_request_with_messages(request)

        initial_feed_count = Feed.objects.count()
        response = import_opml(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("admin:core_feed_changelist"))
        self.assertEqual(Feed.objects.count(), initial_feed_count + 1)
        self.assertTrue(
            Feed.objects.filter(feed_url="http://example.com/feed1.xml").exists()
        )
        self.assertIn("OPML file imported successfully.", [str(m) for m in messages])

    def test_import_opml_with_nested_categories(self):
        """Test importing an OPML file with nested categories."""
        opml_content = """
        <opml version="2.0">
            <body>
                <outline text="News">
                    <outline text="Tech News" title="Tech News" type="rss" xmlUrl="http://example.com/technews.xml" />
                </outline>
            </body>
        </opml>
        """
        opml_file = self._create_opml_file(opml_content, "nested.opml")
        request = self.factory.post("/fake-url", {"opml_file": opml_file})
        self._setup_request_with_messages(request)

        import_opml(request)

        self.assertTrue(
            Feed.objects.filter(feed_url="http://example.com/technews.xml").exists()
        )
        new_feed = Feed.objects.get(feed_url="http://example.com/technews.xml")
        self.assertTrue(new_feed.tags.filter(name="News").exists())

    def test_import_opml_reuses_feeds_and_tags_with_duplicate_keys(self):
        """The same feed URL in two languages, or two tags with one name,
        must not abort the import."""
        url = "http://example.com/shared.xml"
        Feed.objects.create(feed_url=url, target_language="English")
        Feed.objects.create(feed_url=url, target_language="French")
        Tag.objects.create(name="News")
        Tag.objects.create(name="News")
        opml_content = f"""
        <opml version="2.0">
            <body>
                <outline text="News">
                    <outline text="Shared" type="rss" xmlUrl="{url}" />
                    <outline text="Local" type="rss" xmlUrl="file:///etc/passwd" />
                </outline>
            </body>
        </opml>
        """
        request = self.factory.post(
            "/fake-url", {"opml_file": self._create_opml_file(opml_content)}
        )
        messages = self._setup_request_with_messages(request)

        import_opml(request)

        self.assertIn("OPML file imported successfully.", [str(m) for m in messages])
        self.assertEqual(Feed.objects.filter(feed_url=url).count(), 2)
        self.assertEqual(Tag.objects.filter(name="News").count(), 2)
        self.assertTrue(Feed.objects.filter(feed_url=url, tags__name="News").exists())
        self.assertFalse(Feed.objects.filter(feed_url__startswith="file:").exists())

    def test_import_opml_accepts_file_spooled_to_disk(self):
        """Uploads above FILE_UPLOAD_MAX_MEMORY_SIZE arrive as temporary files."""
        from django.core.files.uploadedfile import TemporaryUploadedFile

        opml_file = TemporaryUploadedFile("big.opml", "application/xml", 0, "utf-8")
        opml_file.write(
            b'<opml version="2.0"><body><outline text="Big" type="rss" '
            b'xmlUrl="http://example.com/big.xml" /></body></opml>'
        )
        opml_file.seek(0)
        request = self.factory.post("/fake-url")
        request._files = {"opml_file": opml_file}
        request._post = {}
        self._setup_request_with_messages(request)

        import_opml(request)

        self.assertTrue(
            Feed.objects.filter(feed_url="http://example.com/big.xml").exists()
        )

    def test_import_opml_invalid_file(self):
        """Test importing an invalid OPML file (missing body)."""
        opml_content = "<opml version='2.0'><head></head></opml>"
        opml_file = self._create_opml_file(opml_content, "invalid.opml")
        request = self.factory.post("/fake-url", {"opml_file": opml_file})
        messages = self._setup_request_with_messages(request)

        initial_feed_count = Feed.objects.count()
        import_opml(request)

        self.assertEqual(Feed.objects.count(), initial_feed_count)
        self.assertIn("Invalid OPML: Missing body element", [str(m) for m in messages])

    @patch("core.views.feed2json")
    @patch("core.views.cache_rss")
    def test_rss_view_json_format(self, mock_cache_rss, mock_feed2json):
        """Test the rss view with format='json'."""
        mock_cache_rss.return_value = (
            "<rss><channel><title>Test Feed</title></channel></rss>"
        )
        mock_feed2json.return_value = {"title": "JSON Feed"}

        request = self.factory.get(f"/rss/{self.feed.slug}")
        response = rss(request, self.feed.slug, feed_type="o", format="json")

        mock_cache_rss.assert_called_once_with(self.feed.slug, "o", "json")
        mock_feed2json.assert_called_once_with(
            "<rss><channel><title>Test Feed</title></channel></rss>"
        )
        self.assertIsInstance(response, JsonResponse)
        self.assertEqual(response.status_code, 200)
        json_content = json.loads(response.content)
        self.assertEqual(json_content["title"], "JSON Feed")

    @patch("core.views.feed2json")
    @patch("core.views.cache_rss")
    def test_rss_view_json_format_no_feed_data(
        self, mock_cache_rss, mock_feed2json
    ):
        """Test the rss view with format='json' when no feed data is available."""
        mock_cache_rss.return_value = None  # No feed data
        mock_feed2json.return_value = {"title": "JSON Feed"}

        request = self.factory.get(f"/rss/{self.feed.slug}")
        response = rss(request, self.feed.slug, format="json")

        self.assertIsInstance(response, JsonResponse)
        self.assertEqual(response.status_code, 404)
        json_content = json.loads(response.content)
        self.assertEqual(json_content["error"], "No feed data available")

    @patch("core.views.cache_rss")
    def test_rss_view_xml_format_no_feed_data(self, mock_cache_rss):
        """Test the rss view with format='xml' when no feed data is available."""
        mock_cache_rss.return_value = None  # No feed data

        request = self.factory.get(f"/rss/{self.feed.slug}")
        response = rss(request, self.feed.slug, format="xml")

        self.assertEqual(response.status_code, 404)

    @patch("core.views.cache_rss")
    def test_rss_view_returns_generated_content(self, mock_cache_rss):
        """The view no longer pre-reads a legacy key; whatever cache_rss
        returns (fresh or internally cached) is served."""
        cached_content = "<rss><channel><title>Cached Feed</title></channel></rss>"
        mock_cache_rss.return_value = cached_content

        request = self.factory.get(f"/rss/{self.feed.slug}")
        response = rss(request, self.feed.slug)

        self.assertEqual(response.status_code, 200)
        mock_cache_rss.assert_called_once_with(self.feed.slug, "t", "xml")
        response_content = response.content
        self.assertEqual(response_content, cached_content.encode())

    @patch("core.views.cache_tag")
    def test_tag_view_returns_generated_content(self, mock_cache_tag):
        """Same delegation check for the tag view."""
        cached_content = "<rss><channel><title>Cached Tag Feed</title></channel></rss>"
        mock_cache_tag.return_value = cached_content

        request = self.factory.get(f"/tag/{self.tag.slug}")
        response = tag_view(request, self.tag.slug)

        self.assertEqual(response.status_code, 200)
        mock_cache_tag.assert_called_once_with(self.tag.slug, "t", "xml")
        response_content = response.content
        self.assertEqual(response_content, cached_content.encode())

    @patch("core.views.cache_tag")
    def test_tag_view_exception_handling(self, mock_cache_tag):
        """Test the tag view when an exception occurs."""
        mock_cache_tag.side_effect = Exception("Cache tag error")

        request = self.factory.get(f"/tag/{self.tag.slug}")
        response = tag_view(request, self.tag.slug)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.content,
            b"Feed not found, Maybe it's still in progress, Please try again later.",
        )

    def test_import_opml_get_request(self):
        """Test the import_opml view with GET request."""
        request = self.factory.get("/fake-url")
        response = import_opml(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("admin:core_feed_changelist"))

    def test_import_opml_no_file_uploaded(self):
        """Test the import_opml view when no file is uploaded."""
        request = self.factory.post("/fake-url", {})
        messages = self._setup_request_with_messages(request)

        response = import_opml(request)

        self.assertEqual(response.status_code, 302)
        self.assertIn("Please upload a valid OPML file.", [str(m) for m in messages])

    def test_import_opml_invalid_file_type(self):
        """Test the import_opml view with invalid file type."""
        # Create a mock file that's not InMemoryUploadedFile
        mock_file = MagicMock()
        mock_file.name = "test.txt"

        request = self.factory.post("/fake-url", {"opml_file": mock_file})
        messages = self._setup_request_with_messages(request)

        response = import_opml(request)

        self.assertEqual(response.status_code, 302)
        # The mock file will cause XML parsing error, so we check for that instead
        self.assertTrue(any("XML syntax error:" in str(m) for m in messages))

    def test_import_opml_xml_syntax_error(self):
        """Test the import_opml view with XML syntax error."""
        invalid_xml = "<opml version='2.0'><body><outline>"
        opml_file = self._create_opml_file(invalid_xml, "invalid.opml")
        request = self.factory.post("/fake-url", {"opml_file": opml_file})
        messages = self._setup_request_with_messages(request)

        initial_feed_count = Feed.objects.count()
        import_opml(request)

        self.assertEqual(Feed.objects.count(), initial_feed_count)
        self.assertTrue(any("XML syntax error:" in str(m) for m in messages))

    def test_import_opml_general_exception(self):
        """Test the import_opml view with general exception."""
        opml_content = """
        <opml version="2.0">
            <body>
                <outline text="Feed 1" title="Feed 1" type="rss" xmlUrl="http://example.com/feed1.xml" />
            </body>
        </opml>
        """
        opml_file = self._create_opml_file(opml_content, "feeds.opml")
        request = self.factory.post("/fake-url", {"opml_file": opml_file})
        messages = self._setup_request_with_messages(request)

        with patch(
            "core.views.Feed.objects.create", side_effect=Exception("Database error")
        ):

            initial_feed_count = Feed.objects.count()
            import_opml(request)

            self.assertEqual(Feed.objects.count(), initial_feed_count)
            self.assertTrue(
                any("Error importing OPML file:" in str(m) for m in messages)
            )

    def test_import_opml_with_tags(self):
        """Test importing an OPML file with tags."""
        opml_content = """
        <opml version="2.0">
            <body>
                <outline text="Technology">
                    <outline text="Tech Blog" title="Tech Blog" type="rss" xmlUrl="http://example.com/tech.xml" />
                </outline>
            </body>
        </opml>
        """
        opml_file = self._create_opml_file(opml_content, "with_tags.opml")
        request = self.factory.post("/fake-url", {"opml_file": opml_file})
        self._setup_request_with_messages(request)

        initial_feed_count = Feed.objects.count()
        initial_tag_count = Tag.objects.count()

        import_opml(request)

        self.assertEqual(Feed.objects.count(), initial_feed_count + 1)
        self.assertEqual(Tag.objects.count(), initial_tag_count + 1)

        new_feed = Feed.objects.get(feed_url="http://example.com/tech.xml")
        new_tag = Tag.objects.get(name="Technology")
        self.assertTrue(new_feed.tags.filter(name="Technology").exists())


class ImportOpmlAccessTestCase(TestCase):
    """GHSA-6g83-8v98-rq5v: OPML import must not be reachable anonymously."""

    OPML = (
        b'<?xml version="1.0"?><opml version="1.0"><body>'
        b'<outline text="x" xmlUrl="http://169.254.169.254/latest/meta-data/"/>'
        b"</body></opml>"
    )

    def _post(self, url):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        token = "a" * 32
        client.cookies["csrftoken"] = token
        opml = SimpleUploadedFile("a.opml", self.OPML, content_type="text/xml")
        return client.post(url, {"opml_file": opml}, HTTP_X_CSRFTOKEN=token)

    def test_public_import_route_does_not_create_feeds(self):
        response = self._post("/rss/import_opml/")
        self.assertNotEqual(response.status_code, 302)
        self.assertEqual(Feed.objects.count(), 0)

    def test_admin_import_route_requires_login(self):
        response = self._post(reverse("admin:core_feed_import_opml"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.assertEqual(Feed.objects.count(), 0)
