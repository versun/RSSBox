import re

from utils.text_handler import get_token_count

QUESTION_TYPES = ("noul", "choice", "score")
PROTECTED_PAYLOAD_KEYS = ("model", "state", "questions")


class DecisionsResponseError(Exception):
    def __init__(self, message, tokens_used=0):
        super().__init__(message)
        self.tokens_used = tokens_used


def render_template_single_pass(template, replacements):
    if not template:
        return template
    if not replacements:
        return template
    pattern = re.compile("|".join(re.escape(key) for key in replacements))
    return pattern.sub(lambda match: replacements[match.group(0)], template)


def build_instructions(instructions_template, agent_instruction, filter_prompt):
    return render_template_single_pass(
        instructions_template,
        {
            "{agent_instruction}": agent_instruction or "",
            "{filter_prompt}": filter_prompt or "",
        },
    )


def apply_state_template(state_template, text):
    return render_template_single_pass(
        state_template, {"{text}": text if text is not None else ""}
    )


def truncate_state(state, max_chars=0, max_tokens=0, token_counter=None):
    result = state
    if max_tokens and max_tokens > 0:
        counter = token_counter or get_token_count
        if counter(result) > max_tokens:
            low, high = 0, len(result)
            while low < high:
                middle = (low + high + 1) // 2
                if counter(result[:middle]) <= max_tokens:
                    low = middle
                else:
                    high = middle - 1
            result = result[:low]
    if max_chars and max_chars > 0 and len(result) > max_chars:
        result = result[:max_chars]
    return result


def build_question(
    question_type,
    instructions,
    criteria_true="",
    criteria_false="",
    criteria_json=None,
):
    if question_type == "noul":
        if not criteria_true or not str(criteria_true).strip():
            raise ValueError("noul criteria_true must not be empty")
        if not criteria_false or not str(criteria_false).strip():
            raise ValueError("noul criteria_false must not be empty")
        criteria = {"true": criteria_true, "false": criteria_false}
    elif question_type == "choice":
        if not isinstance(criteria_json, dict) or not criteria_json:
            raise ValueError("choice criteria_json must be a non-empty object")
        criteria = criteria_json
    elif question_type == "score":
        if not isinstance(criteria_json, list) or len(criteria_json) < 2:
            raise ValueError("score criteria_json must be a list of at least two levels")
        criteria = criteria_json
    else:
        raise ValueError(f"Unsupported question_type: {question_type!r}")
    return {"type": question_type, "instructions": instructions, "criteria": criteria}


def build_decisions_payload(model, state, questions, extra_params=None):
    payload = {}
    if extra_params is not None:
        if not isinstance(extra_params, dict):
            raise ValueError("extra_params must be a JSON object")
        payload.update(extra_params)
    payload["model"] = model
    payload["state"] = state
    payload["questions"] = questions
    return payload


def build_url(base_url, endpoint_path):
    return f"{(base_url or '').rstrip('/')}{endpoint_path or ''}"


def _extract_tokens(payload):
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if usage is None:
        return 0
    if not isinstance(usage, dict):
        raise DecisionsResponseError("usage must be an object", tokens_used=0)
    total = 0
    for key in ("input_tokens", "output_tokens"):
        value = usage.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DecisionsResponseError(f"usage.{key} must be a number", tokens_used=0)
        if value < 0:
            raise DecisionsResponseError(f"usage.{key} must not be negative", tokens_used=0)
        total += int(value)
    return total


def _require_number(value, field, tokens_used):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionsResponseError(f"{field} must be a number", tokens_used=tokens_used)
    return float(value)


def parse_decisions_response(
    payload,
    question_id,
    question_type,
    threshold=0.5,
    positive_choice="",
    score_threshold=0.0,
):
    tokens = _extract_tokens(payload)
    answers = payload.get("answers") if isinstance(payload, dict) else None
    if not isinstance(answers, dict):
        raise DecisionsResponseError("response has no answers object", tokens_used=tokens)
    if question_id not in answers:
        raise DecisionsResponseError(
            f"answers has no entry for question_id {question_id!r}", tokens_used=tokens
        )
    answer = answers[question_id]
    if not isinstance(answer, dict):
        raise DecisionsResponseError("answer must be an object", tokens_used=tokens)
    if answer.get("type") != question_type:
        raise DecisionsResponseError(
            f"answer type {answer.get('type')!r} does not match {question_type!r}",
            tokens_used=tokens,
        )
    if question_type == "noul":
        if "noul" not in answer:
            raise DecisionsResponseError("noul answer has no noul value", tokens_used=tokens)
        probability = _require_number(answer["noul"], "noul", tokens)
        if not 0.0 <= probability <= 1.0:
            raise DecisionsResponseError("noul must be between 0 and 1", tokens_used=tokens)
        passed = probability >= threshold
    elif question_type == "choice":
        probabilities = answer.get("probabilities")
        if not isinstance(probabilities, dict):
            raise DecisionsResponseError(
                "choice answer has no probabilities object", tokens_used=tokens
            )
        if positive_choice not in probabilities:
            raise DecisionsResponseError(
                f"probabilities has no entry for positive_choice {positive_choice!r}",
                tokens_used=tokens,
            )
        probability = _require_number(
            probabilities[positive_choice], "probability", tokens
        )
        if not 0.0 <= probability <= 1.0:
            raise DecisionsResponseError(
                "probability must be between 0 and 1", tokens_used=tokens
            )
        passed = probability >= threshold
    elif question_type == "score":
        if "score" not in answer:
            raise DecisionsResponseError("score answer has no score value", tokens_used=tokens)
        probability = _require_number(answer["score"], "score", tokens)
        passed = probability >= score_threshold
    else:
        raise DecisionsResponseError(
            f"Unsupported question_type: {question_type!r}", tokens_used=tokens
        )
    return {"passed": passed, "tokens": tokens, "probability": probability}
