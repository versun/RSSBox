from django.test import SimpleTestCase

from utils.decisions_client import (
    DecisionsResponseError,
    apply_state_template,
    build_decisions_payload,
    build_instructions,
    build_question,
    build_url,
    parse_decisions_response,
    render_template_single_pass,
    truncate_state,
)


def word_counter(text):
    return len(text.split())


class TemplateRenderTests(SimpleTestCase):
    def test_substituted_text_is_not_rescanned_out_of_order(self):
        result = render_template_single_pass(
            "{filter_prompt}||{text}",
            {
                "{filter_prompt}": "RULE",
                "{text}": "body contains {filter_prompt} literally",
            },
        )
        self.assertEqual(result, "RULE||body contains {filter_prompt} literally")

    def test_substituted_prompt_is_not_rescanned_for_text(self):
        result = render_template_single_pass(
            "{text}||{filter_prompt}",
            {
                "{text}": "BODY",
                "{filter_prompt}": "rule mentions {text} literally",
            },
        )
        self.assertEqual(result, "BODY||rule mentions {text} literally")

    def test_unknown_placeholder_is_preserved(self):
        result = render_template_single_pass("{known} {unknown}", {"{known}": "K"})
        self.assertEqual(result, "K {unknown}")

    def test_backslash_in_value_is_literal(self):
        value = r"C:\temp\{text}"
        result = render_template_single_pass("{text}", {"{text}": value})
        self.assertEqual(result, value)

    def test_build_instructions_uses_both_parts(self):
        result = build_instructions(
            "{agent_instruction}\n\n{filter_prompt}", "AGENT", "FILTER"
        )
        self.assertEqual(result, "AGENT\n\nFILTER")

    def test_build_instructions_keeps_placeholder_like_article_text(self):
        result = build_instructions(
            "{agent_instruction}\n\n{filter_prompt}",
            "AGENT",
            "prompt says {agent_instruction} inside",
        )
        self.assertEqual(result, "AGENT\n\nprompt says {agent_instruction} inside")

    def test_apply_state_template_wraps_text_once(self):
        result = apply_state_template("ARTICLE:\n{text}", "the {text} body")
        self.assertEqual(result, "ARTICLE:\nthe {text} body")


class TruncateStateTests(SimpleTestCase):
    def test_char_limit_cuts_exactly(self):
        state = "x" * 5000
        result = truncate_state(state, max_chars=1000)
        self.assertEqual(len(result), 1000)

    def test_char_limit_above_length_keeps_state(self):
        state = "x" * 5000
        result = truncate_state(state, max_chars=24000)
        self.assertEqual(result, state)

    def test_zero_limits_disable_truncation(self):
        state = "word " * 100
        result = truncate_state(state, max_chars=0, max_tokens=0, token_counter=word_counter)
        self.assertEqual(result, state)

    def test_token_limit_keeps_state_within_budget(self):
        state = "one two three four five six seven"
        result = truncate_state(state, max_tokens=5, token_counter=word_counter)
        self.assertLessEqual(word_counter(result), 5)
        self.assertTrue(result.startswith("one two three four five"))

    def test_token_limit_runs_before_char_limit(self):
        state = "one two three four five six seven eight nine ten"
        result = truncate_state(
            state, max_chars=5, max_tokens=3, token_counter=word_counter
        )
        self.assertEqual(len(result), 5)
        self.assertTrue(result.startswith("one t"))


class BuildQuestionTests(SimpleTestCase):
    def test_noul_question_shape(self):
        question = build_question(
            "noul",
            instructions="INST",
            criteria_true="TRUE PART",
            criteria_false="FALSE PART",
        )
        self.assertEqual(
            question,
            {
                "type": "noul",
                "instructions": "INST",
                "criteria": {"true": "TRUE PART", "false": "FALSE PART"},
            },
        )

    def test_noul_requires_both_criteria(self):
        with self.assertRaises(ValueError):
            build_question(
                "noul", instructions="I", criteria_true="T", criteria_false=""
            )
        with self.assertRaises(ValueError):
            build_question(
                "noul", instructions="I", criteria_true="", criteria_false="F"
            )

    def test_choice_question_shape(self):
        criteria = {"keep": "Keep it", "drop": "Drop it"}
        question = build_question(
            "choice", instructions="INST", criteria_json=criteria
        )
        self.assertEqual(
            question,
            {"type": "choice", "instructions": "INST", "criteria": criteria},
        )

    def test_choice_requires_object_criteria(self):
        with self.assertRaises(ValueError):
            build_question("choice", instructions="I", criteria_json=["a", "b"])
        with self.assertRaises(ValueError):
            build_question("choice", instructions="I", criteria_json={})

    def test_score_question_shape(self):
        criteria = ["bad", "ok", "great"]
        question = build_question(
            "score", instructions="INST", criteria_json=criteria
        )
        self.assertEqual(
            question,
            {"type": "score", "instructions": "INST", "criteria": criteria},
        )

    def test_score_requires_ordered_list_of_two_or_more(self):
        with self.assertRaises(ValueError):
            build_question("score", instructions="I", criteria_json=["only"])
        with self.assertRaises(ValueError):
            build_question("score", instructions="I", criteria_json={"a": "b"})

    def test_unknown_question_type_raises(self):
        with self.assertRaises(ValueError):
            build_question("bogus", instructions="I")


class PayloadTests(SimpleTestCase):
    def test_protected_keys_override_extra_params(self):
        payload = build_decisions_payload(
            model="m1",
            state="S",
            questions={"keep": {"type": "noul"}},
            extra_params={"model": "evil", "state": "evil", "questions": {}, "temperature": 0},
        )
        self.assertEqual(payload["model"], "m1")
        self.assertEqual(payload["state"], "S")
        self.assertEqual(payload["questions"], {"keep": {"type": "noul"}})
        self.assertEqual(payload["temperature"], 0)

    def test_payload_without_extra_params(self):
        payload = build_decisions_payload(model="m", state="S", questions={})
        self.assertEqual(payload, {"model": "m", "state": "S", "questions": {}})

    def test_non_dict_extra_params_raises(self):
        with self.assertRaises(ValueError):
            build_decisions_payload(
                model="m", state="S", questions={}, extra_params=["x"]
            )

    def test_build_url_strips_trailing_slash_of_base(self):
        self.assertEqual(
            build_url("https://integrate.api.nvidia.com/v1/", "/decisions"),
            "https://integrate.api.nvidia.com/v1/decisions",
        )
        self.assertEqual(
            build_url("https://integrate.api.nvidia.com/v1", "/decisions"),
            "https://integrate.api.nvidia.com/v1/decisions",
        )


class ParseResponseTests(SimpleTestCase):
    def parse_noul(self, answer, usage=None, threshold=0.5):
        payload = {"answers": {"keep": answer}}
        if usage is not None:
            payload["usage"] = usage
        return parse_decisions_response(
            payload, question_id="keep", question_type="noul", threshold=threshold
        )

    def parse_choice(self, answer, usage=None, positive="keep", threshold=0.5):
        payload = {"answers": {"keep": answer}}
        if usage is not None:
            payload["usage"] = usage
        return parse_decisions_response(
            payload,
            question_id="keep",
            question_type="choice",
            positive_choice=positive,
            threshold=threshold,
        )

    def parse_score(self, answer, usage=None, score_threshold=2.0):
        payload = {"answers": {"keep": answer}}
        if usage is not None:
            payload["usage"] = usage
        return parse_decisions_response(
            payload,
            question_id="keep",
            question_type="score",
            score_threshold=score_threshold,
        )

    def test_noul_pass_and_block(self):
        high = self.parse_noul(
            {"type": "noul", "noul": 0.91}, {"input_tokens": 120, "output_tokens": 1}
        )
        self.assertTrue(high["passed"])
        self.assertEqual(high["tokens"], 121)
        self.assertAlmostEqual(high["probability"], 0.91)
        low = self.parse_noul(
            {"type": "noul", "noul": 0.12}, {"input_tokens": 90, "output_tokens": 1}
        )
        self.assertFalse(low["passed"])
        self.assertEqual(low["tokens"], 91)

    def test_noul_threshold_boundary_passes(self):
        at = self.parse_noul({"type": "noul", "noul": 0.5}, threshold=0.5)
        self.assertTrue(at["passed"])
        below = self.parse_noul({"type": "noul", "noul": 0.49}, threshold=0.5)
        self.assertFalse(below["passed"])

    def test_noul_open_config_threshold_changes_outcome(self):
        answer = {"type": "noul", "noul": 0.5}
        self.assertTrue(self.parse_noul(answer, threshold=0.2)["passed"])
        self.assertFalse(self.parse_noul(answer, threshold=0.9)["passed"])

    def test_missing_usage_gives_zero_tokens(self):
        result = self.parse_noul({"type": "noul", "noul": 0.9})
        self.assertEqual(result["tokens"], 0)
        self.assertTrue(result["passed"])

    def test_missing_answer_key_raises_with_tokens_used(self):
        with self.assertRaises(DecisionsResponseError) as ctx:
            parse_decisions_response(
                {
                    "answers": {"other": {"type": "noul", "noul": 0.9}},
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
                question_id="keep",
                question_type="noul",
            )
        self.assertEqual(ctx.exception.tokens_used, 12)

    def test_missing_answers_object_raises(self):
        with self.assertRaises(DecisionsResponseError):
            parse_decisions_response({}, question_id="keep", question_type="noul")

    def test_wrong_answer_type_raises(self):
        with self.assertRaises(DecisionsResponseError):
            self.parse_noul({"type": "choice", "choice": "keep"})

    def test_noul_out_of_range_raises(self):
        for bad in (-0.1, 1.5):
            with self.assertRaises(DecisionsResponseError):
                self.parse_noul({"type": "noul", "noul": bad})

    def test_noul_bool_value_raises(self):
        with self.assertRaises(DecisionsResponseError):
            self.parse_noul({"type": "noul", "noul": True})

    def test_noul_missing_value_raises(self):
        with self.assertRaises(DecisionsResponseError):
            self.parse_noul({"type": "noul"})

    def test_choice_pass_uses_positive_choice_probability(self):
        answer = {
            "type": "choice",
            "choice": "keep",
            "confidence": 0.8,
            "probabilities": {"keep": 0.8, "drop": 0.2},
        }
        result = self.parse_choice(
            answer, {"input_tokens": 50, "output_tokens": 3}
        )
        self.assertTrue(result["passed"])
        self.assertEqual(result["tokens"], 53)
        self.assertAlmostEqual(result["probability"], 0.8)

    def test_choice_block_when_positive_probability_below_threshold(self):
        answer = {
            "type": "choice",
            "choice": "drop",
            "confidence": 0.7,
            "probabilities": {"keep": 0.3, "drop": 0.7},
        }
        result = self.parse_choice(answer)
        self.assertFalse(result["passed"])

    def test_choice_missing_positive_probability_raises(self):
        answer = {
            "type": "choice",
            "choice": "drop",
            "probabilities": {"drop": 1.0},
        }
        with self.assertRaises(DecisionsResponseError):
            self.parse_choice(answer)

    def test_choice_probability_out_of_range_raises(self):
        answer = {
            "type": "choice",
            "choice": "keep",
            "probabilities": {"keep": 1.2, "drop": 0.0},
        }
        with self.assertRaises(DecisionsResponseError):
            self.parse_choice(answer)

    def test_choice_missing_probabilities_raises(self):
        with self.assertRaises(DecisionsResponseError):
            self.parse_choice({"type": "choice", "choice": "keep"})

    def test_choice_threshold_boundary_passes(self):
        answer = {
            "type": "choice",
            "choice": "keep",
            "confidence": 0.5,
            "probabilities": {"keep": 0.5, "drop": 0.5},
        }
        result = self.parse_choice(answer, threshold=0.5)
        self.assertTrue(result["passed"])
        self.assertAlmostEqual(result["probability"], 0.5)

    def test_score_pass_and_block(self):
        high = self.parse_score(
            {"type": "score", "score": 2.7, "confidence": 0.9},
            {"input_tokens": 40, "output_tokens": 2},
        )
        self.assertTrue(high["passed"])
        self.assertEqual(high["tokens"], 42)
        self.assertAlmostEqual(high["probability"], 2.7)
        low = self.parse_score({"type": "score", "score": 1.1})
        self.assertFalse(low["passed"])

    def test_score_threshold_boundary_passes(self):
        at = self.parse_score({"type": "score", "score": 2.0}, score_threshold=2.0)
        self.assertTrue(at["passed"])

    def test_score_missing_value_raises(self):
        with self.assertRaises(DecisionsResponseError) as ctx:
            self.parse_score(
                {"type": "score", "confidence": 0.9},
                {"input_tokens": 9, "output_tokens": 1},
            )
        self.assertEqual(ctx.exception.tokens_used, 10)

    def test_score_non_numeric_raises(self):
        with self.assertRaises(DecisionsResponseError):
            self.parse_score({"type": "score", "score": "high"})
        with self.assertRaises(DecisionsResponseError):
            self.parse_score({"type": "score", "score": True})

    def test_invalid_usage_raises_with_zero_tokens_used(self):
        with self.assertRaises(DecisionsResponseError) as ctx:
            self.parse_noul(
                {"type": "noul", "noul": 0.9},
                {"input_tokens": "lots", "output_tokens": 1},
            )
        self.assertEqual(ctx.exception.tokens_used, 0)

    def test_negative_usage_raises_with_zero_tokens_used(self):
        with self.assertRaises(DecisionsResponseError) as ctx:
            self.parse_noul(
                {"type": "noul", "noul": 0.9},
                {"input_tokens": -1, "output_tokens": 1},
            )
        self.assertEqual(ctx.exception.tokens_used, 0)

    def test_bool_usage_raises_with_zero_tokens_used(self):
        with self.assertRaises(DecisionsResponseError) as ctx:
            self.parse_noul(
                {"type": "noul", "noul": 0.9},
                {"input_tokens": True, "output_tokens": 1},
            )
        self.assertEqual(ctx.exception.tokens_used, 0)
