import logging
from django.db import close_old_connections, transaction
from django.utils import timezone

from core.models.digest import Digest
from core.models.entry import Entry
from utils.text_handler import get_token_count
from config import settings
from core.cache import cache_digest
from core.models.filter import bump_cache_version
from core.tasks.utils import (
    PERSISTENCE_ERRORS,
    add_tokens,
    append_log,
    record_entry_stage_success,
    record_spent_tokens,
)

logger = logging.getLogger(__name__)
_DIGEST_LOG_MAX_BYTES = 4096


def digest_entry_link(slug: str, entry_id: int) -> str:
    """Public page of one digest entry (see core.views.digest_view)."""
    return f"{settings.SITE_URL.rstrip('/')}/rss/digest/view/{slug}/{entry_id}"


class DigestGenerator:
    """
    AI-powered digest content generator.

    Processes articles from specified tags and generates comprehensive
    daily/weekly briefings using OpenAI agents.
    """

    def __init__(self, digest: Digest):
        self.digest = digest
        self.articles = []
        self._snapshot_entries = None

    def prepare_articles(self):
        """
        Fetch and prepare articles for digest generation.

        Returns:
            list: Processed article data
        """
        logger.info(f"Preparing articles for digest '{self.digest.name}'")
        # Reuse the entry snapshot captured at the start of generate() so
        # summary preparation and digest rendering operate on the exact same
        # entries. Direct callers still fall back to a live query.
        if self._snapshot_entries is not None:
            articles = self._snapshot_entries
        else:
            articles = self.digest.get_articles_for_digest()

        self.articles = [
            {
                "title": entry.original_title or entry.translated_title or "No title",
                "link": entry.link,
                "summary": entry.ai_summary or "",
                "published": entry.pubdate,
                "author": entry.author or "Unknown",
            }
            for entry in articles
        ]
        return self.articles

    def build_prompt(self):
        """
        Build AI prompt with article data.

        Returns:
            tuple: (articles_list, system_prompt, url_mapping) - 分离的文章内容、系统提示和URL映射
        """
        logger.info(f"Building prompt for digest '{self.digest.name}'")
        # Prepare articles text with URL optimization
        articles_list = []
        url_mapping = {}  # 存储占位符到真实URL的映射

        for i, article in enumerate(self.articles, 1):
            # 使用markdown格式的占位符，让AI更容易保留
            url_placeholder = f"LINK_{i}"
            url_mapping[url_placeholder] = article["link"]

            articles_list.append(f"""
Original Title: {article["title"]}
Author: {article["author"]}
Link: {url_placeholder}
Published: {article["published"]}
Summary: {article["summary"]}
""")

        # Replace placeholders in the whole system prompt (the digest's own
        # prompt included, as its help text promises), not only in the
        # appended output format.
        system_prompt = (
            (self.digest.prompt + settings.output_format_for_digest_prompt)
            .replace("{digest_name}", self.digest.name)
            .replace("{date}", timezone.localdate().strftime("%Y-%m-%d"))
            .replace("{target_language}", self.digest.target_language)
            .replace("{description}", self.digest.description)
        )

        # 计算token消耗，如果超出限制，则进行分块
        safe_tokens = self.digest.summarizer.max_tokens * 0.65
        available_tokens = safe_tokens - get_token_count(system_prompt)  # 预留给输出

        articles: list[str] = self._chunk_articles_by_token_limit(
            articles_list, available_tokens
        )
        return articles, system_prompt, url_mapping

    def generate(self, force: bool = False):
        """
        Generate digest content using AI.

        Returns:
            dict: Generation result with success status and content
        """
        logger.info(f"Generating digest '{self.digest.name}'")
        close_old_connections()
        # Pin the window upper bound once and snapshot the candidate
        # entries so summary preparation and digest rendering operate on
        # the exact same set (no mid-run window drift or empty summaries).
        now = timezone.now()
        try:
            snapshot_entries = list(
                self.digest.get_articles_for_digest(end_date=now, force=force)
            )
            self._snapshot_entries = snapshot_entries
            failed_entry_ids = _ensure_entries_have_summaries(
                self.digest, articles=snapshot_entries
            )
            if failed_entry_ids:
                # Never publish a digest built on missing summaries.
                raise RuntimeError(f"Summaries failed for entries {failed_entry_ids}")

            self.prepare_articles()

            if not self.articles:
                local_now = timezone.localtime(now)
                append_log(
                    self.digest,
                    f"{local_now.strftime('%Y-%m-%d %H:%M:%S')} No articles were found within the specified range.\n",
                    max_bytes=_DIGEST_LOG_MAX_BYTES,
                )
                self.digest.status = False
                return {"success": False, "error": "No articles were found within the specified range."}

            # Build prompt - 分离文章内容、系统提示和URL映射
            articles_list, system_prompt, url_mapping = self.build_prompt()

            # Call AI agent
            logger.info(f"Calling AI agent for digest '{self.digest.name}'")
            logger.info(f"Total articles to digest: {len(articles_list)}")
            digests_list = []
            final_digest = ""
            for articles_text in articles_list:
                logger.info("Digesting article")
                result = self.digest.summarizer.digester(
                    text=articles_text,  # 合并后的多篇文章内容
                    system_prompt=system_prompt,  # 处理指令
                    digest_name=self.digest.name,
                    date=now.strftime("%Y-%m-%d"),
                )

                if result.get("text"):
                    logger.info("Digested article")
                    digests_list.append(result["text"])
                else:
                    logger.warning("Failed to digest article")
                self.digest.total_tokens += result.get("tokens", 0)

            if not digests_list:
                raise RuntimeError("All digest chunks failed to produce content")

            if len(digests_list) > 1:
                logger.info(
                    f"Final digest has {len(digests_list)} digests, need to merge to one digest"
                )
                # TODO: 是否还需要再次调用summarizer来合并总结 或者 直接合并digests_list
                result = self.digest.summarizer.digester(
                    text="\n".join(digests_list),
                    system_prompt=system_prompt,
                    digest_name=self.digest.name,
                    date=now.strftime("%Y-%m-%d"),
                )
                self.digest.total_tokens += result.get("tokens", 0)
                if result.get("text"):
                    logger.info("Merged digest")
                    final_digest = result["text"]
                else:
                    logger.warning("Failed to merge digest")
            else:
                final_digest = digests_list[0]

            if not final_digest.strip():
                raise RuntimeError("Digest merge produced empty content")

            for placeholder, real_url in url_mapping.items():
                placeholder = f"({placeholder})"
                real_url = f"({real_url})"
                if placeholder in final_digest:
                    final_digest = final_digest.replace(placeholder, real_url)
                    logger.info(f"Replaced placeholder {placeholder} with URL")

            # 获取/创建 Digest 专用 Feed
            digest_feed = self.digest.get_digest_feed()

            # 创建一条新的摘要 Entry
            # The permalink needs the entry id, so the link is written in a
            # second step. Both writes commit together: if the second one
            # fails, no entry with an empty link is left behind.
            with transaction.atomic():
                entry = Entry.objects.create(
                    feed=digest_feed,
                    link="",
                    author=self.digest.name or "Digest",
                    pubdate=now,
                    updated=now,
                    guid=f"digest:{self.digest.id}:{int(now.timestamp())}",
                    original_title=f"{self.digest.name} | {timezone.localtime(now).strftime('%Y-%m-%d %H:%M')}",
                    translated_title=None,
                    original_content=None,
                    translated_content=None,
                    original_summary=None,
                    ai_summary=final_digest,
                )
                entry.link = digest_entry_link(self.digest.slug, entry.pk)
                entry.save(update_fields=["link"])

            # Advance last_generated only after the digest Entry is persisted,
            # so a DB error during creation never skips the window via finally.
            self.digest.last_generated = now
            self.digest.status = True  # Set status to success
            # A fresh entry was written: bump the version so the cache_digest
            # warm-up below rebuilds instead of hitting the stale cached feed.
            bump_cache_version("digest", self.digest.pk)
            try:
                cache_digest(self.digest.slug, "xml")
                cache_digest(self.digest.slug, "json")
            except Exception as cache_error:
                # The digest Entry is already persisted and the old cache was
                # invalidated above; a warm-up failure shouldn't mark the
                # generation itself as failed.
                logger.warning(
                    "Failed to warm digest cache for %s: %s",
                    self.digest.slug,
                    cache_error,
                )
            local_now = timezone.localtime(now)
            append_log(
                self.digest,
                f"{local_now.strftime('%Y-%m-%d %H:%M:%S')} Digest generation successful for {self.digest.name}\n",
                max_bytes=_DIGEST_LOG_MAX_BYTES,
            )
            return {
                "success": True,
                "entry_id": entry.id,
            }
        except Exception as e:
            logger.error(f"Digest generation failed for {self.digest.name}: {e}")
            # A failed digester call may still have paid for chunks/attempts.
            self.digest.total_tokens += getattr(e, "tokens_used", 0)
            local_now = timezone.localtime(now)
            append_log(
                self.digest,
                f"{local_now.strftime('%Y-%m-%d %H:%M:%S')} Digest generation failed for {self.digest.name}: {e}\n",
                max_bytes=_DIGEST_LOG_MAX_BYTES,
            )
            # Mark status as failed
            self.digest.status = False
            return {"success": False, "error": str(e)}
        finally:
            self._snapshot_entries = None
            # Generation takes minutes: write back only what it produced so a
            # concurrent admin edit (prompt, tags, ...) is not overwritten.
            try:
                self.digest.save(
                    update_fields=[
                        "status",
                        "last_generated",
                        "log",
                        "total_tokens",
                        "updated_at",
                    ]
                )
            finally:
                close_old_connections()

    def _chunk_articles_by_token_limit(
        self, articles_list: list[str], max_tokens
    ) -> list[str]:
        """
        Split articles text into chunks.
        Returns [articles_text, articles_text, ...] where each articles_text is <= max_tokens
        """
        logger.info(f"Chunking articles for digest '{self.digest.name}'")
        # 都是 AI summary，通常不会很长；按 token 限制合并为若干块
        chunks: list[str] = []
        current_chunk: str = ""
        current_tokens: int = 0
        max_tokens = int(max_tokens) if max_tokens else 0
        logger.info(
            f"Total articles to chunk: {len(articles_list)}; token limit per chunk: {max_tokens}"
        )
        for articles_text in articles_list:
            article_tokens = get_token_count(articles_text)
            if (
                current_chunk
                and current_tokens + article_tokens > max_tokens
                and max_tokens > 0
            ):
                # 关闭当前块，开启新块
                chunks.append(current_chunk)
                current_chunk = articles_text
                current_tokens = article_tokens
                logger.debug("Started a new chunk due to token limit")
            else:
                # 追加到当前块
                if current_chunk:
                    current_chunk += "\n" + articles_text
                    current_tokens += article_tokens
                else:
                    current_chunk = articles_text
                    current_tokens = article_tokens
        # 收尾，把最后的块加入
        if current_chunk:
            chunks.append(current_chunk)
        logger.info(f"Total chunks produced: {len(chunks)}")
        return chunks


def _ensure_entries_have_summaries(digest: Digest, articles=None):
    """
    Ensure all entries that will be included in the digest have AI summaries.

    This is a critical dependency - digest quality depends on having proper AI summaries
    for all entries. Without this, the digest would use fallback content which is
    much lower quality.

    Only processes articles within the digest's days_range to avoid unnecessary work.

    Args:
        digest: The Digest instance
        articles: Optional pre-fetched iterable of Entry objects to summarize

    Returns:
        list[int]: IDs of entries whose summary failed (left as ai_summary=None).
    """
    from core.tasks.summarize_feeds import _summarize_entry

    # Get articles for digest within the specified days_range
    if articles is None:
        all_articles = list(digest.get_articles_for_digest())
    else:
        all_articles = list(articles)

    if not all_articles:
        logger.info(f"No articles found for digest '{digest.name}'")
        return []

    # Filter entries that need summaries - prioritize existing ai_summary
    entries_without_summary = [
        entry
        for entry in all_articles
        if not (entry.ai_summary or "").strip()
    ]

    if not entries_without_summary:
        logger.info(f"All entries for digest '{digest.name}' already have AI summaries")
        return []

    logger.info(
        f"Found {len(entries_without_summary)} entries without AI summaries. Generating summaries..."
    )

    # Checkpoint after EVERY entry: a crash must not lose already-paid
    # summaries, and tokens belong to whichever agent actually produced them
    # (feed's summarizer or digest's fallback).
    failed_entry_ids = []

    for idx, entry in enumerate(entries_without_summary):
        # Determine which summarizer to use
        if entry.feed.summarizer:
            summarizer = entry.feed.summarizer
            target_language = entry.feed.target_language
            summary_detail = entry.feed.summary_detail or 0.0
            token_owner = entry.feed
        elif digest.summarizer:
            # Use digest's summarizer as fallback
            summarizer = digest.summarizer
            target_language = digest.target_language
            summary_detail = 0.0  # Default detail level for digest fallback
            token_owner = digest
            logger.info(
                f"Using digest summarizer for entry '{entry.original_title}' "
                f"from feed '{entry.feed.name}' that doesn't have its own summarizer"
            )
        else:
            logger.warning(
                f"Entry '{entry.original_title}' from feed '{entry.feed.name}' "
                f"has no summarizer and digest has no fallback summarizer"
            )
            continue

        logger.info(
            f"[{idx + 1}/{len(entries_without_summary)}] Processing: {entry.original_title}"
        )
        try:
            billed_cache_keys: list[str] = []
            summary, entry_tokens = _summarize_entry(
                entry=entry,
                summarizer=summarizer,
                target_language=target_language,
                min_chunk_size=summarizer.min_size(),
                max_chunk_size=summarizer.max_size(),
                summarize_recursively=True,
                max_context_chunks=4,
                max_context_tokens=summarizer.max_tokens or 0,
                chunk_delimiter=".",
                max_chunks_per_entry=20,
                summary_detail=summary_detail,
                billed_cache_keys_out=billed_cache_keys,
            )

            entry.ai_summary = summary
            try:
                with transaction.atomic():
                    entry.save(update_fields=["ai_summary"])
                    add_tokens(token_owner, entry_tokens)
            except PERSISTENCE_ERRORS as save_error:
                # Nothing was committed; carry the paid usage so the handler
                # below can still bill it.
                save_error.tokens_used = entry_tokens
                if billed_cache_keys:
                    save_error.billed_cache_keys = tuple(
                        dict.fromkeys(billed_cache_keys)
                    )
                raise
            record_entry_stage_success(entry, "summary")

            logger.info(
                f"Completed summary for '{entry.original_title}' - Tokens: {entry_tokens}"
            )
        except PERSISTENCE_ERRORS as e:
            # The summary was generated but could not be saved; further
            # entries would fail the same way, so stop paying for more.
            record_spent_tokens(token_owner, e)
            logger.error(
                f"Aborting digest summaries at entry '{entry.original_title}': {e}"
            )
            append_log(
                digest,
                f"Persistence failure, aborted at entry '{entry.original_title}': {e}\n",
                max_bytes=_DIGEST_LOG_MAX_BYTES,
            )
            failed_entry_ids.append(entry.pk)
            break
        except Exception as e:
            record_spent_tokens(token_owner, e)
            logger.error(
                f"Error generating summary for entry '{entry.original_title}': {e}"
            )
            append_log(
                digest,
                f"Error generating summary for entry '{entry.original_title}': {e}\n",
                max_bytes=_DIGEST_LOG_MAX_BYTES,
            )
            # Leave ai_summary empty so the entry is retried next time.
            failed_entry_ids.append(entry.pk)

    return failed_entry_ids
