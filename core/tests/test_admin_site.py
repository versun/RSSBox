from django.test import TestCase, RequestFactory, override_settings
import uuid
from django.contrib.auth.models import User
from unittest.mock import patch, MagicMock

from core.admin.admin_site import (
    CoreAdminSite,
    agent_list,
    agent_add,
    core_admin_site,
)
from core.models import Feed, Filter, Tag
from core.models.agent import OpenAIAgent, DeepLAgent


class CoreAdminSiteTestCase(TestCase):
    """Test cases for CoreAdminSite"""

    def setUp(self):
        self.admin_site = CoreAdminSite()
        self.factory = RequestFactory()
        self.user = User.objects.create_superuser("admin", "admin@test.com", "password")

    def test_get_app_list(self):
        """Test get_app_list method structure and content."""
        request = self.factory.get("/")
        request.user = self.user

        app_list = self.admin_site.get_app_list(request)

        # Verify basic structure
        self.assertEqual(len(app_list), 2)

        # First app section - core models
        first_app = app_list[0]
        self.assertEqual(first_app["app_label"], "core")
        # Allow optional Digest model; must at least contain Feed and Tag
        first_models = first_app["models"]
        self.assertGreaterEqual(len(first_models), 2)
        object_names = {m.get("object_name") for m in first_models}
        self.assertIn("Feed", object_names)
        self.assertIn("Tag", object_names)

        # Verify model entries exist and have required fields
        for model_entry in first_app["models"]:
            self.assertIn("model", model_entry)
            self.assertIn("name", model_entry)
            self.assertIn("perms", model_entry)

        # Second app section - agents and filters
        second_app = app_list[1]
        self.assertEqual(len(second_app["models"]), 2)

        # Check Agent entry has required URL
        agent_model = second_app["models"][0]
        self.assertEqual(agent_model["name"], "Agents")
        self.assertEqual(agent_model["admin_url"], "/agent/list")


class AgentViewsTestCase(TestCase):
    """Test cases for agent views"""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = User.objects.create_superuser("admin", "admin@test.com", "password")

    @patch("core.admin.admin_site.core_admin_site.each_context")
    def test_agent_list_view(self, mock_each_context):
        """Test agent_list view returns 200 response."""
        mock_each_context.return_value = {}

        request = self.factory.get("/agent/list?p=1")
        request.user = self.user

        response = agent_list(request)

        self.assertEqual(response.status_code, 200)
        mock_each_context.assert_called_once_with(request)

    def test_agent_list_shows_agents_of_every_type(self):
        openai_agent = OpenAIAgent.objects.create(
            name=f"Test OpenAI {uuid.uuid4()}", api_key="test-key"
        )
        deepl_agent = DeepLAgent.objects.create(name="Test DeepL", api_key="test-key")
        self.client.force_login(self.user)

        response = self.client.get("/agent/list?p=not-a-number")

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, f"/core/openaiagent/{openai_agent.id}/change/"
        )
        self.assertContains(response, f"/core/deeplagent/{deepl_agent.id}/change/")

    def test_agent_views_require_login(self):
        for url in ("/agent/list", "/agent/add"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn("/login/", response.url)

    @patch("core.admin.admin_site.core_admin_site.each_context")
    def test_agent_add_get_request(self, mock_each_context):
        """Test agent_add GET request returns 200 response."""
        mock_each_context.return_value = {}

        request = self.factory.get("/agent/add")
        request.user = self.user

        response = agent_add(request)

        self.assertEqual(response.status_code, 200)
        mock_each_context.assert_called_once_with(request)

    def test_agent_add_post_redirects(self):
        """Test agent_add POST requests redirect properly."""
        # Valid agent name
        request = self.factory.post("/agent/add", {"agent_name": "openaiagent"})
        request.user = self.user
        response = agent_add(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/core/openaiagent/add")

        # Invalid/missing/path-traversal agent names redirect to root
        for payload in ({}, {"agent_name": "unknown"}, {"agent_name": "../feed"}):
            request = self.factory.post("/agent/add", payload)
            request.user = self.user
            response = agent_add(request)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.url, "/")

    def test_agent_list_empty_state_shows_breadcrumbs_toolbar_and_cta(self):
        """Opening /agent/list with zero agents shows breadcrumbs, Add Agent toolbar button, and empty-state CTA."""
        self.client.force_login(self.user)
        response = self.client.get("/agent/list")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="breadcrumbs"')
        self.assertContains(response, 'class="object-tools"')
        self.assertContains(response, 'href="/agent/add"')
        self.assertContains(response, "Add Agent")
        self.assertContains(response, "No agents configured yet")

    def test_agent_list_shows_capabilities_column(self):
        """Populated /agent/list shows capabilities for each agent."""
        OpenAIAgent.objects.create(name="OpenAI Main", api_key="test-key")
        DeepLAgent.objects.create(name="DeepL Main", api_key="test-key")
        self.client.force_login(self.user)

        response = self.client.get("/agent/list")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Capabilities")
        self.assertContains(response, "Translation, Summarization, Digests, Filtering")
        self.assertContains(response, "<td>Translation</td>", html=True)

    def test_agent_add_displays_provider_capabilities_and_cancel_link(self):
        """Opening /agent/add shows capabilities for every listed provider and a Cancel link to /agent/list."""
        self.client.force_login(self.user)
        response = self.client.get("/agent/add")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="breadcrumbs"')
        self.assertContains(response, 'href="/agent/list"')
        self.assertContains(response, "Cancel")
        self.assertContains(response, "Translation, Summarization, Digests, Filtering")
        self.assertContains(response, "Filtering")
        self.assertContains(response, "Translation")
        for choice in response.context["agent_choices"]:
            self.assertTrue(choice["capabilities"])
