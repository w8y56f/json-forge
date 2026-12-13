"""Check the official GitHub Release without downloading any attachments."""

import json
import time
from dataclasses import dataclass
from urllib.parse import quote

from PySide6.QtCore import QObject, QSettings, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from version_info import VERSION, VERSION_PATTERN


RELEASE_PAGE = "https://github.com/w8y56f/json-forge/releases/tag/"
LATEST_RELEASE_API = "https://api.github.com/repos/w8y56f/json-forge/releases/latest"
AUTO_CHECK_KEY = "auto_check_updates"
LAST_ATTEMPT_KEY = "updates/last_attempt"
LAST_SUCCESS_KEY = "updates/last_success"
CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000
RETRY_INTERVAL_MS = 60 * 60 * 1000
TIMEOUT_MS = 10_000


@dataclass(frozen=True)
class Release:
    tag: str
    url: str


def read_release(data: bytes) -> Release | None:
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("Expected a GitHub Release object")
    tag = payload.get("tag_name")
    if (payload.get("draft") is not False or payload.get("prerelease") is not False
            or not isinstance(tag, str) or not tag.startswith("v")
            or not VERSION_PATTERN.fullmatch(tag[1:])):
        raise ValueError("Expected a stable version tag")
    url = RELEASE_PAGE + quote(tag, safe="")
    if payload.get("html_url") != url:
        raise ValueError("Unexpected GitHub Release URL")
    if tuple(map(int, tag[1:].split("."))) <= tuple(map(int, VERSION.split("."))):
        return None
    return Release(tag, url)


class UpdateChecker(QObject):
    finished = Signal(bool, object, str)  # requested manually, new release, error code

    def __init__(self, settings: QSettings, parent: QObject):
        super().__init__(parent)
        self.settings = settings
        self.network = QNetworkAccessManager(self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._check_if_due)
        self.auto_enabled = False
        self.reply = None
        self.manual = False

    def set_auto_enabled(self, enabled: bool, *, delay_ms: int = 0):
        self.auto_enabled = enabled
        self.timer.stop()
        if enabled and self.reply is None:
            self.timer.start(max(delay_ms, self._remaining_ms()))

    def _timestamp(self, key: str, now: int) -> int:
        try:
            stamp = int(self.settings.value(key, 0))
        except (ValueError, TypeError):
            return 0
        return stamp if 0 < stamp <= now else 0

    def can_remind(self, release: Release) -> bool:
        self.settings.sync()
        value = self.settings.value(f"updates/reminders/{release.tag}", 0)
        if value == "skip":
            return False
        try:
            return int(value) <= time.time_ns() // 1_000_000
        except (TypeError, ValueError):
            return True

    def defer_reminder(self, release: Release, *, skip: bool):
        until = time.time_ns() // 1_000_000 + CHECK_INTERVAL_MS
        self.settings.setValue(f"updates/reminders/{release.tag}", "skip" if skip else until)
        self.settings.sync()

    def _remaining_ms(self) -> int:
        now = time.time_ns() // 1_000_000
        self.settings.sync()
        last_attempt = self._timestamp(LAST_ATTEMPT_KEY, now)
        last_success = self._timestamp(LAST_SUCCESS_KEY, now)
        due = (last_success + CHECK_INTERVAL_MS if last_success and last_success >= last_attempt
               else last_attempt + RETRY_INTERVAL_MS if last_attempt else now)
        return max(0, due - now)

    def _check_if_due(self):
        if not self.auto_enabled or self.reply is not None:
            return
        remaining = self._remaining_ms()
        if remaining:
            self.timer.start(remaining)
        else:
            self.check(manual=False)

    def check(self, *, manual: bool):
        self.manual |= manual
        if self.reply is not None:
            return
        self.timer.stop()
        self.settings.setValue(LAST_ATTEMPT_KEY, time.time_ns() // 1_000_000)
        self.settings.sync()
        request = QNetworkRequest(QUrl(LATEST_RELEASE_API))
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setRawHeader(b"User-Agent", b"JSON-Forge/" + VERSION.encode("ascii"))
        self.reply = self.network.get(request)
        deadline = QTimer(self.reply)
        deadline.setSingleShot(True)
        deadline.timeout.connect(self.reply.abort)
        self.reply.finished.connect(self._finish)
        deadline.start(TIMEOUT_MS)

    def _finish(self):
        reply = self.reply
        release = None
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        headers = {bytes(name).lower(): bytes(value) for name, value in reply.rawHeaderPairs()}
        if reply.error() == QNetworkReply.NetworkError.OperationCanceledError:
            error = "timeout"
        elif status == 429 or (status == 403 and (
            b"retry-after" in headers or headers.get(b"x-ratelimit-remaining") == b"0"
        )):
            error = "rate_limit"
        elif status == 404:
            error = "no_release"
        elif status != 200 or reply.error() != QNetworkReply.NetworkError.NoError:
            error = "network"
        else:
            try:
                release = read_release(bytes(reply.readAll()))
            except ValueError:
                error = "invalid"
            else:
                error = ""
                self.settings.setValue(LAST_SUCCESS_KEY, time.time_ns() // 1_000_000)
                self.settings.sync()
        reply.deleteLater()
        self.reply = None
        manual, self.manual = self.manual, False
        self.set_auto_enabled(self.auto_enabled)
        self.finished.emit(manual, release, error)

    def stop(self):
        self.set_auto_enabled(False)
        if self.reply is not None:
            self.reply.finished.disconnect(self._finish)
            self.reply.abort()
            self.reply.deleteLater()
            self.reply = None
            self.manual = False
