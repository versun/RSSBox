from datetime import timedelta
import logging
import re
import time
import unicodedata

import httpx
from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.utils import timezone
from openai import APIStatusError, APITimeoutError

logger = logging.getLogger(__name__)


class PersistError(Exception):
    """A completed AI call could not be saved, so the pipeline must stop.

    The result was paid for but never persisted; continuing would burn more
    quota on results that also cannot be saved.
    """


class TruncatedResponseError(RuntimeError):
    """The provider stopped early with ``finish_reason='length'``.

    Retrying the exact same request with the same output budget will truncate
    again and burn the full output allowance a second time.
    """


class InvalidTranslationError(RuntimeError):
    """The provider answered normally, but the text cannot be a translation."""


# Targets whose script differs from Latin: a translation into them must
# contain at least one character of that script.
_TARGET_SCRIPTS = {
    "Chinese Simplified": re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]"),
    "Chinese Traditional": re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]"),
    "Japanese": re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]"),
    "Korean": re.compile(r"[\u1100-\u11ff\uac00-\ud7af]"),
    "Russian": re.compile(r"[\u0400-\u04ff]"),
}
_LETTER = re.compile(r"[^\W\d_]")
TITLE_MAX_EXPANSION = 5
TITLE_MIN_ALLOWED_LENGTH = 200
TITLE_SCRIPT_CHECK_MIN_LETTERS = 20


def _visible_text(text) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def _letters_and_digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum()).casefold()


def title_rejection_reason(source, candidate, target_language) -> str | None:
    """Why ``candidate`` is not accepted as a translation of the title ``source``.

    Coarse checks for answers that are not a title at all. Passing them does
    not prove the translation is right, and an unusual title can fail them:
    a rejection goes through the normal retry budget, then pauses for review.
    """
    source = _visible_text(source)
    candidate = _visible_text(candidate)
    if len(candidate) > max(
        TITLE_MIN_ALLOWED_LENGTH, TITLE_MAX_EXPANSION * len(source)
    ):
        return "suspicious_expansion"
    script = _TARGET_SCRIPTS.get(target_language)
    if (
        script
        # Brand names, codes and numbers legitimately come back unchanged,
        # give or take the punctuation a translator normalises.
        and _letters_and_digits(candidate) != _letters_and_digits(source)
        and not script.search(candidate)
        and len(_LETTER.findall(candidate)) >= TITLE_SCRIPT_CHECK_MIN_LETTERS
    ):
        return "target_script_mismatch"
    return None


# Errors that mean later AI results cannot be persisted either; the pipeline
# should stop instead of paying for more calls.
PERSISTENCE_ERRORS = (DatabaseError, PersistError)


def is_timeout_error(error: Exception) -> bool:
    """True when the request timed out on the client side.

    An upstream non-streaming provider typically keeps generating and billing
    after the client drops the socket, so timeouts must not be immediately
    replayed seconds later in the same run (issue #186).
    """
    return isinstance(error, (APITimeoutError, httpx.TimeoutException, TimeoutError))


def classify_ai_error(error: Exception) -> str:
    """Classify an AI pipeline error into a stable category for state/logs."""
    if is_timeout_error(error):
        return "timeout"
    if isinstance(error, TruncatedResponseError):
        return "truncated"
    if isinstance(error, InvalidTranslationError):
        return "invalid_output"
    if isinstance(error, APIStatusError):
        if error.status_code == 429:
            return "rate_limit"
        if error.status_code < 500:
            return "client_error"
        return "server_error"
    msg = str(error).lower()
    if "no text" in msg or "no complete text response" in msg:
        return "empty_response"
    return "error"


def _should_not_retry(error: Exception) -> bool:
    """Errors for which another attempt cannot help or would re-do paid work.

    * Persistence failures: the database is down, a retry cannot succeed.
    * Chunked-completion failures: the call already split its input and
      retried each chunk; retrying the whole text replays the chunks that
      already succeeded and pays for them again.
    * Client timeouts: upstream generation may still be running and billing;
      immediately replaying in-round stacks concurrent expensive requests.
    * Truncated outputs (finish_reason=length): retrying with identical input
      and output budget deterministically truncates again.
    * Client errors other than timeout/conflict/rate limit.
    """
    if (
        isinstance(error, PERSISTENCE_ERRORS)
        or getattr(error, "is_chunked_failure", False)
        or isinstance(error, TruncatedResponseError)
        or is_timeout_error(error)
    ):
        return True
    return isinstance(error, APIStatusError) and (
        error.status_code < 500 and error.status_code not in (408, 409, 429)
    )


def _has_text(result) -> bool:
    return (
        isinstance(result, dict)
        and isinstance(result.get("text"), str)
        and bool(result["text"].strip())
    )


def auto_retry(
    func: callable, max_retries: int = 3, require_text=False, **kwargs
) -> dict:
    """Try at most max_retries times, propagating failure to the caller.

    Usage paid by failed attempts is not lost: it is added to the successful
    result's ``tokens``, or attached to the final error as ``tokens_used``.
    """
    if max_retries < 1:
        raise ValueError("max_retries must be at least 1")
    spent = 0
    billed_cache_keys = set()
    for attempt in range(max_retries):
        try:
            result = func(**kwargs)
        except Exception as e:
            error = e
            spent += getattr(e, "tokens_used", 0)
            billed_cache_keys.update(getattr(e, "billed_cache_keys", ()) or ())
        else:
            if not require_text or _has_text(result):
                if spent:
                    result["tokens"] = result.get("tokens", 0) + spent
                if billed_cache_keys and isinstance(result, dict):
                    merged_keys = list(billed_cache_keys)
                    merged_keys.extend(result.get("billed_cache_keys") or ())
                    result["billed_cache_keys"] = list(dict.fromkeys(merged_keys))
                return result
            if isinstance(result, dict):
                spent += result.get("tokens", 0)
                # An empty answer can still carry cached chunks: their keys
                # must ride along exactly like the exception path's, or the
                # rows keep their unbilled balance and a later reuse of the
                # cache bills those tokens a second time.
                billed_cache_keys.update(result.get("billed_cache_keys") or ())
            error = RuntimeError("Translation or summary returned no text")

        logger.error(f"Attempt {attempt + 1} failed: {error!s}")
        if _should_not_retry(error) or attempt == max_retries - 1:
            if spent:
                error.tokens_used = spent
            if billed_cache_keys:
                error.billed_cache_keys = tuple(billed_cache_keys)
            raise error
        time.sleep(0.5 * (2**attempt))


def extract_content_from_entry(entry_data):
    """Extract content from entry (feedparser)"""
    if "content" in entry_data and entry_data.content:
        for content_item in entry_data.content:
            if content_item.value:
                return content_item.value
    return entry_data.get("summary", "")


def append_log(obj, message: str, max_bytes: int = 2048) -> None:
    """Append ``message`` to ``obj.log``, tolerating NULL log fields.

    Tail-caps the log at ``max_bytes``: the pipelines persist it with
    ``bulk_update``/``save(update_fields=...)``, which never goes through
    the truncation in the models' own ``save()``, so per-entry error lines
    would otherwise grow the column without bound.
    """
    from utils.text_handler import cap_log_bytes

    obj.log = cap_log_bytes(f"{obj.log or ''}{message}", max_bytes)


def add_tokens(obj, tokens: int) -> None:
    """Atomically add ``tokens`` to ``obj.total_tokens`` (Feed, Digest, ...)."""
    if not tokens:
        return
    type(obj).objects.filter(pk=obj.pk).update(
        total_tokens=F("total_tokens") + tokens
    )
    obj.total_tokens += tokens


def record_spent_tokens(obj, error) -> None:
    """Bill the usage a failed AI call already paid for, if it reported it.

    ``completions()``/``auto_retry()`` attach the spent usage to the raised
    exception as ``tokens_used`` (and any cached chunk keys included in that
    tally as ``billed_cache_keys``); character-billed engines report
    ``characters_used``. Atomically updates the totals on ``obj``
    and zeroes the unbilled balance on those chunk cache rows so retries never
    double-bill while crash recovery still accounts for unbilled chunks.
    Any failure here must not mask the original pipeline error.
    """
    from core.models import TranslationChunkCache

    tokens = getattr(error, "tokens_used", 0)
    characters = getattr(error, "characters_used", 0)
    billed_cache_keys = tuple(getattr(error, "billed_cache_keys", ()) or ())
    if not tokens and not characters and not billed_cache_keys:
        return
    spent = {}
    if tokens:
        spent["total_tokens"] = tokens
    if characters:
        # Only Feed tracks characters; billing them anywhere else must not
        # take the tokens and the chunk-cache zeroing down with it.
        if hasattr(obj, "total_characters"):
            spent["total_characters"] = characters
        else:
            logger.warning(
                "Dropping %s characters_used: %s has no total_characters field",
                characters,
                type(obj).__name__,
            )
    try:
        with transaction.atomic():
            if spent:
                type(obj).objects.filter(pk=obj.pk).update(
                    **{field: F(field) + amount for field, amount in spent.items()}
                )
            if billed_cache_keys:
                TranslationChunkCache.objects.filter(
                    cache_key__in=billed_cache_keys
                ).update(tokens=0)
        for field, amount in spent.items():
            setattr(obj, field, getattr(obj, field) + amount)
    except Exception:
        logger.warning(
            "Could not record spent tokens for %s %s", type(obj).__name__, obj.pk
        )


def get_entry_task_state_map(feed, stage: str, entry_ids=None) -> dict:
    """Return ``{entry_id: EntryTaskState}`` for existing state rows of a feed."""
    from core.models import EntryTaskState

    if not getattr(feed, "pk", None):
        return {}
    qs = EntryTaskState.objects.filter(entry__feed=feed, stage=stage)
    if entry_ids is not None:
        qs = qs.filter(entry_id__in=entry_ids)
    return {state.entry_id: state for state in qs}


def should_skip_entry_stage(state, now=None) -> tuple[bool, str]:
    """Check whether an entry stage should be skipped due to pause or backoff."""
    from core.models import EntryTaskState

    if state is None:
        return False, ""
    if state.status == EntryTaskState.STATUS_PAUSED:
        return True, "paused"
    now = now or timezone.now()
    if (
        state.status == EntryTaskState.STATUS_FAILED
        and state.next_retry_at is not None
        and state.next_retry_at > now
    ):
        return True, "backoff"
    return False, ""


def clear_entry_chunk_caches(entry_ids, stages=None) -> None:
    """Delete persisted chunk caches for the given entries/stages."""
    from core.models import TranslationChunkCache

    if not entry_ids:
        return
    try:
        qs = TranslationChunkCache.objects.filter(entry_id__in=entry_ids)
        if stages is not None:
            qs = qs.filter(stage__in=stages)
        qs.delete()
    except Exception:
        logger.warning("Could not clear chunk caches for entries %s", entry_ids)


def record_entry_stage_success(entry, stage: str) -> None:
    """Mark any existing failure/pause state as succeeded and clean chunk cache."""
    from core.models import EntryTaskState

    if not getattr(entry, "pk", None):
        return
    try:
        EntryTaskState.objects.filter(entry_id=entry.pk, stage=stage).update(
            status=EntryTaskState.STATUS_SUCCEEDED,
            attempt_count=0,
            last_error_type="",
            last_error="",
            next_retry_at=None,
            paused_manually=False,
            last_attempt_at=timezone.now(),
            updated_at=timezone.now(),
        )
    except Exception:
        logger.warning(
            "Could not update EntryTaskState on success for entry %s (%s)",
            entry.pk,
            stage,
        )
    clear_entry_chunk_caches([entry.pk], stages=[stage])


def record_entry_stage_failure(
    entry, stage: str, error: Exception, estimated_input_tokens: int = 0
):
    """Persist failure attempt, exponential backoff, or pause when budget exhausted."""
    from core.models import EntryTaskState

    if not getattr(entry, "pk", None):
        return None

    now = timezone.now()
    error_type = classify_ai_error(error)
    max_attempts = max(1, getattr(settings, "ENTRY_MAX_RETRY_ATTEMPTS", 3))
    base_delay = max(0, getattr(settings, "ENTRY_RETRY_BASE_DELAY_SECONDS", 3600))
    max_delay = max(
        base_delay, getattr(settings, "ENTRY_RETRY_MAX_DELAY_SECONDS", 86400)
    )

    try:
        state, _ = EntryTaskState.objects.get_or_create(
            entry_id=entry.pk,
            stage=stage,
        )
        # If the entry previously succeeded and is failing again (e.g. after a
        # content update), start counting attempts cleanly from 1.
        if state.status == EntryTaskState.STATUS_SUCCEEDED:
            state.attempt_count = 0
        state.attempt_count += 1
        state.last_attempt_at = now
        state.last_error_type = error_type
        state.last_error = str(error)[:2000]
        if error_type == "timeout" and estimated_input_tokens > 0:
            state.estimated_unbilled_tokens += int(estimated_input_tokens)

        # Deterministic truncation (finish_reason=length) after adaptive
        # splitting cannot succeed by replaying identical parameters across
        # hourly cycles; pause immediately instead of burning full output
        # budgets repeatedly.
        if error_type == "truncated" or state.attempt_count >= max_attempts:
            state.status = EntryTaskState.STATUS_PAUSED
            state.next_retry_at = None
        else:
            state.status = EntryTaskState.STATUS_FAILED
            delay = min(
                max_delay, base_delay * (2 ** min(state.attempt_count - 1, 30))
            )
            state.next_retry_at = (
                now + timedelta(seconds=delay) if delay > 0 else now
            )

        state.save()
        return state
    except Exception:
        logger.warning(
            "Could not persist EntryTaskState failure for entry %s (%s)",
            entry.pk,
            stage,
        )
        return None


def entry_stage_done_q() -> Q:
    """Match task rows whose stage result is already persisted on the entry.

    Mirrors the workers' "needs work" checks: title/content are missing when
    NULL or empty, the summary only when NULL.
    """
    return (
        Q(stage="title", entry__translated_title__gt="")
        | Q(stage="content", entry__translated_content__gt="")
        | Q(stage="summary", entry__ai_summary__isnull=False)
    )


def reset_entry_task_states_queryset(
    qs,
    *,
    stages=None,
    include_manual_pause: bool = False,
    exclude_succeeded: bool = False,
    clear_last_attempt: bool = False,
) -> int:
    """Reset matching EntryTaskState rows to pending with a fresh retry budget."""
    from core.models import EntryTaskState

    if stages is not None:
        qs = qs.filter(stage__in=stages)
    if not include_manual_pause:
        qs = qs.filter(paused_manually=False)
    # A stage whose result already exists has nothing left to retry: mark it
    # succeeded instead of pending, which workers would skip and never clear.
    now = timezone.now()
    qs.filter(entry_stage_done_q()).exclude(
        status=EntryTaskState.STATUS_SUCCEEDED
    ).update(
        status=EntryTaskState.STATUS_SUCCEEDED,
        attempt_count=0,
        last_error_type="",
        last_error="",
        next_retry_at=None,
        paused_manually=False,
        updated_at=now,
    )
    qs = qs.exclude(entry_stage_done_q())
    if exclude_succeeded:
        qs = qs.exclude(status=EntryTaskState.STATUS_SUCCEEDED)
    updates = {
        "status": EntryTaskState.STATUS_PENDING,
        "attempt_count": 0,
        "last_error_type": "",
        "last_error": "",
        "next_retry_at": None,
        "paused_manually": False,
        "updated_at": now,
    }
    if clear_last_attempt:
        updates["last_attempt_at"] = None
    return qs.update(**updates)


def reset_entry_task_states(
    entry_ids, stages=None, include_manual_pause: bool = False, clear_chunks: bool = True
) -> None:
    """Reset retry budgets/backoff for entries (e.g. on source change or admin action)."""
    from core.models import EntryTaskState

    if not entry_ids:
        return
    try:
        reset_entry_task_states_queryset(
            EntryTaskState.objects.filter(entry_id__in=entry_ids),
            stages=stages,
            include_manual_pause=include_manual_pause,
            clear_last_attempt=clear_chunks,
        )
    except Exception:
        logger.warning("Could not reset EntryTaskState for entries %s", entry_ids)

    if clear_chunks:
        clear_entry_chunk_caches(entry_ids, stages=stages)
