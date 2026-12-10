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


class FilterFormTest(TestCase):
    def test_agent_under_revalidation_stays_selectable(self):
        agent = OpenAIAgent.objects.create(
            name=f"Filter Agent {uuid.uuid4()}", api_key="key", valid=None
        )
        other = OpenAIAgent.objects.create(
            name=f"Other Agent {uuid.uuid4()}", api_key="key", valid=None
        )
        filter_obj = Filter.objects.create(name="F", agent=agent)

        form = FilterForm(instance=filter_obj)
        values = [value for value, _label in form.fields["agent"].choices]
        agent_value = f"{ContentType.objects.get_for_model(OpenAIAgent).id}:{agent.id}"
        other_value = f"{ContentType.objects.get_for_model(OpenAIAgent).id}:{other.id}"

        assert agent_value in values
        assert other_value not in values
        assert form.fields["agent"].initial == agent_value

    def test_target_field_round_trip(self):
        filter_obj = Filter.objects.create(
            name="Targets",
            filter_link=True,
            filter_original_title=True,
            filter_original_content=False,
        )
        form = FilterForm(instance=filter_obj)
        assert set(form.fields["target_field"].initial) == {"link", "original_title"}
