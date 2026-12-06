import fcntl
import os
from unittest.mock import patch, Mock, call, mock_open
from argparse import ArgumentParser

from django.test import SimpleTestCase

from core.management.commands import feed_updater as cmd


class UpdateFeedsHandleTests(SimpleTestCase):
    """Tests for `Command.handle` function covering edge cases."""

    def setUp(self):
        """Set up test data."""
        self.command = cmd.Command()
        self.valid_frequencies = [
            "5 min",
            "15 min",
            "30 min",
            "hourly",
            "daily",
            "weekly",
        ]
        self.frequency_to_lock = {
            "5 min": "/tmp/update_feeds_5_min.lock",
            "15 min": "/tmp/update_feeds_15_min.lock",
            "30 min": "/tmp/update_feeds_30_min.lock",
            "hourly": "/tmp/update_feeds_hourly.lock",
            "daily": "/tmp/update_feeds_daily.lock",
            "weekly": "/tmp/update_feeds_weekly.lock",
        }

    def test_handle_invalid_frequency(self):
        """Invalid frequency string should raise SystemExit(1)."""
        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            with self.assertRaises(SystemExit) as ctx:
                self.command.handle(frequency="2 hours")
            self.assertEqual(ctx.exception.code, 1)

    def test_handle_no_frequency_provided(self):
        """When no frequency is provided, should exit with code 1."""
        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            with self.assertRaises(SystemExit) as ctx:
                self.command.handle(frequency=None)
            self.assertEqual(ctx.exception.code, 1)

    @patch("core.management.commands.feed_updater.fcntl")
    @patch("core.management.commands.feed_updater.open", new_callable=mock_open)
    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_handle_lock_held_by_another_process(
        self, mock_update, mock_open_file, mock_fcntl
    ):
        """When another process holds the flock, exit with code 0 and do not proceed."""
        mock_fcntl.flock.side_effect = BlockingIOError()

        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            with self.assertRaises(SystemExit) as ctx:
                self.command.handle(frequency="5 min")
            self.assertEqual(ctx.exception.code, 0)

        mock_update.assert_not_called()

    @patch("core.management.commands.feed_updater.fcntl")
    @patch("core.management.commands.feed_updater.open", new_callable=mock_open)
    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_handle_happy_path(self, mock_update, mock_open_file, mock_fcntl):
        """Valid frequency with a free lock acquires the flock and proceeds."""
        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            self.command.handle(frequency="5 min")

        mock_fcntl.flock.assert_called_once()
        mock_update.assert_called_once_with(simple_update_frequency="5 min")

    def test_handle_all_valid_frequencies(self):
        """Test that all valid frequencies are accepted."""
        for frequency in self.valid_frequencies:
            with self.subTest(frequency=frequency):
                with (
                    patch("core.management.commands.feed_updater.fcntl"),
                    patch(
                        "core.management.commands.feed_updater.open",
                        new_callable=mock_open,
                    ),
                    patch(
                        "core.management.commands.feed_updater.update_feeds_for_frequency"
                    ) as mock_update,
                ):
                    # Mock stdout and stderr for the command instance
                    with (
                        patch.object(self.command, "stdout"),
                        patch.object(self.command, "stderr"),
                    ):
                        self.command.handle(frequency=frequency)
                    mock_update.assert_called_once_with(
                        simple_update_frequency=frequency
                    )

    @patch("core.management.commands.feed_updater.fcntl")
    @patch("core.management.commands.feed_updater.open", new_callable=mock_open)
    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_handle_exception_during_update(
        self, mock_update, mock_open_file, mock_fcntl
    ):
        """Test exception handling during update_feeds_for_frequency."""
        mock_update.side_effect = Exception("Update failed")

        # Mock stdout and stderr for the command instance
        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            with self.assertRaises(SystemExit) as ctx:
                self.command.handle(frequency="5 min")

        self.assertEqual(ctx.exception.code, 1)

    @patch("core.management.commands.feed_updater.fcntl")
    @patch("core.management.commands.feed_updater.open", new_callable=mock_open)
    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    @patch("core.management.commands.feed_updater.logger")
    def test_handle_exception_logging(
        self, mock_logger, mock_update, mock_open_file, mock_fcntl
    ):
        """Test that exceptions are properly logged."""
        mock_update.side_effect = Exception("Update failed")

        # Mock stdout and stderr for the command instance
        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            with self.assertRaises(SystemExit):
                self.command.handle(frequency="5 min")

        mock_logger.exception.assert_called_once_with(
            "Command update_feeds_for_frequency failed: Update failed"
        )

    @patch("core.management.commands.feed_updater.fcntl")
    @patch("core.management.commands.feed_updater.open", new_callable=mock_open)
    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_handle_lock_file_creation_and_content(
        self, mock_update, mock_open_file, mock_fcntl
    ):
        """Test that the lock file is opened and records the holder PID."""
        # Mock stdout and stderr for the command instance
        with patch.object(self.command, "stdout"), patch.object(self.command, "stderr"):
            with patch(
                "core.management.commands.feed_updater.os.getpid", return_value=12345
            ):
                self.command.handle(frequency="hourly")

        expected_lock_path = "/tmp/update_feeds_hourly.lock"
        mock_open_file.assert_called_once_with(expected_lock_path, "a")

        handle = mock_open_file.return_value.__enter__.return_value
        handle.write.assert_called_once_with("12345")

    def test_handle_frequency_to_lock_file_mapping(self):
        """Test that frequency strings are correctly converted to lock file names."""
        for frequency, expected_lock_path in self.frequency_to_lock.items():
            with self.subTest(frequency=frequency):
                with (
                    patch("core.management.commands.feed_updater.fcntl"),
                    patch(
                        "core.management.commands.feed_updater.open",
                        new_callable=mock_open,
                    ) as mock_open_file,
                    patch(
                        "core.management.commands.feed_updater.update_feeds_for_frequency"
                    ),
                ):
                    with (
                        patch.object(self.command, "stdout"),
                        patch.object(self.command, "stderr"),
                    ):
                        self.command.handle(frequency=frequency)
                    mock_open_file.assert_called_once_with(expected_lock_path, "a")


class UpdateFeedsLockRegressionTests(SimpleTestCase):
    """Regression tests for issue #161 using a real lock file on disk."""

    lock_path = "/tmp/update_feeds_hourly.lock"

    def tearDown(self):
        if os.path.exists(self.lock_path):
            os.remove(self.lock_path)

    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_stale_lock_file_does_not_block_update(self, mock_update):
        """A leftover lock file from a dead process must not block the next run."""
        # Simulate the stale lock left behind by a killed process (issue #161):
        # the file exists and contains a dead PID, but nobody holds the flock.
        with open(self.lock_path, "w") as f:
            f.write("999999")

        command = cmd.Command()
        with patch.object(command, "stdout"), patch.object(command, "stderr"):
            command.handle(frequency="hourly")

        mock_update.assert_called_once_with(simple_update_frequency="hourly")

    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_holder_pid_replaces_stale_lock_file_content(self, mock_update):
        """The lock holder overwrites whatever a previous run left in the file."""
        with open(self.lock_path, "w") as f:
            f.write("9999999999")
        contents = []

        def read_lock_file(**kwargs):
            with open(self.lock_path) as lock_file:
                contents.append(lock_file.read())

        mock_update.side_effect = read_lock_file

        command = cmd.Command()
        with patch.object(command, "stdout"), patch.object(command, "stderr"):
            command.handle(frequency="hourly")

        self.assertEqual(contents, [str(os.getpid())])

    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_competing_run_keeps_holder_pid(self, mock_update):
        """Regression: the lock file was opened with mode "w" before flock, so
        every competing cron run erased the PID of the process holding it."""
        with open(self.lock_path, "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder.write("4242")
            holder.flush()

            command = cmd.Command()
            with patch.object(command, "stdout"), patch.object(command, "stderr"):
                with self.assertRaises(SystemExit) as ctx:
                    command.handle(frequency="hourly")
            self.assertEqual(ctx.exception.code, 0)

            with open(self.lock_path) as f:
                self.assertEqual(f.read(), "4242")

        mock_update.assert_not_called()

    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_lock_held_by_live_process_blocks_update(self, mock_update):
        """While a live process holds the flock, the command exits without updating."""
        with open(self.lock_path, "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            command = cmd.Command()
            with patch.object(command, "stdout"), patch.object(command, "stderr"):
                with self.assertRaises(SystemExit) as ctx:
                    command.handle(frequency="hourly")
            self.assertEqual(ctx.exception.code, 0)

        mock_update.assert_not_called()

    @patch("core.management.commands.feed_updater.update_feeds_for_frequency")
    def test_lock_released_after_failed_run(self, mock_update):
        """A failed run releases the lock, so the next cron tick still runs."""
        command = cmd.Command()
        with patch.object(command, "stdout"), patch.object(command, "stderr"):
            mock_update.side_effect = Exception("boom")
            with self.assertRaises(SystemExit):
                command.handle(frequency="hourly")

            mock_update.side_effect = None
            command.handle(frequency="hourly")

        self.assertEqual(mock_update.call_count, 2)


class UpdateSingleFeedTests(SimpleTestCase):
    """Tests for update_single_feed function."""

    def setUp(self):
        """Set up test data."""
        self.mock_feed = Mock()
        self.mock_feed.name = "Test Feed"
        self.mock_feed.translate_title = False
        self.mock_feed.translate_content = False
        self.mock_feed.summary = False

    def _patch_common_mocks(self):
        """Helper method to patch common mocks."""
        patches = [
            patch("core.management.commands.feed_updater.close_old_connections"),
            patch("core.management.commands.feed_updater.handle_single_feed_fetch"),
            patch("core.management.commands.feed_updater.logger"),
        ]
        return [p.start() for p in patches]

    @patch("core.management.commands.feed_updater.close_old_connections")
    @patch("core.management.commands.feed_updater.handle_single_feed_fetch")
    @patch("core.management.commands.feed_updater.handle_feeds_translation")
    @patch("core.management.commands.feed_updater.handle_feeds_summary")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_single_feed_success_with_all_options(
        self, mock_logger, mock_summary, mock_translation, mock_fetch, mock_close_conn
    ):
        """Test successful feed update with all translation and summary options enabled."""
        self.mock_feed.translate_title = True
        self.mock_feed.translate_content = True
        self.mock_feed.summary = True
        mock_translation.side_effect = lambda feeds, target_field: setattr(
            feeds[0], "translation_status", True
        )
        mock_summary.side_effect = lambda feeds: setattr(
            feeds[0], "translation_status", True
        )

        result = cmd.update_single_feed(self.mock_feed)

        self.assertTrue(result)
        mock_close_conn.assert_called()
        mock_fetch.assert_called_once_with(self.mock_feed)

        expected_calls = [
            call([self.mock_feed], target_field="title"),
            call([self.mock_feed], target_field="content"),
        ]
        mock_translation.assert_has_calls(expected_calls)

        mock_summary.assert_called_once_with([self.mock_feed])
        mock_logger.info.assert_any_call(f"Starting feed update: {self.mock_feed.name}")
        mock_logger.info.assert_any_call(
            f"Completed feed update: {self.mock_feed.name}"
        )

    @patch("core.management.commands.feed_updater.close_old_connections")
    @patch("core.management.commands.feed_updater.handle_single_feed_fetch")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_single_feed_success_minimal_options(
        self, mock_logger, mock_fetch, mock_close_conn
    ):
        """Test successful feed update with minimal options (no translation/summary)."""
        result = cmd.update_single_feed(self.mock_feed)

        self.assertTrue(result)
        mock_fetch.assert_called_once_with(self.mock_feed)
        mock_logger.info.assert_any_call(f"Starting feed update: {self.mock_feed.name}")
        mock_logger.info.assert_any_call(
            f"Completed feed update: {self.mock_feed.name}"
        )

    def test_update_single_feed_exceptions(self):
        """Test exception handling in update_single_feed."""
        mock_close_conn, mock_fetch, mock_logger = self._patch_common_mocks()

        # Test Feed.DoesNotExist exception
        from core.models import Feed

        mock_fetch.side_effect = Feed.DoesNotExist("Feed not found")
        result = cmd.update_single_feed(self.mock_feed)
        self.assertFalse(result)
        mock_logger.error.assert_called_once_with(
            f"Feed not found: ID {self.mock_feed.name}"
        )

        # Reset mock and test general exception
        mock_fetch.reset_mock()
        mock_logger.reset_mock()
        mock_fetch.side_effect = Exception("Fetch failed")

        result = cmd.update_single_feed(self.mock_feed)
        self.assertFalse(result)
        mock_logger.exception.assert_called_once_with(
            f"Error updating feed ID {self.mock_feed.name}: Fetch failed"
        )

        mock_close_conn.assert_called()


class UpdateMultipleFeedsTests(SimpleTestCase):
    """Tests for update_multiple_feeds function."""

    def setUp(self):
        """Set up test data."""
        self.mock_feed1 = Mock()
        self.mock_feed1.name = "Feed 1"
        self.mock_feed1.slug = "feed-1"
        self.mock_feed1.tags.values_list.return_value = [1, 2]

        self.mock_feed2 = Mock()
        self.mock_feed2.name = "Feed 2"
        self.mock_feed2.slug = "feed-2"
        self.mock_feed2.tags.values_list.return_value = [2, 3]

    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_empty_list(self, mock_logger):
        """Test update_multiple_feeds with empty feed list."""
        cmd.update_multiple_feeds([])
        mock_logger.info.assert_called_once_with("No feeds to update.")

    def _create_mock_futures(self, success_count=2):
        """Helper method to create mock futures."""
        futures = []
        for i in range(success_count):
            mock_future = Mock()
            mock_future.result.return_value = True
            futures.append(mock_future)
        return futures

    def _create_mock_tags(self):
        """Helper method to create mock tags."""
        mock_tag1 = Mock(slug="tag-1")
        mock_tag2 = Mock(slug="tag-2")
        return [mock_tag1, mock_tag2]

    @patch("core.management.commands.feed_updater.task_manager")
    @patch("core.management.commands.feed_updater.wait")
    @patch("core.management.commands.feed_updater.cache_rss")
    @patch("core.management.commands.feed_updater.cache_tag")
    @patch("core.management.commands.feed_updater.Tag")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_success(
        self,
        mock_logger,
        mock_tag_model,
        mock_cache_tag,
        mock_cache_rss,
        mock_wait,
        mock_task_manager,
    ):
        """Test successful update of multiple feeds with caching."""
        feeds = [self.mock_feed1, self.mock_feed2]
        mock_futures = self._create_mock_futures(2)
        mock_task_manager.submit_task.side_effect = mock_futures
        mock_wait.return_value = (mock_futures, [])
        mock_tag_model.objects.filter.return_value = self._create_mock_tags()

        cmd.update_multiple_feeds(feeds)

        # Verify task submission
        self.assertEqual(mock_task_manager.submit_task.call_count, 2)
        mock_task_manager.submit_task.assert_any_call(
            "update_feed_feed-1", cmd.update_single_feed, self.mock_feed1
        )
        mock_task_manager.submit_task.assert_any_call(
            "update_feed_feed-2", cmd.update_single_feed, self.mock_feed2
        )

        # Verify wait call
        mock_wait.assert_called_once_with(mock_futures, timeout=1800)

        # Verify RSS caching for each feed
        expected_rss_calls = []
        for feed in feeds:
            for feed_type in ["o", "t"]:
                for format_type in ["xml", "json"]:
                    expected_rss_calls.append(
                        call(feed.slug, feed_type=feed_type, format=format_type)
                    )

        mock_cache_rss.assert_has_calls(expected_rss_calls, any_order=True)

        # Verify tag caching
        expected_tag_calls = []
        for tag in self._create_mock_tags():
            expected_tag_calls.extend(
                [
                    call(tag.slug, feed_type="o", format="xml"),
                    call(tag.slug, feed_type="t", format="xml"),
                    call(tag.slug, feed_type="t", format="json"),
                ]
            )

        mock_cache_tag.assert_has_calls(expected_tag_calls, any_order=True)

    @patch("core.management.commands.feed_updater.task_manager")
    @patch("core.management.commands.feed_updater.wait")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_timeout(
        self, mock_logger, mock_wait, mock_task_manager
    ):
        """Test update_multiple_feeds when some tasks timeout."""
        mock_future1, mock_future2 = self._create_mock_futures(2)
        mock_task_manager.submit_task.return_value = mock_future1

        # Mock timeout scenario
        mock_wait.return_value = ([], [mock_future1])

        cmd.update_multiple_feeds([self.mock_feed1])

        mock_logger.warning.assert_called_once_with(
            "Feed update timed out; 1 tasks did not complete: "
            "['Feed 1']. Waiting for remaining workers to finish."
        )

    @patch("core.management.commands.feed_updater.task_manager")
    @patch("core.management.commands.feed_updater.wait")
    @patch("core.management.commands.feed_updater.cache_rss")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_task_exception(
        self, mock_logger, mock_cache_rss, mock_wait, mock_task_manager
    ):
        """Test update_multiple_feeds when a task raises an exception."""
        mock_future = Mock()
        mock_future.result.side_effect = Exception("Task failed")
        mock_task_manager.submit_task.return_value = mock_future
        mock_wait.return_value = ([mock_future], [])

        cmd.update_multiple_feeds([self.mock_feed1])

        mock_logger.warning.assert_any_call(
            "A feed update task resulted in an exception: Task failed"
        )
        # The failed task must also surface in the aggregate warning so the
        # CLI does not report a clean success.
        mock_logger.warning.assert_any_call(
            "Feed update finished with %s failed feed(s): %s", 1, ["Feed 1"]
        )

    @patch("core.management.commands.feed_updater.task_manager")
    @patch("core.management.commands.feed_updater.wait")
    @patch("core.management.commands.feed_updater.cache_rss")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_cache_exception(
        self, mock_logger, mock_cache_rss, mock_wait, mock_task_manager
    ):
        """Test update_multiple_feeds when RSS caching fails."""
        mock_future = Mock()
        mock_task_manager.submit_task.return_value = mock_future
        mock_wait.return_value = ([mock_future], [])

        # First cache call succeeds, second fails
        mock_cache_rss.side_effect = [None, Exception("Cache failed"), None, None]

        with patch(
            "core.management.commands.feed_updater.time.time", return_value=1234567890
        ):
            cmd.update_multiple_feeds([self.mock_feed1])

        mock_logger.error.assert_called_with(
            f"1234567890: Failed to cache RSS for {self.mock_feed1.slug}: Cache failed"
        )

    @patch("core.management.commands.feed_updater.task_manager")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_general_exception(
        self, mock_logger, mock_task_manager
    ):
        """Test update_multiple_feeds when a general exception occurs."""
        mock_task_manager.submit_task.side_effect = Exception("General error")

        cmd.update_multiple_feeds([self.mock_feed1])

        mock_logger.exception.assert_called_once_with(
            "Command update_multiple_feeds failed: %s", "General error"
        )

    @patch("core.management.commands.feed_updater.task_manager")
    @patch("core.management.commands.feed_updater.wait")
    @patch("core.management.commands.feed_updater.cache_rss")
    @patch("core.management.commands.feed_updater.cache_tag")
    @patch("core.management.commands.feed_updater.Tag")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_multiple_feeds_cache_tag_exception(
        self,
        mock_logger,
        mock_tag_model,
        mock_cache_tag,
        mock_cache_rss,
        mock_wait,
        mock_task_manager,
    ):
        """Test update_multiple_feeds when tag caching fails."""
        mock_future = Mock()
        mock_task_manager.submit_task.return_value = mock_future
        mock_wait.return_value = ([mock_future], [])

        # Mock tags
        mock_tag1 = Mock(slug="tech-news")
        mock_tag2 = Mock(slug="ai-updates")
        mock_tag_model.objects.filter.return_value = [mock_tag1, mock_tag2]

        # RSS caching succeeds, but tag caching fails for second tag
        mock_cache_tag.side_effect = [
            None,  # tag1: cache_tag(tech-news, feed_type="o", format="xml")
            None,  # tag1: cache_tag(tech-news, feed_type="t", format="xml")
            None,  # tag1: cache_tag(tech-news, feed_type="t", format="json")
            Exception(
                "Tag cache failed"
            ),  # tag2: cache_tag(ai-updates, feed_type="o", format="xml") fails
        ]

        cmd.update_multiple_feeds([self.mock_feed1])

        mock_logger.error.assert_called_with(
            f"Failed to cache tag {mock_tag2.slug}: Tag cache failed"
        )


class UpdateFeedsForFrequencyTests(SimpleTestCase):
    """Tests for update_feeds_for_frequency function."""

    def setUp(self):
        """Set up test data."""
        self.frequency_mapping = {
            "5 min": 5,
            "15 min": 15,
            "30 min": 30,
            "hourly": 60,
            "daily": 1440,
            "weekly": 10080,
        }

    @patch("core.management.commands.feed_updater.Feed")
    @patch("core.management.commands.feed_updater.update_multiple_feeds")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_feeds_for_frequency_success(
        self, mock_logger, mock_update_multiple, mock_feed_model
    ):
        """Test successful update_feeds_for_frequency call."""
        mock_feed1, mock_feed2 = Mock(), Mock()
        mock_feeds_iterator = iter([mock_feed1, mock_feed2])

        mock_feed_model.objects.filter.return_value.iterator.return_value = (
            mock_feeds_iterator
        )

        with patch(
            "core.management.commands.feed_updater._current_time",
            return_value="2024-01-01 12:00:00",
        ):
            cmd.update_feeds_for_frequency("hourly")

        mock_feed_model.objects.filter.assert_called_once_with(update_frequency=60)
        mock_logger.info.assert_called_once_with(
            "2024-01-01 12:00:00: Start update feeds for frequency: hourly, feeds count: 2"
        )
        mock_update_multiple.assert_called_once()
        args = mock_update_multiple.call_args[0][0]
        self.assertEqual(len(args), 2)

    @patch("core.management.commands.feed_updater.logger")
    def test_update_feeds_for_frequency_invalid_frequency(self, mock_logger):
        """Test update_feeds_for_frequency with invalid frequency."""
        cmd.update_feeds_for_frequency("invalid")
        mock_logger.error.assert_called_once_with("Invalid frequency: invalid")

    @patch("core.management.commands.feed_updater.Feed")
    @patch("core.management.commands.feed_updater.update_multiple_feeds")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_feeds_for_frequency_exception(
        self, mock_logger, mock_update_multiple, mock_feed_model
    ):
        """Test update_feeds_for_frequency when an exception occurs."""
        mock_feed_model.objects.filter.side_effect = Exception("Database error")

        with patch(
            "core.management.commands.feed_updater._current_time",
            return_value="2024-01-01 12:00:00",
        ):
            cmd.update_feeds_for_frequency("daily")

        mock_logger.exception.assert_called_once_with(
            "2024-01-01 12:00:00: Command update_feeds_for_frequency daily: Database error"
        )

    @patch("core.management.commands.feed_updater.Feed")
    @patch("core.management.commands.feed_updater.update_multiple_feeds")
    @patch("core.management.commands.feed_updater.logger")
    def test_update_feeds_for_frequency_all_frequencies(
        self, mock_logger, mock_update_multiple, mock_feed_model
    ):
        """Test update_feeds_for_frequency with all valid frequencies."""
        mock_feed_model.objects.filter.return_value.iterator.return_value = iter([])

        for frequency, expected_value in self.frequency_mapping.items():
            with self.subTest(frequency=frequency):
                mock_feed_model.reset_mock()
                cmd.update_feeds_for_frequency(frequency)
                mock_feed_model.objects.filter.assert_called_once_with(
                    update_frequency=expected_value
                )


class AddArgumentsTests(SimpleTestCase):
    """Tests for `Command.add_arguments` method."""

    def setUp(self):
        """Set up test data."""
        self.command = cmd.Command()
        self.parser = ArgumentParser()
        self.valid_frequencies = [
            "5 min",
            "15 min",
            "30 min",
            "hourly",
            "daily",
            "weekly",
        ]

    def test_add_arguments_adds_frequency_parameter(self):
        """Test that add_arguments correctly adds the --frequency parameter."""
        self.command.add_arguments(self.parser)
        parsed_args = self.parser.parse_args(["--frequency", "5 min"])
        self.assertEqual(parsed_args.frequency, "5 min")

    def test_add_arguments_frequency_parameter_properties(self):
        """Test that the --frequency parameter has correct properties."""
        self.command.add_arguments(self.parser)

        frequency_action = None
        for action in self.parser._actions:
            if "--frequency" in action.option_strings:
                frequency_action = action
                break

        self.assertIsNotNone(frequency_action, "Frequency parameter should be added")
        self.assertEqual(
            frequency_action.type, str, "Frequency parameter should be str type"
        )
        self.assertEqual(
            frequency_action.nargs, "?", "Frequency parameter should have nargs='?'"
        )
        self.assertIn("Specify update frequency", frequency_action.help)

    def test_add_arguments_frequency_parameter_optional(self):
        """Test that --frequency parameter is optional."""
        self.command.add_arguments(self.parser)
        parsed_args = self.parser.parse_args([])
        self.assertIsNone(parsed_args.frequency)

    def test_add_arguments_frequency_parameter_valid_values(self):
        """Test that --frequency parameter accepts valid frequency values."""
        self.command.add_arguments(self.parser)

        for frequency in self.valid_frequencies:
            with self.subTest(frequency=frequency):
                parsed_args = self.parser.parse_args(["--frequency", frequency])
                self.assertEqual(parsed_args.frequency, frequency)

    def test_add_arguments_frequency_without_value(self):
        """Test that --frequency can be specified without a value (nargs='?')."""
        self.command.add_arguments(self.parser)
        parsed_args = self.parser.parse_args(["--frequency"])
        self.assertIsNone(parsed_args.frequency)
