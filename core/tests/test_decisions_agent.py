import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from django.core.exceptions import ValidationError
from django.test import TestCase

from core.models.decisions_agent import DecisionsAgent
from utils.decisions_client import DecisionsResponseError


class DecisionsStub:
    def __init__(self):
        self.requests = []
        self.responder = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": json.loads(raw.decode("utf-8")) if raw else {},
                    }
                )
                status, payload = outer.responder(self.path, outer.requests[-1]["body"])
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"


def noul_responder(probability):
    def respond(path, body):
        question_id = next(iter(body["questions"]))
        return 200, {
            "answers": {question_id: {"type": "noul", "noul": probability}},
            "usage": {"input_tokens": 120, "output_tokens": 1},
        }

    return respond


class DecisionsAgentCleanTests(TestCase):
    def make_agent(self, **overrides):
        fields = {
            "name": "Decider Clean",
            "api_key": "fake-key",
        }
        fields.update(overrides)
        return DecisionsAgent(**fields)

    def assert_field_error(self, agent, field):
        with self.assertRaises(ValidationError) as ctx:
            agent.clean()
        self.assertIn(field, ctx.exception.message_dict)

    def test_defaults_are_valid(self):
        agent = self.make_agent()
        agent.clean()
        self.assertEqual(agent.base_url, "https://integrate.api.nvidia.com/v1")
        self.assertEqual(agent.endpoint_path, "/decisions")
        self.assertEqual(agent.model, "perplexity-ai/pplx-decider-v1.3")
        self.assertEqual(agent.question_type, "noul")
        self.assertEqual(agent.question_id, "keep")
        self.assertEqual(agent.threshold, 0.5)
        self.assertEqual(agent.max_state_tokens, 0)
        self.assertEqual(agent.max_state_chars, 24000)
        self.assertTrue(agent.is_ai)

    def test_threshold_out_of_range_rejected(self):
        for bad in (-0.1, 1.5):
            with self.subTest(bad=bad):
                self.assert_field_error(self.make_agent(threshold=bad), "threshold")

    def test_negative_limits_rejected(self):
        self.assert_field_error(self.make_agent(max_state_tokens=-1), "max_state_tokens")
        self.assert_field_error(self.make_agent(max_state_chars=-5), "max_state_chars")
        self.assert_field_error(self.make_agent(rate_limit_rpm=-2), "rate_limit_rpm")

    def test_non_positive_timeout_rejected(self):
        for bad in (0, -3.0):
            with self.subTest(bad=bad):
                self.assert_field_error(
                    self.make_agent(request_timeout=bad), "request_timeout"
                )

    def test_invalid_endpoint_path_rejected(self):
        for bad in ("decisions", "/decisions ", "/a/../b", "/a b"):
            with self.subTest(bad=bad):
                self.assert_field_error(
                    self.make_agent(endpoint_path=bad), "endpoint_path"
                )

    def test_state_template_with_unknown_placeholder_rejected(self):
        self.assert_field_error(
            self.make_agent(state_template="TITLE {title} BODY {text}"),
            "state_template",
        )

    def test_instructions_template_with_unknown_placeholder_rejected(self):
        self.assert_field_error(
            self.make_agent(
                instructions_template="{agent_instruction} {filter_prompt} {extra}"
            ),
            "instructions_template",
        )

    def test_templates_with_known_placeholders_pass(self):
        agent = self.make_agent(
            state_template="ARTICLE:\n{text}",
            instructions_template="{agent_instruction}\n\n{filter_prompt}",
        )
        agent.clean()

    def test_invalid_question_id_rejected(self):
        for bad in ("", "has space", "a/b", "a.b"):
            with self.subTest(bad=bad):
                self.assert_field_error(self.make_agent(question_id=bad), "question_id")

    def test_choice_criteria_must_be_object_with_positive_choice(self):
        good = self.make_agent(
            question_type="choice",
            criteria_json={"keep": "Keep", "drop": "Drop"},
            positive_choice="keep",
        )
        good.clean()
        self.assert_field_error(
            self.make_agent(
                question_type="choice",
                criteria_json=["keep", "drop"],
                positive_choice="keep",
            ),
            "criteria_json",
        )
        self.assert_field_error(
            self.make_agent(
                question_type="choice",
                criteria_json={"keep": "Keep"},
                positive_choice="drop",
            ),
            "positive_choice",
        )

    def test_score_criteria_must_be_list_of_two_or_more(self):
        good = self.make_agent(question_type="score", criteria_json=["low", "high"])
        good.clean()
        self.assert_field_error(
            self.make_agent(question_type="score", criteria_json=["only"]),
            "criteria_json",
        )
        self.assert_field_error(
            self.make_agent(question_type="score", criteria_json={"a": "b"}),
            "criteria_json",
        )

    def test_noul_empty_criteria_rejected(self):
        self.assert_field_error(self.make_agent(criteria_true=""), "criteria_true")
        self.assert_field_error(self.make_agent(criteria_false=""), "criteria_false")

    def test_extra_params_must_be_object(self):
        agent = self.make_agent()
        agent.extra_params = ["temperature"]
        self.assert_field_error(agent, "extra_params")

    def test_authorization_custom_header_rejected(self):
        self.assert_field_error(
            self.make_agent(custom_headers='{"Authorization": "Bearer x"}'),
            "custom_headers",
        )


class DecisionsAgentFilterTests(TestCase):
    def make_agent(self, stub, **overrides):
        fields = {
            "name": "Decider Filter",
            "api_key": "fake-key",
            "base_url": stub.base_url,
            "criteria_true": "Relevant AI article",
            "criteria_false": "Irrelevant article",
        }
        fields.update(overrides)
        return DecisionsAgent.objects.create(**fields)

    def test_filter_passes_at_boundary_and_sends_expected_request(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.5)
            agent = self.make_agent(stub)
            result = agent.filter(text="ARTICLE BODY", system_prompt="FILTER RULE")
            self.assertTrue(result["passed"])
            self.assertEqual(result["tokens"], 121)
            self.assertEqual(len(stub.requests), 1)
            request = stub.requests[0]
            self.assertEqual(request["path"], "/v1/decisions")
            self.assertEqual(request["headers"].get("Authorization"), "Bearer fake-key")
            body = request["body"]
            self.assertEqual(body["model"], "perplexity-ai/pplx-decider-v1.3")
            self.assertEqual(body["state"], "ARTICLE BODY")
            question = body["questions"]["keep"]
            self.assertEqual(question["type"], "noul")
            self.assertEqual(
                question["criteria"],
                {"true": "Relevant AI article", "false": "Irrelevant article"},
            )
            self.assertIn("FILTER RULE", question["instructions"])

    def test_filter_blocks_below_threshold(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.12)
            agent = self.make_agent(stub)
            result = agent.filter(text="X", system_prompt="R")
            self.assertFalse(result["passed"])
            self.assertEqual(result["tokens"], 121)

    def test_open_config_endpoint_and_model_are_honored(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(
                stub, endpoint_path="/systemone", model="custom/model-x"
            )
            agent.filter(text="X", system_prompt="R")
            self.assertEqual(stub.requests[0]["path"], "/v1/systemone")
            self.assertEqual(stub.requests[0]["body"]["model"], "custom/model-x")

    def test_open_config_templates_wrap_state_and_instructions(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(
                stub,
                state_template="ARTICLE:\n{text}",
                instructions_template="{agent_instruction}\n\n{filter_prompt}",
                filter_instruction="AGENT RULE",
            )
            agent.filter(text="Body text", system_prompt="FILTER RULE")
            body = stub.requests[0]["body"]
            self.assertEqual(body["state"], "ARTICLE:\nBody text")
            self.assertEqual(
                body["questions"]["keep"]["instructions"],
                "AGENT RULE\n\nFILTER RULE",
            )

    def test_max_state_chars_truncates_sent_state(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(stub, max_state_chars=1000)
            agent.filter(text="y" * 5000, system_prompt="R")
            self.assertEqual(len(stub.requests[0]["body"]["state"]), 1000)

    def test_extra_params_protected_keys_cannot_override(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(
                stub,
                extra_params={
                    "model": "evil",
                    "state": "evil",
                    "questions": {},
                    "temperature": 0,
                },
            )
            agent.filter(text="REAL", system_prompt="R")
            body = stub.requests[0]["body"]
            self.assertEqual(body["model"], "perplexity-ai/pplx-decider-v1.3")
            self.assertEqual(body["state"], "REAL")
            self.assertIn("keep", body["questions"])
            self.assertEqual(body["temperature"], 0)

    def test_custom_headers_are_sent(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(
                stub, custom_headers=json.dumps({"X-Trace": "abc123"})
            )
            agent.filter(text="X", system_prompt="R")
            self.assertEqual(stub.requests[0]["headers"].get("X-Trace"), "abc123")

    def test_http_error_raises(self):
        with DecisionsStub() as stub:
            stub.responder = lambda path, body: (500, {"error": "boom"})
            agent = self.make_agent(stub)
            with self.assertRaises(Exception) as ctx:
                agent.filter(text="X", system_prompt="R")
            self.assertIn("500", str(ctx.exception))

    def test_bad_response_shape_raises_with_tokens_used(self):
        with DecisionsStub() as stub:
            stub.responder = lambda path, body: (
                200,
                {
                    "answers": {"keep": {"type": "noul", "noul": 1.5}},
                    "usage": {"input_tokens": 30, "output_tokens": 2},
                },
            )
            agent = self.make_agent(stub)
            with self.assertRaises(DecisionsResponseError) as ctx:
                agent.filter(text="X", system_prompt="R")
            self.assertEqual(ctx.exception.tokens_used, 32)

    def test_empty_api_key_raises_before_any_request(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(stub, api_key="")
            with self.assertRaises(Exception):
                agent.filter(text="X", system_prompt="R")
            self.assertEqual(stub.requests, [])

    def test_choice_type_end_to_end(self):
        with DecisionsStub() as stub:
            def respond(path, body):
                return 200, {
                    "answers": {
                        "keep": {
                            "type": "choice",
                            "choice": "keep",
                            "confidence": 0.8,
                            "probabilities": {"keep": 0.8, "drop": 0.2},
                        }
                    },
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                }

            stub.responder = respond
            agent = self.make_agent(
                stub,
                question_type="choice",
                criteria_json={"keep": "Keep it", "drop": "Drop it"},
                positive_choice="keep",
            )
            result = agent.filter(text="X", system_prompt="R")
            self.assertTrue(result["passed"])
            self.assertEqual(result["tokens"], 11)
            question = stub.requests[0]["body"]["questions"]["keep"]
            self.assertEqual(question["type"], "choice")
            self.assertEqual(question["criteria"], {"keep": "Keep it", "drop": "Drop it"})

    def test_score_type_end_to_end(self):
        with DecisionsStub() as stub:
            stub.responder = lambda path, body: (
                200,
                {
                    "answers": {"keep": {"type": "score", "score": 3.0, "confidence": 0.9}},
                    "usage": {"input_tokens": 7, "output_tokens": 1},
                },
            )
            agent = self.make_agent(
                stub,
                question_type="score",
                criteria_json=["bad", "ok", "great"],
                score_threshold=2.0,
            )
            result = agent.filter(text="X", system_prompt="R")
            self.assertTrue(result["passed"])
            self.assertEqual(result["tokens"], 8)

    def test_translate_summarize_digester_return_empty(self):
        agent = DecisionsAgent(name="Stub Methods", api_key="fake")
        self.assertEqual(agent.translate("hello", "Vietnamese"), {"text": "", "tokens": 0})
        self.assertEqual(agent.summarize("hello", "Vietnamese"), {"text": "", "tokens": 0})
        self.assertEqual(
            agent.digester("hello", "prompt", "Digest", "2026-12-10"),
            {"text": "", "tokens": 0},
        )


class DecisionsAgentValidateTests(TestCase):
    def make_agent(self, stub, **overrides):
        fields = {
            "name": "Decider Validate",
            "api_key": "fake-key",
            "base_url": stub.base_url,
            "criteria_true": "Relevant",
            "criteria_false": "Irrelevant",
        }
        fields.update(overrides)
        return DecisionsAgent.objects.create(**fields)

    def test_validate_success_sets_valid_true_and_sends_minimal_request(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(stub)
            self.assertTrue(agent.validate())
            agent.refresh_from_db()
            self.assertTrue(agent.valid)
            self.assertEqual(agent.log, "")
            self.assertEqual(len(stub.requests), 1)
            body = stub.requests[0]["body"]
            self.assertEqual(body["state"], "validate")
            self.assertEqual(stub.requests[0]["path"], "/v1/decisions")

    def test_validate_401_fails(self):
        with DecisionsStub() as stub:
            stub.responder = lambda path, body: (401, {"error": "unauthorized"})
            agent = self.make_agent(stub)
            self.assertFalse(agent.validate())
            agent.refresh_from_db()
            self.assertFalse(agent.valid)
            self.assertIn("401", agent.log)

    def test_validate_403_fails(self):
        with DecisionsStub() as stub:
            stub.responder = lambda path, body: (403, {"error": "forbidden"})
            agent = self.make_agent(stub)
            self.assertFalse(agent.validate())
            agent.refresh_from_db()
            self.assertFalse(agent.valid)
            self.assertIn("403", agent.log)

    def test_validate_wrong_answer_type_fails(self):
        with DecisionsStub() as stub:
            stub.responder = lambda path, body: (
                200,
                {
                    "answers": {"keep": {"type": "choice", "choice": "keep"}},
                    "usage": {"input_tokens": 5, "output_tokens": 1},
                },
            )
            agent = self.make_agent(stub)
            self.assertFalse(agent.validate())
            agent.refresh_from_db()
            self.assertFalse(agent.valid)

    def test_validate_without_api_key_fails_without_request(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = self.make_agent(stub, api_key="")
            self.assertFalse(agent.validate())
            self.assertFalse(agent.valid)
            self.assertEqual(stub.requests, [])

    def test_validate_unsaved_instance_does_not_crash(self):
        with DecisionsStub() as stub:
            stub.responder = noul_responder(0.9)
            agent = DecisionsAgent(
                name="Unsaved Validate",
                api_key="fake-key",
                base_url=stub.base_url,
                criteria_true="Relevant",
                criteria_false="Irrelevant",
            )
            self.assertTrue(agent.validate())
            self.assertTrue(agent.valid)
            self.assertIsNone(agent.pk)
