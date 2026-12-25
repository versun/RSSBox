from django.test import TestCase
from django.test.client import RequestFactory
from django.contrib.admin import ModelAdmin
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages.storage.fallback import FallbackStorage
from django.urls import reverse
from lxml import etree
import uuid

from ..models import DecisionsAgent, Feed, Entry, Tag, Filter, OpenAIAgent
from ..actions import (
    clean_translated_content,
    _generate_opml_feed,
    clean_ai_summary,
    clean_filter_results,
    export_original_feed_as_opml,
    export_translated_feed_as_opml,
    feed_force_update,
    tag_force_update,
    feed_batch_modify,
)
from unittest.mock import patch


class ActionsTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.feed = Feed.objects.create(
            name="Test Feed", feed_url="https://example.com/rss.xml"
        )
        self.entry1 = Entry.objects.create(
            feed=self.feed,
            original_title="Title 1",
            translated_title="Translated Title 1",
            translated_content="Translated Content 1",
            ai_summary="AI summary",
        )
        self.entry2 = Entry.objects.create(
            feed=self.feed,
            original_title="Title 2",
            translated_title="Translated Title 2",
            translated_content="Translated Content 2",
        )
        self.modeladmin = ModelAdmin(Feed, None)

    def _get_request_with_messages(self, method="GET", data=None):
        """Helper to create request with message framework"""
        if method == "GET":
            request = self.factory.get("/")
        else:
            request = self.factory.post("/", data or {})
        setattr(request, "session", "session")
        setattr(request, "_messages", FallbackStorage(request))
        # 添加用户属性以避免认证错误
        setattr(
            request, "user", type("User", (), {"is_active": True, "is_staff": True})()
        )
        return request

    def test_clean_translated_content_action(self):
        """Test cleaning translated content from feed entries."""
        request = self._get_request_with_messages()
        queryset = Feed.objects.filter(id=self.feed.id)

        clean_translated_content(self.modeladmin, request, queryset)

        self.entry1.refresh_from_db()
        self.entry2.refresh_from_db()
        self.assertIsNone(self.entry1.translated_title)
        self.assertIsNone(self.entry1.translated_content)
        self.assertIsNone(self.entry2.translated_title)
        self.assertIsNone(self.entry2.translated_content)

    def test_generate_opml_feed(self):
        """Test the _generate_opml_feed helper function."""
        tag = Tag.objects.create(name="Tech")
        self.feed.tags.add(tag)

        queryset = Feed.objects.filter(id=self.feed.id)
        get_url_func = lambda feed: feed.feed_url

        response = _generate_opml_feed("Test Export", queryset, get_url_func, "test")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/xml")
        self.assertIn(
            'attachment; filename="test_feeds_from_rssbox.opml"',
            response["Content-Disposition"],
        )

        # Parse and validate XML content
        root = etree.fromstring(response.content)
        self.assertEqual(root.tag, "opml")
        self.assertEqual(root.find("head/title").text, "Test Export | RSSBox")
        category_outline = root.find('body/outline[@title="Tech"]')
        self.assertIsNotNone(category_outline)
        feed_outline = category_outline.find("outline")
        self.assertIsNotNone(feed_outline)
        self.assertEqual(feed_outline.get("title"), self.feed.name)
        self.assertEqual(feed_outline.get("xmlUrl"), self.feed.feed_url)

    def test_clean_ai_summary_action(self):
        """Test cleaning AI summary from feed entries."""
        request = self._get_request_with_messages()
        queryset = Feed.objects.filter(id=self.feed.id)

        clean_ai_summary(self.modeladmin, request, queryset)

        self.entry1.refresh_from_db()
        self.assertIsNone(self.entry1.ai_summary)

    @patch("core.actions.task_manager.submit_task")
    def test_feed_force_update_action(self, mock_submit_task):
        """Test the feed_force_update admin action."""
        request = self.factory.get("/")
        queryset = Feed.objects.filter(id=self.feed.id)

        feed_force_update(self.modeladmin, request, queryset)

        self.feed.refresh_from_db()
        self.assertIsNone(self.feed.fetch_status)
        self.assertIsNone(self.feed.translation_status)
        mock_submit_task.assert_called_once()

    @patch("core.actions.task_manager.submit_task")
    def test_tag_force_update_action(self, mock_submit_task):
        """Test the tag_force_update admin action."""
        request = self.factory.get("/")
        tag = Tag.objects.create(name="Test Tag")
        queryset = Tag.objects.filter(id=tag.id)

        tag_force_update(self.modeladmin, request, queryset)

        tag.refresh_from_db()
        self.assertIsNotNone(tag.last_updated)
        self.assertEqual(mock_submit_task.call_count, 2)
        task_names = [call.args[0] for call in mock_submit_task.call_args_list]
        self.assertEqual(len(task_names), len(set(task_names)))
        self.assertIn(f"force_update_tag_{tag.slug}_xml", task_names)
        self.assertIn(f"force_update_tag_{tag.slug}_json", task_names)

    def test_feed_batch_modify_boolean_fields(self):
        """Test batch modify for boolean fields."""
        post_data = {"apply": "Apply", "translate_title": "True", "summary": "False"}
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertTrue(self.feed.translate_title)
        self.assertFalse(self.feed.summary)

    @patch("core.actions.get_translator_agent_choices", return_value=[])
    def test_feed_batch_modify_other_fields(self, mock_all_agents):
        """Test batch modify for non-boolean fields."""
        tag = Tag.objects.create(name="New Tag")
        post_data = {
            "apply": "Apply",
            "update_frequency": "Change",
            "update_frequency_value": "60",
            "tags": "Change",
            "tags_value": [str(tag.id)],
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.update_frequency, 60)
        self.assertIn(tag, self.feed.tags.all())

    @patch("core.models.filter.Filter.clear_ai_filter_cache_results")
    def test_clean_filter_results_action(self, mock_clear_cache):
        """Test cleaning filter results."""
        request = self._get_request_with_messages()
        filter1 = Filter.objects.create(name="Test Filter 1")
        filter2 = Filter.objects.create(name="Test Filter 2")
        queryset = Filter.objects.filter(id__in=[filter1.id, filter2.id])

        clean_filter_results(self.modeladmin, request, queryset)

        self.assertEqual(mock_clear_cache.call_count, 2)

    def test_export_opml_actions(self):
        """Test both original and translated OPML export actions."""
        tag = Tag.objects.create(name="News")
        self.feed.tags.add(tag)
        self.feed.slug = "test-feed"
        self.feed.save()
        queryset = Feed.objects.filter(id=self.feed.id)

        # Test original export
        response = export_original_feed_as_opml(
            self.modeladmin, self.factory.get("/"), queryset
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/xml")
        self.assertIn(
            "original_feeds_from_rssbox.opml", response["Content-Disposition"]
        )

        root = etree.fromstring(response.content)
        self.assertEqual(root.tag, "opml")
        self.assertEqual(
            root.find("head/title").text, "Original Feeds | RSSBox"
        )

        # Test translated export with settings patch
        with patch("core.actions.settings.SITE_URL", "https://test.example.com"):
            response = export_translated_feed_as_opml(
                self.modeladmin, self.factory.get("/"), queryset
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn(
                "translated_feeds_from_rssbox.opml",
                response["Content-Disposition"],
            )

            root = etree.fromstring(response.content)
            self.assertEqual(
                root.find("head/title").text, "Translated Feeds | RSSBox"
            )

    def test_opml_edge_cases(self):
        """Test OPML generation edge cases and error handling."""
        # Test multiple feeds in same category
        tag = Tag.objects.create(name="Tech")
        feed2 = Feed.objects.create(
            name="Feed 2", feed_url="https://example2.com/rss.xml"
        )
        self.feed.tags.add(tag)
        feed2.tags.add(tag)

        queryset = Feed.objects.filter(id__in=[self.feed.id, feed2.id])
        response = _generate_opml_feed("Test", queryset, lambda f: f.feed_url, "test")

        self.assertEqual(response.status_code, 200)
        root = etree.fromstring(response.content)
        category_outline = root.find('body/outline[@title="Tech"]')
        self.assertEqual(len(category_outline.findall("outline")), 2)

        # Test exception handling
        with patch("core.actions.etree.Element", side_effect=Exception("Test error")):
            with patch("core.actions.logger.error") as mock_logger:
                response = _generate_opml_feed(
                    "Test", queryset, lambda f: f.feed_url, "test"
                )
                self.assertEqual(response.status_code, 500)
                mock_logger.assert_called_once()

    def test_feed_batch_modify_comprehensive(self):
        """Test comprehensive batch modify scenarios."""
        # Test boolean field combinations
        post_data = {
            "apply": "Apply",
            "translate_title": "False",
            "translate_content": "True",
            "summary": "False",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translate_title)
        self.assertTrue(self.feed.translate_content)
        self.assertFalse(self.feed.summary)

        # Test translator/summarizer fields - 需要先创建OpenAIAgent
        agent = OpenAIAgent.objects.create(
            name=f"Test Agent {uuid.uuid4()}", api_key="test_key", valid=True
        )
        openai_ct = ContentType.objects.get_for_model(OpenAIAgent)

        post_data = {
            "apply": "Apply",
            "translator": "Change",
            "translator_value": f"{openai_ct.id}:{agent.id}",
            "summarizer": "Change",
            "summarizer_value": str(agent.id),
        }
        request = self._get_request_with_messages("POST", post_data)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.translator_content_type_id, openai_ct.id)
        self.assertEqual(self.feed.translator_object_id, agent.id)
        self.assertEqual(self.feed.summarizer_id, agent.id)

        # Test filter assignment
        filter1 = Filter.objects.create(name="Filter 1")
        filter2 = Filter.objects.create(name="Filter 2")
        post_data = {
            "apply": "Apply",
            "filter": "Change",
            "filter_value": [str(filter1.id), str(filter2.id)],
        }
        request = self._get_request_with_messages("POST", post_data)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        feed_filters = list(self.feed.filters.all())
        self.assertIn(filter1, feed_filters)
        self.assertIn(filter2, feed_filters)

    @patch("core.actions.get_translator_agent_choices", return_value=[])
    @patch("core.actions.core_admin_site.each_context", return_value={})
    def test_feed_batch_modify_form_render(self, mock_context, mock_all_agents):
        """Test batch modify form rendering."""
        Tag.objects.create(name="Test Tag")
        Filter.objects.create(name="Test Filter")

        request = self._get_request_with_messages("GET")
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 200)
        mock_all_agents.assert_called_once()

    def test_feed_batch_modify_keep_fields(self):
        """Test batch modify when fields are set to 'Keep' (no change)."""
        # 设置初始值
        self.feed.translate_title = True
        self.feed.translate_content = False
        self.feed.summary = True
        self.feed.save()

        post_data = {
            "apply": "Apply",
            "translate_title": "Keep",
            "translate_content": "Keep",
            "summary": "Keep",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        # 字段应该保持原值不变
        self.assertTrue(self.feed.translate_title)
        self.assertFalse(self.feed.translate_content)
        self.assertTrue(self.feed.summary)

    def test_feed_batch_modify_default_field_types(self):
        """Test batch modify with default field type handling."""
        post_data = {
            "apply": "Apply",
            "target_language": "Change",
            "target_language_value": "zh-CN",
            "additional_prompt": "Change",
            "additional_prompt_value": "Custom prompt",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.target_language, "zh-CN")
        self.assertEqual(self.feed.additional_prompt, "Custom prompt")

    def test_feed_batch_modify_empty_tags_and_filters(self):
        """Test batch modify with empty tags and filters values."""
        post_data = {
            "apply": "Apply",
            "tags": "Change",
            "tags_value": [],  # 空列表
            "filter": "Change",
            "filter_value": [],  # 空列表
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        # 空值不应该影响现有数据
        self.assertEqual(self.feed.tags.count(), 0)
        self.assertEqual(self.feed.filters.count(), 0)

    def test_feed_batch_modify_numeric_fields(self):
        """Test batch modify with numeric field types."""
        post_data = {
            "apply": "Apply",
            "update_frequency": "Change",
            "update_frequency_value": "30",
            "max_posts": "Change",
            "max_posts_value": "100",
            "summary_detail": "Change",
            "summary_detail_value": "0.8",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.update_frequency, 30)
        self.assertEqual(self.feed.max_posts, 100)
        self.assertEqual(self.feed.summary_detail, 0.8)

    def test_feed_batch_modify_translation_display(self):
        """Test batch modify with translation_display field."""
        post_data = {
            "apply": "Apply",
            "translation_display": "Change",
            "translation_display_value": "2",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.translation_display, 2)

    def test_feed_batch_modify_mixed_boolean_combinations(self):
        """Test various combinations of boolean field modifications."""
        # 测试混合的布尔值组合
        post_data = {
            "apply": "Apply",
            "translate_title": "True",
            "translate_content": "Keep",
            "summary": "False",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertTrue(self.feed.translate_title)
        # translate_content 保持原值（因为设置为"Keep"）
        self.assertFalse(self.feed.summary)

    def test_feed_batch_modify_no_apply_post_data(self):
        """Test batch modify when no 'apply' in POST data (form display)."""
        # 设置初始值
        self.feed.translate_title = False
        self.feed.save()

        post_data = {
            "translate_title": "True",  # 没有 "apply" 键
            "translate_title_value": "True",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        # 应该显示表单而不是处理数据
        self.assertEqual(response.status_code, 200)
        self.feed.refresh_from_db()
        # 字段应该保持原值不变
        self.assertFalse(self.feed.translate_title)

    def test_feed_batch_modify_empty_queryset(self):
        """Test batch modify with empty queryset."""
        post_data = {"apply": "Apply"}
        request = self._get_request_with_messages("POST", post_data)
        empty_queryset = Feed.objects.none()

        response = feed_batch_modify(self.modeladmin, request, empty_queryset)

        # 应该正常处理空查询集
        self.assertEqual(response.status_code, 302)

    def test_feed_batch_modify_invalid_field_values(self):
        """An invalid value reports an error and applies none of the changes."""
        tag = Tag.objects.create(name="Rolled Back Tag")
        original_frequency = self.feed.update_frequency
        post_data = {
            "apply": "Apply",
            "tags": "Change",
            "tags_value": [str(tag.id)],
            "update_frequency": "Change",
            "update_frequency_value": "invalid_number",  # 无效数字
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertEqual(self.feed.update_frequency, original_frequency)
        self.assertEqual(self.feed.tags.count(), 0)
        self.assertEqual(len(list(request._messages)), 1)

    def test_feed_batch_modify_rejects_out_of_range_summary_detail(self):
        post_data = {
            "apply": "Apply",
            "summary_detail": "Change",
            "summary_detail_value": "3",
        }
        request = self._get_request_with_messages("POST", post_data)
        original_detail = self.feed.summary_detail

        feed_batch_modify(
            self.modeladmin, request, Feed.objects.filter(id=self.feed.id)
        )

        self.feed.refresh_from_db()
        self.assertEqual(self.feed.summary_detail, original_detail)

    def test_feed_batch_modify_can_clear_additional_prompt(self):
        Feed.objects.filter(id=self.feed.id).update(additional_prompt="old prompt")
        post_data = {
            "apply": "Apply",
            "additional_prompt": "Change",
            "additional_prompt_value": "",
        }
        request = self._get_request_with_messages("POST", post_data)

        feed_batch_modify(
            self.modeladmin, request, Feed.objects.filter(id=self.feed.id)
        )

        self.feed.refresh_from_db()
        self.assertEqual(self.feed.additional_prompt, "")

    def test_feed_batch_modify_single_feed_multiple_operations(self):
        """Test multiple operations on a single feed in one batch."""
        tag = Tag.objects.create(name="Test Tag")
        filter_obj = Filter.objects.create(name="Test Filter")

        post_data = {
            "apply": "Apply",
            "translate_title": "True",
            "translate_content": "False",
            "summary": "True",
            "update_frequency": "Change",
            "update_frequency_value": "60",
            "tags": "Change",
            "tags_value": [str(tag.id)],
            "filter": "Change",
            "filter_value": [str(filter_obj.id)],
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()

        # 验证所有字段都被正确更新
        self.assertTrue(self.feed.translate_title)
        self.assertFalse(self.feed.translate_content)
        self.assertTrue(self.feed.summary)
        self.assertEqual(self.feed.update_frequency, 60)
        self.assertIn(tag, self.feed.tags.all())
        self.assertIn(filter_obj, self.feed.filters.all())

    def test_feed_batch_modify_ignores_unrequested_tag_and_filter_values(self):
        """When tags/filter stay 'Keep', stray values in POST must not fail the batch."""
        post_data = {
            "apply": "Apply",
            "translate_title": "True",
            "tags": "Keep",
            "tags_value": ["not-an-int"],
            "filter": "Keep",
            "filter_value": [""],
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertTrue(self.feed.translate_title)

    def test_feed_batch_modify_rollback_does_not_bump_cache_versions(self):
        """A failed batch update rolls back without prematurely bumping caches."""
        tag = Tag.objects.create(name="Rollback Cache Tag")
        post_data = {
            "apply": "Apply",
            "tags": "Change",
            "tags_value": [str(tag.id)],
            "max_posts": "Change",
            "max_posts_value": "-5",
        }
        request = self._get_request_with_messages("POST", post_data)
        queryset = Feed.objects.filter(id=self.feed.id)

        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, request, queryset)

        bump.assert_not_called()
        self.assertEqual(self.feed.tags.count(), 0)

    def test_feed_batch_modify_rejects_invalid_update_frequency_bucket(self):
        """Non-cron frequency buckets must be rejected rather than bypassing Feed.save()."""
        original_frequency = self.feed.update_frequency
        for bad_value in ("0", "-15", "20000"):
            post_data = {
                "apply": "Apply",
                "update_frequency": "Change",
                "update_frequency_value": bad_value,
            }
            request = self._get_request_with_messages("POST", post_data)
            feed_batch_modify(
                self.modeladmin, request, Feed.objects.filter(id=self.feed.id)
            )
            self.feed.refresh_from_db()
            self.assertEqual(self.feed.update_frequency, original_frequency)

    def test_feed_batch_modify_filtered_queryset_updates_all_fields_and_bumps_caches(
        self,
    ):
        """Modifying fields that the changelist queryset filters on must not drop
        subsequent updates or cache invalidations."""
        tag1 = Tag.objects.create(name="Filter Tag 1")
        tag2 = Tag.objects.create(name="Filter Tag 2")
        self.feed.tags.add(tag1)

        # Case 1: filtered by tags=tag1, changing tags -> tag2 AND summary -> True
        filtered_by_tag = Feed.objects.filter(pk=self.feed.pk, tags=tag1)
        post_data = {
            "apply": "Apply",
            "tags": "Change",
            "tags_value": [str(tag2.pk)],
            "summary": "True",
        }
        request = self._get_request_with_messages("POST", post_data)
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, request, filtered_by_tag)

        self.feed.refresh_from_db()
        self.assertTrue(self.feed.summary)
        self.assertEqual(list(self.feed.tags.values_list("pk", flat=True)), [tag2.pk])
        bumped = {call.args for call in bump.call_args_list}
        self.assertIn(("rss", self.feed.pk), bumped)
        self.assertIn(("tag", tag1.pk), bumped)
        self.assertIn(("tag", tag2.pk), bumped)

        # Case 2: filtered by translate_title=False, changing translate_title -> True
        filtered_by_flag = Feed.objects.filter(
            pk=self.feed.pk, translate_title=False
        )
        request2 = self._get_request_with_messages(
            "POST", {"apply": "Apply", "translate_title": "True"}
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, request2, filtered_by_flag)

        self.feed.refresh_from_db()
        self.assertTrue(self.feed.translate_title)
        bumped = {call.args for call in bump.call_args_list}
        self.assertIn(("rss", self.feed.pk), bumped)
        self.assertIn(("tag", tag2.pk), bumped)

    def test_feed_batch_modify_rejects_decisions_agent_and_missing_translator(self):
        """DecisionsAgent (filter-only) and nonexistent translator IDs must be rejected."""
        decisions_agent = DecisionsAgent.objects.create(
            name=f"Decisions {uuid.uuid4()}", api_key="dec-key", valid=True
        )
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)
        openai_ct = ContentType.objects.get_for_model(OpenAIAgent)
        queryset = Feed.objects.filter(id=self.feed.id)

        # Submitting DecisionsAgent as translator rolls back the entire batch
        post_data = {
            "apply": "Apply",
            "translate_title": "True",
            "translator": "Change",
            "translator_value": f"{decisions_ct.id}:{decisions_agent.id}",
        }
        request = self._get_request_with_messages("POST", post_data)
        with patch("core.actions.bump_cache_version") as bump:
            response = feed_batch_modify(self.modeladmin, request, queryset)

        self.assertEqual(response.status_code, 302)
        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translate_title)
        self.assertIsNone(self.feed.translator_content_type_id)
        self.assertIsNone(self.feed.translator_object_id)
        bump.assert_not_called()
        self.assertEqual(len(list(request._messages)), 1)

        # Nonexistent OpenAIAgent ID is also rejected cleanly
        post_data_missing = {
            "apply": "Apply",
            "translator": "Change",
            "translator_value": f"{openai_ct.id}:999999",
        }
        request2 = self._get_request_with_messages("POST", post_data_missing)
        response2 = feed_batch_modify(self.modeladmin, request2, queryset)
        self.assertEqual(response2.status_code, 302)
        self.feed.refresh_from_db()
        self.assertIsNone(self.feed.translator_content_type_id)
        self.assertIsNone(self.feed.translator_object_id)
        self.assertEqual(len(list(request2._messages)), 1)

    @patch("core.actions.task_manager.submit_task")
    def test_feed_force_update_messages_user_with_queued_count(self, mock_submit_task):
        """feed_force_update confirms the number of queued feeds via message_user."""
        request = self._get_request_with_messages()
        feed_force_update(
            self.modeladmin, request, Feed.objects.filter(id=self.feed.id)
        )
        msgs = list(request._messages)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].level, messages.SUCCESS)
        self.assertIn("1 feed", str(msgs[0]))

        feed2 = Feed.objects.create(
            name="Feed 2", feed_url="https://example.com/rss2.xml"
        )
        request2 = self._get_request_with_messages()
        feed_force_update(
            self.modeladmin,
            request2,
            Feed.objects.filter(id__in=[self.feed.id, feed2.id]),
        )
        msgs2 = list(request2._messages)
        self.assertEqual(len(msgs2), 1)
        self.assertEqual(msgs2[0].level, messages.SUCCESS)
        self.assertIn("2 feeds", str(msgs2[0]))

    @patch("core.actions.task_manager.submit_task")
    def test_tag_force_update_messages_user_with_queued_count(self, mock_submit_task):
        """tag_force_update confirms the number of queued tags via message_user."""
        tag1 = Tag.objects.create(name="Tag One")
        tag2 = Tag.objects.create(name="Tag Two")

        request = self._get_request_with_messages()
        tag_force_update(self.modeladmin, request, Tag.objects.filter(id=tag1.id))
        msgs = list(request._messages)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].level, messages.SUCCESS)
        self.assertIn("1 tag", str(msgs[0]))

        request2 = self._get_request_with_messages()
        tag_force_update(
            self.modeladmin, request2, Tag.objects.filter(id__in=[tag1.id, tag2.id])
        )
        msgs2 = list(request2._messages)
        self.assertEqual(len(msgs2), 1)
        self.assertEqual(msgs2[0].level, messages.SUCCESS)
        self.assertIn("2 tags", str(msgs2[0]))

    def test_feed_batch_modify_messages_success_and_noop(self):
        """feed_batch_modify emits SUCCESS with counts on change and INFO on no-op."""
        # Zero-change submission -> INFO banner
        request_noop = self._get_request_with_messages(
            "POST", {"apply": "Confirm", "translate_title": "Keep"}
        )
        feed_batch_modify(
            self.modeladmin, request_noop, Feed.objects.filter(id=self.feed.id)
        )
        noop_msgs = list(request_noop._messages)
        self.assertEqual(len(noop_msgs), 1)
        self.assertEqual(noop_msgs[0].level, messages.INFO)
        self.assertIn("No fields", str(noop_msgs[0]))

        # Multi-feed, multi-field submission (translator counts as 1 field) -> SUCCESS
        feed2 = Feed.objects.create(
            name="Feed 2", feed_url="https://example.com/rss-msg.xml"
        )
        agent = OpenAIAgent.objects.create(
            name=f"Msg Agent {uuid.uuid4()}", api_key="k", valid=True
        )
        openai_ct = ContentType.objects.get_for_model(OpenAIAgent)
        request_ok = self._get_request_with_messages(
            "POST",
            {
                "apply": "Confirm",
                "update_frequency": "True",
                "update_frequency_value": "60",
                "translator": "True",
                "translator_value": f"{openai_ct.id}:{agent.id}",
                "translate_title": "True",
            },
        )
        feed_batch_modify(
            self.modeladmin,
            request_ok,
            Feed.objects.filter(id__in=[self.feed.id, feed2.id]),
        )
        ok_msgs = list(request_ok._messages)
        self.assertEqual(len(ok_msgs), 1)
        self.assertEqual(ok_msgs[0].level, messages.SUCCESS)
        self.assertIn("3 fields", str(ok_msgs[0]))
        self.assertIn("2 feeds", str(ok_msgs[0]))

    def test_feed_batch_modify_tags_modes_and_cache_invalidation(self):
        """tags supports Replace, Add, Remove, and Clear modes with cache invalidation."""
        t1 = Tag.objects.create(name="T1")
        t2 = Tag.objects.create(name="T2")
        t3 = Tag.objects.create(name="T3")
        self.feed.tags.add(t1)
        qs = Feed.objects.filter(id=self.feed.id)

        # Add mode: preserves t1, adds t2
        req_add = self._get_request_with_messages(
            "POST", {"apply": "Confirm", "tags": "Add", "tags_value": [str(t2.pk)]}
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_add, qs)
        self.assertEqual(set(self.feed.tags.values_list("pk", flat=True)), {t1.pk, t2.pk})
        bumped = {c.args for c in bump.call_args_list}
        self.assertEqual(bumped, {("tag", t2.pk)})
        self.assertEqual(list(req_add._messages)[0].level, messages.SUCCESS)

        # Remove mode: removes t1, keeps t2 (and ignores t3 which isn't attached)
        req_remove = self._get_request_with_messages(
            "POST",
            {
                "apply": "Confirm",
                "tags": "Remove",
                "tags_value": [str(t1.pk), str(t3.pk)],
            },
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_remove, qs)
        self.assertEqual(set(self.feed.tags.values_list("pk", flat=True)), {t2.pk})
        bumped = {c.args for c in bump.call_args_list}
        self.assertEqual(bumped, {("tag", t1.pk)})

        # Replace mode: replaces t2 with t3, bumps both t2 and t3
        req_replace = self._get_request_with_messages(
            "POST", {"apply": "Confirm", "tags": "Replace", "tags_value": [str(t3.pk)]}
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_replace, qs)
        self.assertEqual(set(self.feed.tags.values_list("pk", flat=True)), {t3.pk})
        bumped = {c.args for c in bump.call_args_list}
        self.assertEqual(bumped, {("tag", t2.pk), ("tag", t3.pk)})

        # Clear mode: removes all tags and ignores stray tags_value
        req_clear = self._get_request_with_messages(
            "POST",
            {"apply": "Confirm", "tags": "Clear", "tags_value": ["not-an-int"]},
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_clear, qs)
        self.assertEqual(self.feed.tags.count(), 0)
        bumped = {c.args for c in bump.call_args_list}
        self.assertEqual(bumped, {("tag", t3.pk)})
        self.assertEqual(list(req_clear._messages)[0].level, messages.SUCCESS)

        # Invalid mode rolls back atomically
        req_bad = self._get_request_with_messages(
            "POST",
            {"apply": "Confirm", "translate_title": "True", "tags": "UnknownMode"},
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_bad, qs)
        self.feed.refresh_from_db()
        self.assertFalse(self.feed.translate_title)
        bump.assert_not_called()
        self.assertEqual(list(req_bad._messages)[0].level, messages.ERROR)

    def test_feed_batch_modify_filter_modes_and_cache_invalidation(self):
        """filter supports Replace, Add, Remove, and Clear modes with cache invalidation."""
        f1 = Filter.objects.create(name="F1")
        f2 = Filter.objects.create(name="F2")
        f3 = Filter.objects.create(name="F3")
        opt_in_tag = Tag.objects.create(name="OptIn", apply_feed_filters=True)
        opt_out_tag = Tag.objects.create(name="OptOut", apply_feed_filters=False)
        self.feed.tags.add(opt_in_tag, opt_out_tag)
        self.feed.filters.add(f1)
        qs = Feed.objects.filter(id=self.feed.id)
        expected_bumps = {("rss", self.feed.pk), ("tag", opt_in_tag.pk)}

        # Add mode
        req_add = self._get_request_with_messages(
            "POST", {"apply": "Confirm", "filter": "Add", "filter_value": [str(f2.pk)]}
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_add, qs)
        self.assertEqual(
            set(self.feed.filters.values_list("pk", flat=True)), {f1.pk, f2.pk}
        )
        self.assertEqual({c.args for c in bump.call_args_list}, expected_bumps)

        # Remove mode
        req_remove = self._get_request_with_messages(
            "POST",
            {"apply": "Confirm", "filter": "Remove", "filter_value": [str(f1.pk)]},
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_remove, qs)
        self.assertEqual(
            set(self.feed.filters.values_list("pk", flat=True)), {f2.pk}
        )
        self.assertEqual({c.args for c in bump.call_args_list}, expected_bumps)

        # Replace mode
        req_replace = self._get_request_with_messages(
            "POST",
            {"apply": "Confirm", "filter": "Replace", "filter_value": [str(f3.pk)]},
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_replace, qs)
        self.assertEqual(
            set(self.feed.filters.values_list("pk", flat=True)), {f3.pk}
        )
        self.assertEqual({c.args for c in bump.call_args_list}, expected_bumps)

        # Clear mode
        req_clear = self._get_request_with_messages(
            "POST",
            {"apply": "Confirm", "filter": "Clear", "filter_value": ["not-an-int"]},
        )
        with patch("core.actions.bump_cache_version") as bump:
            feed_batch_modify(self.modeladmin, req_clear, qs)
        self.assertEqual(self.feed.filters.count(), 0)
        self.assertEqual({c.args for c in bump.call_args_list}, expected_bumps)
        self.assertEqual(list(req_clear._messages)[0].level, messages.SUCCESS)

    @patch("core.actions.get_translator_agent_choices", return_value=[])
    @patch("core.actions.core_admin_site.each_context", return_value={})
    def test_feed_batch_modify_template_layout_and_controls(
        self, mock_context, mock_all_agents
    ):
        """Rendered batch modify template includes breadcrumbs, Cancel, fixed labels, modes, and JS."""
        Tag.objects.create(name="Tag A")
        Filter.objects.create(name="Filter A")
        request = self._get_request_with_messages("GET")
        response = feed_batch_modify(
            self.modeladmin, request, Feed.objects.filter(id=self.feed.id)
        )
        html = response.content.decode("utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertIn('class="breadcrumbs"', html)
        changelist_url = reverse("admin:core_feed_changelist")
        self.assertIn(f'href="{changelist_url}"', html)
        self.assertIn("Cancel", html)
        self.assertIn("Confirm", html)
        self.assertIn("Additional Prompt", html)
        self.assertNotIn("Addtional Prompt", html)
        self.assertIn(">Tags<", html)
        self.assertIn(">Filters<", html)
        for mode in ("Keep", "Replace", "Add", "Remove", "Clear"):
            self.assertIn(f'name="tags" value="{mode}"', html)
            self.assertIn(f'name="filter" value="{mode}"', html)
        self.assertIn('id="batch-modified-count"', html)
        self.assertIn("autoSelectChangeRadio", html)
        self.assertNotIn("<br />", html)
        self.assertNotIn("<br/>", html)
        self.assertNotIn("<br>", html)
