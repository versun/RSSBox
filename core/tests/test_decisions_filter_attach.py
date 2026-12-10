import json

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone
from unittest.mock import patch

from core.models import Entry, Feed, Filter, FilterResult, OpenAIAgent
from core.models.decisions_agent import DecisionsAgent
from core.tests.test_decisions_agent import DecisionsStub, noul_responder


class FilterAgentGFKTests(TestCase):
    def setUp(self):
        self.feed = Feed.objects.create(
            name="Attach Feed",
            slug="attach-feed",
            feed_url="https://example.com/feed",
            max_posts=10,
        )

    def make_entry(self, feed=None, title="Bài AI", content="Nội dung"):
        return Entry.objects.create(
            feed=feed or self.feed,
            link="https://example.com/a",
            original_title=title,
            original_content=content,
            pubdate=timezone.now(),
        )

    def make_decisions_agent(self, stub, **overrides):
        fields = {
            "name": "Decider Attach",
            "api_key": "fake-key",
            "base_url": stub.base_url,
            "criteria_true": "Relevant",
            "criteria_false": "Irrelevant",
            "valid": True,
        }
        fields.update(overrides)
        return DecisionsAgent.objects.create(**fields)

    def test_filter_can_point_to_decisions_agent_via_gfk(self):
        agent = DecisionsAgent.objects.create(
            name="GFK Target", api_key="fake", valid=True
        )
        flt = Filter.objects.create(name="F", agent=agent, filter_method=Filter.AI_ONLY)
        flt.refresh_from_db()
        self.assertEqual(flt.agent, agent)
        self.assertEqual(
            flt.agent_content_type,
            ContentType.objects.get_for_model(DecisionsAgent),
        )
        self.assertEqual(flt.agent_object_id, agent.pk)

    def test_filter_attach_property_tracks_gfk_pair(self):
        flt = Filter(name="Empty")
        self.assertFalse(flt.has_ai_agent)
        agent = DecisionsAgent.objects.create(name="Prop Agent", api_key="x")
        flt.agent = agent
        self.assertTrue(flt.has_ai_agent)
        flt.agent = None
        self.assertFalse(flt.has_ai_agent)

    def test_openai_agent_still_attachable_via_gfk(self):
        agent = OpenAIAgent.objects.create(name="OpenAI GFK", api_key="k", valid=True)
        flt = Filter.objects.create(name="F2", agent=agent, filter_method=Filter.AI_ONLY)
        flt.refresh_from_db()
        self.assertEqual(flt.agent, agent)
        self.assertEqual(
            flt.agent_content_type,
            ContentType.objects.get_for_model(OpenAIAgent),
        )

    def test_ai_filter_pass_and_block_through_decisions_agent(self):
        with DecisionsStub() as stub:
            agent = self.make_decisions_agent(stub)
            flt = Filter.objects.create(
                name="AI",
                agent=agent,
                filter_method=Filter.AI_ONLY,
                filter_prompt="Keep AI articles",
                filter_original_title=True,
                filter_original_content=False,
            )
            keep_entry = self.make_entry(title="Bài về AI")
            stub.responder = noul_responder(0.9)
            qs, tokens = flt.apply_ai_filter(Entry.objects.filter(pk=keep_entry.pk))
            self.assertIn(keep_entry.pk, list(qs.values_list("pk", flat=True)))
            self.assertEqual(tokens, 121)
            result = FilterResult.objects.get(filter=flt, entry=keep_entry)
            self.assertTrue(result.passed)

            drop_entry = self.make_entry(title="Bài nấu ăn")
            stub.responder = noul_responder(0.1)
            qs, tokens = flt.apply_ai_filter(Entry.objects.filter(pk=drop_entry.pk))
            self.assertNotIn(drop_entry.pk, list(qs.values_list("pk", flat=True)))
            result = FilterResult.objects.get(filter=flt, entry=drop_entry)
            self.assertFalse(result.passed)

    def test_filter_without_agent_fails_open(self):
        flt = Filter.objects.create(name="NoAgent", filter_method=Filter.AI_ONLY)
        entry = self.make_entry()
        qs, tokens = flt.apply_ai_filter(Entry.objects.filter(pk=entry.pk))
        self.assertIn(entry.pk, list(qs.values_list("pk", flat=True)))
        self.assertEqual(tokens, 0)

    def test_ai_failure_keeps_previous_decision(self):
        with DecisionsStub() as stub:
            agent = self.make_decisions_agent(stub)
            flt = Filter.objects.create(
                name="FailKeep",
                agent=agent,
                filter_method=Filter.AI_ONLY,
                filter_prompt="Rule",
            )
            entry = self.make_entry()
            stub.responder = lambda path, body: (500, {"error": "boom"})
            qs, tokens = flt.apply_ai_filter(Entry.objects.filter(pk=entry.pk))
            self.assertIn(entry.pk, list(qs.values_list("pk", flat=True)))
            result = FilterResult.objects.get(filter=flt, entry=entry)
            self.assertIsNone(result.passed)

    def test_deleting_decisions_agent_clears_filter_links(self):
        agent = DecisionsAgent.objects.create(name="ToDelete", api_key="x", valid=True)
        flt = Filter.objects.create(name="LinkF", agent=agent, filter_method=Filter.AI_ONLY)
        agent.delete()
        flt.refresh_from_db()
        self.assertIsNone(flt.agent_content_type_id)
        self.assertIsNone(flt.agent_object_id)
        self.assertFalse(flt.has_ai_agent)

    def test_deleting_openai_agent_clears_filter_links(self):
        agent = OpenAIAgent.objects.create(name="OpenAI Del", api_key="k", valid=True)
        flt = Filter.objects.create(name="LinkF2", agent=agent, filter_method=Filter.AI_ONLY)
        agent.delete()
        flt.refresh_from_db()
        self.assertIsNone(flt.agent_content_type_id)
        self.assertIsNone(flt.agent_object_id)

    def test_invalid_agent_type_is_rejected_by_gfk(self):
        from core.models import Feed

        feed = Feed.objects.create(
            name="X", slug="x", feed_url="https://example.com/x", max_posts=1
        )
        agent = DecisionsAgent.objects.create(name="Valid Target", api_key="x")
        flt = Filter(name="Bad")
        flt.agent = feed
        with self.assertRaises(Exception):
            flt.full_clean()
        self.assertIsNotNone(agent.pk)


