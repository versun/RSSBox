import logging
import re
import uuid
from django.utils import timezone
from django.db import transaction
from django.db.models import F
from bs4 import BeautifulSoup
import mistune
import newspaper

from core.models import Feed, Entry, Agent
from utils import text_handler
from core.tasks.fetch_feeds import FALLBACK_USER_AGENT, get_fetch_user_agent
from core.tasks.utils import (
    PERSISTENCE_ERRORS,
    InvalidTranslationError,
    PersistError,
    append_log,
    auto_retry,
    get_entry_task_state_map,
    is_timeout_error,
    record_entry_stage_failure,
    record_entry_stage_success,
    record_spent_tokens,
    reset_entry_task_states,
    should_skip_entry_stage,
    title_rejection_reason,
)

logger = logging.getLogger(__name__)


def handle_feeds_translation(feeds: list, target_field: str = "title"):
    for feed in feeds:
        try:
            if not feed.entries.exists():
                continue

            feed.translation_status = None
            feed.translation_started_at = timezone.now()
            feed.save(
                update_fields=["translation_status", "translation_started_at"]
            )
            logger.info(
                "Start translate %s of feed %s to %s",
                target_field,
                feed.feed_url,
                feed.target_language,
            )

            saved = translate_feed(feed, target_field=target_field)
            feed.translation_started_at = None
            if feed.translation_status or saved:
                # Bump on partial success too: last_translate drives the
                # translated feed's ETag/Last-Modified, so readers must see
                # the entries that did get translated.
                feed.last_translate = timezone.now()
            if feed.translation_status:
                append_log(feed, f"{timezone.now()} Translate Completed <br>")
            else:
                append_log(
                    feed,
                    f"{timezone.now()} Translation incomplete; failed entries remain pending <br>",
                )
        except Exception as e:
            logger.error(f"Error in translate_feed for feed {feed.name}: {str(e)}")
            feed.translation_status = False
            feed.translation_started_at = None
            append_log(feed, f"{timezone.now()} {str(e)} <br>")

    Feed.objects.bulk_update(
        feeds,
        fields=[
            "translation_status",
            "translation_started_at",
            "log",
            "last_translate",
        ],
    )


def _entry_was_deleted(entry_pk, save_error) -> bool:
    """True only if the save failed because the row is gone (e.g. deleted by
    a concurrent admin "reprocess"); a query failure means the DB itself is
    unhealthy, in which case the feed should still abort."""
    # Django raises this when an update_fields save matches 0 rows.
    if "did not affect any rows" in str(save_error):
        return True
    try:
        return not Entry.objects.filter(pk=entry_pk).exists()
    except Exception:
        return False


def translate_feed(
    feed: Feed, target_field: str = "title", entry_ids: list | None = None
) -> int:
    """Translate feed entries; return how many entries were saved."""
    logger.info("Translating feed: %s", feed.target_language)
    total_tokens = 0
    total_characters = 0
    saved_entries = 0
    if not feed.translator:
        logger.error("Translate Engine Not Set for feed %s", feed.name)
        append_log(feed, f"{timezone.now()} Translate Engine Not Set<br>")
        feed.translation_status = False
        return 0
    feed.translation_status = True

    state_map = get_entry_task_state_map(feed, target_field, entry_ids=entry_ids)
    now = timezone.now()

    # 只处理前 feed.max_posts 条 entries; -id ties break equal pubdates
    # the same way cleanup_entries picks its keep-set.
    candidates = feed.processable_entries.order_by("-pubdate", "-id")
    if entry_ids is not None:
        entries = candidates.filter(pk__in=entry_ids).iterator(chunk_size=50)
    else:
        entries = candidates[: max(0, feed.max_posts)].iterator(chunk_size=50)

    for entry in entries:
        entry_tokens = 0
        entry_characters = 0
        entry_billed_cache_keys = []
        attempt_id = uuid.uuid4().hex[:12]
        try:
            logger.debug("Processing entry %s", entry.pk)
            needs_work = (
                target_field == "title"
                and feed.translate_title
                and not entry.translated_title
                and bool((entry.original_title or "").strip())
            ) or (
                target_field == "content"
                and feed.translate_content
                and not entry.translated_content
                and (bool(entry.original_content) or feed.fetch_article)
            )
            if not needs_work:
                continue

            entry_state = state_map.get(entry.pk)
            skip, skip_reason = should_skip_entry_stage(entry_state, now=now)
            if skip:
                if skip_reason == "backoff":
                    # Still failing and awaiting retry (not paused/isolated),
                    # so this feed's translation is not yet complete.
                    feed.translation_status = False
                logger.info(
                    "Skipping entry %s stage=%s (%s, attempts=%s, next_retry_at=%s)",
                    entry.pk,
                    target_field,
                    skip_reason,
                    entry_state.attempt_count,
                    entry_state.next_retry_at,
                )
                continue

            entry_needs_save = False

            # Process title translation
            if (
                target_field == "title"
                and feed.translate_title
                and not entry.translated_title
            ):
                metrics = _translate_entry_title(
                    entry=entry,
                    target_language=feed.target_language,
                    engine=feed.translator,
                    user_prompt=feed.additional_prompt,
                    attempt_id=attempt_id,
                )
                entry_tokens += metrics["tokens"]
                entry_characters += metrics["characters"]
                if metrics.get("billed_cache_keys"):
                    entry_billed_cache_keys.extend(metrics["billed_cache_keys"])
                if entry.translated_title:
                    entry_needs_save = True

            # Process content translation
            if target_field == "content" and feed.translate_content:
                # Only fetch while the entry still lacks both a translation and
                # a previously fetched full article. Using the explicit data
                # flag ``article_fetched`` (decoupled from EntryTaskState retry
                # counters) guarantees that:
                # - a failed web fetch is retried on the next attempt;
                # - enabling fetch_article later still fetches full text;
                # - a successful fetch (even before any LLM error or after
                #   force-update resets attempt_count) is never overwritten so
                #   cached chunks stay valid.
                if (
                    feed.fetch_article
                    and not entry.translated_content
                    and not entry.article_fetched
                ):
                    article_content = _fetch_article_content(entry.link)
                    if article_content and not _article_matches_entry(
                        entry, article_content
                    ):
                        # Same path as a failed fetch: keep the feed's own
                        # body rather than overwrite it with another region
                        # of the page (issue #198).
                        logger.warning(
                            "Fetched article for %s does not match the feed item; "
                            "keeping the feed content",
                            entry.link,
                        )
                        append_log(
                            feed,
                            f"{timezone.now()} Fetched article does not match "
                            f"the feed item, kept feed content: {entry.link}<br>",
                        )
                        article_content = ""
                    if article_content:
                        entry.article_fetched = True
                        if article_content != entry.original_content:
                            entry.original_content = article_content
                            # Only the summary is derived from the body that
                            # just changed. ``translated_title`` depends on
                            # ``original_title`` alone and this pipeline never
                            # touches it: clearing it here dropped the title
                            # translation paid for earlier in the same run
                            # (issue #181).
                            entry.ai_summary = None
                            # Only a changed source counts as an update; translating
                            # must not overwrite the publisher's timestamp. The
                            # bumped ``updated`` is also what lets the AI filter
                            # re-evaluate this entry against its new content.
                            entry.updated = timezone.now()
                            fetch_update_fields = [
                                "original_content",
                                "updated",
                                "ai_summary",
                                "article_fetched",
                            ]
                        else:
                            fetch_update_fields = ["article_fetched"]
                        try:
                            entry.save(update_fields=fetch_update_fields)
                        except Exception as save_error:
                            if _entry_was_deleted(entry.pk, save_error):
                                logger.warning(
                                    "Entry %s was deleted while saving fetched article; skipping",
                                    entry.pk,
                                )
                                continue
                            raise PersistError(
                                f"Could not persist fetched content for entry {entry.pk}: {save_error}"
                            ) from save_error
                        if "original_content" in fetch_update_fields:
                            # The body changed, so everything derived from the
                            # old body is stale — including the content stage's
                            # retry budget: the input that exhausted it is gone,
                            # so the new body gets a fresh one. This is the same
                            # reset the fetch pipeline applies when the RSS
                            # payload itself changes; manual pauses survive.
                            reset_entry_task_states(
                                [entry.pk],
                                stages=["content", "summary"],
                                clear_chunks=True,
                            )

                if entry.original_content and not entry.translated_content:
                    metrics = _translate_entry_content(
                        entry=entry,
                        target_language=feed.target_language,
                        engine=feed.translator,
                        user_prompt=feed.additional_prompt,
                        attempt_id=attempt_id,
                    )
                    entry_tokens += metrics["tokens"]
                    entry_characters += metrics["characters"]
                    if metrics.get("billed_cache_keys"):
                        entry_billed_cache_keys.extend(metrics["billed_cache_keys"])
                    if entry.translated_content:
                        entry_needs_save = True

            if entry_needs_save:
                fields = [f"translated_{target_field}"]
                try:
                    with transaction.atomic():
                        entry.save(update_fields=fields)
                        if entry_tokens or entry_characters:
                            Feed.objects.filter(pk=feed.pk).update(
                                total_tokens=F("total_tokens") + entry_tokens,
                                total_characters=F("total_characters") + entry_characters,
                            )
                except Exception as save_error:
                    if _entry_was_deleted(entry.pk, save_error):
                        # The row vanished mid-run; the DB is fine, so bill
                        # the paid call and move on to the next entry.
                        if entry_tokens or entry_characters:
                            Feed.objects.filter(pk=feed.pk).update(
                                total_tokens=F("total_tokens") + entry_tokens,
                                total_characters=F("total_characters")
                                + entry_characters,
                            )
                            feed.total_tokens += entry_tokens
                            feed.total_characters += entry_characters
                        logger.warning(
                            "Entry %s was deleted during translation; skipping",
                            entry.pk,
                        )
                        continue
                    # Any other save failure aborts the feed (see handler
                    # below); the paid usage rides on the error for billing.
                    error = PersistError(
                        f"Could not persist translation for entry {entry.pk}: {save_error}"
                    )
                    error.tokens_used = entry_tokens
                    error.characters_used = entry_characters
                    if entry_billed_cache_keys:
                        error.billed_cache_keys = tuple(
                            dict.fromkeys(entry_billed_cache_keys)
                        )
                    raise error from save_error
                record_entry_stage_success(entry, target_field)
                feed.total_tokens += entry_tokens
                feed.total_characters += entry_characters
                total_tokens += entry_tokens
                total_characters += entry_characters
                saved_entries += 1
        except PERSISTENCE_ERRORS as e:
            # The paid result could not be saved; further entries would hit
            # the same wall, so stop this feed instead of paying for more.
            record_spent_tokens(feed, e)
            logger.error(
                f"Aborting translation for feed {feed.name} at entry {entry.link}: {e}"
            )
            append_log(
                feed,
                f"{timezone.now()} Persistence failure, translation aborted at entry {entry.pk}: {e}<br>",
            )
            feed.translation_status = False
            break
        except Exception as e:
            record_spent_tokens(feed, e)
            est_tokens = 0
            if is_timeout_error(e):
                est_tokens = getattr(e, "estimated_unbilled_tokens", 0)
                if not est_tokens:
                    source_text = (
                        entry.original_title
                        if target_field == "title"
                        else entry.original_content
                    )
                    try:
                        est_tokens = text_handler.get_token_count(source_text or "")
                    except Exception:
                        est_tokens = 0
            state = record_entry_stage_failure(
                entry,
                target_field,
                e,
                estimated_input_tokens=est_tokens,
            )
            logger.error(
                "Error processing entry %s (%s) stage=%s attempt_id=%s error_type=%s "
                "attempts=%s status=%s next_retry_at=%s: %s",
                entry.pk,
                entry.link,
                target_field,
                attempt_id,
                state.last_error_type if state else "unknown",
                state.attempt_count if state else None,
                state.status if state else None,
                state.next_retry_at if state else None,
                str(e),
            )
            append_log(
                feed,
                f"{timezone.now()} Error processing entry {entry.link}: {str(e)}<br>",
            )
            feed.translation_status = False

    logger.info(
        f"Translation completed. Tokens: {total_tokens}, Chars: {total_characters}"
    )
    return saved_entries


def _translate_entry_title(
    entry: Entry,
    target_language: str,
    engine: Agent,
    user_prompt: str = None,
    attempt_id: str | None = None,
) -> dict:
    """Translate entry title; the result is set on ``entry.translated_title``."""
    if entry.translated_title or not (entry.original_title or "").strip():
        return {"tokens": 0, "characters": 0}

    logger.debug("[Title] Translating title")
    chunk_cache_context = {
        "entry_id": entry.pk,
        "stage": "title",
        "target_language": target_language,
    }
    if attempt_id:
        chunk_cache_context["attempt_id"] = attempt_id
    result = auto_retry(
        engine.translate,
        max_retries=3,
        require_text=True,
        text=entry.original_title,
        target_language=target_language,
        text_type="title",
        user_prompt=user_prompt,
        chunk_cache_context=chunk_cache_context,
    )

    translated_title = result.get("text")
    total_tokens = result.get("tokens", 0)
    total_characters = result.get("characters", 0)
    billed_cache_keys = tuple(result.get("billed_cache_keys") or ())
    reason = title_rejection_reason(
        entry.original_title, translated_title, target_language
    )
    if reason:
        # Raised outside auto_retry on purpose: the same title would get
        # the same kind of answer, so the next try waits for the backoff.
        error = InvalidTranslationError(
            f"Rejected title translation ({reason}, "
            f"{len(translated_title)} chars): {translated_title[:300]}"
        )
        error.tokens_used = total_tokens
        error.characters_used = total_characters
        if billed_cache_keys:
            error.billed_cache_keys = billed_cache_keys
        raise error
    entry.translated_title = translated_title or None

    metrics = {"tokens": total_tokens, "characters": total_characters}
    if billed_cache_keys:
        metrics["billed_cache_keys"] = billed_cache_keys
    return metrics


def _translate_entry_content(
    entry: Entry,
    target_language: str,
    engine: Agent,
    user_prompt: str = None,
    attempt_id: str | None = None,
) -> dict:
    """Translate entry content; the result is set on ``entry.translated_content``."""
    if entry.translated_content:
        return {"tokens": 0, "characters": 0}

    soup = BeautifulSoup(entry.original_content, "lxml")

    # Add notranslate class to elements that shouldn't be translated
    for element in soup.find_all(string=True):
        if not element.get_text(strip=True):
            continue
        if text_handler.should_skip(element):
            parent = element.parent
            if parent is not None:
                existing = parent.get("class")
                classes = (
                    existing.split()
                    if isinstance(existing, str)
                    else list(existing or [])
                )
                if "notranslate" not in classes:
                    classes.append("notranslate")
                parent.attrs.update({"class": classes, "translate": "no"})

    processed_html = str(soup)

    chunk_cache_context = {
        "entry_id": entry.pk,
        "stage": "content",
        "target_language": target_language,
    }
    if attempt_id:
        chunk_cache_context["attempt_id"] = attempt_id

    # Perform translation
    result = auto_retry(
        func=engine.translate,
        max_retries=3,
        require_text=True,
        text=processed_html,
        target_language=target_language,
        text_type="content",
        user_prompt=user_prompt,
        chunk_cache_context=chunk_cache_context,
    )

    translated_content = result.get("text")
    logger.info(f"Translated content: {translated_content[:100]}")
    entry.translated_content = translated_content or None
    billed_cache_keys = tuple(result.get("billed_cache_keys") or ())

    metrics = {
        "tokens": result.get("tokens", 0),
        "characters": result.get("characters", 0),
    }
    if billed_cache_keys:
        metrics["billed_cache_keys"] = billed_cache_keys
    return metrics


_WORD = re.compile(r"[^\W\d_]+")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_UNSPACED_SCRIPT = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
# Below this many terms the feed item says too little to judge a page by.
ARTICLE_MIN_WITNESS_TERMS = 8
ARTICLE_MIN_WITNESS_OVERLAP = 0.3
ARTICLE_MIN_TITLE_TERMS = 4
ARTICLE_MIN_TITLE_OVERLAP = 0.75


def _terms(html: str) -> set:
    text = BeautifulSoup(html or "", "lxml").get_text(" ").lower()
    # An address is not vocabulary: the page it points to never spells out
    # its own host and path.
    text = _URL.sub(" ", text)
    terms = set()
    for word in _WORD.findall(text):
        if _UNSPACED_SCRIPT.search(word):
            terms.update(word[i : i + 2] for i in range(len(word) - 1))
        elif len(word) >= 4:
            terms.add(word)
    return terms


def _article_matches_entry(entry: Entry, article_html: str) -> bool:
    """False when the extracted page text shares almost no vocabulary with
    the feed item it is supposed to be the full text of.

    The feed's own title and body are the only independent description of
    the article we have; an extractor that picked a sidebar or a site blurb
    returns text that ignores them. A heuristic: it can be wrong both ways.
    """
    article = _terms(article_html)
    title = _terms(f"<p>{entry.original_title or ''}</p>")
    # An aggregator's body is its own boilerplate ("Comments", "Points"),
    # which no linked page repeats: a title the page carries is enough.
    if (
        len(title) >= ARTICLE_MIN_TITLE_TERMS
        and len(title & article) / len(title) >= ARTICLE_MIN_TITLE_OVERLAP
    ):
        return True
    witness = title | _terms(
        f"{entry.original_content or ''} {entry.original_summary or ''}"
    )
    if len(witness) < ARTICLE_MIN_WITNESS_TERMS:
        return True
    return len(witness & article) / len(witness) >= ARTICLE_MIN_WITNESS_OVERLAP


def _download_article(link: str, user_agent: str):
    """Download and parse one article with an explicit User-Agent."""
    config = newspaper.Config()
    config.browser_user_agent = user_agent
    article = newspaper.Article(link, config=config)
    article.download()
    article.parse()
    return article


def _fetch_article_content(link: str) -> str:
    """Fetch the full article as HTML; "" when it cannot be fetched."""
    try:
        user_agent = get_fetch_user_agent()
        try:
            article = _download_article(link, user_agent)
        except Exception:
            # A WAF (e.g. Cloudflare) may block browser-like UAs: retry once
            # with the plain HTTP-client UA, mirroring the feed fetch fallback.
            if user_agent == FALLBACK_USER_AGENT:
                raise
            logger.warning(
                "Article download failed for %s, retrying with fallback UA", link
            )
            article = _download_article(link, FALLBACK_USER_AGENT)
        return mistune.html(article.text)
    except Exception as e:
        logger.error(f"Article fetch failed: {link}: {str(e)}")
        return ""
