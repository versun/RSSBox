# Remove entries greater than feed.max_posts

import fcntl
import os
import sys
import time
import logging
from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone
from core.models import Feed, TranslationChunkCache

def _current_time() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Clean up entries by removing those beyond each feed's max_posts limit"

    def handle(self, *args, **options):
        lock_file_path = "/tmp/cleanup_entries.lock"

        # Kernel-managed flock: released automatically on process exit (even on
        # crash/OOM/container stop), so it can never go stale (see issue #161).
        # Open without truncating: a competing run must not wipe the PID
        # written by the process that holds the lock.
        with open(lock_file_path, "a") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.stdout.write(
                    self.style.WARNING(
                        f"{_current_time()}: Cleanup process is already running. Exiting."
                    )
                )
                sys.exit(0)

            # Record the holder PID for debugging only; the flock itself is the lock.
            lock_file.truncate(0)
            lock_file.seek(0)
            lock_file.write(str(os.getpid()))
            lock_file.flush()

            try:
                cleanup_all_feeds()
                self.stdout.write(
                    self.style.SUCCESS(
                        f"{_current_time()}: Successfully cleaned up all feeds"
                    )
                )
            except Exception as e:
                logger.exception(f"Command cleanup_entries failed: {str(e)}")
                self.stderr.write(self.style.ERROR(f"Error: {str(e)}"))
                sys.exit(1)


def cleanup_feed_entries(feed: Feed):
    """Remove entries beyond the feed's max_posts limit"""
    try:
        close_old_connections()

        if feed.max_posts < 0:
            # A negative limit is a misconfiguration, not a request to empty
            # the feed: deleting every row would wipe the paid translations
            # stored on them. Skip and let the admin fix the value.
            logger.warning(
                f"Skipping cleanup for {feed.name}: negative max_posts "
                f"({feed.max_posts})"
            )
            return

        total_entries = feed.entries.count()
        if total_entries <= feed.max_posts:
            return

        # Get IDs of entries to keep: the same window display, summary and
        # translation use (-pubdate). Keeping by -id instead could delete
        # still-pending entries that are newer by pubdate (e.g. a back-
        # filled item with a recent date but low id). -id is only the
        # deterministic tie-breaker.
        keep_ids = list(
            feed.entries.order_by("-pubdate", "-id").values_list("id", flat=True)[
                : feed.max_posts
            ]
        )

        # Delete older entries
        deleted_count = feed.entries.exclude(id__in=keep_ids).delete()[0]
        logger.info(
            f"Cleaned {deleted_count} entries from {feed.name} "
            f"(kept {len(keep_ids)}/{total_entries})"
        )
    except Exception as e:
        logger.exception(f"Error cleaning feed {feed.name}: {str(e)}")
    finally:
        close_old_connections()


def cleanup_all_feeds():
    """Clean up entries for all feeds"""
    try:
        # Replace iterator with list to avoid connection issues
        feeds = list(Feed.objects.all())
        total_feeds = len(feeds)
        processed = 0

        for feed in feeds:
            processed += 1
            cleanup_feed_entries(feed)

            if processed % 10 == 0:
                logger.info(
                    f"{_current_time()}: Processing feed {processed}/{total_feeds}"
                )
                close_old_connections()  # Close connections after processing batch

        logger.info(f"{_current_time()}: Completed cleanup for {total_feeds} feeds")

        # Also prune expired chunk translation caches so orphaned rows never accumulate.
        ttl = getattr(settings, "CHUNK_CACHE_TTL_SECONDS", 60 * 60 * 72)
        cutoff = timezone.now() - timedelta(seconds=ttl)
        pruned, _ = TranslationChunkCache.objects.filter(created_at__lt=cutoff).delete()
        if pruned:
            logger.info("Pruned %s expired TranslationChunkCache rows", pruned)
    except Exception as e:
        logger.exception("cleanup_all_feeds failed: %s", str(e))
        raise
