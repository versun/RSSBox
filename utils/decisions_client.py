"""HTTP client and protocol helpers for System One / Decisions APIs.

Supports the standard ``/v1/systemone`` and ``/v1/decisions`` JSON protocol
(e.g. TypeSafe Jev, Perplexity Decisions / NVIDIA pplx-decider, Ollama / LiteLLM
compatible endpoints) with ``noul``, ``choice``, and ``score`` question types.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from utils.http_headers import merge_headers

logger = logging.getLogger(__name__)

QUESTION_TYPE_NOUL = "noul"
QUESTION_TYPE_CHOICE = "choice"
QUESTION_TYPE_SCORE = "score"
VALID_QUESTION_TYPES = (
    QUESTION_TYPE_NOUL,
    QUESTION_TYPE_CHOICE,
    QUESTION_TYPE_SCORE,
)

DEFAULT_QUESTION_ID = "filter_decision"
DEFAULT_MAX_STATE_CHARS = 24000
DEFAULT_NOUL_CRITERIA_TRUE = (
    "The article satisfies the filter rule and should be kept (passed)."
)
DEFAULT_NOUL_CRITERIA_FALSE = (
    "The article violates the filter rule and should be hidden (blocked)."
)
DEFAULT_CHOICE_INSTRUCTIONS = (
    "Classify this RSS article into the single most appropriate option "
    "according to the provided criteria."
)
DEFAULT_SCORE_INSTRUCTIONS = (
    "Rate this RSS article according to the provided scoring rubric."
)
MAX_CRITERIA_ITEMS = 255

# Keys controlled by the client that extra_params must never overwrite.
RESERVED_PAYLOAD_KEYS = frozenset({"model", "state", "questions"})

STATE_PLACEHOLDERS = frozenset(
    {
        "text",
        "link",
        "original_title",
        "original_content",
        "translated_title",
        "translated_content",
    }
)
INSTRUCTION_PLACEHOLDERS = frozenset({"instruction"})

_STATE_PLACEHOLDER_RE = re.compile(
    r"\{(" + "|".join(sorted(STATE_PLACEHOLDERS)) + r")\}"
)
_INSTRUCTION_PLACEHOLDER_RE = re.compile(
    r"\{(" + "|".join(sorted(INSTRUCTION_PLACEHOLDERS)) + r")\}"
)
_QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

DEFAULT_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "HTTP-Referer": "https://www.rssbox.app",
    "X-Title": "RSSBox",
}


class DecisionsClientError(RuntimeError):
    """Raised when a Decisions API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        tokens_used: int = 0,
    ):
        super().__init__(message)
        self.status_code = status_code
        if tokens_used:
            self.tokens_used = tokens_used


class DecisionsResponseError(DecisionsClientError):
    """Raised when a Decisions API response violates the expected contract."""


def is_real_number(value: Any) -> bool:
    """Return True for finite int/float values, excluding booleans."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def validate_finite_float(
    value: Any,
    *,
    field_name: str,
    min_value: float | None = None,
    max_value: float | None = None,
    min_exclusive: bool = False,
) -> float:
    """Validate that ``value`` is a finite float within optional bounds."""
    if not is_real_number(value):
        raise ValueError(f"{field_name} must be a finite number.")
    num = float(value)
    if min_value is not None:
        if min_exclusive and num <= min_value:
            raise ValueError(f"{field_name} must be greater than {min_value}.")
        if not min_exclusive and num < min_value:
            raise ValueError(f"{field_name} must be at least {min_value}.")
    if max_value is not None and num > max_value:
        raise ValueError(f"{field_name} must be at most {max_value}.")
    return num


def validate_question_id(question_id: str | None) -> str:
    """Return a validated wire-level question key (defaults when blank)."""
    normalized = (question_id or "").strip()
    if not normalized:
        return DEFAULT_QUESTION_ID
    if not _QUESTION_ID_RE.fullmatch(normalized):
        raise ValueError(
            "Question ID may only contain letters, digits, underscores, "
            "hyphens, and dots (max 64 characters)."
        )
    return normalized


def build_endpoint_url(base_url: str, endpoint_path: str = "/v1/systemone") -> str:
    """Validate and join ``base_url`` and ``endpoint_path`` safely.

    Restricts ``base_url`` to ``http``/``https`` schemes and rejects absolute
    or protocol-relative ``endpoint_path`` values that could redirect requests
    to a different host.
    """
    raw_base = (base_url or "").strip()
    parsed = urlparse(raw_base)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("API URL must be a valid http:// or https:// URL.")

    raw_path = (endpoint_path or "").strip()
    if not raw_path:
        if parsed.fragment:
            raise ValueError("API URL must not contain a URL fragment.")
        return raw_base if parsed.query else raw_base.rstrip("/")

    if parsed.query or parsed.fragment:
        raise ValueError(
            "API URL must not contain a query string or fragment when an endpoint path is set."
        )

    if raw_path.startswith("//") or "://" in raw_path:
        raise ValueError(
            "Endpoint path must be a relative path (e.g. /v1/systemone), "
            "not a full URL."
        )
    if any(ch.isspace() for ch in raw_path):
        raise ValueError("Endpoint path must not contain whitespace.")

    parsed_path = urlparse(raw_path)
    if parsed_path.scheme or parsed_path.netloc:
        raise ValueError(
            "Endpoint path must be a relative path (e.g. /v1/systemone), "
            "not a full URL."
        )
    if parsed_path.fragment:
        raise ValueError("Endpoint path must not contain a URL fragment.")
    if (
        "\\" in raw_path
        or ".." in parsed_path.path.split("/")
        or ".." in unquote(parsed_path.path).split("/")
    ):
        raise ValueError("Endpoint path must not contain '..' segments or backslashes.")

    return f"{raw_base.rstrip('/')}/{raw_path.lstrip('/')}"


def truncate_state(state: Any, max_chars: int = 0) -> Any:
    """Truncate string ``state`` to ``max_chars`` characters (0 disables truncation)."""
    if (
        isinstance(state, str)
        and isinstance(max_chars, int)
        and not isinstance(max_chars, bool)
        and max_chars > 0
        and len(state) > max_chars
    ):
        return state[:max_chars]
    return state


def validate_state_template(template: str | None) -> None:
    """Ensure a non-empty state template references at least one content placeholder."""
    if not template or not template.strip():
        return
    if not _STATE_PLACEHOLDER_RE.search(template):
        placeholders = ", ".join(f"{{{name}}}" for name in sorted(STATE_PLACEHOLDERS))
        raise ValueError(
            f"State template must include at least one placeholder ({placeholders})."
        )


def render_state_template(
    template: str | None,
    *,
    text: str,
    fields: Mapping[str, str] | None = None,
) -> str:
    """Render ``state_template`` using safe single-pass placeholder substitution.

    Unlike ``str.format``, literal braces (e.g. JSON snippets in the template)
    are preserved untouched and placeholder-like tokens inside ``text`` or entry
    fields are never recursively expanded.
    """
    if not template or not template.strip():
        return text

    context: dict[str, str] = {name: "" for name in STATE_PLACEHOLDERS}
    context["text"] = text
    if fields:
        for key, value in fields.items():
            if key in STATE_PLACEHOLDERS and value is not None:
                context[key] = str(value)

    return _STATE_PLACEHOLDER_RE.sub(lambda m: context[m.group(1)], template)


def validate_instructions_template(template: str | None) -> None:
    """Ensure a non-empty instructions template includes ``{instruction}``."""
    if not template or not template.strip():
        return
    if not _INSTRUCTION_PLACEHOLDER_RE.search(template):
        raise ValueError(
            "Instructions template must include the {instruction} placeholder."
        )


def render_instructions_template(template: str | None, instruction: str) -> str:
    """Render ``instructions_template`` using safe single-pass substitution."""
    if not template or not template.strip():
        return instruction
    return _INSTRUCTION_PLACEHOLDER_RE.sub(lambda _m: instruction, template)


def validate_choice_criteria(criteria: Any) -> dict[str, str]:
    """Validate and normalize ``choice`` criteria into ``{option_key: description}``.

    Accepts either:
    - a JSON object mapping 2..255 non-empty option keys to string descriptions
    - a JSON list of 2..255 unique non-empty option strings (mapped to themselves)
    """
    if isinstance(criteria, Mapping):
        if len(criteria) < 2 or len(criteria) > MAX_CRITERIA_ITEMS:
            raise ValueError(
                f"Choice criteria must contain between 2 and {MAX_CRITERIA_ITEMS} options."
            )
        normalized: dict[str, str] = {}
        for key, desc in criteria.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("Choice criteria keys must be non-empty strings.")
            clean_key = key.strip()
            if clean_key in normalized:
                raise ValueError(f"Duplicate choice criteria key: '{clean_key}'.")
            if desc is None:
                normalized[clean_key] = clean_key
            elif isinstance(desc, str):
                normalized[clean_key] = desc.strip() or clean_key
            else:
                raise ValueError(
                    f"Choice criteria description for '{clean_key}' must be a string."
                )
        return normalized

    if isinstance(criteria, list):
        if len(criteria) < 2 or len(criteria) > MAX_CRITERIA_ITEMS:
            raise ValueError(
                f"Choice criteria must contain between 2 and {MAX_CRITERIA_ITEMS} options."
            )
        normalized = {}
        for item in criteria:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("Choice criteria items must be non-empty strings.")
            clean_item = item.strip()
            if clean_item in normalized:
                raise ValueError(f"Duplicate choice option: '{clean_item}'.")
            normalized[clean_item] = clean_item
        return normalized

    raise ValueError(
        'Choice criteria must be a JSON object (e.g. {"keep": "...", "drop": "..."}) '
        "or a JSON array of non-empty option strings."
    )


def validate_score_criteria(criteria: Any) -> list[str]:
    """Validate ``score`` rubric criteria as an ordered list of 2..255 non-empty strings."""
    if not isinstance(criteria, list):
        raise ValueError(
            'Score criteria must be an ordered JSON array of strings (e.g. ["Low", "Medium", "High"]).'
        )
    if len(criteria) < 2 or len(criteria) > MAX_CRITERIA_ITEMS:
        raise ValueError(
            f"Score criteria must contain between 2 and {MAX_CRITERIA_ITEMS} rubric levels."
        )
    normalized: list[str] = []
    for item in criteria:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("Every score rubric level must be a non-empty string.")
        normalized.append(item.strip())
    return normalized


def validate_extra_params(extra_params: Any) -> dict[str, Any]:
    """Validate optional top-level extra JSON parameters for a DecisionsAgent."""
    if extra_params is None or extra_params == "":
        return {}
    if not isinstance(extra_params, Mapping):
        raise ValueError("Extra Params must be a JSON object.")
    cleaned: dict[str, Any] = {}
    for key, value in extra_params.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Extra Params keys must be non-empty strings.")
        lower = key.lower()
        if lower in RESERVED_PAYLOAD_KEYS:
            raise ValueError(
                f"Do not set '{key}' in Extra Params; it is managed automatically."
            )
        if lower == "extra_headers":
            raise ValueError(
                "Do not set 'extra_headers' in Extra Params; "
                "use Custom HTTP Headers instead."
            )
        cleaned[key] = value
    return cleaned


def build_decision_payload(
    *,
    model: str,
    state: Any,
    question_type: str,
    instructions: str,
    question_id: str = DEFAULT_QUESTION_ID,
    criteria_true: str = "",
    criteria_false: str = "",
    criteria_json: Any = None,
    extra_params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a System One / Decisions API JSON request payload."""
    qid = validate_question_id(question_id)
    if question_type not in VALID_QUESTION_TYPES:
        raise ValueError(f"Unsupported question type: {question_type!r}")

    question_spec: dict[str, Any] = {
        "type": question_type,
        "instructions": instructions,
    }

    if question_type == QUESTION_TYPE_NOUL:
        noul_criteria: dict[str, str] = {}
        if criteria_true and criteria_true.strip():
            noul_criteria["true"] = criteria_true.strip()
        if criteria_false and criteria_false.strip():
            noul_criteria["false"] = criteria_false.strip()
        if noul_criteria:
            question_spec["criteria"] = noul_criteria
    elif question_type == QUESTION_TYPE_CHOICE:
        question_spec["criteria"] = validate_choice_criteria(criteria_json)
    elif question_type == QUESTION_TYPE_SCORE:
        question_spec["criteria"] = validate_score_criteria(criteria_json)

    payload: dict[str, Any] = {}
    if extra_params:
        payload.update(validate_extra_params(extra_params))

    if model and model.strip():
        payload["model"] = model.strip()
    payload["state"] = state
    payload["questions"] = {qid: question_spec}
    return payload


def _non_negative_int(value: Any) -> int | None:
    """Accept non-negative ints and integer-valued finite floats, excluding bools."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if (
        isinstance(value, float)
        and math.isfinite(value)
        and value >= 0
        and value.is_integer()
    ):
        return int(value)
    return None


def parse_usage_tokens(data: Mapping[str, Any]) -> int:
    """Extract total token usage across System One and OpenAI/Perplexity usage schemas."""
    usage = data.get("usage")
    if not isinstance(usage, Mapping):
        return 0

    total = _non_negative_int(usage.get("total_tokens"))
    if total is not None:
        return total

    input_tok = _non_negative_int(usage.get("input_tokens"))
    if input_tok is None:
        input_tok = _non_negative_int(usage.get("prompt_tokens"))
    output_tok = _non_negative_int(usage.get("output_tokens"))
    if output_tok is None:
        output_tok = _non_negative_int(usage.get("completion_tokens"))

    return (input_tok or 0) + (output_tok or 0)


def _extract_answer(data: Mapping[str, Any], question_id: str) -> Mapping[str, Any]:
    """Locate the question answer object in a Decisions API JSON body."""
    for container_key in ("answers", "decisions", "results"):
        container = data.get(container_key)
        if isinstance(container, Mapping) and question_id in container:
            answer = container[question_id]
            if isinstance(answer, Mapping):
                return answer
            raise DecisionsResponseError(
                f"Answer for question '{question_id}' is not a JSON object."
            )
    raise DecisionsResponseError(
        f"Decisions API response missing answer for question '{question_id}'."
    )


def parse_decision_response(
    data: Any,
    *,
    question_id: str = DEFAULT_QUESTION_ID,
    question_type: str = QUESTION_TYPE_NOUL,
    threshold: float | None = 0.5,
    positive_choice: str | None = None,
    score_threshold: float | None = None,
) -> dict[str, Any]:
    """Parse and validate a Decisions API response into ``passed``, ``score``, ``choice``, ``tokens``."""
    if not isinstance(data, Mapping):
        raise DecisionsResponseError("Decisions API response must be a JSON object.")

    tokens = parse_usage_tokens(data)

    try:
        answer = _extract_answer(data, question_id)
    except DecisionsResponseError as exc:
        if tokens:
            exc.tokens_used = tokens
        raise

    answer_type = answer.get("type")
    if answer_type is not None and answer_type != question_type:
        raise DecisionsResponseError(
            f"Answer type {answer_type!r} does not match expected {question_type!r}.",
            tokens_used=tokens,
        )

    if question_type == QUESTION_TYPE_NOUL:
        raw_prob = answer.get("noul")
        if raw_prob is None:
            raw_prob = answer.get("probability")
        if raw_prob is None and isinstance(answer.get("probabilities"), Mapping):
            raw_prob = answer["probabilities"].get("true")

        if not is_real_number(raw_prob) or not (0.0 <= float(raw_prob) <= 1.0):
            raise DecisionsResponseError(
                f"Invalid noul probability in response: {raw_prob!r}",
                tokens_used=tokens,
            )
        prob = float(raw_prob)
        try:
            eff_threshold = validate_finite_float(
                0.5 if threshold is None else threshold,
                field_name="threshold",
                min_value=0.0,
                max_value=1.0,
            )
        except ValueError as exc:
            raise DecisionsResponseError(str(exc), tokens_used=tokens) from exc

        return {
            "passed": prob >= eff_threshold,
            "score": prob,
            "choice": None,
            "probabilities": None,
            "tokens": tokens,
            "raw_answer": dict(answer),
        }

    if question_type == QUESTION_TYPE_CHOICE:
        target = (positive_choice or "").strip()
        if not target:
            raise DecisionsResponseError(
                "Positive choice must be configured for choice questions.",
                tokens_used=tokens,
            )

        probabilities: dict[str, float] | None = None
        for prob_map_key in ("probabilities", "choices"):
            raw_map = answer.get(prob_map_key)
            if isinstance(raw_map, Mapping):
                parsed_map: dict[str, float] = {}
                for opt_key, opt_val in raw_map.items():
                    if not isinstance(opt_key, str) or not opt_key.strip():
                        continue
                    if is_real_number(opt_val) and 0.0 <= float(opt_val) <= 1.0:
                        parsed_map[opt_key.strip()] = float(opt_val)
                    elif opt_key.strip() == target:
                        raise DecisionsResponseError(
                            f"Invalid probability for positive choice '{target}': {opt_val!r}",
                            tokens_used=tokens,
                        )
                probabilities = parsed_map
                break

        raw_selected = answer.get("choice")
        if isinstance(raw_selected, str) and raw_selected.strip():
            selected = raw_selected.strip()
        elif probabilities:
            selected = max(probabilities, key=lambda k: probabilities[k])
        else:
            raise DecisionsResponseError(
                f"Invalid choice value in response: {raw_selected!r}",
                tokens_used=tokens,
            )

        prob_score = probabilities.get(target) if probabilities else None

        if threshold is not None:
            try:
                eff_threshold = validate_finite_float(
                    threshold,
                    field_name="threshold",
                    min_value=0.0,
                    max_value=1.0,
                )
            except ValueError as exc:
                raise DecisionsResponseError(str(exc), tokens_used=tokens) from exc

            if prob_score is None:
                raise DecisionsResponseError(
                    f"Choice answer has no valid probability for positive choice '{target}'.",
                    tokens_used=tokens,
                )
            passed = prob_score >= eff_threshold
        else:
            passed = selected == target

        return {
            "passed": passed,
            "score": prob_score,
            "choice": selected,
            "probabilities": probabilities,
            "tokens": tokens,
            "raw_answer": dict(answer),
        }

    if question_type == QUESTION_TYPE_SCORE:
        raw_score = answer.get("score")
        if not is_real_number(raw_score):
            raise DecisionsResponseError(
                f"Invalid score value in response: {raw_score!r}",
                tokens_used=tokens,
            )
        numeric_score = float(raw_score)
        try:
            eff_score_threshold = validate_finite_float(
                score_threshold,
                field_name="score_threshold",
                min_value=0.0,
                min_exclusive=True,
            )
        except ValueError as exc:
            raise DecisionsResponseError(str(exc), tokens_used=tokens) from exc

        return {
            "passed": numeric_score >= eff_score_threshold,
            "score": numeric_score,
            "choice": None,
            "probabilities": None,
            "tokens": tokens,
            "raw_answer": dict(answer),
        }

    raise DecisionsResponseError(
        f"Unsupported question type: {question_type!r}",
        tokens_used=tokens,
    )


def _extract_error_detail(response: httpx.Response) -> str:
    """Extract a concise, safe error description from a non-2xx HTTP response."""
    try:
        body = response.json()
    except Exception:
        body = None

    if isinstance(body, Mapping):
        for key in ("error", "detail", "message"):
            val = body.get(key)
            if isinstance(val, Mapping) and val.get("message"):
                return str(val["message"])[:500]
            if val:
                return str(val)[:500]

    text = (response.text or "").strip()
    if text:
        return text[:500]
    return response.reason_phrase or "HTTP error"


def post_decision(
    *,
    url: str,
    payload: Mapping[str, Any],
    api_key: str = "",
    custom_headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """POST a decision request using ``httpx`` without following cross-host redirects."""
    headers = merge_headers(DEFAULT_HEADERS, custom_headers or {})
    if api_key:
        headers = merge_headers(headers, {"Authorization": f"Bearer {api_key}"})

    if http_client is not None:
        response = http_client.post(
            url,
            json=dict(payload),
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        )
    else:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            response = client.post(url, json=dict(payload), headers=headers)

    if response.status_code < 200 or response.status_code >= 300:
        detail = _extract_error_detail(response)
        raise DecisionsClientError(
            f"Decisions API returned HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
        )

    try:
        data = response.json()
    except Exception as exc:
        raise DecisionsResponseError(
            f"Decisions API returned non-JSON response: {exc}",
            status_code=response.status_code,
        ) from exc

    if not isinstance(data, dict):
        raise DecisionsResponseError(
            "Decisions API response root must be a JSON object.",
            status_code=response.status_code,
        )

    return data
