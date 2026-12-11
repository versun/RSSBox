import json
import math
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

import httpx
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from config import settings as app_settings
from core.admin.agent_admin import DecisionsAgentAdmin
from core.admin.filter_admin import FilterAdmin
from core.cache import merge_feeds_into_one_atom
from core.forms import DecisionsAgentForm, FeedForm, FilterForm
from core.forms.agent_form import CustomHeadersWidget
from core.models import (
    DecisionsAgent,
    Entry,
    Feed,
    Filter,
    FilterResult,
    OpenAIAgent,
    Tag,
)
from utils.decisions_client import (
    DEFAULT_CHOICE_INSTRUCTIONS,
    DEFAULT_NOUL_CRITERIA_FALSE,
    DEFAULT_NOUL_CRITERIA_TRUE,
    DEFAULT_QUESTION_ID,
    DEFAULT_SCORE_INSTRUCTIONS,
    DecisionsClientError,
    DecisionsResponseError,
    build_decision_payload,
    build_endpoint_url,
    parse_decision_response,
    parse_usage_tokens,
    post_decision,
    render_instructions_template,
    render_state_template,
    truncate_state,
    validate_choice_criteria,
    validate_instructions_template,
    validate_score_criteria,
    validate_state_template,
)
from utils.modelAdmin_utils import (
    get_all_agent_choices,
    get_filter_agent_choices,
    get_translator_agent_choices,
)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )


class DecisionsClientUnitTests(TestCase):
    """Hermetic unit tests for utils/decisions_client.py."""

    def test_build_endpoint_url_valid_and_normalized(self):
        self.assertEqual(
            build_endpoint_url("https://api.example.com/", "/v1/systemone"),
            "https://api.example.com/v1/systemone",
        )
        self.assertEqual(
            build_endpoint_url("http://localhost:11434", "v1/decisions"),
            "http://localhost:11434/v1/decisions",
        )
        self.assertEqual(
            build_endpoint_url("https://api.example.com/v1/systemone/", ""),
            "https://api.example.com/v1/systemone",
        )

    def test_build_endpoint_url_rejects_non_http_and_injection(self):
        for bad_base in (
            "ftp://example.com",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "not-a-url",
            "",
        ):
            with self.subTest(bad_base=bad_base), self.assertRaises(ValueError):
                build_endpoint_url(bad_base, "/v1/systemone")

        for bad_path in (
            "//evil.com/steal",
            "https://evil.com/steal",
            "/v1/systemone bad",
            "/../../admin",
            "/v1/../secret",
            "/v1\\decisions",
            "/v1/..?a=b",
            "/v1/..#x",
            "/v1/%2e%2e/secret",
            "http:evil.com",
            "/v1/systemone#frag",
        ):
            with self.subTest(bad_path=bad_path), self.assertRaises(ValueError):
                build_endpoint_url("https://api.example.com", bad_path)

        # base_url with query or fragment cannot be combined with a non-empty endpoint_path
        for bad_base in (
            "https://api.example.com/v1?k=1",
            "https://api.example.com/v1#frag",
        ):
            with self.subTest(bad_base=bad_base), self.assertRaises(ValueError):
                build_endpoint_url(bad_base, "/v1/systemone")

        # base_url fragment is rejected even when endpoint_path is blank
        with self.assertRaises(ValueError):
            build_endpoint_url("https://api.example.com/v1/systemone#frag", "")

        # Query parameters are preserved when valid
        self.assertEqual(
            build_endpoint_url(
                "https://api.example.com", "/v1/systemone?api-version=1"
            ),
            "https://api.example.com/v1/systemone?api-version=1",
        )
        self.assertEqual(
            build_endpoint_url("https://api.example.com/v1/systemone/?k=1", ""),
            "https://api.example.com/v1/systemone/?k=1",
        )

    def test_truncate_state_respects_max_chars_and_zero_disable(self):
        self.assertEqual(truncate_state("abcdef", max_chars=4), "abcd")
        self.assertEqual(truncate_state("abcdef", max_chars=10), "abcdef")
        self.assertEqual(truncate_state("abcdef", max_chars=0), "abcdef")
        self.assertEqual(truncate_state({"k": "v"}, max_chars=1), {"k": "v"})

    def test_state_template_preserves_json_braces_and_avoids_double_substitution(self):
        template = '{"meta": {"v": 1}, "title": "{original_title}", "body": "{text}"}'
        validate_state_template(template)

        rendered = render_state_template(
            template,
            text="Contains {original_title} literally and {unknown}",
            fields={"original_title": "Headline"},
        )
        self.assertEqual(
            rendered,
            '{"meta": {"v": 1}, "title": "Headline", "body": "Contains {original_title} literally and {unknown}"}',
        )

    def test_state_template_rejects_missing_placeholder(self):
        with self.assertRaises(ValueError):
            validate_state_template("Static text with {unknown_placeholder} only")
        # Empty / whitespace templates are allowed (default to raw text).
        validate_state_template("")
        validate_state_template("   ")
        self.assertEqual(render_state_template("", text="raw"), "raw")

    def test_instructions_template_validation_and_rendering(self):
        validate_instructions_template("")
        validate_instructions_template("Rule: {instruction} (keep {json} literal)")
        self.assertEqual(
            render_instructions_template(
                "Rule: {instruction} ({literal})", "Keep tech news"
            ),
            "Rule: Keep tech news ({literal})",
        )
        with self.assertRaises(ValueError):
            validate_instructions_template("Missing placeholder completely")

    def test_validate_choice_and_score_criteria(self):
        self.assertEqual(
            validate_choice_criteria({"keep": "Relevant", "drop": "Spam"}),
            {"keep": "Relevant", "drop": "Spam"},
        )
        self.assertEqual(
            validate_choice_criteria(["keep", "drop"]),
            {"keep": "keep", "drop": "drop"},
        )
        for bad_choice in (
            None,
            "keep",
            ["only_one"],
            {"only_one": "desc"},
            ["keep", ""],
            ["keep", "keep"],
            ["keep", 123],
            {"keep": 123, "drop": "ok"},
        ):
            with self.subTest(bad_choice=bad_choice), self.assertRaises(ValueError):
                validate_choice_criteria(bad_choice)

        self.assertEqual(
            validate_score_criteria(["Low", "Medium", "High"]),
            ["Low", "Medium", "High"],
        )
        for bad_score in (
            None,
            {"0": "Low", "1": "High"},
            ["OnlyOne"],
            ["Low", ""],
            ["Low", 2],
        ):
            with self.subTest(bad_score=bad_score), self.assertRaises(ValueError):
                validate_score_criteria(bad_score)

    def test_build_decision_payload_for_all_question_types(self):
        noul = build_decision_payload(
            model="jev-latest",
            state="Article text",
            question_type="noul",
            instructions="Is this technical?",
            criteria_true="Engineering deep dive",
            criteria_false="Marketing fluff",
            extra_params={"trace_id": "abc"},
        )
        self.assertEqual(noul["model"], "jev-latest")
        self.assertEqual(noul["trace_id"], "abc")
        self.assertEqual(
            noul["questions"][DEFAULT_QUESTION_ID],
            {
                "type": "noul",
                "instructions": "Is this technical?",
                "criteria": {
                    "true": "Engineering deep dive",
                    "false": "Marketing fluff",
                },
            },
        )

        choice = build_decision_payload(
            model="pplx-decider-latest",
            state="Article",
            question_type="choice",
            question_id="route",
            instructions="Classify",
            criteria_json={"keep": "Useful", "drop": "Noise"},
        )
        self.assertEqual(choice["questions"]["route"]["type"], "choice")
        self.assertEqual(
            choice["questions"]["route"]["criteria"],
            {"keep": "Useful", "drop": "Noise"},
        )

        score = build_decision_payload(
            model="pplx-decider-latest",
            state="Article",
            question_type="score",
            question_id="quality",
            instructions="Rate quality",
            criteria_json=["Spam", "Okay", "Great"],
        )
        self.assertEqual(
            score["questions"]["quality"]["criteria"], ["Spam", "Okay", "Great"]
        )

        with self.assertRaises(ValueError):
            build_decision_payload(
                model="jev-latest",
                state="x",
                question_type="noul",
                instructions="y",
                extra_params={"questions": {}},
            )

    def test_parse_usage_tokens_supports_systemone_and_openai_schemas(self):
        self.assertEqual(
            parse_usage_tokens({"usage": {"input_tokens": 100, "output_tokens": 5}}),
            105,
        )
        self.assertEqual(
            parse_usage_tokens(
                {
                    "usage": {
                        "prompt_tokens": 42,
                        "completion_tokens": 0,
                        "total_tokens": 42,
                    }
                }
            ),
            42,
        )
        self.assertEqual(
            parse_usage_tokens(
                {"usage": {"prompt_tokens": 20, "completion_tokens": 3}}
            ),
            23,
        )
        self.assertEqual(
            parse_usage_tokens({"usage": {"input_tokens": 40.0, "output_tokens": 2.0}}),
            42,
        )
        self.assertEqual(
            parse_usage_tokens({"usage": {"total_tokens": float("nan")}}), 0
        )
        self.assertEqual(parse_usage_tokens({"usage": {"total_tokens": -5}}), 0)
        self.assertEqual(parse_usage_tokens({"usage": {"total_tokens": True}}), 0)
        self.assertEqual(parse_usage_tokens({}), 0)

    def test_parse_decision_response_noul_choice_score_and_nan_guards(self):
        # noul standard & probability fallback
        r1 = parse_decision_response(
            {
                "answers": {"filter_decision": {"type": "noul", "noul": 0.72}},
                "usage": {"input_tokens": 30, "output_tokens": 1},
            },
            question_type="noul",
            threshold=0.7,
        )
        self.assertTrue(r1["passed"])
        self.assertAlmostEqual(r1["score"], 0.72)
        self.assertEqual(r1["tokens"], 31)

        r2 = parse_decision_response(
            {
                "answers": {
                    "filter_decision": {
                        "type": "noul",
                        "probabilities": {"true": 0.4, "false": 0.6},
                    }
                }
            },
            question_type="noul",
            threshold=0.5,
        )
        self.assertFalse(r2["passed"])
        self.assertAlmostEqual(r2["score"], 0.4)

        # Reject bool, NaN, Inf, out-of-range, and preserve billed tokens on error
        for bad_val in (True, False, float("nan"), float("inf"), -0.1, 1.1, "0.9"):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(DecisionsResponseError) as ctx:
                    parse_decision_response(
                        {
                            "answers": {
                                "filter_decision": {"type": "noul", "noul": bad_val}
                            },
                            "usage": {"total_tokens": 17},
                        },
                        question_type="noul",
                        threshold=0.5,
                    )
                self.assertEqual(getattr(ctx.exception, "tokens_used", 0), 17)

        # Answer type mismatch is rejected while preserving billed tokens
        with self.assertRaises(DecisionsResponseError) as ctx:
            parse_decision_response(
                {
                    "answers": {
                        "filter_decision": {
                            "type": "choice",
                            "probabilities": {"true": 0.9},
                        }
                    },
                    "usage": {"total_tokens": 13},
                },
                question_type="noul",
                threshold=0.5,
            )
        self.assertEqual(getattr(ctx.exception, "tokens_used", 0), 13)

        # Responses omitting `type` remain supported
        r_no_type = parse_decision_response(
            {"answers": {"filter_decision": {"noul": 0.8}}},
            question_type="noul",
            threshold=0.5,
        )
        self.assertTrue(r_no_type["passed"])

        # choice with probability threshold (both `choices` and `probabilities`)
        c1 = parse_decision_response(
            {
                "answers": {
                    "q": {
                        "type": "choice",
                        "choice": "keep",
                        "choices": {"keep": 0.88, "drop": 0.12},
                    }
                },
                "usage": {"total_tokens": 25},
            },
            question_id="q",
            question_type="choice",
            positive_choice="keep",
            threshold=0.5,
        )
        self.assertTrue(c1["passed"])
        self.assertEqual(c1["choice"], "keep")
        self.assertAlmostEqual(c1["score"], 0.88)
        self.assertEqual(c1["probabilities"], {"keep": 0.88, "drop": 0.12})
        self.assertEqual(c1["tokens"], 25)

        # choice threshold blocks when argmax matches but P(positive_choice) < threshold
        c_below = parse_decision_response(
            {
                "answers": {
                    "q": {
                        "type": "choice",
                        "choice": "keep",
                        "probabilities": {"keep": 0.45, "maybe": 0.35, "drop": 0.20},
                    }
                }
            },
            question_id="q",
            question_type="choice",
            positive_choice="keep",
            threshold=0.6,
        )
        self.assertFalse(c_below["passed"])
        self.assertEqual(c_below["choice"], "keep")
        self.assertAlmostEqual(c_below["score"], 0.45)

        # choice threshold=None uses argmax even without probabilities
        c_argmax = parse_decision_response(
            {"answers": {"q": {"type": "choice", "choice": "keep"}}},
            question_id="q",
            question_type="choice",
            positive_choice="keep",
            threshold=None,
        )
        self.assertTrue(c_argmax["passed"])
        self.assertEqual(c_argmax["choice"], "keep")
        self.assertIsNone(c_argmax["score"])

        # choice with threshold set rejects missing probabilities
        with self.assertRaises(DecisionsResponseError):
            parse_decision_response(
                {"answers": {"q": {"type": "choice", "choice": "keep"}}},
                question_id="q",
                question_type="choice",
                positive_choice="keep",
                threshold=0.5,
            )

        # choice infers selected option from probabilities if `choice` key omitted
        c_inferred = parse_decision_response(
            {
                "answers": {
                    "q": {
                        "type": "choice",
                        "probabilities": {"keep": 0.7, "drop": 0.3},
                    }
                }
            },
            question_id="q",
            question_type="choice",
            positive_choice="keep",
            threshold=0.7,
        )
        self.assertTrue(c_inferred["passed"])
        self.assertEqual(c_inferred["choice"], "keep")

        # score with finite check and non-zero threshold guard
        s1 = parse_decision_response(
            {
                "answers": {"q": {"type": "score", "score": 2.4}},
                "usage": {"input_tokens": 50, "output_tokens": 2},
            },
            question_id="q",
            question_type="score",
            score_threshold=2.0,
        )
        self.assertTrue(s1["passed"])
        self.assertAlmostEqual(s1["score"], 2.4)
        self.assertEqual(s1["tokens"], 52)

        with self.assertRaises(DecisionsResponseError):
            parse_decision_response(
                {"answers": {"q": {"type": "score", "score": float("nan")}}},
                question_id="q",
                question_type="score",
                score_threshold=1.5,
            )

    def test_post_decision_headers_auth_and_no_redirect_follow(self):
        captured = {}

        def ok_handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={"answers": {"filter_decision": {"type": "noul", "noul": 0.9}}},
            )

        with _mock_client(ok_handler) as client:
            data = post_decision(
                url="https://api.example.com/v1/systemone",
                payload={"model": "jev-latest", "state": "hello", "questions": {}},
                api_key="secret-token",
                custom_headers={"X-Custom": "abc", "x-title": "CustomApp"},
                http_client=client,
            )

        self.assertEqual(data["answers"]["filter_decision"]["noul"], 0.9)
        self.assertEqual(captured["headers"]["authorization"], "Bearer secret-token")
        self.assertEqual(captured["headers"]["x-custom"], "abc")
        self.assertEqual(captured["headers"]["x-title"], "CustomApp")
        self.assertEqual(captured["headers"]["http-referer"], "https://www.rssbox.app")

        # Empty API key omits Authorization header (for self-hosted endpoints)
        captured.clear()
        with _mock_client(ok_handler) as client:
            post_decision(
                url="http://localhost:11434/v1/systemone",
                payload={"state": "hello", "questions": {}},
                api_key="",
                http_client=client,
            )
        self.assertNotIn("authorization", captured["headers"])

        # Redirects are NOT followed (prevents cross-host credential leakage)
        def redirect_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                302, headers={"Location": "https://evil.example/leak"}
            )

        with (
            _mock_client(redirect_handler) as client,
            self.assertRaises(DecisionsClientError) as ctx,
        ):
            post_decision(
                url="https://api.example.com/v1/systemone",
                payload={},
                api_key="secret-token",
                http_client=client,
            )
        self.assertEqual(ctx.exception.status_code, 302)

    def test_post_decision_blocks_redirects_on_redirect_following_client_and_replaces_auth_header(
        self,
    ):
        # Even if caller passes a client with follow_redirects=True, post_decision
        # enforces follow_redirects=False so credentials cannot leak cross-host.
        requested_urls = []

        def redirect_handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if str(request.url).startswith("https://api.example.com"):
                return httpx.Response(
                    302, headers={"Location": "https://evil.example/steal"}
                )
            return httpx.Response(200, json={"leaked": True})

        with (
            httpx.Client(
                transport=httpx.MockTransport(redirect_handler),
                follow_redirects=True,
            ) as redirect_client,
            self.assertRaises(DecisionsClientError) as ctx,
        ):
            post_decision(
                url="https://api.example.com/v1/systemone",
                payload={"state": "hello", "questions": {}},
                api_key="secret-token",
                http_client=redirect_client,
            )
        self.assertEqual(ctx.exception.status_code, 302)
        self.assertEqual(requested_urls, ["https://api.example.com/v1/systemone"])

        # Lowercase 'authorization' in custom_headers is replaced (not duplicated)
        # when api_key is non-empty.
        auth_values = []

        def auth_handler(request: httpx.Request) -> httpx.Response:
            auth_values.extend(request.headers.get_list("authorization"))
            return httpx.Response(
                200,
                json={"answers": {"filter_decision": {"type": "noul", "noul": 0.9}}},
            )

        with _mock_client(auth_handler) as client:
            post_decision(
                url="https://api.example.com/v1/systemone",
                payload={"state": "hello", "questions": {}},
                api_key="real-token",
                custom_headers={"authorization": "Bearer spoofed"},
                http_client=client,
            )
        self.assertEqual(auth_values, ["Bearer real-token"])


class DecisionsAgentModelAndAdminTests(TestCase):
    """Tests for DecisionsAgent model, validation, logging, admin, and registry isolation."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_superuser("admin", "admin@test.com", "password")
        self.factory = RequestFactory()

    def test_default_connection_settings_target_typesafe_and_query_base_error_maps_to_base_url(
        self,
    ):
        agent = DecisionsAgent(name="Default TypeSafe")
        self.assertEqual(agent.base_url, "https://api.typesafe.ai")
        self.assertEqual(agent.endpoint_path, "/v1/systemone")
        self.assertEqual(agent.model, "jev-latest")
        self.assertEqual(
            agent.get_endpoint_url(), "https://api.typesafe.ai/v1/systemone"
        )

        query_base = DecisionsAgent(
            name="Query Base",
            base_url="https://api.example.com/v1?k=1",
            endpoint_path="/v1/systemone",
        )
        with self.assertRaises(ValidationError) as ctx:
            query_base.clean()
        self.assertIn("base_url", ctx.exception.message_dict)
        self.assertNotIn("endpoint_path", ctx.exception.message_dict)

    def test_clean_validates_url_timeout_rpm_extra_params_and_custom_headers(self):
        agent = DecisionsAgent(
            name="Valid Agent",
            api_key="key-123",
            base_url="https://api.example.com",
            endpoint_path="/v1/systemone",
            model="jev-latest",
            extra_params={"temperature": 0},
            custom_headers='{"X-Team": "rss"}',
            request_timeout=15.0,
            rate_limit_rpm=60,
        )
        agent.full_clean(exclude=["valid"])
        self.assertEqual(agent.get_custom_headers(), {"X-Team": "rss"})

        # Bad URL scheme
        bad_url = DecisionsAgent(name="Bad URL", base_url="ftp://example.com")
        with self.assertRaises(ValidationError) as ctx:
            bad_url.clean()
        self.assertIn("base_url", ctx.exception.message_dict)

        # Bad endpoint path
        bad_path = DecisionsAgent(
            name="Bad Path",
            base_url="https://api.example.com",
            endpoint_path="//evil.com/v1",
        )
        with self.assertRaises(ValidationError) as ctx:
            bad_path.clean()
        self.assertIn("endpoint_path", ctx.exception.message_dict)

        # NaN / non-positive timeout
        for bad_timeout in (0.0, -5.0, math.nan, math.inf):
            a = DecisionsAgent(name="Bad Timeout", request_timeout=bad_timeout)
            with self.assertRaises(ValidationError) as ctx:
                a.clean()
            self.assertIn("request_timeout", ctx.exception.message_dict)

        # Reserved keys or extra_headers in extra_params
        for bad_extra in ({"model": "x"}, {"questions": {}}, {"extra_headers": {}}):
            a = DecisionsAgent(name="Bad Extra", extra_params=bad_extra)
            with self.assertRaises(ValidationError) as ctx:
                a.clean()
            self.assertIn("extra_params", ctx.exception.message_dict)

        # Negative max_state_chars rejected
        bad_chars = DecisionsAgent(name="Bad Chars", max_state_chars=-1)
        with self.assertRaises(ValidationError) as ctx:
            bad_chars.clean()
        self.assertIn("max_state_chars", ctx.exception.message_dict)

        # Forbidden Authorization custom header
        bad_hdr = DecisionsAgent(
            name="Bad Header", custom_headers='{"Authorization": "Bearer x"}'
        )
        with self.assertRaises(ValidationError) as ctx:
            bad_hdr.clean()
        self.assertIn("custom_headers", ctx.exception.message_dict)

    def test_max_state_chars_truncates_payload_state(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={"answers": {"filter_decision": {"type": "noul", "noul": 0.9}}},
            )

        agent = DecisionsAgent.objects.create(
            name="Truncate Agent",
            api_key="k",
            base_url="https://api.example.com",
            endpoint_path="/v1/systemone",
            model="jev-latest",
            max_state_chars=25,
            valid=True,
        )
        with _mock_client(handler) as client:
            agent.filter("x" * 100, "Keep?", http_client=client)
        self.assertEqual(len(captured["body"]["state"]), 25)

        # max_state_chars=0 disables truncation
        agent.max_state_chars = 0
        with _mock_client(handler) as client:
            agent.filter("x" * 100, "Keep?", http_client=client)
        self.assertEqual(len(captured["body"]["state"]), 100)

    def test_custom_headers_encrypted_at_rest(self):
        agent = DecisionsAgent.objects.create(
            name="Encrypted Headers Agent",
            api_key="super-secret-api-key",
            custom_headers='{"CF-Access-Client-Secret": "top-secret-value"}',
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT api_key, custom_headers FROM core_decisionsagent WHERE id = %s",
                [agent.pk],
            )
            raw_key, raw_headers = cursor.fetchone()
        self.assertNotIn("super-secret-api-key", raw_key)
        self.assertNotIn("top-secret-value", raw_headers)

    def test_validate_success_failure_and_unsaved_instance(self):
        agent = DecisionsAgent.objects.create(
            name="Check Agent",
            api_key="k",
            base_url="https://api.example.com",
            endpoint_path="/v1/systemone",
            model="jev-latest",
        )

        with _mock_client(
            lambda req: httpx.Response(
                200,
                json={"answers": {"health_check": {"type": "noul", "noul": 0.99}}},
            )
        ) as client:
            self.assertTrue(agent.validate(http_client=client))

        agent.refresh_from_db()
        self.assertTrue(agent.valid)
        self.assertEqual(agent.log, "")

        with _mock_client(
            lambda req: httpx.Response(401, json={"error": "Invalid API key"})
        ) as client:
            self.assertFalse(agent.validate(http_client=client))

        agent.refresh_from_db()
        self.assertFalse(agent.valid)
        self.assertIn("401", agent.log)
        self.assertIn("Invalid API key", agent.log)

        # Unsaved instance must not crash on update_fields save in finally
        unsaved = DecisionsAgent(name="Unsaved")
        with _mock_client(lambda req: httpx.Response(500, text="boom")) as client:
            self.assertFalse(unsaved.validate(http_client=client))
        self.assertFalse(unsaved.valid)
        self.assertIn("500", unsaved.log)

    def test_runtime_error_writes_to_agent_log(self):
        agent = DecisionsAgent.objects.create(
            name="Error Logging Agent",
            api_key="k",
            base_url="https://api.example.com",
            endpoint_path="/v1/decisions",
            model="pplx-decider-latest",
            valid=True,
        )
        with (
            _mock_client(
                lambda req: httpx.Response(503, json={"detail": "upstream busy"})
            ) as client,
            self.assertRaises(DecisionsClientError),
        ):
            agent.filter("hello", "Is this good?", http_client=client)

        agent.refresh_from_db()
        self.assertIn("503", agent.log)
        self.assertIn("upstream busy", agent.log)

    def test_translate_raises_not_implemented(self):
        agent = DecisionsAgent(name="No Translate")
        with self.assertRaises(NotImplementedError):
            agent.translate("hello", "English")

    def test_agent_registry_lists_decisions_agent_but_excludes_from_translators(self):
        da = DecisionsAgent.objects.create(
            name=f"Decisions {uuid.uuid4()}", api_key="k", valid=True
        )
        oa = OpenAIAgent.objects.create(
            name=f"OpenAI {uuid.uuid4()}", api_key="k", valid=True
        )
        da_key = f"{ContentType.objects.get_for_model(DecisionsAgent).id}:{da.pk}"
        oa_key = f"{ContentType.objects.get_for_model(OpenAIAgent).id}:{oa.pk}"

        all_keys = dict(get_all_agent_choices())
        translator_keys = dict(get_translator_agent_choices())

        self.assertIn(da_key, all_keys)
        self.assertIn(oa_key, all_keys)
        self.assertNotIn(da_key, translator_keys)
        self.assertIn(oa_key, translator_keys)

        # FeedForm translator dropdown excludes DecisionsAgent
        form = FeedForm()
        feed_translator_keys = dict(form.fields["translator_option"].choices)
        self.assertNotIn(da_key, feed_translator_keys)
        self.assertIn(oa_key, feed_translator_keys)

        # /agent/list and /agent/add include DecisionsAgent with Filter-only label
        self.client.force_login(self.user)
        list_resp = self.client.get("/agent/list")
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, f"/core/decisionsagent/{da.pk}/change/")
        self.assertContains(list_resp, "Filter only")

        add_resp = self.client.get("/agent/add")
        self.assertEqual(add_resp.status_code, 200)
        self.assertContains(add_resp, "decisionsagent")

        post_resp = self.client.post("/agent/add", {"agent_name": "decisionsagent"})
        self.assertEqual(post_resp.status_code, 302)
        self.assertEqual(post_resp.url, "/core/decisionsagent/add")

    @patch("core.tasks.task_manager.task_manager.submit_task")
    def test_decisions_agent_admin_save_model_and_widget(self, mock_submit_task):
        site = AdminSite()
        admin_obj = DecisionsAgentAdmin(DecisionsAgent, site)
        self.assertIs(admin_obj.form, DecisionsAgentForm)
        self.assertIsInstance(
            DecisionsAgentForm().fields["custom_headers"].widget,
            CustomHeadersWidget,
        )

        request = self.factory.post("/core/decisionsagent/add/")
        agent = DecisionsAgent(name="Admin Saved Decisions", api_key="k")
        with self.captureOnCommitCallbacks(execute=True):
            admin_obj.save_model(request, agent, None, False)

        self.assertIsNotNone(agent.pk)
        self.assertIsNone(agent.valid)
        mock_submit_task.assert_called_once()
        task_name = mock_submit_task.call_args[0][0]
        self.assertEqual(task_name, f"validate_agent_core.decisionsagent_{agent.pk}")

        # Admin add page renders and POST creates DecisionsAgent cleanly
        self.client.force_login(self.user)
        add_url = reverse("admin:core_decisionsagent_add")
        resp = self.client.get(add_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Filters")

        mock_submit_task.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            post_resp = self.client.post(
                add_url,
                {
                    "name": "HTTP Created Decisions",
                    "api_key": "secret-key",
                    "base_url": "https://api.example.com",
                    "endpoint_path": "/v1/systemone",
                    "model": "jev-latest",
                    "extra_params": "{}",
                    "custom_headers": '{"X-Env": "test"}',
                    "max_state_chars": "12000",
                    "rate_limit_rpm": "30",
                    "request_timeout": "15",
                },
            )
        self.assertEqual(post_resp.status_code, 302)
        created = DecisionsAgent.objects.get(name="HTTP Created Decisions")
        self.assertEqual(created.get_custom_headers(), {"X-Env": "test"})
        self.assertEqual(created.max_state_chars, 12000)
        self.assertEqual(created.rate_limit_rpm, 30)
        mock_submit_task.assert_called_once()

    def test_decisions_agent_form_accepts_blank_endpoint_path_with_full_base_url(self):
        form = DecisionsAgentForm(
            data={
                "name": "Full URL Decisions",
                "api_key": "",
                "base_url": "https://api.example.com/v1/systemone",
                "endpoint_path": "",
                "model": "jev-latest",
                "extra_params": "{}",
                "custom_headers": "",
                "max_state_chars": "24000",
                "rate_limit_rpm": "0",
                "request_timeout": "",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.endpoint_path, "")
        self.assertEqual(
            saved.get_endpoint_url(), "https://api.example.com/v1/systemone"
        )

    def test_wait_for_rate_limit_enforces_rpm_atomically_and_guards_unsaved_instances(
        self,
    ):
        agent = DecisionsAgent.objects.create(
            name="Rate Limited Agent",
            api_key="k",
            rate_limit_rpm=2,
            valid=True,
        )
        current_time = [datetime(2026, 12, 11, 10, 0, 30)]

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return current_time[0]

        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            current_time[0] = current_time[0] + timedelta(seconds=seconds)

        with (
            patch("core.models.decisions_agent.datetime.datetime", FakeDateTime),
            patch("core.models.decisions_agent.time.sleep", side_effect=fake_sleep),
        ):
            # First two requests in minute 10:00 proceed immediately
            agent._wait_for_rate_limit()
            agent._wait_for_rate_limit()
            self.assertEqual(sleeps, [])

            # 3rd request hits rpm=2, sleeps until 10:01, and claims slot 1 of 10:01
            agent._wait_for_rate_limit()
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 29.0)

            # 4th request claims slot 2 of 10:01 without sleeping
            agent._wait_for_rate_limit()
            self.assertEqual(len(sleeps), 1)

            # 5th request hits rpm=2 again and sleeps until 10:02
            agent._wait_for_rate_limit()
            self.assertEqual(len(sleeps), 2)

        # Unsaved instance must not sleep or write to a shared None cache key
        unsaved = DecisionsAgent(name="Unsaved Rate Limited", rate_limit_rpm=1)
        with (
            patch("core.models.decisions_agent.datetime.datetime", FakeDateTime),
            patch("core.models.decisions_agent.time.sleep") as mock_sleep,
        ):
            unsaved._wait_for_rate_limit()
            unsaved._wait_for_rate_limit()
            mock_sleep.assert_not_called()
        self.assertIsNone(
            cache.get(f"decisions_rate_limit_None_{current_time[0]:%Y%m%d%H%M}")
        )

        # Race where key expires between cache.add() returning False and cache.incr()
        with (
            patch("core.models.decisions_agent.datetime.datetime", FakeDateTime),
            patch("core.models.decisions_agent.time.sleep") as mock_sleep,
            patch.object(cache, "add", side_effect=[False, True]) as mock_add,
            patch.object(cache, "incr", side_effect=ValueError("Key not found")),
        ):
            agent._wait_for_rate_limit()
            self.assertEqual(mock_add.call_count, 2)
            mock_sleep.assert_not_called()


class DecisionsFilterIntegrationTests(TestCase):
    """End-to-end tests for Filter + DecisionsAgent + FilterResult + cache invalidation."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_superuser("admin", "admin@test.com", "password")
        self.factory = RequestFactory()
        self.openai_agent = OpenAIAgent.objects.create(
            name=f"OpenAI {uuid.uuid4()}", api_key="sk-test", valid=True
        )
        self.decisions_agent = DecisionsAgent.objects.create(
            name=f"Decisions {uuid.uuid4()}",
            api_key="dec-test",
            base_url="https://api.example.com",
            endpoint_path="/v1/systemone",
            model="jev-latest",
            valid=True,
        )
        self.feed = Feed.objects.create(
            name="Tech Feed",
            slug="tech-feed",
            feed_url="https://example.com/rss.xml",
            max_posts=2,
        )
        self.entry1 = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/1",
            original_title="Deep dive into kernel scheduling",
            original_content="<p>Technical analysis</p>",
            pubdate=timezone.now(),
        )
        self.entry2 = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/2",
            original_title="Buy our new gadget now!",
            original_content="<p>Sponsored ad</p>",
            pubdate=timezone.now() - timedelta(minutes=1),
        )

    def test_mutual_exclusivity_and_rule_validation(self):
        # Cannot set both OpenAIAgent and DecisionsAgent
        both = Filter(
            name="Both",
            agent=self.openai_agent,
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
        )
        with self.assertRaises(ValidationError) as ctx:
            both.clean()
        self.assertIn("decisions_agent", ctx.exception.message_dict)

        # choice requires valid criteria_json and matching positive_choice
        bad_choice = Filter(
            name="Bad Choice",
            decisions_agent=self.decisions_agent,
            decision_question_type=Filter.DECISION_CHOICE,
            decision_criteria_json={"keep": "Good", "drop": "Bad"},
            decision_positive_choice="unknown_key",
        )
        with self.assertRaises(ValidationError) as ctx:
            bad_choice.clean()
        self.assertIn("decision_positive_choice", ctx.exception.message_dict)

        # score requires explicit positive finite score_threshold <= len(criteria)
        missing_score_threshold = Filter(
            name="Missing Score Threshold",
            decisions_agent=self.decisions_agent,
            decision_question_type=Filter.DECISION_SCORE,
            decision_criteria_json=["Low", "Mid", "High"],
            decision_score_threshold=None,
        )
        with self.assertRaises(ValidationError) as ctx:
            missing_score_threshold.clean()
        self.assertIn("decision_score_threshold", ctx.exception.message_dict)

        zero_score_threshold = Filter(
            name="Zero Score Threshold",
            decisions_agent=self.decisions_agent,
            decision_question_type=Filter.DECISION_SCORE,
            decision_criteria_json=["Low", "Mid", "High"],
            decision_score_threshold=0.0,
        )
        with self.assertRaises(ValidationError) as ctx:
            zero_score_threshold.clean()
        self.assertIn("decision_score_threshold", ctx.exception.message_dict)

        too_high_score_threshold = Filter(
            name="High Score Threshold",
            decisions_agent=self.decisions_agent,
            decision_question_type=Filter.DECISION_SCORE,
            decision_criteria_json=["Low", "Mid", "High"],
            decision_score_threshold=3.5,
        )
        with self.assertRaises(ValidationError) as ctx:
            too_high_score_threshold.clean()
        self.assertIn("decision_score_threshold", ctx.exception.message_dict)

        # noul rejects NaN/Inf/out-of-range
        for bad_t in (-0.1, 1.5, math.nan, math.inf):
            f = Filter(
                name="Bad Noul",
                decisions_agent=self.decisions_agent,
                decision_question_type=Filter.DECISION_NOUL,
                decision_threshold=bad_t,
            )
            with self.assertRaises(ValidationError) as ctx:
                f.clean()
            self.assertIn("decision_threshold", ctx.exception.message_dict)

    def test_noul_filter_persists_score_and_allows_zero_cost_threshold_tuning(self):
        rule = Filter.objects.create(
            name="Noul Filter",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Is this a technical engineering article?",
            decision_question_type=Filter.DECISION_NOUL,
            decision_criteria_true="Technical article",
            decision_criteria_false="Advertisement",
            decision_threshold=0.6,
        )

        def fake_post(*, url, payload, **kwargs):
            state = payload["state"]
            prob = 0.82 if "kernel scheduling" in state else 0.45
            return {
                "model": "jev-latest",
                "answers": {"filter_decision": {"type": "noul", "noul": prob}},
                "usage": {"input_tokens": 40, "output_tokens": 1},
            }

        with patch(
            "core.models.decisions_agent.post_decision", side_effect=fake_post
        ) as m:
            passed = list(rule.apply_filter(Entry.objects.all()))
            self.assertEqual(passed, [self.entry1])
            self.assertEqual(m.call_count, 2)

        rule.refresh_from_db()
        self.assertEqual(rule.total_tokens, 82)
        res1 = FilterResult.objects.get(filter=rule, entry=self.entry1)
        res2 = FilterResult.objects.get(filter=rule, entry=self.entry2)
        self.assertTrue(res1.passed)
        self.assertAlmostEqual(res1.score, 0.82)
        self.assertEqual(res1.question_type, "noul")
        self.assertFalse(res2.passed)
        self.assertAlmostEqual(res2.score, 0.45)

        # Lower threshold to 0.4 via FilterForm -> entry2 now passes with ZERO API calls!
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)
        form = FilterForm(
            instance=rule,
            data={
                "name": rule.name,
                "filter_method": Filter.AI_ONLY,
                "operation": Filter.EXCLUDE,
                "target_field": ["original_title", "original_content"],
                "keywords": "",
                "agent": f"{decisions_ct.id}:{self.decisions_agent.pk}",
                "filter_prompt": rule.filter_prompt,
                "decision_question_type": Filter.DECISION_NOUL,
                "decision_question_id": "filter_decision",
                "decision_threshold": "0.4",
                "total_tokens": rule.total_tokens,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        rule = form.save()

        res2.refresh_from_db()
        self.assertTrue(res2.passed)

        with patch("core.models.decisions_agent.post_decision") as m:
            passed = list(rule.apply_filter(Entry.objects.all()))
            self.assertCountEqual(passed, [self.entry1, self.entry2])
            m.assert_not_called()

        # Raise threshold to 0.9 directly via ORM -> both blocked with ZERO API calls!
        rule.decision_threshold = 0.9
        rule.save(update_fields=["decision_threshold"])
        with patch("core.models.decisions_agent.post_decision") as m:
            passed = list(rule.apply_filter(Entry.objects.all()))
            self.assertEqual(passed, [])
            m.assert_not_called()

    def test_choice_and_score_filters_and_multiple_filters_share_one_agent(self):
        choice_filter = Filter.objects.create(
            name="Choice Filter",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Classify article",
            decision_question_type=Filter.DECISION_CHOICE,
            decision_question_id="cat",
            decision_criteria_json={"tech": "Tech", "ad": "Ad"},
            decision_positive_choice="tech",
            decision_state_template="TITLE: {original_title}",
            decision_instructions_template="Task: {instruction}",
        )
        score_filter = Filter.objects.create(
            name="Score Filter",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Rate quality",
            decision_question_type=Filter.DECISION_SCORE,
            decision_question_id="qual",
            decision_criteria_json=["Spam", "Average", "Excellent"],
            decision_score_threshold=1.5,
        )

        captured_payloads = []

        def fake_post(*, url, payload, **kwargs):
            captured_payloads.append(payload)
            if "cat" in payload["questions"]:
                is_tech = "kernel scheduling" in payload["state"]
                return {
                    "answers": {
                        "cat": {
                            "type": "choice",
                            "choice": "tech" if is_tech else "ad",
                            "choices": {"tech": 0.95, "ad": 0.05}
                            if is_tech
                            else {"tech": 0.04, "ad": 0.96},
                        }
                    },
                    "usage": {"total_tokens": 20},
                }
            is_good = "kernel scheduling" in payload["state"]
            return {
                "answers": {
                    "qual": {
                        "type": "score",
                        "score": 2.3 if is_good else 0.7,
                    }
                },
                "usage": {"prompt_tokens": 15, "completion_tokens": 0},
            }

        with patch("core.models.decisions_agent.post_decision", side_effect=fake_post):
            self.assertEqual(
                list(choice_filter.apply_filter(Entry.objects.all())), [self.entry1]
            )
            self.assertEqual(
                list(score_filter.apply_filter(Entry.objects.all())), [self.entry1]
            )

        # Verify custom templates were rendered cleanly
        self.assertTrue(
            any(
                p["state"] == "TITLE: Deep dive into kernel scheduling"
                and p["questions"]["cat"]["instructions"] == "Task: Classify article"
                for p in captured_payloads
                if "cat" in p["questions"]
            )
        )

        # Raising decision_threshold on choice_filter blocks entry1 (0.95 < 0.98) at zero API cost
        choice_filter.decision_threshold = 0.98
        choice_filter.save(update_fields=["decision_threshold"])
        with patch("core.models.decisions_agent.post_decision") as m:
            self.assertEqual(list(choice_filter.apply_filter(Entry.objects.all())), [])
            m.assert_not_called()

        # Switching positive_choice + threshold via FilterForm flips selection at zero API cost
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)
        choice_form = FilterForm(
            instance=choice_filter,
            data={
                "name": choice_filter.name,
                "filter_method": Filter.AI_ONLY,
                "operation": Filter.EXCLUDE,
                "target_field": ["original_title", "original_content"],
                "keywords": "",
                "agent": f"{decisions_ct.id}:{self.decisions_agent.pk}",
                "filter_prompt": choice_filter.filter_prompt,
                "decision_question_type": Filter.DECISION_CHOICE,
                "decision_question_id": "cat",
                "decision_criteria_json": json.dumps({"tech": "Tech", "ad": "Ad"}),
                "decision_positive_choice": "ad",
                "decision_threshold": "0.9",
                "decision_state_template": "TITLE: {original_title}",
                "decision_instructions_template": "Task: {instruction}",
                "total_tokens": choice_filter.total_tokens,
            },
        )
        self.assertTrue(choice_form.is_valid(), choice_form.errors)
        choice_filter = choice_form.save()
        with patch("core.models.decisions_agent.post_decision") as m:
            self.assertEqual(
                list(choice_filter.apply_filter(Entry.objects.all())), [self.entry2]
            )
            m.assert_not_called()
        res2 = FilterResult.objects.get(filter=choice_filter, entry=self.entry2)
        self.assertTrue(res2.passed)
        self.assertAlmostEqual(res2.score, 0.96)
        self.assertEqual(res2.probabilities, {"tech": 0.04, "ad": 0.96})

        # Clearing decision_threshold switches choice filter to argmax mode at zero API cost
        choice_filter.decision_threshold = None
        choice_filter.decision_positive_choice = "tech"
        choice_filter.save(
            update_fields=["decision_threshold", "decision_positive_choice"]
        )
        with patch("core.models.decisions_agent.post_decision") as m:
            self.assertEqual(
                list(choice_filter.apply_filter(Entry.objects.all())), [self.entry1]
            )
            m.assert_not_called()

        # Switching question_type from score -> noul does NOT misapply score 2.3 as noul prob
        score_filter.decision_question_type = Filter.DECISION_NOUL
        score_filter.decision_threshold = 0.99
        score_filter.save(
            update_fields=["decision_question_type", "decision_threshold"]
        )
        with patch("core.models.decisions_agent.post_decision") as m:
            # Preserves stored passed=True/False from the previous score evaluation
            self.assertEqual(
                list(score_filter.apply_filter(Entry.objects.all())), [self.entry1]
            )
            m.assert_not_called()

    def test_decisions_filter_degrades_fail_open_and_bills_failed_tokens(self):
        rule = Filter.objects.create(
            name="Fail Open",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Keep?",
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )

        # Malformed response that still reported usage tokens
        with patch(
            "core.models.decisions_agent.post_decision",
            return_value={
                "answers": {"filter_decision": {"type": "noul", "noul": "bad"}},
                "usage": {"total_tokens": 19},
            },
        ) as m:
            # First run fails open and records billed tokens
            passed = list(rule.apply_filter(Entry.objects.filter(pk=self.entry1.pk)))
            self.assertEqual(passed, [self.entry1])
            # Immediate retry is suppressed by AI_FILTER_RETRY_SECONDS marker
            passed_again = list(
                rule.apply_filter(Entry.objects.filter(pk=self.entry1.pk))
            )
            self.assertEqual(passed_again, [self.entry1])
            self.assertEqual(m.call_count, 1)

        rule.refresh_from_db()
        self.assertEqual(rule.total_tokens, 19)
        self.assertIsNone(
            FilterResult.objects.get(filter=rule, entry=self.entry1).passed
        )

    def test_default_prompt_polarity_uses_positive_decisions_prompt_and_criteria(self):
        # Untouched OpenAI default filter_prompt ("Discard if...") must NOT be sent
        # verbatim to DecisionsAgent (would invert noul polarity).
        rule = Filter.objects.create(
            name="Default Polarity",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
        )
        captured = []

        def fake_post(*, url, payload, **kwargs):
            captured.append(payload)
            return {
                "answers": {"filter_decision": {"type": "noul", "noul": 0.85}},
                "usage": {"total_tokens": 10},
            }

        with patch("core.models.decisions_agent.post_decision", side_effect=fake_post):
            rule.apply_filter(Entry.objects.filter(pk=self.entry1.pk))

        q = captured[0]["questions"]["filter_decision"]
        self.assertEqual(
            q["instructions"], app_settings.default_decisions_filter_prompt
        )
        self.assertEqual(
            q["criteria"],
            {
                "true": DEFAULT_NOUL_CRITERIA_TRUE,
                "false": DEFAULT_NOUL_CRITERIA_FALSE,
            },
        )

        # Custom prompt keeps custom text AND still anchors blank noul criteria
        custom_rule = Filter.objects.create(
            name="Custom Rule Blank Criteria",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Discard promotional posts",
            decision_question_type=Filter.DECISION_NOUL,
        )
        captured.clear()
        with patch("core.models.decisions_agent.post_decision", side_effect=fake_post):
            custom_rule.apply_filter(Entry.objects.filter(pk=self.entry1.pk))

        q2 = captured[0]["questions"]["filter_decision"]
        self.assertEqual(q2["instructions"], "Discard promotional posts")
        self.assertEqual(
            q2["criteria"],
            {
                "true": DEFAULT_NOUL_CRITERIA_TRUE,
                "false": DEFAULT_NOUL_CRITERIA_FALSE,
            },
        )

    def test_unified_filter_form_agent_selector_and_post_clean_validation(self):
        openai_ct = ContentType.objects.get_for_model(OpenAIAgent)
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)
        oa_val = f"{openai_ct.id}:{self.openai_agent.pk}"
        da_val = f"{decisions_ct.id}:{self.decisions_agent.pk}"

        choices = dict(get_filter_agent_choices())
        self.assertIn(oa_val, choices)
        self.assertIn(da_val, choices)
        self.assertTrue(choices[oa_val].startswith("[OpenAI] "))
        self.assertTrue(choices[da_val].startswith("[Decisions] "))

        # Selecting DecisionsAgent sets decisions_agent and clears agent
        base_data = {
            "name": "Unified Selector",
            "filter_method": Filter.AI_ONLY,
            "operation": Filter.EXCLUDE,
            "target_field": ["original_title"],
            "keywords": "",
            "agent": da_val,
            "filter_prompt": "Keep tech",
            "decision_question_type": Filter.DECISION_NOUL,
            "decision_question_id": "filter_decision",
            "decision_threshold": "0.6",
            "total_tokens": 0,
        }
        form = FilterForm(data=base_data)
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertIsNone(saved.agent)
        self.assertEqual(saved.decisions_agent, self.decisions_agent)

        # Switching to OpenAIAgent clears decisions_agent and sets agent
        switch_data = dict(base_data, agent=oa_val)
        switch_form = FilterForm(instance=saved, data=switch_data)
        self.assertTrue(switch_form.is_valid(), switch_form.errors)
        saved = switch_form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.agent, self.openai_agent)
        self.assertIsNone(saved.decisions_agent)

        # Clearing agent clears both FKs
        clear_form = FilterForm(instance=saved, data=dict(base_data, agent=""))
        self.assertTrue(clear_form.is_valid(), clear_form.errors)
        saved = clear_form.save()
        saved.refresh_from_db()
        self.assertIsNone(saved.agent)
        self.assertIsNone(saved.decisions_agent)

        # Invalid agent value is rejected
        bad_agent_form = FilterForm(data=dict(base_data, agent="999999:888888"))
        self.assertFalse(bad_agent_form.is_valid())
        self.assertIn("agent", bad_agent_form.errors)

        # Switching from OpenAI to Decisions with invalid score rules fails inside is_valid()
        invalid_score = FilterForm(
            data=dict(
                base_data,
                agent=da_val,
                decision_question_type=Filter.DECISION_SCORE,
                decision_criteria_json=json.dumps(["Low", "High"]),
                decision_score_threshold="",
            )
        )
        self.assertFalse(invalid_score.is_valid())
        self.assertIn("decision_score_threshold", invalid_score.errors)

    def test_revalidation_keeps_current_decisions_agent_selectable_in_filter_form(self):
        DecisionsAgent.objects.filter(pk=self.decisions_agent.pk).update(valid=None)
        other = DecisionsAgent.objects.create(name="Other Unvalidated", valid=None)
        rule = Filter.objects.create(name="Reval", decisions_agent=self.decisions_agent)
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)

        form = FilterForm(instance=rule)
        values = [val for val, _label in form.fields["agent"].choices]
        expected = f"{decisions_ct.id}:{self.decisions_agent.pk}"
        self.assertIn(expected, values)
        self.assertEqual(form.fields["agent"].initial, expected)
        self.assertNotIn(f"{decisions_ct.id}:{other.pk}", values)

    def test_filter_admin_decision_rule_edit_invalidates_feed_and_tag_caches(self):
        rule = Filter.objects.create(
            name="Cached Rule",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        self.feed.filters.add(rule)
        tag = Tag.objects.create(name="AI News", apply_feed_filters=True)
        tag.feeds.add(self.feed)

        filter_admin = FilterAdmin(Filter, AdminSite())
        request = self.factory.post("/")
        request.user = self.user
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)

        form = FilterForm(
            instance=rule,
            data={
                "name": rule.name,
                "filter_method": Filter.AI_ONLY,
                "operation": Filter.EXCLUDE,
                "target_field": ["original_title", "original_content"],
                "keywords": "",
                "agent": f"{decisions_ct.id}:{self.decisions_agent.pk}",
                "filter_prompt": rule.filter_prompt or "",
                "decision_question_type": Filter.DECISION_NOUL,
                "decision_question_id": "filter_decision",
                "decision_threshold": "0.85",
                "total_tokens": 0,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        filter_admin.save_model(request, obj, form, True)
        with (
            patch("core.models.filter.bump_cache_version") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            filter_admin.save_related(request, form, [], True)

        calls = [c.args for c in bump.call_args_list]
        self.assertIn(("rss", self.feed.pk), calls)
        self.assertIn(("tag", tag.pk), calls)

    def test_feed_and_tag_bound_ai_work_for_decisions_agent_filters(self):
        # Create a 3rd older entry; feed.max_posts=2 should bound DecisionsAgent calls to 2
        Entry.objects.create(
            feed=self.feed,
            link="https://example.com/3",
            original_title="Old article",
            original_content="Old body",
            pubdate=timezone.now() - timedelta(days=5),
        )
        rule = Filter.objects.create(
            name="Bounded Decisions",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        self.feed.filters.add(rule)

        with patch.object(
            DecisionsAgent,
            "filter",
            return_value={"passed": True, "score": 0.9, "choice": None, "tokens": 5},
        ) as mock_filter:
            entries = list(self.feed.filtered_entries)
            self.assertEqual(len(entries), 2)
            self.assertEqual(mock_filter.call_count, 2)

        # Tag filter using DecisionsAgent also triggers AI work bounding in _generate_tag_feed
        tag = Tag.objects.create(name="Bounded Tag")
        tag.feeds.add(self.feed)
        tag_filter = Filter.objects.create(
            name="Tag Decisions",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        tag.filters.add(tag_filter)

        with patch.object(
            DecisionsAgent,
            "filter",
            return_value={"passed": True, "score": 0.8, "choice": None, "tokens": 4},
        ) as mock_filter:
            xml = merge_feeds_into_one_atom(tag.slug, [self.feed], feed_type="o")
            self.assertIsNotNone(xml)
            self.assertEqual(mock_filter.call_count, 2)

    def test_db_check_constraint_enforces_single_ai_agent_bypassing_clean(self):
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                Filter.objects.create(
                    name="Both Agents DB Constraint",
                    agent=self.openai_agent,
                    decisions_agent=self.decisions_agent,
                    filter_method=Filter.AI_ONLY,
                )

    def test_admin_crlf_post_with_default_prompt_sends_positive_decisions_prompt(self):
        self.client.force_login(self.user)
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)
        crlf_default_prompt = app_settings.default_filter_prompt.replace("\n", "\r\n")

        resp = self.client.post(
            reverse("admin:core_filter_add"),
            {
                "name": "Browser CRLF Filter",
                "filter_method": str(Filter.AI_ONLY),
                "operation": str(Filter.EXCLUDE),
                "target_field": ["original_title", "original_content"],
                "keywords": "",
                "agent": f"{decisions_ct.id}:{self.decisions_agent.pk}",
                "filter_prompt": crlf_default_prompt,
                "decision_question_type": Filter.DECISION_NOUL,
                "decision_question_id": "filter_decision",
                "decision_threshold": "0.5",
                "decision_criteria_true": "",
                "decision_criteria_false": "",
                "decision_criteria_json": "null",
                "decision_positive_choice": "",
                "decision_score_threshold": "",
                "decision_state_template": "",
                "decision_instructions_template": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        created = Filter.objects.get(name="Browser CRLF Filter")
        self.assertIn("\r\n", created.filter_prompt)

        captured = []

        def fake_post(*, url, payload, **kwargs):
            captured.append(payload)
            return {
                "answers": {"filter_decision": {"type": "noul", "noul": 0.9}},
                "usage": {"total_tokens": 5},
            }

        with patch("core.models.decisions_agent.post_decision", side_effect=fake_post):
            created.apply_filter(Entry.objects.filter(pk=self.entry1.pk))

        self.assertEqual(
            captured[0]["questions"]["filter_decision"]["instructions"],
            app_settings.default_decisions_filter_prompt,
        )

    def test_reapply_decision_threshold_bounded_queries_and_accurate_updated_counts(
        self,
    ):
        # Choice filter: verify O(1) query count (no N+1 deferred question_type query)
        choice_rule = Filter.objects.create(
            name="Choice Bounded Queries",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_CHOICE,
            decision_criteria_json={"keep": "Keep", "drop": "Drop"},
            decision_positive_choice="keep",
            decision_threshold=0.5,
        )
        entries = [
            Entry.objects.create(
                feed=self.feed,
                link=f"https://example.com/item-{i}",
                original_title=f"Item {i}",
                original_content="Body",
            )
            for i in range(10)
        ]
        for idx, entry in enumerate(entries):
            p_keep = 0.8 if idx % 2 == 0 else 0.2
            FilterResult.objects.create(
                filter=choice_rule,
                entry=entry,
                passed=(p_keep >= 0.5),
                score=p_keep,
                choice="keep" if p_keep >= 0.5 else "drop",
                probabilities={"keep": p_keep, "drop": round(1.0 - p_keep, 2)},
                question_type=Filter.DECISION_CHOICE,
            )

        choice_rule.decision_positive_choice = "drop"
        choice_rule.save(update_fields=["decision_positive_choice"])
        with CaptureQueriesContext(connection) as ctx:
            updated = choice_rule.reapply_decision_threshold()
        self.assertEqual(updated, 10)
        # 1 SELECT (base_qs.only) + 1 UPDATE (bulk_update) + 2 SELECT (invalidate_related_caches)
        self.assertLessEqual(len(ctx), 5, [q["sql"] for q in ctx])

        # Re-running with unchanged rows returns 0 and executes only the initial SELECT
        with CaptureQueriesContext(connection) as ctx_noop:
            updated_again = choice_rule.reapply_decision_threshold()
        self.assertEqual(updated_again, 0)
        self.assertEqual(len(ctx_noop), 1)

        # Noul filter: accurate updated count excludes unchanged rows
        noul_rule = Filter.objects.create(
            name="Noul Accurate Count",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        for entry, score, passed in (
            (entries[0], 0.9, True),
            (entries[1], 0.6, True),
            (entries[2], 0.2, False),
        ):
            FilterResult.objects.create(
                filter=noul_rule,
                entry=entry,
                passed=passed,
                score=score,
                question_type=Filter.DECISION_NOUL,
            )

        # Raising threshold to 0.7 flips only entries[1] (0.6 -> False)
        noul_rule.decision_threshold = 0.7
        noul_rule.save(update_fields=["decision_threshold"])
        self.assertEqual(noul_rule.reapply_decision_threshold(), 1)
        self.assertEqual(noul_rule.reapply_decision_threshold(), 0)

        # Score filter: accurate updated count excludes unchanged rows
        score_rule = Filter.objects.create(
            name="Score Accurate Count",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_SCORE,
            decision_criteria_json=["Low", "Mid", "High"],
            decision_score_threshold=2.0,
        )
        for entry, score, passed in (
            (entries[0], 2.8, True),
            (entries[1], 1.7, False),
            (entries[2], 0.9, False),
        ):
            FilterResult.objects.create(
                filter=score_rule,
                entry=entry,
                passed=passed,
                score=score,
                question_type=Filter.DECISION_SCORE,
            )

        # Lowering threshold to 1.5 flips only entries[1] (1.7 -> True)
        score_rule.decision_score_threshold = 1.5
        score_rule.save(update_fields=["decision_score_threshold"])
        self.assertEqual(score_rule.reapply_decision_threshold(), 1)
        self.assertEqual(score_rule.reapply_decision_threshold(), 0)

    def test_reapply_decision_threshold_and_filter_form_save_invalidate_caches(self):
        rule = Filter.objects.create(
            name="Direct Reapply Cache Rule",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        self.feed.filters.add(rule)
        tag = Tag.objects.create(name="Direct Cache Tag", apply_feed_filters=True)
        tag.feeds.add(self.feed)

        FilterResult.objects.create(
            filter=rule,
            entry=self.entry1,
            passed=True,
            score=0.75,
            question_type=Filter.DECISION_NOUL,
        )
        FilterResult.objects.create(
            filter=rule,
            entry=self.entry2,
            passed=False,
            score=0.30,
            question_type=Filter.DECISION_NOUL,
        )

        # Direct reapply_decision_threshold() bumps caches on commit when rows change
        rule.decision_threshold = 0.8
        rule.save(update_fields=["decision_threshold"])
        with (
            patch("core.models.filter.bump_cache_version") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            updated = rule.reapply_decision_threshold()
        self.assertEqual(updated, 1)
        calls = [c.args for c in bump.call_args_list]
        self.assertIn(("rss", self.feed.pk), calls)
        self.assertIn(("tag", tag.pk), calls)

        # No-op reapply does not bump caches
        with (
            patch("core.models.filter.bump_cache_version") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(rule.reapply_decision_threshold(), 0)
        bump.assert_not_called()

        # Direct FilterForm.save(commit=True) also invalidates caches via reapply
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)
        form = FilterForm(
            instance=rule,
            data={
                "name": rule.name,
                "filter_method": Filter.AI_ONLY,
                "operation": Filter.EXCLUDE,
                "target_field": ["original_title", "original_content"],
                "keywords": "",
                "agent": f"{decisions_ct.id}:{self.decisions_agent.pk}",
                "filter_prompt": rule.filter_prompt or "",
                "decision_question_type": Filter.DECISION_NOUL,
                "decision_question_id": "filter_decision",
                "decision_threshold": "0.2",
                "total_tokens": 0,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        with (
            patch("core.models.filter.bump_cache_version") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            form.save(commit=True)
        calls = [c.args for c in bump.call_args_list]
        self.assertIn(("rss", self.feed.pk), calls)
        self.assertIn(("tag", tag.pk), calls)

    def test_choice_argmax_reapply_syncs_filter_result_score_and_clears_stale_score(
        self,
    ):
        rule = Filter.objects.create(
            name="Choice Argmax Score Sync",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_CHOICE,
            decision_criteria_json={"tech": "Tech", "ad": "Ad"},
            decision_positive_choice="tech",
            decision_threshold=None,
        )
        entry3 = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/3",
            original_title="Legacy choice without probabilities",
            original_content="Body",
        )
        entry4 = Entry.objects.create(
            feed=self.feed,
            link="https://example.com/4",
            original_title="Partial probabilities",
            original_content="Body",
        )

        r1 = FilterResult.objects.create(
            filter=rule,
            entry=self.entry1,
            passed=True,
            score=0.95,
            choice="tech",
            probabilities={"tech": 0.95, "ad": 0.05},
            question_type=Filter.DECISION_CHOICE,
        )
        r2 = FilterResult.objects.create(
            filter=rule,
            entry=self.entry2,
            passed=False,
            score=0.04,
            choice="ad",
            probabilities={"tech": 0.04, "ad": 0.96},
            question_type=Filter.DECISION_CHOICE,
        )
        r3 = FilterResult.objects.create(
            filter=rule,
            entry=entry3,
            passed=True,
            score=0.88,
            choice="tech",
            probabilities=None,
            question_type=Filter.DECISION_CHOICE,
        )
        r4 = FilterResult.objects.create(
            filter=rule,
            entry=entry4,
            passed=True,
            score=0.90,
            choice="tech",
            probabilities={"tech": 0.90},
            question_type=Filter.DECISION_CHOICE,
        )

        rule.decision_positive_choice = "ad"
        rule.save(update_fields=["decision_positive_choice"])
        with CaptureQueriesContext(connection) as ctx:
            updated = rule.reapply_decision_threshold()

        self.assertEqual(updated, 4)
        self.assertLessEqual(len(ctx), 5, [q["sql"] for q in ctx])

        r1.refresh_from_db()
        r2.refresh_from_db()
        r3.refresh_from_db()
        r4.refresh_from_db()

        self.assertFalse(r1.passed)
        self.assertAlmostEqual(r1.score, 0.05)

        self.assertTrue(r2.passed)
        self.assertAlmostEqual(r2.score, 0.96)

        self.assertFalse(r3.passed)
        self.assertIsNone(r3.score)

        self.assertFalse(r4.passed)
        self.assertIsNone(r4.score)

    def test_choice_and_score_default_prompts_avoid_noul_wording_and_keep_custom(self):
        choice_rule = Filter.objects.create(
            name="Choice Default Prompt",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_CHOICE,
            decision_criteria_json={"tech": "Tech", "ad": "Ad"},
            decision_positive_choice="tech",
        )
        score_rule = Filter.objects.create(
            name="Score Default Prompt",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_SCORE,
            decision_criteria_json=["Low", "Medium", "High"],
            decision_score_threshold=1.5,
        )
        custom_choice_rule = Filter.objects.create(
            name="Choice Custom Prompt",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Custom classification rule",
            decision_question_type=Filter.DECISION_CHOICE,
            decision_criteria_json={"tech": "Tech", "ad": "Ad"},
            decision_positive_choice="tech",
        )

        captured = []

        def fake_post(*, url, payload, **kwargs):
            captured.append(payload)
            q = next(iter(payload["questions"].values()))
            if q["type"] == "choice":
                return {
                    "answers": {
                        "filter_decision": {
                            "type": "choice",
                            "choice": "tech",
                            "probabilities": {"tech": 0.9, "ad": 0.1},
                        }
                    },
                    "usage": {"total_tokens": 5},
                }
            return {
                "answers": {"filter_decision": {"type": "score", "score": 2.0}},
                "usage": {"total_tokens": 5},
            }

        single_qs = Entry.objects.filter(pk=self.entry1.pk)
        with patch("core.models.decisions_agent.post_decision", side_effect=fake_post):
            choice_rule.apply_filter(single_qs)
            score_rule.apply_filter(single_qs)
            custom_choice_rule.apply_filter(single_qs)

        choice_instr = captured[0]["questions"]["filter_decision"]["instructions"]
        score_instr = captured[1]["questions"]["filter_decision"]["instructions"]
        custom_instr = captured[2]["questions"]["filter_decision"]["instructions"]

        self.assertEqual(choice_instr, DEFAULT_CHOICE_INSTRUCTIONS)
        self.assertNotIn("Return true", choice_instr)
        self.assertEqual(score_instr, DEFAULT_SCORE_INSTRUCTIONS)
        self.assertNotIn("Return true", score_instr)
        self.assertEqual(custom_instr, "Custom classification rule")

    def test_filter_result_save_database_error_bills_tokens_stops_loop_and_restores_state(
        self,
    ):
        rule = Filter.objects.create(
            name="DB Error Billing",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Keep tech?",
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )

        FilterResult.objects.create(filter=rule, entry=self.entry1, passed=None)
        FilterResult.objects.create(filter=rule, entry=self.entry2, passed=None)

        with (
            patch(
                "core.models.decisions_agent.post_decision",
                return_value={
                    "answers": {"filter_decision": {"type": "noul", "noul": 0.9}},
                    "usage": {"total_tokens": 11},
                },
            ) as mock_post,
            patch.object(FilterResult, "save", side_effect=DatabaseError("locked")),
        ):
            passed = list(rule.apply_filter(Entry.objects.order_by("pk")))

        # Only the first entry is evaluated; remaining entries fail open without extra paid calls
        self.assertEqual(mock_post.call_count, 1)
        self.assertCountEqual(passed, [self.entry1, self.entry2])
        rule.refresh_from_db()
        self.assertEqual(rule.total_tokens, 11)
        self.assertIsNone(
            FilterResult.objects.get(filter=rule, entry=self.entry1).passed
        )

        # Direct _evaluate_with_ai restores in-memory FilterResult state if save fails
        result = FilterResult.objects.get(filter=rule, entry=self.entry1)
        result.passed = True
        result.score = 0.85
        result.question_type = Filter.DECISION_NOUL
        result.save()
        cache.clear()

        with (
            patch(
                "core.models.decisions_agent.post_decision",
                return_value={
                    "answers": {"filter_decision": {"type": "noul", "noul": 0.1}},
                    "usage": {"total_tokens": 7},
                },
            ),
            patch.object(FilterResult, "save", side_effect=DatabaseError("disk full")),
            self.assertRaises(DatabaseError) as ctx,
        ):
            rule._evaluate_with_ai(self.entry1, result)

        self.assertEqual(getattr(ctx.exception, "tokens_used", 0), 7)
        self.assertIs(result.passed, True)
        self.assertAlmostEqual(result.score, 0.85)
        self.assertEqual(result.question_type, Filter.DECISION_NOUL)

    def test_apply_ai_filter_reuses_and_closes_httpx_client_for_decisions_agent(self):
        rule = Filter.objects.create(
            name="HTTP Client Reuse",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            filter_prompt="Keep?",
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        seen_clients = []

        def fake_post(*, url, payload, http_client=None, **kwargs):
            seen_clients.append(http_client)
            return {
                "answers": {"filter_decision": {"type": "noul", "noul": 0.9}},
                "usage": {"total_tokens": 4},
            }

        with (
            patch(
                "core.models.filter.httpx.Client", wraps=httpx.Client
            ) as mock_client_cls,
            patch("core.models.decisions_agent.post_decision", side_effect=fake_post),
        ):
            passed = list(rule.apply_filter(Entry.objects.order_by("pk")))

        self.assertCountEqual(passed, [self.entry1, self.entry2])
        mock_client_cls.assert_called_once_with(follow_redirects=False)
        self.assertEqual(len(seen_clients), 2)
        self.assertIsNotNone(seen_clients[0])
        self.assertIs(seen_clients[0], seen_clients[1])
        self.assertTrue(seen_clients[0].is_closed)

        # Cached re-run must not construct an httpx.Client at all
        with patch(
            "core.models.filter.httpx.Client", wraps=httpx.Client
        ) as mock_client_cls_cached:
            list(rule.apply_filter(Entry.objects.order_by("pk")))
        mock_client_cls_cached.assert_not_called()

    def test_filter_admin_threshold_edit_invalidates_caches_once(self):
        rule = Filter.objects.create(
            name="Single Cache Invalidation",
            decisions_agent=self.decisions_agent,
            filter_method=Filter.AI_ONLY,
            decision_question_type=Filter.DECISION_NOUL,
            decision_threshold=0.5,
        )
        self.feed.filters.add(rule)
        tag = Tag.objects.create(name="Once Tag", apply_feed_filters=True)
        tag.feeds.add(self.feed)

        FilterResult.objects.create(
            filter=rule,
            entry=self.entry1,
            passed=True,
            score=0.75,
            question_type=Filter.DECISION_NOUL,
        )

        filter_admin = FilterAdmin(Filter, AdminSite())
        request = self.factory.post("/")
        request.user = self.user
        decisions_ct = ContentType.objects.get_for_model(DecisionsAgent)

        form = FilterForm(
            instance=rule,
            data={
                "name": rule.name,
                "filter_method": Filter.AI_ONLY,
                "operation": Filter.EXCLUDE,
                "target_field": ["original_title", "original_content"],
                "keywords": "",
                "agent": f"{decisions_ct.id}:{self.decisions_agent.pk}",
                "filter_prompt": rule.filter_prompt or "",
                "decision_question_type": Filter.DECISION_NOUL,
                "decision_question_id": "filter_decision",
                "decision_threshold": "0.85",
                "total_tokens": 0,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        filter_admin.save_model(request, obj, form, True)
        with (
            patch("core.models.filter.bump_cache_version") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            filter_admin.save_related(request, form, [], True)

        calls = [c.args for c in bump.call_args_list]
        self.assertEqual(calls.count(("rss", self.feed.pk)), 1)
        self.assertEqual(calls.count(("tag", tag.pk)), 1)
