from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
import uuid

from core.forms.feed_form import FeedForm
from core.forms.filter_form import FilterForm
from core.models import Feed, Filter
from core.models.agent import OpenAIAgent


class FeedFormTest(TestCase):
    """Tests for FeedForm functionality."""

    def setUp(self):
        self.agent = OpenAIAgent.objects.create(
            name=f"Test Agent {uuid.uuid4()}", api_key="key", valid=True
        )
        self.ct = ContentType.objects.get_for_model(OpenAIAgent)
        self.agent_value = f"{self.ct.id}:{self.agent.id}"

    def test_form_functionality(self):
        """Test form initial values and save processing."""
        # Test initial values for existing instance
        feed = Feed.objects.create(
            feed_url="https://example.com/rss.xml",
            update_frequency=15,
            translate_title=True,
            translate_content=False,
            summary=True,
            translator_content_type=self.ct,
            translator_object_id=self.agent.id,
            summarizer=self.agent,
        )

        form = FeedForm(instance=feed)
        assert form.fields["translator_option"].initial == self.agent_value
        # summary_engine_option 字段不存在，已删除
        assert form.fields["simple_update_frequency"].initial == 15
        assert form["translate_title"].initial is True
        assert form["translate_content"].initial is False
        assert form["summary"].initial is True

        # Test save processes custom fields
        form_data = {
            "update_frequency": 60,
            "max_posts": 20,
            "translation_display": 0,
            "total_tokens": 0,
            "total_characters": 0,
            "feed_url": "https://another.com/rss.xml",
            "simple_update_frequency": 60,
            "translate_title": True,
            "translate_content": True,
            "summary": False,
            "translator_option": self.agent_value,
            # summary_engine_option 字段不存在，已删除
            "target_language": "English",
            "summarizer": self.agent.id,
        }

        form = FeedForm(data=form_data)
        assert form.is_valid(), form.errors
        saved_feed = form.save()

        assert saved_feed.update_frequency == 60
        assert saved_feed.translate_title is True
        assert saved_feed.translate_content is True
        assert saved_feed.summary is False
        assert saved_feed.translator_content_type_id == self.ct.id
        assert saved_feed.translator_object_id == self.agent.id
        assert saved_feed.summarizer_id == self.agent.id

    def test_agents_under_revalidation_stay_selected(self):
        """Saving an agent sets valid=None until its check finishes; editing a
        feed in that window must not unset the feed's translator/summarizer."""
        feed = Feed.objects.create(
            feed_url="https://example.com/revalidate.xml",
            translator_content_type=self.ct,
            translator_object_id=self.agent.id,
            summarizer=self.agent,
        )
        OpenAIAgent.objects.filter(pk=self.agent.pk).update(valid=None)

        form = FeedForm(instance=feed)
        data = {
            name: form[name].initial
            for name in form.fields
            if form[name].initial is not None
        }
        data["tags"] = []
        data["filters"] = []
        form = FeedForm(data=data, instance=feed)
        assert form.is_valid(), form.errors
        saved_feed = form.save()

        assert saved_feed.translator_object_id == self.agent.id
        assert saved_feed.translator_content_type_id == self.ct.id
        assert saved_feed.summarizer_id == self.agent.id

    def test_help_text_links_when_zero_agents_exist(self):
        OpenAIAgent.objects.all().delete()
        form = FeedForm()

        self.assertIn('href="/agent/add"', str(form.fields["translator_option"].help_text))
        self.assertIn('href="/agent/add"', str(form.fields["summarizer"].help_text))

    def test_help_text_links_when_agents_are_pending_or_invalid(self):
        OpenAIAgent.objects.filter(pk=self.agent.pk).update(valid=None)
        form = FeedForm()

        self.assertIn('href="/agent/list"', str(form.fields["translator_option"].help_text))
        self.assertIn('href="/agent/list"', str(form.fields["summarizer"].help_text))

        OpenAIAgent.objects.filter(pk=self.agent.pk).update(valid=False)
        form = FeedForm()

        self.assertIn('href="/agent/list"', str(form.fields["translator_option"].help_text))
        self.assertIn('href="/agent/list"', str(form.fields["summarizer"].help_text))

    def test_help_text_omits_setup_link_when_valid_agent_exists(self):
        form = FeedForm()

        self.assertNotIn("/agent/add", str(form.fields["translator_option"].help_text))
        self.assertNotIn("/agent/list", str(form.fields["translator_option"].help_text))
        self.assertNotIn("/agent/add", str(form.fields["summarizer"].help_text))
        self.assertNotIn("/agent/list", str(form.fields["summarizer"].help_text))

    def test_clean_requires_agents_for_enabled_ai_options(self):
        base_data = {
            "update_frequency": 60,
            "max_posts": 20,
            "translation_display": 0,
            "total_tokens": 0,
            "total_characters": 0,
            "feed_url": "https://example.com/feed.xml",
            "simple_update_frequency": 60,
            "target_language": "English",
            "translator_option": "",
            "summarizer": "",
        }

        # translate_title without translator_option
        form = FeedForm(data={**base_data, "translate_title": True})
        self.assertFalse(form.is_valid())
        self.assertIn("translator_option", form.errors)
        self.assertNotIn("summarizer", form.errors)

        # translate_content without translator_option
        form = FeedForm(data={**base_data, "translate_content": True})
        self.assertFalse(form.is_valid())
        self.assertIn("translator_option", form.errors)
        self.assertNotIn("summarizer", form.errors)

        # summary without summarizer
        form = FeedForm(data={**base_data, "summary": True})
        self.assertFalse(form.is_valid())
        self.assertIn("summarizer", form.errors)
        self.assertNotIn("translator_option", form.errors)

        # Both enabled without agents returns both field errors
        form = FeedForm(
            data={**base_data, "translate_title": True, "summary": True}
        )
        self.assertFalse(form.is_valid())
        self.assertIn("translator_option", form.errors)
        self.assertIn("summarizer", form.errors)

        # None enabled without agents is valid
        form = FeedForm(data=base_data)
        self.assertTrue(form.is_valid(), form.errors)


class DigestAdminFormOnboardingTest(TestCase):
    def test_digest_form_help_text_links(self):
        from core.admin.digest_admin import DigestAdminForm

        # Zero OpenAI agents -> link to /agent/add
        form = DigestAdminForm()
        self.assertIn('href="/agent/add"', str(form.fields["summarizer"].help_text))

        # Pending OpenAI agent -> link to /agent/list
        agent = OpenAIAgent.objects.create(
            name=f"Digest Agent {uuid.uuid4()}", api_key="key", valid=None
        )
        form = DigestAdminForm()
        self.assertIn('href="/agent/list"', str(form.fields["summarizer"].help_text))

        # Valid OpenAI agent -> no setup/status link
        OpenAIAgent.objects.filter(pk=agent.pk).update(valid=True)
        form = DigestAdminForm()
        self.assertNotIn("/agent/add", str(form.fields["summarizer"].help_text))
        self.assertNotIn("/agent/list", str(form.fields["summarizer"].help_text))


class FilterFormTest(TestCase):
    def test_agent_under_revalidation_stays_selectable(self):
        agent = OpenAIAgent.objects.create(
            name=f"Filter Agent {uuid.uuid4()}", api_key="key", valid=None
        )
        other = OpenAIAgent.objects.create(
            name=f"Other Agent {uuid.uuid4()}", api_key="key", valid=None
        )
        ct = ContentType.objects.get_for_model(OpenAIAgent)
        filter_obj = Filter.objects.create(name="F", agent=agent)

        form = FilterForm(instance=filter_obj)
        choice_values = [val for val, _label in form.fields["agent"].choices]

        assert f"{ct.id}:{agent.pk}" in choice_values
        assert f"{ct.id}:{other.pk}" not in choice_values
        assert form.fields["agent"].initial == f"{ct.id}:{agent.pk}"

    def test_target_field_round_trip(self):
        filter_obj = Filter.objects.create(
            name="Targets",
            filter_link=True,
            filter_original_title=True,
            filter_original_content=False,
        )
        form = FilterForm(instance=filter_obj)
        assert set(form.fields["target_field"].initial) == {"link", "original_title"}
