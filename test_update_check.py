import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QObject, QSettings
from PySide6.QtWidgets import QApplication

from update_check import (
    CHECK_INTERVAL_MS, LAST_ATTEMPT_KEY, LAST_SUCCESS_KEY, RELEASE_PAGE,
    RETRY_INTERVAL_MS, Release, UpdateChecker, read_release,
)


class UpdateCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
        self.owner = QObject()
        self.checker = UpdateChecker(self.settings, self.owner)
        self.addCleanup(self.checker.stop)
        self.now = 1_800_000_000_000
        self.enterContext(patch("update_check.time.time_ns", side_effect=lambda: self.now * 1_000_000))

    def test_numeric_version_ordering(self):
        release = {"tag_name": "v2.0.10", "html_url": RELEASE_PAGE + "v2.0.10",
                   "draft": False, "prerelease": False}
        data = json.dumps(release).encode()
        with patch("update_check.VERSION", "2.0.9"):
            self.assertEqual(read_release(data), Release("v2.0.10", release["html_url"]))
        with patch("update_check.VERSION", "2.0.10"):
            self.assertIsNone(read_release(data))

    def test_reject_unexpected_release_links_and_prereleases(self):
        release = {"tag_name": "v3.0.0", "html_url": RELEASE_PAGE + "v3.0.0",
                   "draft": False, "prerelease": False}
        for field, value in (("draft", True), ("prerelease", True),
                             ("html_url", "https://example.org/v3.0.0"),
                             ("html_url", RELEASE_PAGE + "v2.0.0")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                read_release(json.dumps({**release, field: value}).encode())

    def test_due_time_persists_and_uses_retry_after_failure(self):
        self.assertEqual(self.checker._remaining_ms(), 0)
        self.settings.setValue(LAST_ATTEMPT_KEY, self.now)
        self.settings.setValue(LAST_SUCCESS_KEY, self.now)
        self.settings.sync()
        reopened_settings = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        reopened_checker = UpdateChecker(reopened_settings, self.owner)
        self.assertEqual(reopened_checker._remaining_ms(), CHECK_INTERVAL_MS)
        self.now += CHECK_INTERVAL_MS
        self.assertEqual(reopened_checker._remaining_ms(), 0)
        reopened_settings.setValue(LAST_ATTEMPT_KEY, self.now)
        self.assertEqual(reopened_checker._remaining_ms(), RETRY_INTERVAL_MS)
        self.now += RETRY_INTERVAL_MS
        self.assertEqual(reopened_checker._remaining_ms(), 0)

    def test_timer_respects_auto_setting_and_becomes_due(self):
        self.settings.setValue(LAST_SUCCESS_KEY, self.now)
        self.checker.set_auto_enabled(True)
        with patch.object(self.checker, "check") as check:
            self.checker._check_if_due()
            check.assert_not_called()
            self.now += CHECK_INTERVAL_MS
            self.checker._check_if_due()
            check.assert_called_once_with(manual=False)
            self.checker.set_auto_enabled(False)
            self.assertFalse(self.checker.timer.isActive())
            self.checker._check_if_due()
            self.assertEqual(check.call_count, 1)

    def test_reminder_preferences_persist_per_version(self):
        skipped = Release("v2.0.1", RELEASE_PAGE + "v2.0.1")
        deferred = Release("v2.0.2", RELEASE_PAGE + "v2.0.2")
        next_release = Release("v2.0.3", RELEASE_PAGE + "v2.0.3")
        self.checker.defer_reminder(skipped, skip=True)
        self.checker.defer_reminder(deferred, skip=False)
        reopened_settings = QSettings(self.settings.fileName(), QSettings.Format.IniFormat)
        reopened_checker = UpdateChecker(reopened_settings, self.owner)
        self.assertFalse(reopened_checker.can_remind(skipped))
        self.assertFalse(reopened_checker.can_remind(deferred))
        self.assertTrue(reopened_checker.can_remind(next_release))
        self.now += CHECK_INTERVAL_MS
        self.assertFalse(reopened_checker.can_remind(skipped))
        self.assertTrue(reopened_checker.can_remind(deferred))
