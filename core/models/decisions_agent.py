import datetime
import json
import logging
import math
import re
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from encrypted_model_fields.fields import EncryptedCharField, EncryptedTextField

from core.models.agent import Agent
from utils.decisions_client import (
    QUESTION_TYPES,
    DecisionsResponseError,
    apply_state_template,
    build_decisions_payload,
    build_instructions,
    build_question,
    build_url,
    parse_decisions_response,
    truncate_state,
)
from utils.http_headers import parse_and_validate_headers, serialize_headers

logger = logging.getLogger(__name__)

QUESTION_CHOICES = [
    ("noul", _("Noul (probability of true)")),
    ("choice", _("Choice (probability of positive choice)")),
    ("score", _("Score (weighted level average)")),
]

QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
PLACEHOLDER_RE = re.compile(r"\{[^{}]+\}")

DEFAULT_FILTER_INSTRUCTION = (
    "You are an RSS content filter. Judge whether the article should be kept. "
    "Keep only articles that match the filter rule."
)
DEFAULT_CRITERIA_TRUE = "The article should be kept by the filter rule."
DEFAULT_CRITERIA_FALSE = "The article should not be kept by the filter rule."
DEFAULT_STATE_TEMPLATE = "{text}"
DEFAULT_INSTRUCTIONS_TEMPLATE = "{agent_instruction}\n\n{filter_prompt}"


class DecisionsAgent(Agent):
    is_ai = models.BooleanField(default=True, editable=False)
    api_key = EncryptedCharField(_("API Key"), max_length=255, blank=True, default="")
    base_url = models.URLField(
        _("Base URL"), default="https://integrate.api.nvidia.com/v1"
    )
    endpoint_path = models.CharField(
        _("Endpoint Path"),
        max_length=255,
        default="/decisions",
        help_text=_("Must start with / and contain no spaces or .. segments"),
    )
    model = models.CharField(
        max_length=255,
        default="perplexity-ai/pplx-decider-v1.3",
        help_text=_("Model id sent in the decisions payload"),
    )
    filter_instruction = models.TextField(
        _("Filter Instruction"), default=DEFAULT_FILTER_INSTRUCTION
    )
    criteria_true = models.TextField(
        _("Criteria True"), blank=True, default=DEFAULT_CRITERIA_TRUE
    )
    criteria_false = models.TextField(
        _("Criteria False"), blank=True, default=DEFAULT_CRITERIA_FALSE
    )
    criteria_json = models.JSONField(
        _("Criteria JSON"),
        blank=True,
        null=True,
        default=None,
        help_text=_("Object for choice questions, ordered list for score questions"),
    )
    question_type = models.CharField(
        _("Question Type"),
        max_length=20,
        choices=QUESTION_CHOICES,
        default="noul",
    )
    question_id = models.CharField(_("Question ID"), max_length=100, default="keep")
    threshold = models.FloatField(
        _("Threshold"),
        default=0.5,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text=_("Probability threshold for noul and choice questions"),
    )
    positive_choice = models.CharField(
        _("Positive Choice"),
        max_length=255,
        blank=True,
        default="",
        help_text=_("Choice key whose probability is compared with the threshold"),
    )
    score_threshold = models.FloatField(_("Score Threshold"), default=0.0)
    state_template = models.TextField(
        _("State Template"),
        default=DEFAULT_STATE_TEMPLATE,
        help_text=_("Only {text} is replaced"),
    )
    instructions_template = models.TextField(
        _("Instructions Template"),
        default=DEFAULT_INSTRUCTIONS_TEMPLATE,
        help_text=_("Only {agent_instruction} and {filter_prompt} are replaced"),
    )
    extra_params = models.JSONField(_("Extra Params"), default=dict, blank=True)
    custom_headers = EncryptedTextField(
        _("Custom HTTP Headers"),
        blank=True,
        default="",
        help_text=_(
            "Optional custom HTTP headers (encrypted at rest). "
            "The Authorization header is not allowed."
        ),
    )
    max_state_tokens = models.IntegerField(
        _("Max State Tokens"),
        default=0,
        validators=[MinValueValidator(0)],
        help_text=_("0 disables the token limit"),
    )
    max_state_chars = models.IntegerField(
        _("Max State Chars"),
        default=24000,
        validators=[MinValueValidator(0)],
        help_text=_("0 disables the character limit"),
    )
    request_timeout = models.FloatField(
        _("Request Timeout (s)"),
        null=True,
        blank=True,
        default=None,
        help_text=_(
            "Optional per-agent timeout override in seconds "
            "(leave blank to use OPENAI_API_TIMEOUT)."
        ),
    )
    rate_limit_rpm = models.IntegerField(
        _("Rate Limit (RPM)"),
        default=0,
        validators=[MinValueValidator(0)],
        help_text=_("Maximum requests per minute (0 = no limit)"),
    )

    class Meta:
        verbose_name = "Decisions"
        verbose_name_plural = "Decisions"

    def clean(self):
        super().clean()
        errors = {}
        if not self.model or not str(self.model).strip():
            errors["model"] = _("Model must not be empty.")
        endpoint = self.endpoint_path or ""
        if (
            not endpoint.startswith("/")
            or any(ch.isspace() for ch in endpoint)
            or ".." in endpoint.split("/")
        ):
            errors["endpoint_path"] = _(
                "Endpoint path must start with /, contain no whitespace "
                "and no .. segment."
            )
        if self.threshold is None or not 0.0 <= float(self.threshold) <= 1.0:
            errors["threshold"] = _("Threshold must be between 0 and 1.")
        if self.question_type not in QUESTION_TYPES:
            errors["question_type"] = _("Question type must be noul, choice or score.")
        if not QUESTION_ID_RE.match(self.question_id or ""):
            errors["question_id"] = _(
                "Question ID may only contain letters, digits, underscore and hyphen."
            )
        state_placeholders = set(
            PLACEHOLDER_RE.findall(self.state_template or "")
        )
        if state_placeholders - {"{text}"}:
            errors["state_template"] = _(
                "State template may only use the {text} placeholder."
            )
        instructions_placeholders = set(
            PLACEHOLDER_RE.findall(self.instructions_template or "")
        )
        if instructions_placeholders - {"{agent_instruction}", "{filter_prompt}"}:
            errors["instructions_template"] = _(
                "Instructions template may only use {agent_instruction} "
                "and {filter_prompt}."
            )
        if self.question_type == "noul":
            if not self.criteria_true or not str(self.criteria_true).strip():
                errors["criteria_true"] = _("Criteria true must not be empty.")
            if not self.criteria_false or not str(self.criteria_false).strip():
                errors["criteria_false"] = _("Criteria false must not be empty.")
        elif self.question_type == "choice":
            if not isinstance(self.criteria_json, dict) or not self.criteria_json:
                errors["criteria_json"] = _(
                    "Choice criteria must be a non-empty JSON object."
                )
            elif self.positive_choice not in self.criteria_json:
                errors["positive_choice"] = _(
                    "Positive choice must be a key of the criteria object."
                )
        elif self.question_type == "score":
            if not isinstance(self.criteria_json, list) or len(self.criteria_json) < 2:
                errors["criteria_json"] = _(
                    "Score criteria must be a JSON list of at least two levels."
                )
        if self.extra_params is not None and not isinstance(self.extra_params, dict):
            errors["extra_params"] = _("Extra params must be a JSON object.")
        if self.request_timeout is not None and (
            not math.isfinite(self.request_timeout) or self.request_timeout <= 0
        ):
            errors["request_timeout"] = _(
                "Request timeout must be a finite number greater than 0."
            )
        if (self.max_state_tokens or 0) < 0:
            errors["max_state_tokens"] = _("Max state tokens must be 0 or greater.")
        if (self.max_state_chars or 0) < 0:
            errors["max_state_chars"] = _("Max state chars must be 0 or greater.")
        if (self.rate_limit_rpm or 0) < 0:
            errors["rate_limit_rpm"] = _("Rate limit must be 0 or greater.")
        try:
            normalized_headers = parse_and_validate_headers(self.custom_headers)
            self.custom_headers = serialize_headers(normalized_headers)
        except ValidationError as exc:
            errors["custom_headers"] = exc.messages
        if errors:
            raise ValidationError(errors)

    def get_custom_headers(self) -> dict:
        if not self.custom_headers:
            return {}
        try:
            return parse_and_validate_headers(self.custom_headers)
        except ValidationError as exc:
            logger.warning(
                "Ignoring invalid stored custom_headers for DecisionsAgent id=%s: %s",
                self.pk,
                exc.messages,
            )
            return {}

    def _effective_timeout(self):
        if (
            self.request_timeout is not None
            and math.isfinite(self.request_timeout)
            and self.request_timeout > 0
        ):
            return float(self.request_timeout)
        return float(settings.OPENAI_API_TIMEOUT)

    def _wait_for_rate_limit(self):
        if (self.rate_limit_rpm or 0) <= 0:
            return
        now = datetime.datetime.now()
        cache_key = f"decisions_rate_limit_{self.id}_{now:%Y%m%d%H%M}"
        request_count = cache.get(cache_key, 0)
        if request_count >= self.rate_limit_rpm:
            next_minute = now.replace(second=0, microsecond=0) + datetime.timedelta(
                minutes=1
            )
            wait_seconds = (next_minute - now).total_seconds() + 0.1
            logger.info(
                "Rate limit reached. Waiting %.2f seconds...", wait_seconds
            )
            time.sleep(wait_seconds)
            cache_key = f"decisions_rate_limit_{self.id}_{next_minute:%Y%m%d%H%M}"
            request_count = cache.get(cache_key, 0)
        cache.set(cache_key, request_count + 1, timeout=60)

    def _build_request(self, state, instructions):
        question = build_question(
            self.question_type,
            instructions=instructions,
            criteria_true=self.criteria_true,
            criteria_false=self.criteria_false,
            criteria_json=self.criteria_json,
        )
        return build_decisions_payload(
            model=self.model,
            state=state,
            questions={self.question_id: question},
            extra_params=self.extra_params or {},
        )

    def _post_decisions(self, payload):
        url = build_url(self.base_url, self.endpoint_path)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        headers.update(self.get_custom_headers())
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._effective_timeout()
            ) as response:
                status = response.status
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(
                f"Decisions request failed with HTTP {exc.code}: {detail}"
            ) from exc
        if status != 200:
            raise RuntimeError(f"Decisions request failed with HTTP {status}")
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise DecisionsResponseError(
                "Decisions response is not valid JSON", tokens_used=0
            ) from exc

    def _parse(self, payload):
        return parse_decisions_response(
            payload,
            question_id=self.question_id,
            question_type=self.question_type,
            threshold=float(self.threshold or 0.0),
            positive_choice=self.positive_choice or "",
            score_threshold=float(self.score_threshold or 0.0),
        )

    def filter(self, text: str, system_prompt: str, **kwargs) -> dict:
        if not self.api_key:
            raise RuntimeError("DecisionsAgent API key is empty")
        logger.info(">>> Start Decisions Filter: %s...", (text or "")[:50])
        state = apply_state_template(self.state_template, text or "")
        state = truncate_state(
            state,
            max_chars=self.max_state_chars or 0,
            max_tokens=self.max_state_tokens or 0,
        )
        instructions = build_instructions(
            self.instructions_template,
            self.filter_instruction,
            system_prompt or "",
        )
        payload = self._build_request(state, instructions)
        self._wait_for_rate_limit()
        response = self._post_decisions(payload)
        result = self._parse(response)
        logger.info(
            ">>> Decisions Filter %s (probability=%s tokens=%s)",
            "Passed" if result["passed"] else "Blocked",
            result["probability"],
            result["tokens"],
        )
        return {"passed": result["passed"], "tokens": result["tokens"]}

    def validate(self) -> bool:
        if not self.api_key:
            self.log = f"{timezone.now()}: API key is empty"
            self.valid = False
            if self.pk is not None:
                self.save(update_fields=["log", "valid"])
            return False
        try:
            instructions = build_instructions(
                self.instructions_template,
                self.filter_instruction,
                "Keep only relevant articles.",
            )
            payload = self._build_request("validate", instructions)
            self._wait_for_rate_limit()
            response = self._post_decisions(payload)
            self._parse(response)
            self.log = ""
            self.valid = True
            return True
        except Exception as exc:
            logger.error("DecisionsAgent validate -> %s", exc)
            self.log = f"{timezone.now()}: {exc}"
            self.valid = False
            return False
        finally:
            if self.pk is not None:
                self.save(update_fields=["log", "valid"])

    def translate(self, text: str, target_language: str, **kwargs) -> dict:
        logger.warning(
            "DecisionsAgent %s must not be used as translator", self.pk
        )
        return {"text": "", "tokens": 0}

    def summarize(self, text: str, target_language: str, **kwargs) -> dict:
        logger.warning(
            "DecisionsAgent %s must not be used for summarization", self.pk
        )
        return {"text": "", "tokens": 0}

    def digester(self, text: str, system_prompt: str, digest_name: str, date: str, **kwargs) -> dict:
        logger.warning("DecisionsAgent %s must not be used for digest", self.pk)
        return {"text": "", "tokens": 0}
