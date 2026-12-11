import datetime
import logging
import math
import time

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, URLValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from encrypted_model_fields.fields import EncryptedCharField, EncryptedTextField

from core.models.agent import Agent
from utils.decisions_client import (
    DEFAULT_MAX_STATE_CHARS,
    DEFAULT_QUESTION_ID,
    QUESTION_TYPE_NOUL,
    build_decision_payload,
    build_endpoint_url,
    parse_decision_response,
    post_decision,
    render_instructions_template,
    render_state_template,
    truncate_state,
    validate_extra_params,
)
from utils.http_headers import parse_and_validate_headers, serialize_headers

logger = logging.getLogger(__name__)


class DecisionsAgent(Agent):
    """Connection-layer agent for System One / Decisions APIs (Filter only).

    Responsible solely for endpoint connectivity, credentials, rate limiting,
    and executing decision inference requests. Filter-specific rules
    (question type, criteria, thresholds, templates) live on ``Filter``.
    """

    is_ai = models.BooleanField(default=True, editable=False)
    api_key = EncryptedCharField(
        _("API Key"),
        max_length=255,
        blank=True,
        default="",
        help_text=_(
            "API key sent as Bearer token (optional for local/self-hosted endpoints)."
        ),
    )
    base_url = models.URLField(
        _("API URL"),
        default="https://api.typesafe.ai",
        validators=[URLValidator(schemes=["http", "https"])],
        help_text=_(
            "Base URL of the System One / Decisions API service (http or https)."
        ),
    )
    endpoint_path = models.CharField(
        _("Endpoint Path"),
        max_length=255,
        blank=True,
        default="/v1/systemone",
        help_text=_("API endpoint path, e.g. /v1/systemone or /v1/decisions."),
    )
    model = models.CharField(
        _("Model"),
        max_length=100,
        default="jev-latest",
        help_text=_(
            "Model identifier, e.g. jev-latest, pplx-decider-latest, "
            "perplexity-ai/pplx-decider-v1.3."
        ),
    )
    extra_params = models.JSONField(
        _("Extra Params"),
        default=dict,
        blank=True,
        help_text=_("Optional top-level JSON parameters sent with every request."),
    )
    custom_headers = EncryptedTextField(
        _("Custom HTTP Headers"),
        blank=True,
        default="",
        help_text=_(
            "Optional custom HTTP headers sent with every API request (encrypted at rest). "
            "Overrides default HTTP-Referer / X-Title headers if specified. "
            "The Authorization header is not allowed."
        ),
    )
    request_timeout = models.FloatField(
        _("Request Timeout (s)"),
        null=True,
        blank=True,
        default=None,
        help_text=_(
            "Optional per-agent timeout override in seconds "
            "(leave blank to use DECISIONS_API_TIMEOUT)."
        ),
    )
    max_state_chars = models.IntegerField(
        _("Max State Chars"),
        default=DEFAULT_MAX_STATE_CHARS,
        validators=[MinValueValidator(0)],
        help_text=_(
            "Maximum character length of the state sent to the Decisions API "
            "(0 = no limit)."
        ),
    )
    rate_limit_rpm = models.IntegerField(
        _("Rate Limit (RPM)"),
        default=0,
        validators=[MinValueValidator(0)],
        help_text=_("Maximum requests per minute (0 = no limit)."),
    )

    class Meta:
        verbose_name = _("Decisions (Filter only)")
        verbose_name_plural = _("Decisions (Filter only)")

    def clean(self):
        super().clean()
        errors = {}

        try:
            build_endpoint_url(self.base_url, self.endpoint_path)
        except ValueError as exc:
            msg = str(exc)
            if "Endpoint path" in msg:
                errors["endpoint_path"] = msg
            else:
                errors["base_url"] = msg

        if self.request_timeout is not None and (
            not math.isfinite(self.request_timeout) or self.request_timeout <= 0
        ):
            errors["request_timeout"] = _(
                "Request timeout must be a finite number greater than 0."
            )

        if self.rate_limit_rpm is not None and self.rate_limit_rpm < 0:
            errors["rate_limit_rpm"] = _("Rate limit must be 0 or greater.")

        if self.max_state_chars is not None and self.max_state_chars < 0:
            errors["max_state_chars"] = _("Max state chars must be 0 or greater.")

        try:
            self.extra_params = validate_extra_params(self.extra_params)
        except ValueError as exc:
            errors["extra_params"] = str(exc)

        try:
            normalized_headers = parse_and_validate_headers(self.custom_headers)
            self.custom_headers = serialize_headers(normalized_headers)
        except ValidationError as exc:
            errors["custom_headers"] = exc.messages

        if errors:
            raise ValidationError(errors)

    def get_custom_headers(self) -> dict[str, str]:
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

    def get_endpoint_url(self) -> str:
        return build_endpoint_url(self.base_url, self.endpoint_path)

    def get_timeout(self) -> float:
        if (
            self.request_timeout is not None
            and math.isfinite(self.request_timeout)
            and self.request_timeout > 0
        ):
            return float(self.request_timeout)
        return float(getattr(settings, "DECISIONS_API_TIMEOUT", 30.0))

    def _wait_for_rate_limit(self):
        """Enforce per-agent requests-per-minute rate limit shared across filters."""
        if not self.rate_limit_rpm or self.rate_limit_rpm <= 0 or self.pk is None:
            return

        while True:
            now = datetime.datetime.now()
            cache_key = f"decisions_rate_limit_{self.pk}_{now:%Y%m%d%H%M}"
            if cache.add(cache_key, 1, timeout=65):
                return

            try:
                request_count = cache.incr(cache_key)
            except ValueError:
                # Key expired between add() and incr(); retry immediately.
                continue

            if request_count <= self.rate_limit_rpm:
                return

            next_minute = now.replace(second=0, microsecond=0) + datetime.timedelta(
                minutes=1
            )
            wait_seconds = max((next_minute - now).total_seconds() + 0.1, 0.1)
            logger.info(
                "[%s] Rate limit reached. Waiting %.2f seconds...",
                self.name,
                wait_seconds,
            )
            time.sleep(wait_seconds)

    def validate(self, *, http_client=None) -> bool:
        try:
            url = self.get_endpoint_url()
            payload = build_decision_payload(
                model=self.model,
                state="Health check.",
                question_type=QUESTION_TYPE_NOUL,
                instructions="Is this a health check?",
                question_id="health_check",
                extra_params=self.extra_params,
            )
            self._wait_for_rate_limit()
            data = post_decision(
                url=url,
                payload=payload,
                api_key=self.api_key or "",
                custom_headers=self.get_custom_headers(),
                timeout=self.get_timeout(),
                http_client=http_client,
            )
            parse_decision_response(
                data,
                question_id="health_check",
                question_type=QUESTION_TYPE_NOUL,
                threshold=0.5,
            )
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

    def decide(
        self,
        *,
        state,
        question_type: str = QUESTION_TYPE_NOUL,
        question_id: str = DEFAULT_QUESTION_ID,
        instructions: str = "",
        criteria_true: str = "",
        criteria_false: str = "",
        criteria_json=None,
        threshold: float | None = 0.5,
        positive_choice: str = "",
        score_threshold: float | None = None,
        http_client=None,
    ) -> dict:
        """Execute one decision request and return ``passed``, ``score``, ``choice``, ``probabilities``, ``tokens``."""
        try:
            url = self.get_endpoint_url()
            bounded_state = truncate_state(state, max_chars=self.max_state_chars or 0)
            payload = build_decision_payload(
                model=self.model,
                state=bounded_state,
                question_type=question_type,
                instructions=instructions,
                question_id=question_id,
                criteria_true=criteria_true,
                criteria_false=criteria_false,
                criteria_json=criteria_json,
                extra_params=self.extra_params,
            )
            self._wait_for_rate_limit()
            started_at = time.monotonic()
            data = post_decision(
                url=url,
                payload=payload,
                api_key=self.api_key or "",
                custom_headers=self.get_custom_headers(),
                timeout=self.get_timeout(),
                http_client=http_client,
            )
            elapsed = time.monotonic() - started_at
            result = parse_decision_response(
                data,
                question_id=payload["questions"]
                and next(iter(payload["questions"].keys())),
                question_type=question_type,
                threshold=threshold,
                positive_choice=positive_choice,
                score_threshold=score_threshold,
            )
            logger.info(
                "[%s] model=%s type=%s passed=%s score=%s choice=%s elapsed=%.2fs tokens=%s",
                self.name,
                self.model,
                question_type,
                result["passed"],
                result["score"],
                result["choice"],
                elapsed,
                result["tokens"],
            )
            return {
                "passed": result["passed"],
                "score": result["score"],
                "choice": result["choice"],
                "probabilities": result["probabilities"],
                "tokens": result["tokens"],
            }
        except Exception as exc:
            self.log = f"{timezone.now()}: {exc}"
            logger.error("DecisionsAgent [%s]: %s", self.name, exc)
            if self.pk is not None:
                self.save(update_fields=["log"])
            raise

    def filter(
        self,
        text: str,
        system_prompt: str = "",
        *,
        fields: dict | None = None,
        question_type: str = QUESTION_TYPE_NOUL,
        question_id: str = DEFAULT_QUESTION_ID,
        criteria_true: str = "",
        criteria_false: str = "",
        criteria_json=None,
        threshold: float | None = 0.5,
        positive_choice: str = "",
        score_threshold: float | None = None,
        state_template: str = "",
        instructions_template: str = "",
        http_client=None,
        **kwargs,
    ) -> dict:
        logger.info(">>> Start Decisions Filter: %s...", (text or "")[:50])
        rendered_state = render_state_template(state_template, text=text, fields=fields)
        rendered_instructions = render_instructions_template(
            instructions_template, system_prompt
        )
        result = self.decide(
            state=rendered_state,
            question_type=question_type,
            question_id=question_id,
            instructions=rendered_instructions,
            criteria_true=criteria_true,
            criteria_false=criteria_false,
            criteria_json=criteria_json,
            threshold=threshold,
            positive_choice=positive_choice,
            score_threshold=score_threshold,
            http_client=http_client,
        )
        logger.info(
            ">>> Decisions Filter Passed"
            if result["passed"]
            else ">>> Decisions Filter Blocked"
        )
        return result

    def translate(self, text: str, target_language: str, **kwargs) -> dict:
        raise NotImplementedError(
            "DecisionsAgent only supports filtering, not translation."
        )
