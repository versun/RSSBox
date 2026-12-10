from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from core.forms.feed_form import FeedForm
from core.forms.filter_form import FilterForm
from core.models import Feed, Filter, OpenAIAgent
from core.models.decisions_agent import DecisionsAgent
from utils.modelAdmin_utils import (
    AGENT_MODELS,
    FILTER_AGENT_MODELS,
    TRANSLATOR_AGENT_MODELS,
    get_filter_agent_choices,
    get_translator_agent_choices,
)


class AgentChoiceListTests(TestCase):
    def setUp(self):
        self.openai = OpenAIAgent.objects.create(name="Choice OpenAI", api_key="k", valid=True)
        self.decider = DecisionsAgent.objects.create(
            name="Choice Decider", api_key="k", valid=True
        )

    def test_decider_never_in_translator_choices(self):
        values = [value for value, _label in get_translator_agent_choices()]
        openai_ct = ContentType.objects.get_for_model(OpenAIAgent).id
        decider_ct = ContentType.objects.get_for_model(DecisionsAgent).id
        self.assertIn(f"{openai_ct}:{self.openai.pk}", values)
        self.assertNotIn(f"{decider_ct}:{self.decider.pk}", values)

    def test_decider_in_filter_agent_choices(self):
        values = [value for value, _label in get_filter_agent_choices()]
        openai_ct = ContentType.objects.get_for_model(OpenAIAgent).id
        decider_ct = ContentType.objects.get_for_model(DecisionsAgent).id
        self.assertIn(f"{openai_ct}:{self.openai.pk}", values)
        self.assertIn(f"{decider_ct}:{self.decider.pk}", values)

    def test_model_lists_are_separated(self):
        self.assertNotIn(DecisionsAgent, TRANSLATOR_AGENT_MODELS)
        self.assertIn(DecisionsAgent, FILTER_AGENT_MODELS)
        self.assertIn(OpenAIAgent, FILTER_AGENT_MODELS)
        self.assertIn(OpenAIAgent, TRANSLATOR_AGENT_MODELS)

    def test_admin_agent_models_still_includes_decider(self):
        self.assertIn(DecisionsAgent, AGENT_MODELS)

    def test_feed_form_translator_excludes_decider(self):
        feed = Feed(name="F", slug="f", feed_url="https://example.com/f", max_posts=1)
        form = FeedForm(instance=feed)
        values = [value for value, _label in form.fields["translator_option"].choices]
        decider_ct = ContentType.objects.get_for_model(DecisionsAgent).id
        self.assertNotIn(f"{decider_ct}:{self.decider.pk}", values)


class FilterFormAgentTests(TestCase):
    def setUp(self):
        self.openai = OpenAIAgent.objects.create(name="Form OpenAI", api_key="k", valid=True)
        self.decider = DecisionsAgent.objects.create(
            name="Form Decider", api_key="k", valid=True
        )
        self.decider_ct = ContentType.objects.get_for_model(DecisionsAgent).id
        self.openai_ct = ContentType.objects.get_for_model(OpenAIAgent).id

    def form_data(self, agent_value):
        return {
            "name": "FormFilter",
            "operation": Filter.EXCLUDE,
            "filter_method": Filter.AI_ONLY,
            "agent": agent_value,
            "filter_prompt": "Rule",
            "target_field": ["original_title"],
            "keywords": "",
            "total_tokens": 0,
        }

    def test_filter_form_lists_both_agent_families(self):
        form = FilterForm()
        values = [value for value, _label in form.fields["agent"].choices]
        self.assertIn(f"{self.decider_ct}:{self.decider.pk}", values)
        self.assertIn(f"{self.openai_ct}:{self.openai.pk}", values)

    def test_save_with_decider_value_attaches_gfk(self):
        value = f"{self.decider_ct}:{self.decider.pk}"
        form = FilterForm(data=self.form_data(value))
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.agent, self.decider)
        self.assertTrue(saved.has_ai_agent)

    def test_save_with_openai_value_still_works(self):
        value = f"{self.openai_ct}:{self.openai.pk}"
        form = FilterForm(data=self.form_data(value))
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.agent, self.openai)

    def test_agent_under_revalidation_stays_selectable_and_saved(self):
        flt = Filter.objects.create(name="Reval", agent=self.decider, filter_method=Filter.AI_ONLY)
        DecisionsAgent.objects.filter(pk=self.decider.pk).update(valid=None)
        form = FilterForm(instance=flt)
        values = [value for value, _label in form.fields["agent"].choices]
        expected = f"{self.decider_ct}:{self.decider.pk}"
        self.assertIn(expected, values)
        self.assertEqual(form.fields["agent"].initial, expected)
        data = self.form_data(expected)
        data["name"] = "Reval"
        bound = FilterForm(instance=flt, data=data)
        self.assertTrue(bound.is_valid(), bound.errors)
        saved = bound.save()
        saved.refresh_from_db()
        self.assertEqual(saved.agent, self.decider)

    def test_empty_agent_value_clears_link(self):
        flt = Filter.objects.create(name="ClearMe", agent=self.openai, filter_method=Filter.AI_ONLY)
        data = self.form_data("")
        data["name"] = "ClearMe"
        form = FilterForm(instance=flt, data=data)
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertFalse(saved.has_ai_agent)

    def test_invalid_agent_value_is_rejected(self):
        form = FilterForm(data=self.form_data("999999:888888"))
        self.assertFalse(form.is_valid())
        self.assertIn("agent", form.errors)
