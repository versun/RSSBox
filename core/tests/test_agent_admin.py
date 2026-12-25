from unittest.mock import patch
import uuid
from django.contrib.admin.sites import AdminSite
from django.test import TestCase, RequestFactory

from core.admin.agent_admin import AgentAdmin, OpenAIAgentAdmin, DeepLAgentAdmin
from core.models.agent import OpenAIAgent, DeepLAgent
from utils.modelAdmin_utils import status_icon


class AgentAdminTest(TestCase):
    def setUp(self):
        self.site = AdminSite()
        self.factory = RequestFactory()
        self.openai_agent = OpenAIAgent.objects.create(
            name=f"Test OpenAI Agent {uuid.uuid4()}", api_key="sk-1234567890"
        )
        self.admin = OpenAIAgentAdmin(self.openai_agent, self.site)

    @patch("core.tasks.task_manager.task_manager.submit_task")
    def test_save_model_behavior(self, mock_submit_task):
        """Test save_model success and exception handling."""
        request = self.factory.get("/admin/core/openaiahent/add/")

        # Test successful save
        self.openai_agent.valid = True
        with self.captureOnCommitCallbacks(execute=True):
            self.admin.save_model(request, self.openai_agent, None, None)

        self.openai_agent.refresh_from_db()
        mock_submit_task.assert_called_once()
        self.assertIsNone(self.openai_agent.valid)

        # Test exception handling
        mock_submit_task.side_effect = Exception("Task Error")
        mock_submit_task.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            self.admin.save_model(request, self.openai_agent, None, None)

        self.openai_agent.refresh_from_db()
        mock_submit_task.assert_called_once()
        self.assertFalse(self.openai_agent.valid)

    @patch("core.tasks.task_manager.task_manager.submit_task")
    def test_save_model_uses_persisted_agent_id_in_task_name(self, mock_submit_task):
        request = self.factory.get("/admin/core/openaiahent/add/")
        new_agent = OpenAIAgent(
            name=f"Fresh OpenAI Agent {uuid.uuid4()}",
            api_key="sk-xyz",
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.admin.save_model(request, new_agent, None, None)

        self.assertIsNotNone(new_agent.id)
        task_name = mock_submit_task.call_args[0][0]
        self.assertEqual(task_name, f"validate_agent_core.openaiagent_{new_agent.id}")
        self.assertNotIn("None", task_name)

    @patch("core.tasks.task_manager.task_manager.submit_task")
    def test_save_model_submits_id_based_validation_task(self, mock_submit_task):
        request = self.factory.get("/admin/core/openaiahent/add/")

        with self.captureOnCommitCallbacks(execute=True):
            self.admin.save_model(request, self.openai_agent, None, None)

        submit_args = mock_submit_task.call_args[0]
        self.assertEqual(
            submit_args[0], f"validate_agent_core.openaiagent_{self.openai_agent.id}"
        )
        self.assertEqual(submit_args[2], self.openai_agent._meta.label_lower)
        self.assertEqual(submit_args[3], self.openai_agent.id)

    @patch("core.tasks.task_manager.task_manager.submit_task")
    def test_validation_task_names_differ_between_agent_types(self, mock_submit_task):
        """Agents of different types share ids; the task manager drops a task
        whose name is already pending, so the names must not collide."""
        request = self.factory.get("/")
        deepl_agent = DeepLAgent(name="Same id DeepL", api_key="token")
        deepl_agent.id = self.openai_agent.id

        with self.captureOnCommitCallbacks(execute=True):
            self.admin.save_model(request, self.openai_agent, None, None)
            DeepLAgentAdmin(DeepLAgent, self.site).save_model(
                request, deepl_agent, None, None
            )

        names = [call[0][0] for call in mock_submit_task.call_args_list]
        self.assertEqual(len(set(names)), 2)

    def test_masked_api_key(self):
        """Test masked_api_key returns correct masked keys."""
        base_admin = AgentAdmin(self.openai_agent, self.site)

        # Test OpenAI key masking
        self.openai_agent.api_key = "sk-abcdefghijklmnopqrstuvwxyz123456"
        self.openai_agent.save()
        self.assertEqual(base_admin.masked_api_key(self.openai_agent), "sk-...456")

        # Test DeepL key masking
        deepl_agent = DeepLAgent.objects.create(
            name="Test DeepL", api_key="token-1234567890"
        )
        deepl_admin = DeepLAgentAdmin(deepl_agent, self.site)
        self.assertEqual(deepl_admin.masked_api_key(deepl_agent), "tok...890")

        # Test empty key
        self.openai_agent.api_key = ""
        self.assertEqual(base_admin.masked_api_key(self.openai_agent), "")

    def test_show_max_tokens(self):
        """Test show_max_tokens display logic."""
        self.openai_agent.max_tokens = 0
        self.assertEqual(self.admin.show_max_tokens(self.openai_agent), "Detecting...")

        self.openai_agent.max_tokens = 4096
        self.assertEqual(self.admin.show_max_tokens(self.openai_agent), 4096)

    def test_show_log(self):
        """Test show_log returns correct HTML."""
        base_admin = AgentAdmin(self.openai_agent, self.site)
        self.openai_agent.log = "Test log entry."
        self.openai_agent.save()

        html = base_admin.show_log(self.openai_agent)
        self.assertIn("<details>", html)
        self.assertIn("Test log entry.", html)

    def test_is_valid(self):
        """Test is_valid returns correct status icons."""
        base_admin = AgentAdmin(self.openai_agent, self.site)

        test_cases = [
            (True, status_icon(True)),
            (False, status_icon(False)),
            (None, status_icon(None)),
        ]

        for valid_state, expected_icon in test_cases:
            self.openai_agent.valid = valid_state
            self.assertEqual(base_admin.is_valid(self.openai_agent), expected_icon)

    @patch("core.tasks.task_manager.task_manager.submit_task")
    def test_save_agent_displays_background_validation_info_message(
        self, mock_submit_task
    ):
        """Saving an agent via admin emits an info message explaining background validation."""
        from django.contrib.auth.models import User
        from django.contrib.messages import get_messages, INFO

        user = User.objects.create_superuser("admin_msg", "msg@test.com", "password")
        self.client.force_login(user)

        response = self.client.post(
            "/core/deeplagent/add/",
            {
                "name": "New DeepL Agent",
                "api_key": "deepl-key-123",
                "max_characters": 5000,
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        msgs = list(get_messages(response.wsgi_request))
        info_msgs = [str(m) for m in msgs if m.level == INFO]
        self.assertTrue(
            any("background" in m and "selectors" in m for m in info_msgs),
            f"Expected background validation info message, got: {info_msgs}",
        )
        # The hint must not over-promise where the agent will appear: a DeepL
        # agent only ever shows up in translator/feed selectors, never in
        # filter or digest selectors.
        for m in info_msgs:
            self.assertNotIn(
                "feed, filter, and digest",
                m,
                "Message must not claim the agent appears in all selectors",
            )
        self.assertTrue(
            any("supported capabilities" in m for m in info_msgs),
            f"Expected capability-generic wording, got: {info_msgs}",
        )
