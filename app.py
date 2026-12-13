from __future__ import annotations

import sys
import platform
import re
import os
import json
import shutil
import tempfile
import codecs
import hashlib
import subprocess
from uuid import uuid4
from typing import Literal
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import (
    QEvent, QLockFile, QFile, QSaveFile, QIODevice, QUrl, QPoint, QRect, QRegularExpression, QSettings, QSignalBlocker, QSize,
    Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QDesktopServices, QAction, QActionGroup, QColor, QFontDatabase, QFont, QIcon, QKeySequence, QPainter, QPen,
    QPixmap, QPolygon, QShortcut, QTextBlockUserData, QTextCharFormat, QTextCursor,
    QTextDocument, QSyntaxHighlighter,
)
from PySide6.QtWidgets import (
    QSpinBox, QFileDialog, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPushButton, QMenu, QSizePolicy, QStackedWidget, QStatusBar,
    QStyle, QTabBar, QTabWidget, QTextEdit, QToolButton, QToolTip, QVBoxLayout,
    QWidget, QPlainTextEdit, QListWidget, QListWidgetItem, QAbstractItemView, QSplitter,
)

from compare_view import CompareView, update_document_text, HIGHLIGHTS, VIEWERS

from json_tools import (
    JsonToolError, format_json_like, json5_minify_risks, parse_json_like, path_at_position, render_json, rewrite_json_like_key_initials, rewrite_json_like_quotes,
    rewrite_json_like_quote_escapes, searchable_spans, value_stats,
)
from version_info import COMMIT_ID, DISPLAY_COMMIT_ID, DISPLAY_VERSION
from update_check import AUTO_CHECK_KEY, Release, UpdateChecker
from windows_taskbar import (
    clear_window_identity, configure_process_identity, configure_window_identity,
)


APP_VERSION = DISPLAY_VERSION
APP_NAME = "JSON Forge"
SETTINGS_ORGANIZATION = "LocalTools"
SETTINGS_APPLICATION = APP_NAME
LEGACY_SETTINGS_APPLICATION = "JSON Studio"


def is_bundled_app() -> bool:
    """Return whether the process is running from a packaged application."""
    return bool(getattr(sys, "frozen", False))


def bundled_resource_path(*parts: str) -> Path:
    """Return a bundled read-only resource path in development or PyInstaller."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base.joinpath(*parts)


def application_icon_path() -> Path:
    """Return the shared PNG icon used by the running application window."""
    return bundled_resource_path("assets", "JSON-Forge.png")


def application_data_path(*parts: str) -> Path:
    """Return the platform's per-user writable data directory."""
    if sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        root_value = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
        root = Path(root_value) if root_value else Path.home() / "AppData" / "Roaming"
    else:
        root = Path.home() / ".local" / "share"
    return root / APP_NAME / Path(*parts)


def is_release_package() -> bool:
    """Return whether this is a frozen app or a portable release bundle."""
    return is_bundled_app() or (Path(__file__).resolve().parent / "runtime").is_dir()


def settings_file_path() -> Path:
    """Return the portable settings path next to the application source."""
    override = os.environ.get("JSON_STUDIO_SETTINGS_PATH")
    if override:
        return Path(override).expanduser().resolve()
    if is_bundled_app() and sys.platform == "darwin":
        return application_data_path("config", "settings.ini")
    return Path(__file__).resolve().parent / "config" / "settings.ini"


def default_settings_file_path() -> Path:
    """Return the checked-in defaults file path."""
    override = os.environ.get("JSON_STUDIO_DEFAULT_SETTINGS_PATH")
    if override:
        return Path(override).expanduser().resolve()
    if is_bundled_app():
        return bundled_resource_path("config", "settings.default.ini")
    return Path(__file__).resolve().parent / "config" / "settings.default.ini"


_DEFAULT_SETTINGS_CACHE: dict[str, object] | None = None


def default_settings_values(force_reload: bool = False) -> dict[str, object]:
    """Read default values from settings.default.ini, cached per process."""
    global _DEFAULT_SETTINGS_CACHE
    if _DEFAULT_SETTINGS_CACHE is not None and not force_reload:
        return dict(_DEFAULT_SETTINGS_CACHE)
    values: dict[str, object] = {}
    path = default_settings_file_path()
    try:
        if path.is_file():
            defaults = QSettings(str(path), QSettings.Format.IniFormat)
            defaults.setFallbacksEnabled(False)
            defaults.sync()
            if defaults.status() == QSettings.Status.NoError:
                values = {key: defaults.value(key) for key in defaults.allKeys()}
    except (OSError, RuntimeError):
        values = {}
    _DEFAULT_SETTINGS_CACHE = values
    return dict(values)


def default_setting(key: str, fallback=None):
    """Return a setting's configured default, with a code-level fallback."""
    return default_settings_values().get(key, fallback)


def reset_settings_to_defaults(settings: QSettings) -> bool:
    """Replace all current settings with settings.default.ini values."""
    defaults = default_settings_values(force_reload=True)
    if not defaults:
        return False
    settings.clear()
    for key, value in defaults.items():
        settings.setValue(key, value)
    settings.sync()
    return settings.status() == QSettings.Status.NoError


def session_file_path() -> Path:
    """Return the per-user last-session path and migrate a portable legacy copy."""
    override = os.environ.get("JSON_STUDIO_SESSION_PATH")
    if override:
        return Path(override).expanduser().resolve()
    if not is_release_package():
        return Path(__file__).resolve().parent / "cache" / "session.json"
    destination = application_data_path("cache", "session.json")
    legacy = Path(__file__).resolve().parent / "cache" / "session.json"
    migrate_legacy_session_file(legacy, destination)
    return destination


def migrate_legacy_session_file(legacy: Path, destination: Path) -> bool:
    """Move a legacy session to user data, preferring an existing destination.

    The legacy file is removed only after a complete copy, or when a newer
    destination already exists. A failed copy leaves the legacy file intact.
    """
    try:
        if legacy.resolve() == destination.resolve() or not legacy.is_file():
            return False
        if destination.exists():
            if not destination.is_file():
                return False
            legacy.unlink()
            return True

        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".session-migration-", suffix=".tmp",
            dir=str(destination.parent), delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            with legacy.open("rb") as source:
                shutil.copyfileobj(source, temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            # Atomic no-clobber install: if another process got there first,
            # the already-installed public copy wins.
            os.link(temporary_path, destination)
        except FileExistsError:
            pass
        temporary_path.unlink(missing_ok=True)
        legacy.unlink()
        return True
    except OSError:
        try:
            if "temporary_path" in locals():
                temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def instance_lock_path() -> Path:
    """Return the lock path used to enforce the single-instance setting."""
    override = os.environ.get("JSON_STUDIO_INSTANCE_LOCK_PATH")
    if override:
        return Path(override).expanduser().resolve()
    if is_release_package():
        return application_data_path("cache", "json-forge.lock")
    return Path(__file__).resolve().parent / "cache" / "json-forge.lock"


def acquire_instance_lock() -> tuple[QLockFile | None, bool]:
    """Try to acquire the process lock.

    Returns ``(lock, True)`` when another instance owns the lock. If the lock
    cannot be created because the directory is not writable, returns
    ``(None, False)`` so the application can still start.
    """
    path = instance_lock_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(path))
        if lock.tryLock(0):
            return lock, False
        if lock.error() == QLockFile.LockError.LockFailedError:
            return None, True
    except (OSError, RuntimeError):
        pass
    return None, False


def _legacy_settings() -> QSettings:
    """Open the previous native settings store without global fallbacks."""
    settings = QSettings(SETTINGS_ORGANIZATION, LEGACY_SETTINGS_APPLICATION)
    settings.setFallbacksEnabled(False)
    return settings


def create_app_settings() -> QSettings:
    """Create portable INI settings, migrating the previous store once.

    If the application directory is read-only (for example, a protected
    installation directory), the native QSettings store remains a safe
    fallback so preferences can still be saved.
    """
    path = settings_file_path()
    was_missing = not path.exists()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not os.access(path, os.R_OK | os.W_OK):
                raise OSError(f"settings file is not writable: {path}")
        elif not os.access(path.parent, os.W_OK):
            raise OSError(f"settings directory is not writable: {path.parent}")

        settings = QSettings(str(path), QSettings.Format.IniFormat)
        if was_missing:
            for key, value in default_settings_values().items():
                settings.setValue(key, value)
            legacy = _legacy_settings()
            for key in legacy.allKeys():
                settings.setValue(key, legacy.value(key))
        settings.sync()
        if settings.status() != QSettings.Status.NoError:
            raise OSError(f"unable to write settings: {path}")
        return settings
    except (OSError, RuntimeError):
        return QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)


def localized(language: str, chinese: str, english: str, **values) -> str:
    """Return and format a small UI string in the selected language."""
    template = english if language == "en" else chinese
    return template.format(**values) if values else template


def platform_shortcut_hint(platform_name: str | None = None, language: str = "zh_CN") -> str:
    """Return status-bar shortcut labels using the current platform's notation."""
    platform_name = platform_name or sys.platform
    if platform_name == "darwin":
        format_shortcut = "⌘↵"
        compact_shortcut = "⌘⇧M"
        zoom_shortcut = "⌘滚轮 / ⌘+−0"
        bookmark_shortcut = "鼠标点击行号左侧或 ⌘F2 添加/取消书签 · F2/⇧F2 跳转"
    else:
        format_shortcut = "Ctrl+Enter"
        compact_shortcut = "Ctrl+Shift+M"
        zoom_shortcut = "Ctrl+滚轮 / Ctrl++−0"
        bookmark_shortcut = "鼠标点击行号左侧或 Ctrl+F2 添加/取消书签 · F2/Shift+F2 跳转"
    return localized(
        language,
        f"{format_shortcut} 格式化   ·   {compact_shortcut} 紧凑"
        f"   ·   {zoom_shortcut} 缩放   ·   选中字段时自动显示JSONPath"
        f"   ·   {bookmark_shortcut}",
        f"{format_shortcut} Format   ·   {compact_shortcut} Minify"
        f"   ·   {zoom_shortcut} Zoom   ·   Select a field to show JSONPath"
        f"   ·   Click left of a line number or Ctrl/Cmd+F2 to Toggle Bookmark"
        f" · F2/Shift+F2 Navigate Bookmarks",
    )


def search_option_icon(kind: str) -> QIcon:
    """Create compact, theme-neutral icons for search option buttons."""
    pixmap = QPixmap(22, 22)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor("#64748B"), 1.4)
    painter.setPen(pen)
    if kind == "case":
        font = QFont("Sans Serif", 8)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "Aa")
    elif kind == "word":
        font = QFont("Sans Serif", 7)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(pixmap.rect().adjusted(2, 0, -2, -2), Qt.AlignmentFlag.AlignCenter, "ab")
        painter.drawLine(3, 17, 19, 17)
        painter.drawLine(3, 14, 3, 19)
        painter.drawLine(19, 14, 19, 19)
    elif kind == "close":
        pen = QPen(
            QColor("#64748B"),
            2.4,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.drawLine(5, 5, 17, 17)
        painter.drawLine(17, 5, 5, 17)
    else:
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.drawRect(4, 5, 14, 12)
        painter.drawLine(7, 9, 15, 9)
        painter.drawLine(7, 13, 13, 13)
    painter.end()
    return QIcon(pixmap)


class DragBar(QFrame):
    """Dedicated title row that starts the native window move operation."""

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            handle = self.window().windowHandle()
            if handle is not None and handle.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)


class DocumentList(QListWidget):
    """Preserve a multi-selection when its context menu is opened."""

    def mousePressEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.RightButton and item is not None and item.isSelected():
            event.accept()
            return
        super().mousePressEvent(event)


class DocumentTabBar(QTabBar):
    """Tab bar whose hover hint reveals a title only when it is elided."""

    middleClickCloseRequested = Signal(int)
    rename_hint = "双击标签标题可重命名"

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            index = self.tabAt(event.position().toPoint())
            if index >= 0:
                self.middleClickCloseRequested.emit(index)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        callback = getattr(self, "overflow_callback", None)
        if callback is not None:
            QTimer.singleShot(0, callback)

    def tooltip_text(self, index: int) -> str:
        if index < 0 or index >= self.count():
            return ""
        title = self.tabText(index)
        available = self.tabRect(index).width() - 24  # horizontal text padding
        for position in (QTabBar.ButtonPosition.LeftSide, QTabBar.ButtonPosition.RightSide):
            button = self.tabButton(index, position)
            if button is not None and button.isVisible():
                available -= button.sizeHint().width() + 4
        rendered = self.fontMetrics().elidedText(title, self.elideMode(), max(1, available))
        return title if rendered != title else self.rename_hint

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            index = self.tabAt(event.pos())
            if index >= 0:
                QToolTip.showText(event.globalPos(), self.tooltip_text(index), self, self.tabRect(index))
                return True
        return super().event(event)


def setting_as_bool(settings: QSettings, key: str, default: bool) -> bool:
    value = settings.value(key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off", ""}


def setting_as_int(settings: QSettings, key: str, default: int, minimum: int, maximum: int) -> int:
    """Read a bounded integer setting, falling back safely for invalid values."""
    try:
        value = int(settings.value(key, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def system_ui_size():
    return max(9, min(24, round(QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont).pointSizeF())))


class AboutPanel(QWidget):
    auto_check_changed = Signal()

    def __init__(self, settings: QSettings, language: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.language = language
        tr = lambda zh, en, **values: localized(language, zh, en, **values)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        build_label = f" ({DISPLAY_COMMIT_ID})" if DISPLAY_COMMIT_ID != "unknown" else ""
        self.version_label = QLabel(f"{APP_NAME} {APP_VERSION}{build_label}")
        font = self.version_label.font()
        font.setBold(True)
        self.version_label.setFont(font)
        self.version_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.version_label)
        description = QLabel(tr(
            "基于 Python 的版本：{version}\n\n"
            "如果使用电脑环境中的 Python，请注意 Python 版本兼容性；"
            "版本过高或过低都可能导致问题。\n\n"
            "本地 JSON 格式化、转换与路径定位工具\n\nPowered by Stone Wang",
            "Python base version: {version}\n\n"
            "If you use your computer's Python environment, check Python version compatibility; "
            "versions that are too new or too old may cause issues.\n\n"
            "A local JSON tool for formatting, converting, and navigating JSON\n\nPowered by Stone Wang",
            version=platform.python_version(),
        ))
        description.setWordWrap(True)
        layout.addWidget(description)
        layout.addSpacing(10)
        self.auto_update_checkbox = QCheckBox(tr("自动检查更新", "Automatically check for updates"))
        self.auto_update_checkbox.setChecked(
            setting_as_bool(settings, AUTO_CHECK_KEY, default_setting(AUTO_CHECK_KEY, True))
        )
        self.auto_update_checkbox.toggled.connect(self._save_auto_check)
        layout.addWidget(self.auto_update_checkbox)
        layout.addWidget(QLabel(tr("更改立即生效。", "Changes take effect immediately.")))
        self.check_now_button = QPushButton()
        self.check_now_button.setAutoDefault(False)
        self.set_checking(False)
        layout.addWidget(self.check_now_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()

    def _save_auto_check(self, enabled: bool):
        self.settings.setValue(AUTO_CHECK_KEY, enabled)
        self.settings.sync()
        self.auto_check_changed.emit()

    def set_checking(self, checking: bool):
        labels = ("正在检查…", "Checking…") if checking else ("立即检查", "Check Now")
        self.check_now_button.setText(localized(self.language, *labels))
        self.check_now_button.setEnabled(not checking)


class MoreSettingsDialog(QDialog):
    def __init__(self, settings: QSettings, language: str, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.language = language
        tr = lambda zh, en: localized(language, zh, en)
        self.setWindowTitle(tr("更多设置", "More Settings"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        general = QWidget()
        general_layout = QVBoxLayout(general)
        general_layout.setContentsMargins(18, 18, 18, 18)
        form = QFormLayout()
        self.tab_style_combo = QComboBox()
        self.tab_style_combo.addItem(tr("实用模式", "Practical"), "practical")
        self.tab_style_combo.addItem(tr("扁平模式", "Flat"), "flat")
        saved_tab_style = settings.value("tab_style", default_setting("tab_style", "practical"))
        selected_index = self.tab_style_combo.findData(saved_tab_style)
        self.tab_style_combo.setCurrentIndex(max(0, selected_index))
        form.addRow(tr("Tab样式：", "Tab style:"), self.tab_style_combo)
        self.language_combo = QComboBox()
        self.language_combo.addItem("中文", "zh_CN")
        self.language_combo.addItem("English", "en")
        saved_language = settings.value("language", default_setting("language", "en"))
        language_index = self.language_combo.findData(saved_language)
        self.language_combo.setCurrentIndex(max(0, language_index))
        form.addRow(tr("语言：", "Language:"), self.language_combo)
        self.ui_size = QSpinBox()
        self.ui_size.setRange(9, 24)
        self.editor_size = QSpinBox()
        self.editor_size.setRange(8, 32)
        for field, label in ((self.ui_size, tr("界面字号", "Interface font size")),
                             (self.editor_size, tr("编辑器字号", "Editor font size"))):
            field.setSuffix(" pt")
            form.addRow(label, field)
        self._load_font_sizes()
        general_layout.addLayout(form)
        self.line_numbers_checkbox = QCheckBox(tr("显示行号", "Show line numbers"))
        self.line_numbers_checkbox.setChecked(
            setting_as_bool(settings, "show_line_numbers", default_setting("show_line_numbers", True))
        )
        general_layout.addWidget(self.line_numbers_checkbox)
        self.confirm_exit_checkbox = QCheckBox(tr("退出程序时提示确认", "Confirm before exiting"))
        self.confirm_exit_checkbox.setChecked(
            setting_as_bool(settings, "confirm_exit", default_setting("confirm_exit", True))
        )
        general_layout.addWidget(self.confirm_exit_checkbox)
        self.single_instance_checkbox = QCheckBox(
            tr("禁止多实例（仅允许打开一个窗口）", "Prevent multiple instances (allow one window)")
        )
        self.single_instance_checkbox.setChecked(
            setting_as_bool(settings, "single_instance", default_setting("single_instance", True))
        )
        general_layout.addWidget(self.single_instance_checkbox)
        self.brace_guides_checkbox = QCheckBox(tr("收尾连接虚线", "Closing Brace Guide"))
        self.brace_guides_checkbox.setChecked(
            setting_as_bool(settings, "brace_guides", default_setting("brace_guides", True))
        )
        general_layout.addWidget(self.brace_guides_checkbox)
        self.restore_defaults_button = QPushButton(
            tr("恢复全部默认设置", "Restore All Defaults")
        )
        self.restore_defaults_button.clicked.connect(self.restore_defaults)
        general_layout.addStretch()
        tabs.addTab(general, tr("常规", "General"))
        compare = QWidget()
        options = QFormLayout(compare)
        scope_hint = QLabel(tr(
            "以下设置用于新建的对比页。每个对比页都可以单独调整。",
            "These defaults apply to new comparisons. Each comparison has its own settings.",
        ))
        scope_hint.setWordWrap(True)
        options.addRow(scope_hint)
        self.compare_defaults = {}
        for key, label, choices in (
            ("diff_highlight", tr("差异高亮", "Highlight differences"), HIGHLIGHTS),
            ("diff_viewer", tr("视图", "Viewer"), VIEWERS),
        ):
            combo = QComboBox()
            for value, zh, en in choices:
                combo.addItem(tr(zh, en), value)
            self.compare_defaults[key] = combo
            options.addRow(label, combo)
        self.align_default = QCheckBox(tr("并排对齐差异", "Align side-by-side changes"))
        options.addRow(self.align_default)
        self.sync_default = QCheckBox(tr("同步滚动", "Sync scrolling"))
        options.addRow(self.sync_default)
        self.wrap_default = QCheckBox(tr("自动换行", "Soft wrap"))
        options.addRow(self.wrap_default)
        self._load_compare_defaults()
        tabs.addTab(compare, tr("对比", "Comparison"))
        self.about_panel = AboutPanel(settings, language)
        tabs.addTab(self.about_panel, tr("关于", "About"))
        layout.addWidget(tabs)

        buttons = QDialogButtonBox()
        buttons.addButton(self.restore_defaults_button, QDialogButtonBox.ButtonRole.ResetRole)
        save_button = buttons.addButton(tr("保存", "Save"), QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_button = buttons.addButton(tr("取消", "Cancel"), QDialogButtonBox.ButtonRole.RejectRole)
        save_button.clicked.connect(self.accept)
        cancel_button.clicked.connect(self.reject)
        layout.addWidget(buttons)

    def _load_font_sizes(self):
        self.ui_size.setValue(setting_as_int(self.settings, "ui_font_size", system_ui_size(), 9, 24))
        self.editor_size.setValue(setting_as_int(self.settings, "editor_font_size", 13, 8, 32))

    def _load_compare_defaults(self):
        for key, combo in self.compare_defaults.items():
            combo.setCurrentIndex(max(0, combo.findData(self.settings.value(key, combo.itemData(0)))))
        self.wrap_default.setChecked(setting_as_bool(self.settings, "diff_wrap", False))
        self.sync_default.setChecked(setting_as_bool(self.settings, "diff_sync", True))
        self.align_default.setChecked(setting_as_bool(self.settings, "diff_align", False))

    def accept(self):
        if self.ui_size.value() == system_ui_size():
            self.settings.remove("ui_font_size")
        else:
            self.settings.setValue("ui_font_size", self.ui_size.value())
        self.settings.setValue("editor_font_size", self.editor_size.value())
        for key, combo in self.compare_defaults.items():
            self.settings.setValue(key, combo.currentData())
        self.settings.setValue("diff_wrap", self.wrap_default.isChecked())
        self.settings.setValue("diff_sync", self.sync_default.isChecked())
        self.settings.setValue("diff_align", self.align_default.isChecked())
        self.settings.setValue("confirm_exit", self.confirm_exit_checkbox.isChecked())
        self.settings.setValue("show_line_numbers", self.line_numbers_checkbox.isChecked())
        self.settings.setValue("tab_style", self.tab_style_combo.currentData())
        self.settings.setValue("language", self.language_combo.currentData())
        self.settings.setValue("single_instance", self.single_instance_checkbox.isChecked())
        self.settings.setValue("brace_guides", self.brace_guides_checkbox.isChecked())
        self.settings.sync()
        super().accept()

    def _load_controls_from_settings(self):
        self._load_font_sizes()
        self._load_compare_defaults()
        tab_style = self.settings.value("tab_style", default_setting("tab_style", "practical"))
        tab_style_index = self.tab_style_combo.findData(tab_style)
        self.tab_style_combo.setCurrentIndex(max(0, tab_style_index))
        language = self.settings.value("language", default_setting("language", "en"))
        language_index = self.language_combo.findData(language)
        self.language_combo.setCurrentIndex(max(0, language_index))
        self.line_numbers_checkbox.setChecked(
            setting_as_bool(
                self.settings,
                "show_line_numbers",
                default_setting("show_line_numbers", True),
            )
        )
        self.confirm_exit_checkbox.setChecked(
            setting_as_bool(
                self.settings,
                "confirm_exit",
                default_setting("confirm_exit", True),
            )
        )
        self.single_instance_checkbox.setChecked(
            setting_as_bool(
                self.settings,
                "single_instance",
                default_setting("single_instance", True),
            )
        )
        self.brace_guides_checkbox.setChecked(
            setting_as_bool(
                self.settings,
                "brace_guides",
                default_setting("brace_guides", True),
            )
        )

    def restore_defaults(self):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(localized(self.language, "恢复默认配置", "Restore Default Settings"))
        box.setText(localized(
            self.language,
            "确定要恢复默认配置吗？",
            "Restore all settings to their defaults?",
        ))
        box.setInformativeText(localized(
            self.language,
            "当前设置将被 settings.default.ini 中的值覆盖。<br><br>"
            '<span style="color:#DC2626;">点击“确认恢复”后立即覆盖，不需要继续点击“保存”</span>',
            "Current settings will be replaced with values from settings.default.ini.<br><br>"
            '<span style="color:#EF4444;">Click “Restore” to overwrite immediately; '
            "you do not need to click “Save” afterward.</span>",
        ))
        cancel_button = box.addButton(
            localized(self.language, "取消", "Cancel"),
            QMessageBox.ButtonRole.RejectRole,
        )
        restore_button = box.addButton(
            localized(self.language, "确认恢复", "Restore"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        if box.clickedButton() is not restore_button:
            return

        if not reset_settings_to_defaults(self.settings):
            QMessageBox.warning(
                self,
                localized(self.language, "恢复失败", "Restore Failed"),
                localized(
                    self.language,
                    "未找到有效的 config/settings.default.ini。",
                    "A valid config/settings.default.ini was not found.",
                ),
            )
            return
        self._load_controls_from_settings()
        self.accept()


class JsonHighlighter(QSyntaxHighlighter):
    def __init__(self, document, theme: str = "light"):
        super().__init__(document)
        self.set_theme(theme)

    def set_theme(self, theme: str):
        self.rules: list[tuple[QRegularExpression, QTextCharFormat]] = []
        colors = ({
            "string": "#A7F3D0", "key": "#7DD3FC", "number": "#FDE68A",
            "bool": "#C4B5FD", "null": "#FDA4AF", "punct": "#94A3B8",
        } if theme == "dark" else {
            "string": "#047857", "key": "#0369A1", "number": "#A16207",
            "bool": "#6D28D9", "null": "#BE123C", "punct": "#64748B",
        })

        def add(pattern: str, color: str, bold: bool = False):
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            if bold:
                fmt.setFontWeight(QFont.Weight.DemiBold)
            self.rules.append((QRegularExpression(pattern), fmt))

        add(r'"(?:\\.|[^"\\])*"', colors["string"])
        add(r"'(?:\\.|[^'\\])*'", colors["string"])
        # Key rules follow string rules so their color takes precedence.
        # Keep keys colored but at the editor's normal font weight. On macOS,
        # mixing a bold Latin monospace font with a bold CJK fallback makes Qt
        # shape otherwise identical leading spaces at different widths.
        add(r'"(?:\\.|[^"\\])*"(?=\s*:)', colors["key"])
        add(r"'(?:\\.|[^'\\])*'(?=\s*:)", colors["key"])
        add(r"\b[A-Za-z_$][\w$]*(?=\s*:)", colors["key"])
        add(r"(?<![\w.])-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", colors["number"])
        add(r"\b(?:true|false)\b", colors["bool"], True)
        add(r"\bnull\b", colors["null"], True)
        add(r"[{}\[\],:]", colors["punct"])
        self.rehighlight()

    def highlightBlock(self, text: str):
        for regex, fmt in self.rules:
            iterator = regex.globalMatch(text)
            while iterator.hasNext():
                match = iterator.next()
                self.setFormat(match.capturedStart(), match.capturedLength(), fmt)


class EditorGutter(QWidget):
    def __init__(self, editor: "JsonEditor"):
        super().__init__(editor)
        self.editor = editor
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def sizeHint(self):
        return QSize(self.editor.gutter_width(), 0)

    def paintEvent(self, event):
        self.editor.paint_gutter(event)

    def mousePressEvent(self, event):
        self.editor.gutter_mouse_press(event)


class BookmarkData(QTextBlockUserData):
    """Marker attached to a document block so bookmarks follow line edits."""


class JsonEditor(QPlainTextEdit):
    """Plain-text editor with optional line numbers and JSON node folding."""

    foldStateChanged = Signal(bool)
    bookmarksChanged = Signal()
    fontZoomRequested = Signal(int)
    fold_column_width = 20
    bookmark_column_width = 18

    def __init__(self, theme: str, show_line_numbers: bool, parent=None):
        super().__init__(parent)
        self.show_line_numbers = show_line_numbers
        self.editor_theme = theme
        self.brace_guides_visible = True
        self.fold_regions: dict[int, int] = {}
        self.collapsed_blocks: set[int] = set()
        self.brace_pairs: dict[int, int] = {}
        self.highlighted_brace_positions: set[int] = set()
        self.brace_extra_selections: list[QTextEdit.ExtraSelection] = []
        self.search_extra_selections: list[QTextEdit.ExtraSelection] = []
        self.selection_highlight_extra_selections: list[QTextEdit.ExtraSelection] = []
        self._bookmark_end_padding = False
        self.verticalScrollBar().rangeChanged.connect(self._update_bookmark_scroll_range)
        self.gutter = EditorGutter(self)
        self.blockCountChanged.connect(self._update_gutter_width)
        self.updateRequest.connect(self._update_gutter_area)
        self.textChanged.connect(self._rebuild_fold_regions)
        self.cursorPositionChanged.connect(self._update_brace_highlight)
        self._update_gutter_width()

    def set_line_numbers_visible(self, visible: bool):
        self.show_line_numbers = visible
        self._update_gutter_width()
        self.gutter.update()

    def set_editor_theme(self, theme: str):
        self.editor_theme = theme
        self.gutter.update()
        self._update_brace_highlight()

    def set_brace_guides_visible(self, visible: bool):
        self.brace_guides_visible = visible
        self.viewport().update()

    def set_bookmark(self, block_number: int | None = None, marked: bool | None = None):
        if block_number is None:
            block_number = self.textCursor().blockNumber()
        block = self.document().findBlockByNumber(block_number)
        if not block.isValid():
            return False
        currently_marked = isinstance(block.userData(), BookmarkData)
        new_value = not currently_marked if marked is None else marked
        if new_value == currently_marked:
            return currently_marked
        block.setUserData(BookmarkData() if new_value else None)
        self.gutter.update()
        self.bookmarksChanged.emit()
        return new_value

    def bookmark_block_numbers(self) -> list[int]:
        numbers = []
        block = self.document().firstBlock()
        while block.isValid():
            if isinstance(block.userData(), BookmarkData):
                numbers.append(block.blockNumber())
            block = block.next()
        return numbers

    def clear_bookmarks(self):
        changed = False
        block = self.document().firstBlock()
        while block.isValid():
            if isinstance(block.userData(), BookmarkData):
                block.setUserData(None)
                changed = True
            block = block.next()
        if changed:
            self.gutter.update()
            self.bookmarksChanged.emit()

    def _update_bookmark_scroll_range(self, *_):
        if not self._bookmark_end_padding:
            return
        # Permit the last displayed line to reach the top without enabling
        # QPlainTextEdit's automatic centering while typing.
        scrollbar = self.verticalScrollBar()
        maximum = max(scrollbar.maximum(), self.document().lineCount() - 1)
        if maximum != scrollbar.maximum():
            scrollbar.setMaximum(maximum)

    def go_to_bookmark(self, block_number: int):
        block = self.document().findBlockByNumber(block_number)
        if not block.isValid():
            return
        cursor = QTextCursor(block)
        rect = self.cursorRect(cursor)
        viewport = self.viewport().rect()
        already_visible = (
            block.isVisible()
            and rect.top() >= viewport.top()
            and rect.bottom() <= viewport.bottom()
        )
        scrollbar = self.verticalScrollBar()
        previous_scroll = scrollbar.value()
        self.reveal_block(block_number)
        self.setTextCursor(cursor)
        if already_visible:
            scrollbar.setValue(previous_scroll)
        else:
            # Block line numbers count displayed lines, including wrapping
            # and excluding folded lines, just like the vertical scrollbar.
            self.document().documentLayout().blockBoundingRect(block)
            if block.firstLineNumber() > scrollbar.maximum():
                self._bookmark_end_padding = True
            self._update_bookmark_scroll_range()
            scrollbar.setValue(block.firstLineNumber())

    def gutter_width(self) -> int:
        number_width = 0
        if self.show_line_numbers:
            digits = max(2, len(str(max(1, self.blockCount()))))
            number_width = self.fontMetrics().horizontalAdvance("9") * digits + 12
        return self.bookmark_column_width + number_width + self.fold_column_width

    def _update_gutter_width(self, _=None):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter_area(self, rect, dy):
        if dy:
            self.gutter.scroll(0, dy)
        else:
            self.gutter.update(0, rect.y(), self.gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_width()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        contents = self.contentsRect()
        self.gutter.setGeometry(QRect(contents.left(), contents.top(), self.gutter_width(), contents.height()))

    def wheelEvent(self, event):
        zoom_modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
        if event.modifiers() & zoom_modifiers:
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta:
                self.fontZoomRequested.emit(1 if delta > 0 else -1)
                event.accept()
                return
        super().wheelEvent(event)

    def _brace_guide_segments(self):
        """Return visible cross-line brace guides as (x1, y1, x2, y2, color)."""
        if not self.brace_guides_visible:
            return []
        guides = []
        guide_color = "#64748B" if self.editor_theme == "light" else "#38BDF8"
        active_color = "#EF4444"
        for opening, closing in sorted(
            (opening, closing)
            for opening, closing in self.brace_pairs.items()
            if opening < closing
        ):
            opening_block = self.document().findBlock(opening)
            closing_block = self.document().findBlock(closing)
            if (
                not opening_block.isValid()
                or not closing_block.isValid()
                or opening_block.blockNumber() == closing_block.blockNumber()
                or not opening_block.isVisible()
                or not closing_block.isVisible()
            ):
                continue
            opening_cursor = QTextCursor(self.document())
            opening_cursor.setPosition(opening)
            closing_cursor = QTextCursor(self.document())
            closing_cursor.setPosition(closing)
            opening_rect = self.cursorRect(opening_cursor)
            closing_rect = self.cursorRect(closing_cursor)
            if max(opening_rect.bottom(), closing_rect.bottom()) < 0 or min(
                opening_rect.top(), closing_rect.top()
            ) > self.viewport().height():
                continue
            x1 = max(1, opening_rect.left() - 4)
            x2 = max(1, closing_rect.left() - 4)
            y1 = opening_rect.center().y()
            y2 = closing_rect.center().y()
            color = active_color if {opening, closing} == self.highlighted_brace_positions else guide_color
            guides.append((x1, y1, x2, y2, color))
        return guides

    def paintEvent(self, event):
        # Paint the editor first, then draw guides on top so selection
        # backgrounds do not hide the vertical dotted lines.
        super().paintEvent(event)
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setClipRect(event.rect())
        for x1, y1, x2, y2, color in self._brace_guide_segments():
            pen = QPen(QColor(color), 1, Qt.PenStyle.DashLine)
            pen.setDashPattern([2, 3])
            painter.setPen(pen)
            # Align the guide with the closing bracket's column. Formatted
            # JSON places opening braces after a property name, while closing
            # braces return to the parent indentation level; no horizontal
            # segment is drawn back to the opening brace.
            painter.drawLine(x2, y1, x2, y2)
        painter.end()

    def paint_gutter(self, event):
        painter = QPainter(self.gutter)
        dark = self.editor_theme == "dark"
        painter.fillRect(event.rect(), QColor("#0A1322" if dark else "#EEF2F7"))
        number_color = QColor("#64748B" if dark else "#7C8A9D")
        marker_color = QColor("#5EEAD4" if dark else "#0F766E")

        block = self.firstVisibleBlock()
        block_number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        number_area_width = self.gutter_width() - self.bookmark_column_width - self.fold_column_width

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                if self.show_line_numbers:
                    painter.setPen(number_color)
                    painter.drawText(self.bookmark_column_width, top, number_area_width - 4, self.fontMetrics().height(),
                                     Qt.AlignmentFlag.AlignRight, str(block_number + 1))
                if isinstance(block.userData(), BookmarkData):
                    bookmark_color = QColor("#2563EB" if not dark else "#38BDF8")
                    if block_number == self.textCursor().blockNumber():
                        bookmark_color = QColor("#F97316" if not dark else "#FBBF24")
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(bookmark_color)
                    bookmark_center_y = top + self.fontMetrics().height() // 2
                    painter.drawEllipse(
                        QPoint(self.bookmark_column_width // 2, bookmark_center_y),
                        4,
                        4,
                    )
                if block_number in self.fold_regions:
                    center_x = self.bookmark_column_width + number_area_width + self.fold_column_width // 2
                    center_y = top + self.fontMetrics().height() // 2
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(marker_color)
                    if block_number in self.collapsed_blocks:
                        points = QPolygon([
                            QPoint(center_x - 3, center_y - 5),
                            QPoint(center_x - 3, center_y + 5),
                            QPoint(center_x + 4, center_y),
                        ])
                    else:
                        points = QPolygon([
                            QPoint(center_x - 5, center_y - 3),
                            QPoint(center_x + 5, center_y - 3),
                            QPoint(center_x, center_y + 4),
                        ])
                    painter.drawPolygon(points)
            block = block.next()
            block_number += 1
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())

    def gutter_mouse_press(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        x = event.position().x()
        marker_start = self.gutter_width() - self.fold_column_width
        y = event.position().y()
        block = self.firstVisibleBlock()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        while block.isValid():
            height = round(self.blockBoundingRect(block).height())
            if block.isVisible() and top <= y < top + height:
                if x >= marker_start:
                    self.toggle_fold(block.blockNumber())
                else:
                    # Reuse the blank space before the right-aligned line
                    # number without widening the gutter or moving its dot.
                    number_left = marker_start
                    if self.show_line_numbers:
                        number_left -= 4 + self.fontMetrics().horizontalAdvance(str(block.blockNumber() + 1))
                    if x < number_left:
                        self.set_bookmark(block.blockNumber())
                return
            if block.isVisible():
                top += height
            block = block.next()

    def _rebuild_fold_regions(self):
        # Editing invalidates existing block numbers, so expand before rebuilding.
        block = self.document().firstBlock()
        while block.isValid():
            block.setVisible(True)
            block.setLineCount(1)
            block = block.next()

        regions: dict[int, int] = {}
        stack: list[tuple[str, int]] = []
        quote: str | None = None
        escaped = False
        block_number = 0
        for char in self.toPlainText():
            if char == "\n":
                block_number += 1
                continue
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue
            if char in "\"'":
                quote = char
            elif char in "[{":
                stack.append((char, block_number))
            elif char in "]}" and stack:
                expected = "[" if char == "]" else "{"
                if stack[-1][0] == expected:
                    _, start_block = stack.pop()
                    if block_number > start_block:
                        regions[start_block] = max(regions.get(start_block, start_block), block_number)
        self.fold_regions = regions
        self.collapsed_blocks.intersection_update(regions)
        self._rebuild_brace_pairs()
        self._apply_fold_visibility()

    def _rebuild_brace_pairs(self):
        text = self.toPlainText()
        pairs: dict[int, int] = {}
        stack: list[tuple[str, int]] = []
        expected_open = {"}": "{", "]": "[", ")": "("}
        quote: str | None = None
        escaped = False
        qt_position = 0
        for char in text:
            # QTextCursor positions are UTF-16 code-unit offsets, whereas
            # Python string indexes count Unicode code points. Astral
            # characters such as emoji therefore occupy two Qt positions.
            position = qt_position
            qt_position += 2 if ord(char) > 0xFFFF else 1
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue
            if char in "\"'":
                quote = char
            elif char in "{[(":
                stack.append((char, position))
            elif char in "}])" and stack:
                expected = expected_open[char]
                # Recover from an incomplete/mismatched section instead of
                # allowing one stale opener to poison every pair after it.
                matching_index = next(
                    (index for index in range(len(stack) - 1, -1, -1)
                     if stack[index][0] == expected),
                    None,
                )
                if matching_index is not None:
                    _, opening = stack[matching_index]
                    del stack[matching_index:]
                    pairs[opening] = position
                    pairs[position] = opening
        self.brace_pairs = pairs
        self._update_brace_highlight()

    def set_search_extra_selections(self, selections: list[QTextEdit.ExtraSelection]):
        self.search_extra_selections = selections
        self._apply_decorations()

    def set_selection_highlight_extra_selections(self, selections: list[QTextEdit.ExtraSelection]):
        self.selection_highlight_extra_selections = selections
        self._apply_decorations()

    def _apply_decorations(self):
        # Brace selections come last so their foreground remains red even
        # when the same character is also part of a search result.
        self.setExtraSelections(
            self.search_extra_selections
            + self.selection_highlight_extra_selections
            + self.brace_extra_selections
        )

    def _paired_bracket_at(self, position: int) -> int | None:
        # Read through QTextCursor instead of indexing the Python string:
        # both the caret and brace-pair table use Qt's UTF-16 coordinates.
        before = QTextCursor(self.document())
        before.setPosition(position)
        if before.movePosition(
            QTextCursor.MoveOperation.PreviousCharacter,
            QTextCursor.MoveMode.KeepAnchor,
        ):
            before_position = before.selectionStart()
            if before.selectedText() in "{}[]()" and before_position in self.brace_pairs:
                return before_position

        current = QTextCursor(self.document())
        current.setPosition(position)
        if current.movePosition(
            QTextCursor.MoveOperation.NextCharacter,
            QTextCursor.MoveMode.KeepAnchor,
        ):
            current_position = current.selectionStart()
            if current.selectedText() in "{}[]()" and current_position in self.brace_pairs:
                return current_position
        return None

    def _select_container_contents_at(self, position: int) -> bool:
        # For double-click selection, prefer the bracket directly under the
        # caret before the one immediately preceding it. This distinguishes
        # the outer bracket correctly in adjacent closers such as "}}".
        bracket = None
        for operation in (
            QTextCursor.MoveOperation.NextCharacter,
            QTextCursor.MoveOperation.PreviousCharacter,
        ):
            candidate = QTextCursor(self.document())
            candidate.setPosition(position)
            if not candidate.movePosition(operation, QTextCursor.MoveMode.KeepAnchor):
                continue
            candidate_position = candidate.selectionStart()
            if candidate.selectedText() in "{}[]" and candidate_position in self.brace_pairs:
                bracket = candidate_position
                break
        if bracket is None:
            return False

        character_cursor = QTextCursor(self.document())
        character_cursor.setPosition(bracket)
        character_cursor.movePosition(
            QTextCursor.MoveOperation.NextCharacter,
            QTextCursor.MoveMode.KeepAnchor,
        )
        character = character_cursor.selectedText()
        if character in "{[":
            opening = bracket
            closing = self.brace_pairs.get(bracket)
        elif character in "}]":
            opening = self.brace_pairs.get(bracket)
            closing = bracket
        else:
            return False

        if opening is None or closing is None or closing <= opening:
            return False

        opening_block = self.document().findBlock(opening).blockNumber()
        if opening_block in self.collapsed_blocks:
            self.collapsed_blocks.remove(opening_block)
            self._apply_fold_visibility()

        selection = QTextCursor(self.document())
        selection.setPosition(opening + 1)
        selection.setPosition(closing, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(selection)
        return True

    def mouseDoubleClickEvent(self, event):
        click_position = self.cursorForPosition(event.position().toPoint()).position()
        if self._select_container_contents_at(click_position):
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _update_brace_highlight(self):
        if not hasattr(self, "brace_pairs"):
            return
        bracket_position = self._paired_bracket_at(self.textCursor().position())
        positions: set[int] = set()
        if bracket_position is not None and bracket_position in self.brace_pairs:
            positions = {bracket_position, self.brace_pairs[bracket_position]}
        self.highlighted_brace_positions = positions
        color = QColor("#FF6B6B" if self.editor_theme == "dark" else "#FF0000")
        selections: list[QTextEdit.ExtraSelection] = []
        for position in sorted(positions):
            cursor = QTextCursor(self.document())
            cursor.setPosition(position)
            cursor.movePosition(
                QTextCursor.MoveOperation.NextCharacter,
                QTextCursor.MoveMode.KeepAnchor,
            )
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format.setForeground(color)
            selection.format.setFontWeight(QFont.Weight.Black)
            selections.append(selection)
        self.brace_extra_selections = selections
        self._apply_decorations()
        self.viewport().update()

    def toggle_fold(self, start_block: int):
        if start_block not in self.fold_regions:
            return
        if start_block in self.collapsed_blocks:
            self.collapsed_blocks.remove(start_block)
        else:
            self.collapsed_blocks.add(start_block)
            cursor = self.textCursor()
            if start_block < cursor.blockNumber() <= self.fold_regions[start_block]:
                target = self.document().findBlockByNumber(start_block)
                cursor.setPosition(target.position() + max(0, target.length() - 1))
                self.setTextCursor(cursor)
        self._apply_fold_visibility()

    def _apply_fold_visibility(self):
        block = self.document().firstBlock()
        while block.isValid():
            block.setVisible(True)
            block.setLineCount(1)
            block = block.next()
        for start, end in sorted((start, self.fold_regions[start]) for start in self.collapsed_blocks):
            block = self.document().findBlockByNumber(start + 1)
            while block.isValid() and block.blockNumber() <= end:
                block.setVisible(False)
                block.setLineCount(0)
                block = block.next()
        self.document().markContentsDirty(0, self.document().characterCount())
        self.viewport().update()
        self.gutter.update()
        self.foldStateChanged.emit(bool(self.collapsed_blocks))

    def reveal_block(self, block_number: int):
        containing = {
            start for start in self.collapsed_blocks
            if start < block_number <= self.fold_regions.get(start, start)
        }
        if containing:
            self.collapsed_blocks.difference_update(containing)
            self._apply_fold_visibility()


@dataclass
class SearchState:
    visible: bool = False
    query: str = ""
    case_sensitive: bool = False
    whole_word: bool = False
    in_selection: bool = False
    scope: str = "all"
    matches: list[tuple[int, int]] = field(default_factory=list)
    index: int = -1
    selection_range: tuple[int, int] | None = None
    initial_selection: tuple[int, int] | None = None
    candidate_selection: tuple[int, int] | None = None
    revision: int = -1


@dataclass
class FileBinding:
    path: Path | None = None
    encoding: str = "utf-8"
    newline: str = "\n"
    bom: bytes = b""
    digest: str = ""
    saved_text_digest: str = ""

    @classmethod
    def read(cls, path):
        raw = path.read_bytes()
        encoding, bom = "utf-8", b""
        for marker, codec in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                              (codecs.BOM_UTF16_BE, "utf-16-be")):
            if raw.startswith(marker):
                encoding, bom = codec, marker
                break
        text = raw[len(bom):].decode(encoding)
        if "\x00" in text:
            raise ValueError("Binary file")
        first_break = re.search(r"\r\n|\r|\n", text)
        newline = first_break.group() if first_break else "\n"
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return cls(path, encoding, newline, bom, hashlib.sha256(raw).hexdigest(),
                   cls.text_digest(text)), text

    @staticmethod
    def text_digest(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def encode(self, text):
        return self.bom + text.replace("\n", self.newline).encode(self.encoding)


@dataclass
class WorkspaceTab:
    kind: Literal["document", "compare"]
    widget: QWidget
    sources: tuple[str, str] | None = None


class WorkspaceToolbarStack(QStackedWidget):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_height()

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._fit_height()
        return handled

    def _fit_height(self):
        width = self.width()
        height = max((max(page.sizeHint().height(), page.layout().heightForWidth(width))
                    for page in (self.widget(index) for index in range(self.count()))), default=0)
        if height != self.minimumHeight():
            self.setFixedHeight(height)


class JsonWindow(QMainWindow):
    minimum_editor_font_size = 8
    maximum_editor_font_size = 32
    default_editor_font_size = 13

    def __init__(self):
        super().__init__()
        self._disk_check_timer = QTimer(self)
        self._disk_check_timer.setSingleShot(True)
        self._disk_check_timer.timeout.connect(self._check_focused_files)
        self._checking_files = False
        self.next_tab_number = 1
        self.tabs: list[WorkspaceTab] = []
        self._compare_visible = False
        self._search_editor: JsonEditor | None = None
        self.search_matches: list[tuple[int, int]] = []
        self.search_index = -1
        self.search_selection_range: tuple[int, int] | None = None
        self.initial_search_selection: tuple[int, int] | None = None
        self.search_candidate_selection: tuple[int, int] | None = None
        self.selecting_search_match = False
        self.focus_mode_enabled = False
        self._unsaved_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton)
        self._session_ready = False
        self._session_restoring = False
        self._session_dirty = False
        self._last_session_snapshot: str | None = None
        self._session_save_timer = QTimer(self)
        self._session_save_timer.setSingleShot(True)
        self._session_save_timer.setInterval(700)
        self._session_save_timer.timeout.connect(self._save_session_if_dirty)
        self.settings = create_app_settings()
        self.selection_highlight_enabled = setting_as_bool(
            self.settings,
            "selection_highlight_enabled",
            default_setting("selection_highlight_enabled", False),
        )
        self.selection_highlight_case_sensitive = setting_as_bool(
            self.settings,
            "selection_highlight_case_sensitive",
            default_setting("selection_highlight_case_sensitive", False),
        )
        self.selection_highlight_whole_word = setting_as_bool(
            self.settings,
            "selection_highlight_whole_word",
            default_setting("selection_highlight_whole_word", False),
        )
        self.theme = self.settings.value("theme", default_setting("theme", "light"))
        if self.theme not in ("light", "dark"):
            self.theme = "light"
        self.language = self.settings.value("language", default_setting("language", "en"))
        if self.language not in ("zh_CN", "en"):
            self.language = "en"
        self.line_wrap_enabled = setting_as_bool(
            self.settings,
            "line_wrap",
            default_setting("line_wrap", True),
        )
        if not self.settings.contains("line_wrap"):
            self.settings.setValue("line_wrap", self.line_wrap_enabled)
            self.settings.sync()
        self.editor_font_size = setting_as_int(
            self.settings,
            "editor_font_size",
            default_setting("editor_font_size", self.default_editor_font_size),
            self.minimum_editor_font_size,
            self.maximum_editor_font_size,
        )
        if not self.settings.contains("editor_font_size"):
            self.settings.setValue("editor_font_size", self.editor_font_size)
            self.settings.sync()
        self.default_hint = platform_shortcut_hint(language=self.language)
        self.update_checker = UpdateChecker(self.settings, self)
        self.update_checker.finished.connect(self._show_update_result)
        self._manual_update_panel: AboutPanel | None = None
        self._pending_update: Release | None = None
        self._update_reminder_timer = QTimer(self)
        self._update_reminder_timer.setSingleShot(True)
        self._update_reminder_timer.timeout.connect(self._show_pending_update)
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(QIcon(str(application_icon_path())))
        self.resize(1560, 720)
        self.setMinimumSize(760, 480)
        self._apply_ui_font()
        self._build_ui()
        self._connect()
        self.apply_language(self.language)
        self.apply_theme(self.theme)
        restored = self._restore_session()
        if not restored:
            self.add_tab()
        self._session_ready = True
        self._last_session_snapshot = self._session_snapshot() if restored else None
        self._session_dirty = False
        self.editor.setFocus()
        self._sync_document_list()

    @property
    def editor(self) -> QPlainTextEdit:
        return self.editor_stack.currentWidget()

    @property
    def compare_view(self):
        index = self.tab_bar.currentIndex()
        if 0 <= index < len(self.tabs) and self.tabs[index].kind == "compare":
            return self.tabs[index].widget
        return next((tab.widget for tab in reversed(self.tabs) if tab.kind == "compare"), None)

    def _document_tab_index(self, editor):
        return next((i for i, tab in enumerate(self.tabs) if tab.widget is editor), -1)

    def _comparisons(self):
        return [tab for tab in self.tabs if tab.kind == "compare"]

    def tr(self, chinese: str, english: str, **values) -> str:
        return localized(self.language, chinese, english, **values)

    def _get_editor_state(self, name: str, default=None):
        return getattr(self.editor, name, default)

    def _set_editor_state(self, name: str, value) -> None:
        setattr(self.editor, name, value)

    @property
    def key_style(self):
        return self._get_editor_state("json_key_style", "double")

    @key_style.setter
    def key_style(self, value):
        self._set_editor_state("json_key_style", value)

    @property
    def compact_mode(self):
        return self._get_editor_state("json_compact_mode", False)

    @compact_mode.setter
    def compact_mode(self, value):
        self._set_editor_state("json_compact_mode", value)

    @property
    def current_value(self):
        return self._get_editor_state("json_current_value")

    @current_value.setter
    def current_value(self, value):
        self._set_editor_state("json_current_value", value)

    @property
    def rendered_text(self):
        return self._get_editor_state("json_rendered_text")

    @rendered_text.setter
    def rendered_text(self, value):
        self._set_editor_state("json_rendered_text", value)

    def _session_payload(self) -> dict:
        tabs = []
        documents = [tab for tab in self.tabs if tab.kind == "document"]
        for tab in documents:
            editor = tab.widget
            index = self.tabs.index(tab)
            if editor is None:
                continue
            cursor = editor.textCursor()
            binding = editor.file
            tabs.append({
                "title": self.tab_bar.tabText(index),
                "content": self._file_text(editor),
                **({"file": {"path": str(binding.path), "encoding": binding.encoding,
                            "newline": binding.newline, "bom": binding.bom.hex(),
                            "digest": binding.digest, "saved_text_digest": binding.saved_text_digest}}
                   if binding.path else {}),
                "cursor_position": cursor.position(),
                "cursor_anchor": cursor.anchor(),
                "vertical_scroll": editor.verticalScrollBar().value(),
                "horizontal_scroll": editor.horizontalScrollBar().value(),
                "bookmarks": editor.bookmark_block_numbers(),
                "collapsed_blocks": sorted(editor.collapsed_blocks),
            })
        return {
            "version": 1,
            "active_tab": next((i for i, tab in enumerate(documents) if tab.widget is self.editor), 0),
            "next_tab_number": self.next_tab_number,
            "tabs": tabs,
        }

    def _session_snapshot(self) -> str:
        return json.dumps(
            self._session_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _session_int(value, default: int = 0) -> int:
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default

    def _mark_session_dirty(self):
        if self._session_restoring or not self._session_ready:
            return
        self._session_dirty = True
        self._session_save_timer.start()

    def _save_session_if_dirty(self):
        self._save_session()

    def _save_session(self, force: bool = False) -> bool:
        if not force and not self._session_dirty:
            return False
        snapshot = self._session_snapshot()
        path = session_file_path()
        if snapshot == self._last_session_snapshot and path.exists():
            self._session_dirty = False
            return False

        temporary_name = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=".session-",
                suffix=".tmp",
                dir=str(path.parent),
                delete=False,
            ) as temporary:
                temporary_name = temporary.name
                json.dump(self._session_payload(), temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
            os.replace(temporary_name, path)
        except (OSError, TypeError, ValueError):
            if temporary_name:
                try:
                    os.unlink(temporary_name)
                except OSError:
                    pass
            return False

        self._last_session_snapshot = snapshot
        self._session_dirty = False
        return True

    def _restore_session(self) -> bool:
        path = session_file_path()
        if not path.is_file():
            return False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return False
        saved_tabs = payload.get("tabs")
        if not isinstance(saved_tabs, list):
            return False
        tabs = [item for item in saved_tabs if isinstance(item, dict)]
        if not tabs:
            return False

        self._session_restoring = True
        try:
            for item in tabs:
                self.add_tab()
                index = self.tab_bar.count() - 1
                editor = self.editor_stack.widget(index)
                title = item.get("title")
                if isinstance(title, str) and title.strip():
                    self.tab_bar.setTabText(index, title)
                content = item.get("content", "")
                content = content if isinstance(content, str) else ""
                info = item.get("file")
                if isinstance(info, dict) and isinstance(info.get("path"), str) and Path(info["path"]).is_absolute():
                    encoding = info.get("encoding")
                    newline = info.get("newline")
                    bom = info.get("bom")
                    if encoding in ("utf-8", "utf-16-le", "utf-16-be") and newline in ("\n", "\r", "\r\n") and bom in ("", "efbbbf", "fffe", "feff"):
                        binding = FileBinding(Path(info["path"]), encoding, newline, bytes.fromhex(bom),
                                              info.get("digest", ""), info.get("saved_text_digest", ""))
                        if binding.text_digest(content) == binding.saved_text_digest:
                            try:
                                binding, content = FileBinding.read(binding.path)
                            except (OSError, ValueError):
                                pass  # Keep the recoverable session copy.
                        editor.file = binding
                editor.setPlainText(content)
                self._update_file_icon(editor)

                collapsed = item.get("collapsed_blocks", [])
                if isinstance(collapsed, list):
                    editor.collapsed_blocks = {
                        int(block)
                        for block in collapsed
                        if isinstance(block, int) and not isinstance(block, bool)
                        and block in editor.fold_regions
                    }
                    if editor.collapsed_blocks:
                        editor._apply_fold_visibility()

                bookmarks = item.get("bookmarks", [])
                if isinstance(bookmarks, list):
                    for block in bookmarks:
                        if isinstance(block, int) and not isinstance(block, bool):
                            editor.set_bookmark(block, True)

                maximum = max(0, editor.document().characterCount() - 1)
                position = max(0, min(
                    maximum,
                    self._session_int(item.get("cursor_position", 0)),
                ))
                anchor = max(0, min(
                    maximum,
                    self._session_int(item.get("cursor_anchor", position), position),
                ))
                cursor = editor.textCursor()
                cursor.setPosition(anchor)
                cursor.setPosition(position, QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
                editor.verticalScrollBar().setValue(
                    max(0, self._session_int(item.get("vertical_scroll", 0)))
                )
                editor.horizontalScrollBar().setValue(
                    max(0, self._session_int(item.get("horizontal_scroll", 0)))
                )

            active = max(0, min(
                self.tab_bar.count() - 1,
                self._session_int(payload.get("active_tab", 0)),
            ))
            self.tab_bar.setCurrentIndex(active)
            self.editor_stack.setCurrentIndex(active)

            next_number = payload.get("next_tab_number")
            if isinstance(next_number, int) and not isinstance(next_number, bool):
                self.next_tab_number = max(self.next_tab_number, next_number)
            self._update_tab_count_button()
            self._refresh_active_status()
            self._update_fold_button()
            return True
        except (TypeError, ValueError, OverflowError):
            return False
        finally:
            self._session_restoring = False

    def _button(self, text: str, primary: bool = False) -> QPushButton:
        button = QPushButton(text)
        button.setProperty("primary", primary)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    def _build_ui(self):
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 10)
        layout.setSpacing(0)

        self.drag_bar = DragBar()
        self.drag_bar.setObjectName("dragBar")
        self.drag_bar.setMinimumHeight(42)
        title_row = QHBoxLayout(self.drag_bar)
        title_row.setContentsMargins(20, 6, 18, 4)
        title = QLabel(APP_NAME)
        title.setObjectName("title")
        self.subtitle = QLabel("粘贴、整理和定位 JSON")
        self.subtitle.setObjectName("subtitle")
        title_row.addWidget(title)
        version = QLabel(APP_VERSION)
        version.setObjectName("headerVersion")
        title_row.addWidget(version)
        title_row.addSpacing(10)
        title_row.addWidget(self.subtitle)
        title_row.addStretch()
        self.settings_button = QToolButton()
        self.settings_button.setText("⚙ 设置")
        self.settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.theme_menu = QMenu(self.settings_button)
        self.theme_group = QActionGroup(self)
        self.theme_group.setExclusive(True)
        self.dark_action = QAction("深色主题", self, checkable=True)
        self.light_action = QAction("浅色主题", self, checkable=True)
        self.theme_group.addAction(self.dark_action)
        self.theme_group.addAction(self.light_action)
        self.appearance_section = self.theme_menu.addSection("外观")
        self.theme_menu.addActions((self.light_action, self.dark_action))
        self.theme_menu.addSeparator()
        self.more_settings_action = QAction("更多设置", self)
        self.theme_menu.addAction(self.more_settings_action)
        self.about_action = QAction("关于", self)
        self.theme_menu.addAction(self.about_action)
        self.settings_button.setMenu(self.theme_menu)
        self.file_button = QToolButton()
        self.file_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.file_button)
        self.file_button.setMenu(menu)
        self.file_actions = []
        for key, handler in ((QKeySequence.StandardKey.Open, self.open_files),
                             (QKeySequence.StandardKey.Save, self.save_active_file),
                             (QKeySequence.StandardKey.SaveAs, lambda: self.save_active_file(save_as=True))):
            action = menu.addAction("")
            action.setShortcut(key)
            action.triggered.connect(handler)
            self.addAction(action)
            self.file_actions.append(action)
        self.setAcceptDrops(True)
        title_row.addWidget(self.file_button)
        title_row.addWidget(self.settings_button)
        layout.addWidget(self.drag_bar)

        self.tab_row_widget = QFrame()
        self.tab_row_widget.setObjectName("tabRow")
        tab_row = QHBoxLayout(self.tab_row_widget)
        tab_row.setContentsMargins(20, 4, 20, 5)
        tab_row.setSpacing(5)
        self.tab_bar = DocumentTabBar()
        self.tab_bar.setObjectName("documentTabs")
        self.tab_bar.setMovable(True)
        self.tab_bar.setTabsClosable(True)
        self.tab_bar.setExpanding(False)
        self.tab_bar.setElideMode(Qt.TextElideMode.ElideRight)
        self.tab_bar.setUsesScrollButtons(False)
        self.tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tab_bar.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.tab_bar.overflow_callback = self._update_tab_navigation
        self.tab_left_button = QToolButton()
        self.tab_left_button.setObjectName("tabScrollLeft")
        self.tab_left_button.setText("<")
        self.tab_left_button.setToolTip("向左浏览标签")
        self.tab_left_button.setAccessibleName("向左浏览标签")
        self.tab_right_button = QToolButton()
        self.tab_right_button.setObjectName("tabScrollRight")
        self.tab_right_button.setText(">")
        self.tab_right_button.setToolTip("向右浏览标签")
        self.tab_right_button.setAccessibleName("向右浏览标签")
        self.tab_left_button.hide()
        self.tab_right_button.hide()
        self.add_tab_button = QToolButton()
        self.add_tab_button.setObjectName("addTab")
        self.add_tab_button.setText("+(0)")
        self.add_tab_button.setToolTip("新建标签页")
        self.focus_mode_button = self._button("专注编辑")
        self.focus_mode_button.setCheckable(True)
        self.documents_button = QToolButton()
        self.documents_button.setObjectName("compareFilesButton")
        self.documents_button.setCheckable(True)
        self.documents_button.setChecked(setting_as_bool(self.settings, "documents_visible", True))
        tab_row.addWidget(self.documents_button)
        tab_row.addWidget(self.tab_bar)
        tab_row.addWidget(self.tab_left_button)
        tab_row.addWidget(self.tab_right_button)
        tab_row.addWidget(self.add_tab_button)
        tab_row.addStretch()
        tab_row.addWidget(self.focus_mode_button)
        layout.addWidget(self.tab_row_widget)

        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        tools = QHBoxLayout(toolbar)
        tools.setContentsMargins(10, 8, 10, 8)
        tools.setSpacing(7)
        self.format_button = self._button("格式化", True)
        self.compact_button = self._button("压缩JSON")
        self.copy_postman_button = self._button("拷贝Postman JSON")
        self.remove_null_button = self._button("移除null值")
        self.sort_menu_button = QToolButton()
        self.sort_menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.sort_menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sort_menu = QMenu(self.sort_menu_button)
        self.sort_keys_ascending_action = self.sort_menu.addAction("按key升序")
        self.sort_keys_descending_action = self.sort_menu.addAction("按key降序")
        self.sort_menu_button.setMenu(self.sort_menu)
        self.key_value_menu_button = QToolButton()
        self.key_value_menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.key_value_menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.key_value_menu = QMenu(self.key_value_menu_button)
        self.bare_action = self.key_value_menu.addAction("key无引号")
        self.double_action = self.key_value_menu.addAction("key双引号")
        self.single_action = self.key_value_menu.addAction("key单引号")
        self.key_value_menu.addSeparator()
        self.key_value_double_action = self.key_value_menu.addAction("value双引号")
        self.key_value_single_action = self.key_value_menu.addAction("value单引号")
        self.key_value_menu.addSeparator()
        self.key_initial_upper_action = self.key_value_menu.addAction("key首字母大写")
        self.key_initial_lower_action = self.key_value_menu.addAction("key首字母小写")
        self.key_value_menu.addSeparator()
        self.remove_quote_escapes_action = self.key_value_menu.addAction("移除单/双引号转义")
        self.escape_double_quotes_action = self.key_value_menu.addAction("key-value双引号转义")
        self.escape_single_quotes_action = self.key_value_menu.addAction("key-value单引号转义")
        self.key_value_menu_button.setMenu(self.key_value_menu)
        self.wrap_button = self._button("换行")
        self.wrap_button.setCheckable(True)
        self.wrap_button.setChecked(self.line_wrap_enabled)
        self.selection_highlight_button = QToolButton()
        self.selection_highlight_button.setCheckable(True)
        self.selection_highlight_button.setChecked(self.selection_highlight_enabled)
        self.selection_highlight_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.selection_highlight_menu = QMenu(self.selection_highlight_button)
        self.selection_highlight_case_action = self.selection_highlight_menu.addAction("")
        self.selection_highlight_case_action.setCheckable(True)
        self.selection_highlight_case_action.setChecked(self.selection_highlight_case_sensitive)
        self.selection_highlight_word_action = self.selection_highlight_menu.addAction("")
        self.selection_highlight_word_action.setCheckable(True)
        self.selection_highlight_word_action.setChecked(self.selection_highlight_whole_word)
        self.selection_highlight_button.setMenu(self.selection_highlight_menu)
        self.fold_button = self._button("折叠")
        self.fold_button.setEnabled(False)
        self.paste_button = self._button("从剪贴板粘贴")
        self.clear_button = self._button("清空")
        for button in (self.format_button, self.compact_button, self.copy_postman_button,
                       self.remove_null_button, self.sort_menu_button, self.key_value_menu_button):
            tools.addWidget(button)
        tools.addStretch()
        tools.addWidget(self.wrap_button)
        tools.addWidget(self.selection_highlight_button)
        tools.addWidget(self.fold_button)
        tools.addWidget(self.paste_button)
        tools.addWidget(self.clear_button)
        self.toolbar_container = QWidget()
        toolbar_layout = QVBoxLayout(self.toolbar_container)
        toolbar_layout.setContentsMargins(20, 7, 20, 0)
        toolbar_layout.addWidget(toolbar)
        self.toolbar_stack = WorkspaceToolbarStack()
        self.toolbar_stack.addWidget(self.toolbar_container)
        layout.addWidget(self.toolbar_stack)

        self.editor_stack = QStackedWidget()
        self.editor_stack.setObjectName("editorStack")
        self.editor_container = QWidget()
        editor_layout = QVBoxLayout(self.editor_container)
        editor_layout.setContentsMargins(20, 12, 20, 0)
        editor_layout.addWidget(self.editor_stack)
        self.workspace = QStackedWidget()
        self.workspace.addWidget(self.editor_container)
        self.document_sidebar = QWidget()
        sidebar_layout = QVBoxLayout(self.document_sidebar)
        sidebar_layout.setContentsMargins(8, 12, 4, 0)
        self.documents_label = QLabel()
        sidebar_layout.addWidget(self.documents_label)
        self.document_list = DocumentList()
        list_font = self.document_list.font()
        list_font.setPointSizeF(list_font.pointSizeF() + 1)
        self.document_list.setFont(list_font)
        self.document_list.setIconSize(self.tab_bar.iconSize())
        self.document_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.document_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.document_list.setMinimumWidth(100)
        sidebar_layout.addWidget(self.document_list)
        self.workspace_splitter = QSplitter()
        self.workspace_splitter.addWidget(self.document_sidebar)
        self.workspace_splitter.addWidget(self.workspace)
        self.workspace_splitter.setCollapsible(1, False)
        self.workspace_splitter.setStretchFactor(1, 1)
        sidebar_width = setting_as_int(self.settings, "documents_width", 200, 100, 600)
        self.workspace_splitter.setSizes([sidebar_width, 1300])
        self.document_sidebar.setVisible(self.documents_button.isChecked())
        layout.addWidget(self.workspace_splitter, 1)
        self._build_search_bar()
        self.editor_container.installEventFilter(self)

        self.hint = QLabel(self.default_hint)
        self.hint.setObjectName("hint")
        self.hint_container = QWidget()
        hint_layout = QHBoxLayout(self.hint_container)
        hint_layout.setContentsMargins(20, 8, 20, 0)
        hint_layout.addWidget(self.hint)
        layout.addWidget(self.hint_container)
        self.setCentralWidget(root)

        self.status_bar = QStatusBar()
        self.status_bar.setSizeGripEnabled(False)
        self.status_bar.setMinimumHeight(38)
        self.path_label = QLabel("路径  $")
        self.path_label.setObjectName("path")
        self.copy_path_label = QLabel("复制JSON Path ->")
        self.copy_full = QToolButton()
        self.copy_full.setText("复制 $")
        self.copy_plain = QToolButton()
        self.copy_plain.setText("复制无 $")
        self.position_label = QLabel("行 1，列 1")
        self.stats_label = QLabel("等待输入")
        self.bookmark_label = QLabel("书签 0 / 0")
        self.status_bar.addWidget(self.path_label, 1)
        self.status_bar.addWidget(self.copy_path_label)
        self.status_bar.addWidget(self.copy_full)
        self.status_bar.addWidget(self.copy_plain)
        self.status_bar.addWidget(self.bookmark_label)
        self.status_bar.addPermanentWidget(self.stats_label)
        self.status_bar.addPermanentWidget(self.position_label)
        self.setStatusBar(self.status_bar)

    def _build_search_bar(self):
        self.search_bar = QFrame(self.editor_container)
        self.search_bar.setObjectName("searchBar")
        self.search_bar.setFixedHeight(43)
        search_layout = QHBoxLayout(self.search_bar)
        search_layout.setContentsMargins(7, 5, 7, 5)
        search_layout.setSpacing(3)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("searchInput")
        self.search_input.setPlaceholderText("查找")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setMinimumWidth(180)
        self.search_input.installEventFilter(self)
        self.match_label = QLabel("0 of 0")
        self.match_label.setObjectName("matchCount")
        self.match_label.setMinimumWidth(58)
        self.match_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.case_button = QToolButton()
        self.case_button.setIcon(search_option_icon("case"))
        self.case_button.setToolTip("大小写敏感")
        self.case_button.setCheckable(True)
        self.case_button.setObjectName("searchOption")
        self.word_button = QToolButton()
        self.word_button.setIcon(search_option_icon("word"))
        self.word_button.setToolTip("Whole Word")
        self.word_button.setCheckable(True)
        self.word_button.setObjectName("searchOption")
        self.selection_button = QToolButton()
        self.selection_button.setIcon(search_option_icon("selection"))
        self.selection_button.setToolTip("Find in Selection")
        self.selection_button.setCheckable(True)
        self.selection_button.setObjectName("searchOption")

        self.search_scope = QComboBox()
        self.search_scope.setObjectName("searchScope")
        self.search_scope.addItem("都搜索", "all")
        self.search_scope.addItem("仅属性名", "keys")
        self.search_scope.addItem("仅属性值", "values")

        self.search_up_button = QToolButton()
        self.search_up_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowUp))
        self.search_up_button.setToolTip("上一个匹配（Shift+Enter）")
        self.search_down_button = QToolButton()
        self.search_down_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowDown))
        self.search_down_button.setToolTip("下一个匹配（Enter）")
        self.search_close_button = QToolButton()
        self.search_close_button.setIcon(search_option_icon("close"))
        self.search_close_button.setToolTip("关闭查找（Esc）")

        for button in (
            self.case_button, self.word_button, self.selection_button,
            self.search_up_button, self.search_down_button, self.search_close_button,
        ):
            button.setFixedSize(28, 28)

        for widget in (
            self.search_input, self.match_label, self.case_button, self.word_button,
            self.selection_button, self.search_scope, self.search_up_button,
            self.search_down_button, self.search_close_button,
        ):
            search_layout.addWidget(widget)
        self.search_bar.hide()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            if self._handle_file_drop(event):
                return True
        if event.type() == QEvent.Type.FocusIn:
            view = self.compare_view
            if view and watched in (view.left, view.right):
                view.active_side = int(watched is view.right)
        if watched is self.editor_container and event.type() == QEvent.Type.Resize:
            self._position_search_bar()
        if watched is self.search_input and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                direction = -1 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
                self.navigate_search(direction)
                return True
        return super().eventFilter(watched, event)

    def _handle_file_drop(self, event):
        paths = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if not paths:
            return False
        event.acceptProposedAction()
        if event.type() == QEvent.Type.Drop:
            self._open_paths(paths)
        return True

    def dragEnterEvent(self, event):
        if not self._handle_file_drop(event):
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        if not self._handle_file_drop(event):
            super().dropEvent(event)

    def _position_search_bar(self):
        if not hasattr(self, "search_bar"):
            return
        width = min(690, max(560, self.editor_container.width() - 50))
        self.search_bar.setGeometry(
            self.editor_container.width() - width - 25,
            15,
            width,
            self.search_bar.height(),
        )
        self.search_bar.raise_()

    def _connect(self):
        self.documents_button.toggled.connect(self._toggle_documents)
        self.workspace_splitter.splitterMoved.connect(self._save_documents_width)
        self.document_list.itemClicked.connect(self._document_clicked)
        self.document_list.customContextMenuRequested.connect(self._show_document_menu)
        self.format_button.clicked.connect(
            lambda: self.apply_transform(False, "double", preserve_source=True)
        )
        self.compact_button.clicked.connect(lambda: self.apply_transform(True, "double"))
        self.copy_postman_button.clicked.connect(self.copy_postman_json)
        self.remove_null_button.clicked.connect(self.remove_null_fields)
        self.sort_keys_ascending_action.triggered.connect(lambda: self.sort_keys(reverse=False))
        self.sort_keys_descending_action.triggered.connect(lambda: self.sort_keys(reverse=True))
        self.bare_action.triggered.connect(lambda: self.apply_transform(
            self.compact_mode, "bare", preserve_presentation=True
        ))
        self.double_action.triggered.connect(lambda: self.apply_transform(
            self.compact_mode, "double", preserve_presentation=True
        ))
        self.single_action.triggered.connect(lambda: self.apply_transform(
            self.compact_mode, "single", preserve_presentation=True
        ))
        self.key_value_double_action.triggered.connect(lambda: self.apply_transform(
            self.compact_mode, "double", preserve_presentation=True, value_quote="double"
        ))
        self.key_value_single_action.triggered.connect(lambda: self.apply_transform(
            self.compact_mode, "double", preserve_presentation=True, value_quote="single"
        ))
        self.key_initial_upper_action.triggered.connect(
            lambda: self.apply_key_initial_case(uppercase=True)
        )
        self.key_initial_lower_action.triggered.connect(
            lambda: self.apply_key_initial_case(uppercase=False)
        )
        self.remove_quote_escapes_action.triggered.connect(
            lambda: self.apply_quote_escapes(target_quote=None)
        )
        self.escape_double_quotes_action.triggered.connect(
            lambda: self.apply_quote_escapes(target_quote="double")
        )
        self.escape_single_quotes_action.triggered.connect(
            lambda: self.apply_quote_escapes(target_quote="single")
        )
        self.wrap_button.toggled.connect(self.set_line_wrap_enabled)
        self.selection_highlight_button.toggled.connect(self.set_selection_highlight_enabled)
        self.selection_highlight_case_action.toggled.connect(self.set_selection_highlight_case_sensitive)
        self.selection_highlight_word_action.toggled.connect(self.set_selection_highlight_whole_word)
        self.fold_button.clicked.connect(self.toggle_all_folds)
        self.focus_mode_button.toggled.connect(self.toggle_focus_mode)
        self.paste_button.clicked.connect(self.paste)
        self.clear_button.clicked.connect(lambda: self.editor.clear())
        self.copy_full.clicked.connect(lambda: self.copy_path(True))
        self.copy_plain.clicked.connect(lambda: self.copy_path(False))
        self.dark_action.triggered.connect(lambda: self.apply_theme("dark"))
        self.light_action.triggered.connect(lambda: self.apply_theme("light"))
        self.about_action.triggered.connect(self.show_about)
        self.more_settings_action.triggered.connect(self.show_more_settings)
        self.add_tab_button.clicked.connect(self.add_tab)
        self.tab_left_button.clicked.connect(lambda: self.navigate_tab(-1))
        self.tab_right_button.clicked.connect(lambda: self.navigate_tab(1))
        self.tab_bar.currentChanged.connect(self.switch_tab)
        self.tab_bar.tabCloseRequested.connect(self._close_tab_from_button)
        self.tab_bar.middleClickCloseRequested.connect(
            lambda index: self.close_tab(index, confirm=False)
        )
        self.tab_bar.tabBarDoubleClicked.connect(self.rename_tab)
        self.tab_bar.tabMoved.connect(self.move_tab)
        self.tab_bar.customContextMenuRequested.connect(self.show_tab_context_menu)
        for shortcut in ("Ctrl+F2", "Meta+F2"):
            QShortcut(QKeySequence(shortcut), self, activated=self.toggle_bookmark)
        QShortcut(QKeySequence("F2"), self, activated=lambda: self.navigate_bookmark(1))
        QShortcut(QKeySequence("Shift+F2"), self, activated=lambda: self.navigate_bookmark(-1))
        self.search_input.textChanged.connect(lambda: self.perform_search())
        self.case_button.toggled.connect(lambda: self.perform_search())
        self.word_button.toggled.connect(lambda: self.perform_search())
        self.selection_button.toggled.connect(self._toggle_find_in_selection)
        self.search_scope.currentIndexChanged.connect(lambda: self.perform_search())
        self.search_up_button.clicked.connect(lambda: self.navigate_search(-1))
        self.search_down_button.clicked.connect(lambda: self.navigate_search(1))
        self.search_close_button.clicked.connect(self.close_search)
        QShortcut(
            QKeySequence("Ctrl+Return"),
            self,
            activated=lambda: self.apply_transform(False, "double", preserve_source=True),
        )
        QShortcut(QKeySequence("Ctrl+Shift+M"), self, activated=lambda: self.apply_transform(True, "double"))
        QShortcut(QKeySequence("Ctrl+T"), self, activated=self.add_tab)
        QShortcut(QKeySequence("Ctrl+W"), self, activated=self._close_current_view)
        focus_modifier = "Meta" if sys.platform == "darwin" else "Ctrl"
        QShortcut(
            QKeySequence(f"{focus_modifier}+Shift+F"),
            self,
            activated=lambda: self.toggle_focus_mode(not self.focus_mode_enabled),
        )
        zoom_modifier = "Meta" if sys.platform == "darwin" else "Ctrl"
        for key, adjustment in (("+", 1), ("=", 1), ("-", -1), ("0", 0)):
            QShortcut(
                QKeySequence(f"{zoom_modifier}+{key}"),
                self,
                activated=lambda change=adjustment: self.adjust_editor_font_size(change),
            )
        QShortcut(QKeySequence.StandardKey.Find, self, activated=self.open_search)
        QShortcut(QKeySequence("Escape"), self, activated=self.close_search)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(lambda: self._save_session(force=True))

    def toggle_focus_mode(self, enabled: bool):
        """Show the editor with only its compact tab strip for more working room."""
        self.documents_button.setVisible(not enabled)
        self.focus_mode_enabled = enabled
        self._update_document_sidebar()
        self.drag_bar.setVisible(not enabled)
        self.toolbar_stack.setVisible(not enabled or self._compare_visible)
        self.hint_container.setVisible(not enabled and not self._compare_visible)
        self.status_bar.setVisible(not enabled and not self._compare_visible)
        if self.focus_mode_button.isChecked() != enabled:
            self.focus_mode_button.setChecked(enabled)
        self._update_focus_mode_button()
        (self.compare_view.primary_editor if self._compare_visible else self.editor).setFocus()

    def _update_document_sidebar(self):
        self.documents_button.setEnabled(not self._compare_visible)
        visible = self.documents_button.isChecked() and not self.focus_mode_enabled and not self._compare_visible
        self.document_sidebar.setVisible(visible)
        if visible and self.workspace_splitter.sizes()[0] == 0:
            width = setting_as_int(self.settings, "documents_width", 200, 100, 600)
            self.workspace_splitter.setSizes([width, max(300, self.workspace_splitter.width() - width)])

    def _toggle_documents(self, visible):
        self._update_document_sidebar()
        self.settings.setValue("documents_visible", visible)

    def _save_documents_width(self, *_):
        width = self.workspace_splitter.sizes()[0]
        if width >= 100 and self.documents_button.isChecked():
            self.settings.setValue("documents_width", width)

    def _sync_document_list(self):
        selected = {item.data(Qt.ItemDataRole.UserRole) for item in self.document_list.selectedItems()}
        with QSignalBlocker(self.document_list):
            self.document_list.clear()
            for index, tab in enumerate(self.tabs):
                if tab.kind != "document":
                    continue
                editor = tab.widget
                item = QListWidgetItem(self.tab_bar.tabText(index))
                item.setData(Qt.ItemDataRole.UserRole, editor.document_id)
                item.setToolTip(str(editor.file.path or item.text()))
                item.setIcon(self.tab_bar.tabIcon(index))
                font = self.document_list.font()
                font.setBold(editor is self.editor)
                item.setFont(font)
                self.document_list.addItem(item)
                item.setSelected(editor.document_id in selected)
        for tab in self._comparisons():
            view = tab.widget
            sources = [self._find_document(key) for key in tab.sources]
            view.available = all(source is not None for source in sources)
            for pane, source in zip((view.left, view.right), sources):
                pane.setReadOnly(source is None)
            for label, source in zip(view.titles, sources):
                label.setEnabled(source is not None)
                if source is not None:
                    label.setText(self.tab_bar.tabText(self._document_tab_index(source)))
                label.setToolTip(label.text())
            self.tab_bar.setTabText(self.tabs.index(tab), " ↔ ".join(label.text() for label in view.titles))
            view.update_message()

    def _find_document(self, document_id):
        for index in range(self.editor_stack.count()):
            editor = self.editor_stack.widget(index)
            if editor.document_id == document_id:
                return editor
        return None

    def _document_clicked(self, item):
        if QApplication.keyboardModifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.ShiftModifier):
            return
        editor = self._find_document(item.data(Qt.ItemDataRole.UserRole))
        if editor is not None:
            index = self._document_tab_index(editor)
            self.tab_bar.setCurrentIndex(index)
            self.switch_tab(index)
            editor.setFocus()

    def _create_document_menu(self):
        menu = QMenu(self.document_list)
        selected = self.document_list.selectedItems()
        if len(selected) == 1:
            editor = self._find_document(selected[0].data(Qt.ItemDataRole.UserRole))
            return self._create_tab_context_menu(self._document_tab_index(editor))
        if len(selected) == 2:
            action = menu.addAction(self.tr("对比", "Compare"))
            action.triggered.connect(self._compare_selected_documents)
        return menu

    def _show_document_menu(self, position):
        if self.document_list.itemAt(position) is not None:
            menu = self._create_document_menu()
            if not menu.isEmpty():
                menu.exec(self.document_list.viewport().mapToGlobal(position))

    def _compare_selected_documents(self):
        items = sorted(self.document_list.selectedItems(), key=self.document_list.row)
        if len(items) != 2:
            return
        sources = tuple(item.data(Qt.ItemDataRole.UserRole) for item in items)
        existing = next((tab for tab in self._comparisons() if tab.sources == sources), None)
        if existing is not None:
            self.tab_bar.setCurrentIndex(self.tabs.index(existing))
            return
        view = CompareView(JsonHighlighter, highlight=self.settings.value("diff_highlight", "words"),
                           viewer=self.settings.value("diff_viewer", "side"),
                           align=setting_as_bool(self.settings, "diff_align", False),
                           wrap=setting_as_bool(self.settings, "diff_wrap", False),
                           sync=setting_as_bool(self.settings, "diff_sync", True))
        tab = WorkspaceTab("compare", view, sources)
        self.tabs.append(tab)
        self.workspace.addWidget(view)
        self.toolbar_stack.addWidget(view.toolbar)
        view.set_title_font_size(self.ui_font_size + 1)
        view.set_appearance(self.theme, self.editor_font_size)
        view.retranslate(self.language)
        view.textEdited.connect(lambda side, text: self._apply_comparison_edit(tab, side, text))
        view.historyRequested.connect(lambda side, redo: self._comparison_history(tab, side, redo))
        view.fontZoomRequested.connect(self.adjust_editor_font_size)
        view.active_side = 1 if view.unified else 0
        for side, (title, pane) in enumerate(zip(view.titles, (view.left, view.right))):
            title.clicked.connect(lambda checked=False, side=side: self._activate_source(tab, side))
            pane.installEventFilter(self)
            pane.viewport().installEventFilter(self)
        view.swapRequested.connect(lambda: self._swap_compare(tab))
        with QSignalBlocker(self.tab_bar):
            index = self.tab_bar.addTab(self._compare_icon, "")
        self._sync_document_list()
        self._refresh_compare(tab)
        self.tab_bar.setCurrentIndex(index)
        self.switch_tab(index)
        self._update_tab_count_button()

    def _activate_source(self, tab, side):
        editor = self._find_document(tab.sources[side])
        if editor is not None:
            self.tab_bar.setCurrentIndex(self._document_tab_index(editor))
            editor.setFocus()

    def _apply_comparison_edit(self, tab, side, text):
        source = self._find_document(tab.sources[side])
        if source is not None:
            update_document_text(source, source.toPlainText(), text)

    def _comparison_history(self, tab, side, redo):
        source = self._find_document(tab.sources[side])
        if source is not None:
            (source.redo if redo else source.undo)()

    def _refresh_compare(self, tab=None):
        if tab is None:
            tab = next((item for item in self._comparisons() if item.widget is self.compare_view), None)
        if tab is None:
            return
        sources = [self._find_document(key) for key in tab.sources]
        self._sync_document_list()
        if all(source is not None for source in sources):
            tab.widget.start(*(source.toPlainText() for source in sources))

    def _swap_compare(self, tab=None):
        if tab is None:
            tab = next((item for item in self._comparisons() if item.widget is self.compare_view), None)
        if tab is None:
            return
        tab.sources = tab.sources[::-1]
        view = tab.widget
        titles = [label.text() for label in view.titles][::-1]
        for label, title in zip(view.titles, titles):
            label.setText(title)
        view.swap_snapshot()
        self._sync_document_list()

    def _set_workspace_mode(self, view=None):
        self._compare_visible = view is not None
        self._update_document_sidebar()
        self.toolbar_stack.setCurrentWidget(view.toolbar if view is not None else self.toolbar_container)
        self.toolbar_stack.setVisible(view is not None or not self.focus_mode_enabled)
        if view is not None:
            self.close_search()
        self.workspace.setCurrentWidget(view if view is not None else self.editor_container)
        for widget in (self.hint_container, self.status_bar):
            widget.setVisible(view is None and not self.focus_mode_enabled)
        target = view.primary_editor if view is not None else self.editor
        if target is not None:
            target.setFocus()

    def _show_compare(self, visible):
        target = self.compare_view if visible else self.editor
        index = next((i for i, tab in enumerate(self.tabs) if tab.widget is target), -1)
        if index >= 0:
            self.tab_bar.setCurrentIndex(index)
            self.switch_tab(index)

    def _close_current_view(self):
        self.close_tab(self.tab_bar.currentIndex())

    def _update_focus_mode_button(self):
        shortcut = "⌘⇧F" if sys.platform == "darwin" else "Ctrl+Shift+F"
        if self.focus_mode_enabled:
            self.focus_mode_button.setText(self.tr("退出专注", "Exit Focus"))
            self.focus_mode_button.setToolTip(self.tr(
                "恢复完整界面（{shortcut}）",
                "Restore the full interface ({shortcut})",
                shortcut=shortcut,
            ))
        else:
            self.focus_mode_button.setText(self.tr("专注编辑", "Focus Editor"))
            self.focus_mode_button.setToolTip(self.tr(
                "最大化编辑区域（{shortcut}）",
                "Maximize the editor area ({shortcut})",
                shortcut=shortcut,
            ))

    def _create_editor(self) -> JsonEditor:
        editor = JsonEditor(
            self.theme,
            setting_as_bool(
                self.settings,
                "show_line_numbers",
                default_setting("show_line_numbers", True),
            ),
        )
        editor.set_brace_guides_visible(
            setting_as_bool(
                self.settings,
                "brace_guides",
                default_setting("brace_guides", True),
            )
        )
        editor.setObjectName("editor")
        editor.document_id = uuid4().hex
        editor.file = FileBinding()
        editor.viewport().installEventFilter(self)
        editor.setPlaceholderText(self.tr(
            '在这里粘贴 JSON，例如：\n日志前缀... {"user": {"name": "Alice"}} ...尾部内容',
            'Paste JSON here, for example:\nLog prefix... {"user": {"name": "Alice"}} ...suffix',
        ))
        editor.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth
            if self.line_wrap_enabled
            else QPlainTextEdit.LineWrapMode.NoWrap
        )
        font = QFont("JetBrains Mono")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPointSize(self.editor_font_size)
        editor.setFont(font)
        # One formatting level is a tab displayed at the same width as the
        # original two-space indentation. Tabs remain stable when Qt falls
        # back to CJK fonts for syntax-highlighted property names.
        editor.setTabStopDistance(editor.fontMetrics().horizontalAdvance("  "))
        editor.json_current_value = None
        editor.json_rendered_text = None
        editor.json_key_style = "double"
        editor.json_compact_mode = False
        editor.search_state = SearchState()
        editor.json_stats_text = self.tr("等待输入", "Waiting for input")
        editor.json_stats_state = "waiting"
        editor.json_stats_counts = None
        editor.json_highlighter = JsonHighlighter(editor.document(), self.theme)
        editor._update_brace_highlight()
        editor.foldStateChanged.connect(lambda _collapsed, current=editor: self._fold_state_changed(current))
        editor.bookmarksChanged.connect(lambda current=editor: self._editor_bookmarks_changed(current))
        editor.cursorPositionChanged.connect(lambda current=editor: self._editor_cursor_changed(current))
        editor.selectionChanged.connect(lambda current=editor: self._editor_selection_changed(current))
        editor.textChanged.connect(lambda current=editor: self._editor_text_changed(current))
        editor.fontZoomRequested.connect(self.adjust_editor_font_size)
        return editor

    def add_tab(self, checked: bool = False):
        editor = self._create_editor()
        title = f"untitled-{self.next_tab_number}"
        self.next_tab_number += 1
        self.tabs.append(WorkspaceTab("document", editor))
        with QSignalBlocker(self.tab_bar):
            index = self.tab_bar.addTab(title)
        self.editor_stack.addWidget(editor)
        self._update_tab_count_button()
        self.tab_bar.setCurrentIndex(index)
        self.switch_tab(index)
        self._update_fold_button()
        editor.setFocus()
        self._mark_session_dirty()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._schedule_disk_check()

    def _schedule_disk_check(self):
        if getattr(self, "_session_ready", False) and not self._checking_files:
            self._disk_check_timer.start(0)

    def _check_focused_files(self):
        index = self.tab_bar.currentIndex()
        if not self.isActiveWindow() or not 0 <= index < len(self.tabs):
            return
        tab = self.tabs[index]
        editors = ([tab.widget] if tab.kind == "document"
                   else [self._find_document(key) for key in tab.sources])
        self._checking_files = True
        try:
            for editor in editors:
                if editor is None or editor.file.path is None:
                    continue
                if self._check_file(editor):
                    break
        finally:
            self._checking_files = False

    def _check_file(self, editor):
        path = editor.file.path
        try:
            if hashlib.sha256(path.read_bytes()).hexdigest() == editor.file.digest:
                return False
            title = self.tr("文件已被修改", "File has been modified")
            button = self.tr("重新加载", "Reload")
            deleted = False
        except FileNotFoundError:
            title = self.tr("文件已被删除", "File has been deleted")
            button = self.tr("确认", "OK")
            deleted = True
        except OSError as error:
            self._file_error(path, error)
            return False

        box = QMessageBox(QMessageBox.Icon.Warning, title, f"{title}\n{path}", parent=self)
        box.addButton(button, QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if deleted:
            for tab in list(self._comparisons()):
                if editor.document_id in tab.sources:
                    self.close_tab(self.tabs.index(tab), confirm=False)
            editor.file = FileBinding()
            self.close_tab(self._document_tab_index(editor), confirm=False)
            self._disk_check_timer.start(0)
            return True
        try:
            binding, content = FileBinding.read(path)
        except FileNotFoundError:
            self._disk_check_timer.start(0)
            return True
        except (OSError, ValueError) as error:
            self._file_error(path, error)
            return False
        editor.file = binding
        editor.setPlainText(content)
        self._update_file_icon(editor)
        self._mark_session_dirty()
        return False

    def switch_tab(self, index: int):
        if 0 <= index < len(self.tabs):
            self._schedule_disk_check()
            tab = self.tabs[index]
            if tab.kind == "compare":
                self._set_workspace_mode(tab.widget)
                self._update_tab_navigation()
                return
            target = tab.widget
            if target is not self._search_editor:
                self._save_search_state()
            self.editor_stack.setCurrentWidget(target)
            if target is not self._search_editor:
                self._search_editor = target
                self._restore_search_state()
            self._refresh_active_status()
            self._update_tab_navigation()
            self._update_fold_button()
            self._update_selection_highlights()
            self._mark_session_dirty()
            self._set_workspace_mode()
            self._sync_document_list()

    def _fold_state_changed(self, editor: JsonEditor):
        if editor is self.editor:
            self._update_fold_button()
        self._mark_session_dirty()

    def _editor_bookmarks_changed(self, editor: JsonEditor):
        if editor is self.editor:
            self._update_bookmark_status()
        self._mark_session_dirty()

    def _update_fold_button(self):
        editor = self.editor
        if editor is None:
            self.fold_button.setText(self.tr("折叠", "Collapse"))
            self.fold_button.setEnabled(False)
            return
        collapsed = bool(editor.collapsed_blocks)
        self.fold_button.setText(
            self.tr("展开", "Expand") if collapsed else self.tr("折叠", "Collapse")
        )
        self.fold_button.setEnabled(bool(editor.fold_regions))

    def set_line_wrap_enabled(self, enabled: bool):
        """Apply and persist the global editor line-wrap preference."""
        self.line_wrap_enabled = bool(enabled)
        self.settings.setValue("line_wrap", self.line_wrap_enabled)
        self.settings.sync()
        mode = (
            QPlainTextEdit.LineWrapMode.WidgetWidth
            if self.line_wrap_enabled
            else QPlainTextEdit.LineWrapMode.NoWrap
        )
        for index in range(self.editor_stack.count()):
            self.editor_stack.widget(index).setLineWrapMode(mode)

    def set_selection_highlight_enabled(self, enabled: bool):
        self.selection_highlight_enabled = bool(enabled)
        self.settings.setValue("selection_highlight_enabled", self.selection_highlight_enabled)
        if self.selection_highlight_enabled:
            self._update_selection_highlights()
            return
        for index in range(self.editor_stack.count()):
            self.editor_stack.widget(index).set_selection_highlight_extra_selections([])

    def set_selection_highlight_case_sensitive(self, enabled: bool):
        self.selection_highlight_case_sensitive = bool(enabled)
        self.settings.setValue("selection_highlight_case_sensitive", self.selection_highlight_case_sensitive)
        self._update_selection_highlights()

    def set_selection_highlight_whole_word(self, enabled: bool):
        self.selection_highlight_whole_word = bool(enabled)
        self.settings.setValue("selection_highlight_whole_word", self.selection_highlight_whole_word)
        self._update_selection_highlights()

    def _update_selection_highlights(self):
        """Highlight all current-tab matches for the active editor selection."""
        editor = self.editor
        if editor is None:
            return
        if not self.selection_highlight_enabled:
            editor.set_selection_highlight_extra_selections([])
            return
        cursor = editor.textCursor()
        query = cursor.selectedText().replace("\u2029", "\n")
        if not cursor.hasSelection() or not query or not query.strip():
            editor.set_selection_highlight_extra_selections([])
            return

        flags = QTextDocument.FindFlags()
        if self.selection_highlight_case_sensitive:
            flags |= QTextDocument.FindFlag.FindCaseSensitively
        if self.selection_highlight_whole_word:
            flags |= QTextDocument.FindFlag.FindWholeWords

        selections: list[QTextEdit.ExtraSelection] = []
        match = editor.document().find(query, 0, flags)
        color = "#86EFAC" if self.theme == "light" else "#166534"
        foreground = QColor("#052E16" if self.theme == "light" else "#DCFCE7")
        while not match.isNull():
            selection = QTextEdit.ExtraSelection()
            selection.cursor = match
            selection.format.setBackground(QColor(color))
            selection.format.setForeground(foreground)
            selections.append(selection)
            next_position = match.selectionEnd()
            if next_position <= match.selectionStart():
                break
            match = editor.document().find(query, next_position, flags)
        editor.set_selection_highlight_extra_selections(selections)

    def adjust_editor_font_size(self, adjustment: int):
        """Zoom all editor tabs and persist the selected point size."""
        if adjustment == 0:
            size = self.default_editor_font_size
        else:
            size = self.editor_font_size + adjustment
        size = max(self.minimum_editor_font_size, min(self.maximum_editor_font_size, size))
        if size == self.editor_font_size:
            return
        self.editor_font_size = size
        self.settings.setValue("editor_font_size", size)
        self.settings.sync()
        for index in range(self.editor_stack.count()):
            editor = self.editor_stack.widget(index)
            font = editor.font()
            font.setPointSize(size)
            editor.setFont(font)
            editor.setTabStopDistance(editor.fontMetrics().horizontalAdvance("  "))
            editor._update_gutter_width()
            editor.gutter.update()
        for tab in self._comparisons():
            tab.widget.set_appearance(self.theme, size)
        self._flash(self.tr("编辑器字号：{size} pt", "Editor font size: {size} pt", size=size))

    def toggle_all_folds(self):
        if self._compare_visible:
            return
        editor = self.editor
        if editor is None or not editor.fold_regions:
            self._flash(self.tr("当前内容没有可折叠的对象或数组", "No collapsible objects or arrays"))
            return
        if editor.collapsed_blocks:
            editor.collapsed_blocks.clear()
        else:
            editor.collapsed_blocks = set(editor.fold_regions)
        editor._apply_fold_visibility()

    def toggle_bookmark(self):
        if self._compare_visible:
            return
        editor = self.editor
        if editor is None:
            return
        editor.set_bookmark()

    def navigate_bookmark(self, direction: int):
        if self._compare_visible:
            return
        editor = self.editor
        if editor is None:
            return
        bookmarks = editor.bookmark_block_numbers()
        if not bookmarks:
            self._flash(self.tr("当前没有书签", "No bookmarks"))
            return
        current_line = editor.textCursor().blockNumber()
        if direction > 0:
            target = next((line for line in bookmarks if line > current_line), bookmarks[0])
        else:
            target = next((line for line in reversed(bookmarks) if line < current_line), bookmarks[-1])
        editor.go_to_bookmark(target)
        self._update_bookmark_status()

    def _update_bookmark_status(self):
        if not hasattr(self, "bookmark_label") or self.editor is None:
            return
        bookmarks = self.editor.bookmark_block_numbers()
        current_line = self.editor.textCursor().blockNumber()
        current_index = bookmarks.index(current_line) + 1 if current_line in bookmarks else 0
        self.bookmark_label.setText(self.tr(
            "书签 {index} / {total}",
            "Bookmarks {index} / {total}",
            index=current_index,
            total=len(bookmarks),
        ))

    def _close_tab_from_button(self, index):
        if not 0 <= index < len(self.tabs):
            return
        if self.tabs[index].kind == "compare" and not self._confirm_close_tab(
            self.tab_bar.tabText(index), comparison=True
        ):
            return
        self.close_tab(index)

    def close_tab(self, index: int, *, confirm: bool = True):
        if not 0 <= index < len(self.tabs):
            return
        tab = self.tabs[index]
        editor = tab.widget
        if tab.kind == "document":
            if editor.file.path and editor.file.text_digest(self._file_text(editor)) != editor.file.saved_text_digest:
                options = QMessageBox.StandardButton
                choice = QMessageBox.question(self, self.tr("保存更改", "Save Changes"),
                    self.tr("保存对 {name} 的更改？", "Save changes to {name}?", name=editor.file.path.name),
                    options.Save | options.Discard | options.Cancel, options.Save)
                if choice == options.Cancel or (choice == options.Save and not self._save_file(editor)):
                    return
            elif not editor.file.path and confirm and editor.toPlainText() and not self._confirm_close_tab(self.tab_bar.tabText(index)):
                return
            if self.editor_stack.count() == 1:
                editor.file = FileBinding()
                editor.document_id = uuid4().hex
                self._update_file_icon(editor)
                editor.setPlainText("")
                editor.search_state = SearchState()
                self._restore_search_state()
                self.tab_bar.setTabText(index, f"untitled-{self.next_tab_number}")
                self.next_tab_number += 1
                self._update_tab_count_button()
                self._mark_session_dirty()
                return
            if editor is self._search_editor:
                self._save_search_state()
                self._search_editor = None
            self.editor_stack.removeWidget(editor)
        else:
            editor.dispose()
            self.toolbar_stack.removeWidget(editor.toolbar)
            editor.toolbar.deleteLater()
            self.workspace.removeWidget(editor)
        with QSignalBlocker(self.tab_bar):
            self.tab_bar.removeTab(index)
        self.tabs.pop(index)
        editor.deleteLater()
        self._update_tab_count_button()
        self.switch_tab(self.tab_bar.currentIndex())
        self._mark_session_dirty()

    def _update_tab_count_button(self):
        count = self.tab_bar.count()
        self.add_tab_button.setText(f"+({count})")
        self.add_tab_button.setToolTip(self.tr(
            "新建标签页（当前 {count} 个）",
            "New tab ({count} open)",
            count=count,
        ))
        QTimer.singleShot(0, self._update_tab_navigation)
        self._sync_document_list()

    def _update_tab_navigation(self):
        if not hasattr(self, "tab_bar"):
            return
        total_width = sum(self.tab_bar.tabSizeHint(index).width() for index in range(self.tab_bar.count()))
        overflow = total_width > self.tab_bar.width()
        self.tab_left_button.setVisible(overflow)
        self.tab_right_button.setVisible(overflow)
        current = self.tab_bar.currentIndex()
        self.tab_left_button.setEnabled(current > 0)
        self.tab_right_button.setEnabled(0 <= current < self.tab_bar.count() - 1)

    def navigate_tab(self, offset: int):
        target = self.tab_bar.currentIndex() + offset
        if 0 <= target < self.tab_bar.count():
            self.tab_bar.setCurrentIndex(target)
        self._update_tab_navigation()

    def move_tab(self, old_index: int, new_index: int):
        if not 0 <= old_index < len(self.tabs):
            return
        tab = self.tabs.pop(old_index)
        self.tabs.insert(new_index, tab)
        active_editor = self.editor
        for index, document in enumerate(item for item in self.tabs if item.kind == "document"):
            self.editor_stack.removeWidget(document.widget)
            self.editor_stack.insertWidget(index, document.widget)
        self.editor_stack.setCurrentWidget(active_editor)
        self.switch_tab(self.tab_bar.currentIndex())
        self._sync_document_list()
        self._mark_session_dirty()

    @staticmethod
    def _file_text(editor):
        return editor.document().toRawText().replace("\u2029", "\n")

    def _file_error(self, path, error):
        QMessageBox.warning(self, self.tr("文件操作失败", "File operation failed"), f"{path}\n{error}")

    def _editor_for_path(self, path):
        return next((tab.widget for tab in self.tabs if tab.kind == "document"
                     and tab.widget.file.path == path), None)

    def open_files(self):
        names, _ = QFileDialog.getOpenFileNames(self, self.tr("打开文件", "Open files"))
        self._open_paths(map(Path, names))

    def _open_paths(self, paths):
        for path in paths:
            path = path.resolve()
            editor = self._editor_for_path(path)
            if editor is None:
                try:
                    binding, content = FileBinding.read(path)
                except (OSError, ValueError) as error:
                    self._file_error(path, error)
                    continue
                self.add_tab()
                editor = self.editor
                editor.file = binding
                editor.setPlainText(content)
                self._update_file_icon(editor)
                self.tab_bar.setTabText(self._document_tab_index(editor), path.name)
                self._sync_document_list()
                self._mark_session_dirty()
            self.tab_bar.setCurrentIndex(self._document_tab_index(editor))

    def save_active_file(self, *, save_as=False):
        index = self.tab_bar.currentIndex()
        if index < 0:
            return
        tab = self.tabs[index]
        editor = tab.widget
        if tab.kind == "compare":
            side = 1 if editor.unified else editor.active_side
            editor = self._find_document(tab.sources[side])
        if editor is not None:
            self._save_file(editor, save_as=save_as)

    def _save_file(self, editor, *, save_as=False):
        binding = editor.file
        path = binding.path
        index = self._document_tab_index(editor)
        if save_as or path is None:
            name, _ = QFileDialog.getSaveFileName(self, self.tr("另存为", "Save As"),
                                                  str(path or self.tab_bar.tabText(index)))
            if not name:
                return False
            path = Path(name).resolve()
        owner = self._editor_for_path(path)
        if owner is not None and owner is not editor:
            self._file_error(path, self.tr("文件已在其他标签打开。", "This file is open in another tab."))
            return False
        text = self._file_text(editor)
        try:
            if path == binding.path:
                current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
                if current != binding.digest:
                    answer = QMessageBox.question(self, self.tr("文件已更改", "File changed"),
                        self.tr("磁盘文件已更改或移除。仍要保存吗？", "The file changed on disk or was removed. Save anyway?"),
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel)
                    if answer != QMessageBox.StandardButton.Yes:
                        return False
                elif binding.text_digest(text) == binding.saved_text_digest:
                    return True
            data = binding.encode(text)
            output = QSaveFile(str(path))
            if not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(data) != len(data) or not output.commit():
                raise OSError(output.errorString())
        except (OSError, UnicodeError) as error:
            self._file_error(path, error)
            return False
        binding.path = path
        binding.digest = hashlib.sha256(data).hexdigest()
        binding.saved_text_digest = binding.text_digest(text)
        editor.document().setModified(False)
        self._update_file_icon(editor)
        if self.tab_bar.tabText(index) != path.name or save_as or owner is None:
            self.tab_bar.setTabText(index, path.name)
            self._sync_document_list()
        self._mark_session_dirty()
        return True

    def _reveal_file(self, path):
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(path)])
            elif sys.platform == "win32":
                subprocess.Popen(["explorer.exe", "/select,", str(path)])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
        except OSError as error:
            self._file_error(path, error)

    def rename_tab(self, index: int):
        if index < 0 or self.tabs[index].kind != "document":
            return
        current = self.tab_bar.tabText(index)
        title, accepted = QInputDialog.getText(
            self,
            self.tr("重命名标签", "Rename Tab"),
            self.tr("标签名称：", "Tab name:"),
            text=current,
        )
        title = title.strip()
        if accepted and title and title != current:
            binding = self.tabs[index].widget.file
            if binding.path:
                try:
                    if Path(title).name != title or title in (".", ".."):
                        raise ValueError(self.tr("请输入文件名。", "Enter a file name."))
                    target = binding.path.with_name(title)
                    if target.exists() or target.is_symlink() or self._editor_for_path(target):
                        raise FileExistsError(str(target))
                    file = QFile(str(binding.path))
                    if not file.rename(str(target)):
                        raise OSError(file.errorString())
                    binding.path = target
                except (ValueError, OSError) as error:
                    self._file_error(binding.path, error)
                    return
            self.tab_bar.setTabText(index, title)
            self._mark_session_dirty()
            self._sync_document_list()

    def show_tab_context_menu(self, position: QPoint):
        index = self.tab_bar.tabAt(position)
        if index < 0:
            return
        menu = self._create_tab_context_menu(index)
        menu.exec(self.tab_bar.mapToGlobal(position))

    def _create_tab_context_menu(self, index: int) -> QMenu:
        menu = QMenu(self.tab_bar)
        if self.tabs[index].kind == "document":
            rename_action = menu.addAction(self.tr("重命名", "Rename"))
            rename_action.triggered.connect(lambda _checked=False: self.rename_tab(index))
        close_action = menu.addAction(self.tr("关闭", "Close"))
        close_action.triggered.connect(lambda _checked=False: self.close_tab(index, confirm=False))
        tab = self.tabs[index]
        if tab.kind == "document" and tab.widget.file.path:
            label = self.tr("在 Finder 中显示", "Open in Finder") if sys.platform == "darwin" else self.tr("在文件管理器中显示", "Open in Explorer")
            menu.addAction(label, lambda: self._reveal_file(tab.widget.file.path))
        return menu

    def _confirm_close_tab(self, title: str, *, comparison: bool = False) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("关闭标签", "Close Tab"))
        box.setText(self.tr("确定要关闭“{title}”吗？", 'Close "{title}"?', title=title))
        if not comparison:
            box.setInformativeText(self.tr(
                "该标签中有内容，关闭后内容将丢失。",
                "This tab contains text. Its contents will be lost.",
            ))
        cancel_button = box.addButton(self.tr("取消", "Cancel"), QMessageBox.ButtonRole.RejectRole)
        close_button = box.addButton(self.tr("关闭", "Close"), QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        return box.clickedButton() is close_button

    def show_more_settings(self):
        dialog = MoreSettingsDialog(self.settings, self.language, self)
        self._connect_about_panel(dialog.about_panel)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        self._detach_about_panel(dialog.about_panel)
        dialog.deleteLater()
        self._schedule_update_checks()
        if accepted:
            self.apply_language(
                self.settings.value("language", default_setting("language", "en"))
            )
            brace_guides_visible = setting_as_bool(
                self.settings,
                "brace_guides",
                default_setting("brace_guides", True),
            )
            for index in range(self.editor_stack.count()):
                self.editor_stack.widget(index).set_brace_guides_visible(brace_guides_visible)
            line_wrap_enabled = setting_as_bool(
                self.settings,
                "line_wrap",
                default_setting("line_wrap", True),
            )
            self.wrap_button.setChecked(line_wrap_enabled)
            self.set_line_wrap_enabled(line_wrap_enabled)
            self.selection_highlight_button.blockSignals(True)
            self.selection_highlight_case_action.blockSignals(True)
            self.selection_highlight_word_action.blockSignals(True)
            self.selection_highlight_button.setChecked(setting_as_bool(
                self.settings,
                "selection_highlight_enabled",
                default_setting("selection_highlight_enabled", False),
            ))
            self.selection_highlight_case_action.setChecked(setting_as_bool(
                self.settings,
                "selection_highlight_case_sensitive",
                default_setting("selection_highlight_case_sensitive", False),
            ))
            self.selection_highlight_word_action.setChecked(setting_as_bool(
                self.settings,
                "selection_highlight_whole_word",
                default_setting("selection_highlight_whole_word", False),
            ))
            self.selection_highlight_button.blockSignals(False)
            self.selection_highlight_case_action.blockSignals(False)
            self.selection_highlight_word_action.blockSignals(False)
            self.selection_highlight_enabled = self.selection_highlight_button.isChecked()
            self.selection_highlight_case_sensitive = self.selection_highlight_case_action.isChecked()
            self.selection_highlight_whole_word = self.selection_highlight_word_action.isChecked()
            if self.selection_highlight_enabled:
                self._update_selection_highlights()
            else:
                for index in range(self.editor_stack.count()):
                    self.editor_stack.widget(index).set_selection_highlight_extra_selections([])
            theme = self.settings.value("theme", default_setting("theme", "light"))
            if theme not in ("light", "dark"):
                theme = "light"
            self._apply_ui_font()
            size = setting_as_int(self.settings, "editor_font_size", self.default_editor_font_size,
                                  self.minimum_editor_font_size, self.maximum_editor_font_size)
            if size != self.editor_font_size:
                self.adjust_editor_font_size(size - self.editor_font_size)
            self.apply_theme(theme)
            self.documents_button.setChecked(setting_as_bool(self.settings, "documents_visible", True))
            width = setting_as_int(self.settings, "documents_width", 200, 100, 600)
            self.workspace_splitter.setSizes([width, max(300, self.workspace_splitter.width() - width)])

    def _connect_about_panel(self, panel: AboutPanel):
        panel.auto_check_changed.connect(self._schedule_update_checks)
        panel.check_now_button.clicked.connect(lambda: self._check_for_updates(panel))

    def _detach_about_panel(self, panel: AboutPanel):
        if self._manual_update_panel is panel:
            self._manual_update_panel = None

    def _schedule_update_checks(self, *, delay_ms: int = 0):
        enabled = setting_as_bool(
            self.settings, AUTO_CHECK_KEY, default_setting(AUTO_CHECK_KEY, True)
        )
        self.update_checker.set_auto_enabled(enabled, delay_ms=delay_ms)
        if not enabled:
            self._pending_update = None
            self._update_reminder_timer.stop()

    def _check_for_updates(self, panel: AboutPanel):
        self._manual_update_panel = panel
        panel.set_checking(True)
        self.update_checker.check(manual=True)

    def _open_release_page(self, parent: QWidget, release: Release):
        if not QDesktopServices.openUrl(QUrl(release.url)):
            QMessageBox.warning(
                parent, APP_NAME,
                self.tr(
                    "无法打开浏览器。发布页面：\n{url}",
                    "Could not open the browser. Release page:\n{url}", url=release.url,
                ),
            )

    def _show_update_result(self, manual: bool, release: Release | None, error: str):
        if not manual:
            if self.update_checker.auto_enabled and release and self.update_checker.can_remind(release):
                self._pending_update = release
                self._update_reminder_timer.start(0)
            return

        panel, self._manual_update_panel = self._manual_update_panel, None
        parent = self
        if panel is not None:
            panel.set_checking(False)
            if panel.window().isVisible():
                parent = panel.window()
        title = self.tr("检查更新", "Check for Updates")
        if error:
            messages = {
                "timeout": ("检查更新超时，请稍后重试。", "The update check timed out. Try again later."),
                "rate_limit": ("GitHub 请求已达限额，请稍后重试。", "GitHub rate limit reached. Try again later."),
                "no_release": ("找不到正式发布版本。", "No published stable release was found."),
                "invalid": ("无法识别 GitHub 返回的发布信息。", "GitHub returned unexpected release information."),
                "network": ("无法从 GitHub 获取更新信息，请检查网络连接。",
                            "Could not check GitHub for updates. Check your network connection."),
            }
            QMessageBox.warning(parent, title, self.tr(*messages[error]))
            return

        self._pending_update = None
        self._update_reminder_timer.stop()
        if release is None:
            QMessageBox.information(parent, title, self.tr(
                "当前版本 {current} 已是最新。", "You’re up to date ({current}).", current=APP_VERSION,
            ))
        else:
            self._show_release_dialog(parent, release, automatic=False)

    def _show_pending_update(self):
        release = self._pending_update
        if release is None:
            return
        if not self.update_checker.auto_enabled:
            self._pending_update = None
        elif self.update_checker.manual or QApplication.activeModalWidget() is not None:
            self._update_reminder_timer.start(250)
        else:
            self._pending_update = None
            if self.update_checker.can_remind(release):
                self._show_release_dialog(self, release, automatic=True)

    def _show_release_dialog(self, parent: QWidget, release: Release, *, automatic: bool):
        box = QMessageBox(parent)
        box.setWindowTitle(self.tr("检查更新", "Check for Updates"))
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(self.tr(
            "发现新版本 {latest}。当前版本为 {current}。",
            "Version {latest} is available. You’re using {current}.",
            latest=release.tag, current=APP_VERSION,
        ))
        view = box.addButton(self.tr("查看 GitHub Release", "View GitHub Release"),
                             QMessageBox.ButtonRole.AcceptRole)
        if automatic:
            box.setInformativeText(self.tr(
                "你可以随时在「设置 → 关于 → 立即检查」手动检查更新。",
                "You can check anytime under Settings → About → Check Now.",
            ))
            skip = box.addButton(self.tr("跳过此版本", "Skip This Version"),
                                 QMessageBox.ButtonRole.ActionRole)
            dismiss = box.addButton(self.tr("晚点提醒我", "Remind Me Later"),
                                    QMessageBox.ButtonRole.RejectRole)
        else:
            dismiss = box.addButton(self.tr("关闭", "Close"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(dismiss)
        box.setEscapeButton(dismiss)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if automatic:
            self.update_checker.defer_reminder(release, skip=clicked is skip)
        if clicked is view:
            self._open_release_page(parent, release)

    def show_about(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(self.tr(f"关于 {APP_NAME}", f"About {APP_NAME}"))
        dialog.setMinimumWidth(420)
        layout = QVBoxLayout(dialog)
        panel = AboutPanel(self.settings, self.language, dialog)
        self._connect_about_panel(panel)
        layout.addWidget(panel)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(self.tr("关闭", "Close"))
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
        self._detach_about_panel(panel)
        dialog.deleteLater()

    def _confirm_exit(self) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self.tr(f"退出 {APP_NAME}", f"Exit {APP_NAME}"))
        box.setText(self.tr(f"确定要退出 {APP_NAME} 吗？", f"Exit {APP_NAME}?"))
        cancel_button = box.addButton(self.tr("取消", "Cancel"), QMessageBox.ButtonRole.RejectRole)
        exit_button = box.addButton(self.tr("退出", "Exit"), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(cancel_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        return box.clickedButton() is exit_button

    def closeEvent(self, event):
        if not setting_as_bool(
            self.settings,
            "confirm_exit",
            default_setting("confirm_exit", True),
        ) or self._confirm_exit():
            self.update_checker.stop()
            self._update_reminder_timer.stop()
            self._pending_update = None
            self._session_save_timer.stop()
            self._save_session(force=True)
            if getattr(self, "_taskbar_hwnd", None) is not None:
                clear_window_identity(self._taskbar_hwnd)
                self._taskbar_hwnd = None
            event.accept()
        else:
            event.ignore()

    def _save_search_state(self):
        editor = self._search_editor
        if editor is None:
            return
        editor.search_state = SearchState(
            visible=not self.search_bar.isHidden(),
            query=self.search_input.text(),
            case_sensitive=self.case_button.isChecked(),
            whole_word=self.word_button.isChecked(),
            in_selection=self.selection_button.isChecked(),
            scope=self.search_scope.currentData(),
            matches=list(self.search_matches),
            index=self.search_index,
            selection_range=self.search_selection_range,
            initial_selection=self.initial_search_selection,
            candidate_selection=self.search_candidate_selection,
            revision=editor.document().revision(),
        )

    def _restore_search_state(self):
        state = self.editor.search_state
        # Restoring the shared controls must not search or select a match.
        with (QSignalBlocker(self.search_input), QSignalBlocker(self.case_button),
              QSignalBlocker(self.word_button), QSignalBlocker(self.selection_button),
              QSignalBlocker(self.search_scope)):
            self.search_input.setText(state.query)
            self.case_button.setChecked(state.case_sensitive)
            self.word_button.setChecked(state.whole_word)
            self.selection_button.setChecked(state.in_selection)
            self.search_scope.setCurrentIndex(self.search_scope.findData(state.scope))
        self.search_matches = list(state.matches)
        self.search_index = state.index
        self.search_selection_range = state.selection_range
        self.initial_search_selection = state.initial_selection
        self.search_candidate_selection = state.candidate_selection
        self.search_bar.setVisible(state.visible)
        if state.visible:
            self._position_search_bar()
        if state.visible and state.revision != self.editor.document().revision():
            self.perform_search(select_match=False)
        else:
            self.match_label.setText(f"{state.index + 1} of {len(state.matches)}")
            self._update_search_highlights()

    def open_search(self):
        if self._compare_visible:
            return
        if self.search_bar.isVisible():
            self.search_input.setFocus()
            self.search_input.selectAll()
            return
        cursor = self.editor.textCursor()
        self.initial_search_selection = (
            (cursor.selectionStart(), cursor.selectionEnd()) if cursor.hasSelection() else None
        )
        self.search_candidate_selection = self.initial_search_selection
        selected = cursor.selectedText().replace("\u2029", "\n")
        self.search_bar.show()
        self._position_search_bar()
        self.search_bar.raise_()
        if selected and "\n" not in selected:
            with QSignalBlocker(self.search_input):
                self.search_input.setText(selected)
        self.perform_search()
        self.search_input.setFocus()
        self.search_input.selectAll()

    def close_search(self):
        if not hasattr(self, "search_bar") or not self.search_bar.isVisible():
            return
        self.search_bar.hide()
        self.search_matches = []
        self.search_index = -1
        self.search_selection_range = None
        self.initial_search_selection = None
        self.search_candidate_selection = None
        self.selection_button.blockSignals(True)
        self.selection_button.setChecked(False)
        self.selection_button.blockSignals(False)
        self.editor.set_search_extra_selections([])
        self.editor.setFocus()

    def _toggle_find_in_selection(self, checked: bool):
        if checked:
            selection = self.search_candidate_selection or self.initial_search_selection
            if selection is None:
                cursor = self.editor.textCursor()
                if cursor.hasSelection():
                    selection = (cursor.selectionStart(), cursor.selectionEnd())
            if selection is None or selection[0] == selection[1]:
                self.search_selection_range = None
                self.search_candidate_selection = None
                self.initial_search_selection = None
                self.selection_button.blockSignals(True)
                self.selection_button.setChecked(False)
                self.selection_button.blockSignals(False)
                QMessageBox.warning(
                    self,
                    self.tr("无法在选区中查找", "Find in Selection"),
                    self.tr(
                        "请先在编辑器中选择搜索范围。",
                        "Select a search range in the editor first.",
                    ),
                )
                return
            self.search_selection_range = selection
        else:
            self.search_selection_range = None
            self.search_candidate_selection = None
            self.initial_search_selection = None
        self.perform_search()
        if not checked:
            cursor = self.editor.textCursor()
            if cursor.hasSelection():
                cursor.clearSelection()
                self.editor.setTextCursor(cursor)

    @staticmethod
    def _is_word_character(char: str) -> bool:
        return bool(char) and (char.isalnum() or char == "_")

    def perform_search(self, *, select_match: bool = True):
        if not self.search_bar.isVisible():
            return
        editor = self.editor
        text = editor.toPlainText()
        query = self.search_input.text()
        self.search_matches = []
        self.search_index = -1
        if not query:
            self.match_label.setText("0 of 0")
            self._update_search_highlights()
            return

        flags = 0 if self.case_button.isChecked() else re.IGNORECASE
        pattern = re.compile(re.escape(query), flags)
        scope = self.search_scope.currentData()
        allowed: list[tuple[int, int]] | None = None
        if scope != "all":
            key_spans, value_spans = searchable_spans(text)
            allowed = key_spans if scope == "keys" else value_spans

        for match in pattern.finditer(text):
            start, end = match.span()
            if self.word_button.isChecked():
                before = text[start - 1] if start else ""
                after = text[end] if end < len(text) else ""
                if self._is_word_character(before) or self._is_word_character(after):
                    continue
            if self.search_selection_range:
                range_start, range_end = self.search_selection_range
                if start < range_start or end > range_end:
                    continue
            if allowed is not None and not any(start >= left and end <= right for left, right in allowed):
                continue
            self.search_matches.append((start, end))

        if self.search_matches:
            cursor_position = editor.textCursor().selectionStart()
            self.search_index = next(
                (index for index, (start, _) in enumerate(self.search_matches) if start >= cursor_position),
                0,
            )
            if select_match:
                self._select_search_match()
            else:
                self.match_label.setText(f"{self.search_index + 1} of {len(self.search_matches)}")
                self._update_search_highlights()
        else:
            self.match_label.setText("0 of 0")
            self._update_search_highlights()

    def navigate_search(self, offset: int):
        if not self.search_matches:
            self.perform_search()
            if not self.search_matches:
                return
        self.search_index = (self.search_index + offset) % len(self.search_matches)
        self._select_search_match()

    def _select_search_match(self):
        if not self.search_matches or self.search_index < 0:
            return
        editor = self.editor
        start, end = self.search_matches[self.search_index]
        block_number = editor.document().findBlock(start).blockNumber()
        editor.reveal_block(block_number)
        cursor = QTextCursor(editor.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.selecting_search_match = True
        try:
            editor.setTextCursor(cursor)
        finally:
            self.selecting_search_match = False
        editor.centerCursor()
        self.match_label.setText(f"{self.search_index + 1} of {len(self.search_matches)}")
        self._update_search_highlights()

    def _update_search_highlights(self):
        editor = self.editor
        selections: list[QTextEdit.ExtraSelection] = []
        if self.search_selection_range:
            range_start, range_end = self.search_selection_range
            range_selection = QTextEdit.ExtraSelection()
            range_cursor = QTextCursor(editor.document())
            range_cursor.setPosition(range_start)
            range_cursor.setPosition(range_end, QTextCursor.MoveMode.KeepAnchor)
            range_selection.cursor = range_cursor
            range_color = "#1E3A5F" if self.theme == "dark" else "#DBEAFE"
            range_selection.format.setBackground(QColor(range_color))
            selections.append(range_selection)
        for index, (start, end) in enumerate(self.search_matches):
            selection = QTextEdit.ExtraSelection()
            cursor = QTextCursor(editor.document())
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            selection.cursor = cursor
            color = "#FB923C" if index == self.search_index else "#FDE68A"
            if self.theme == "dark" and index != self.search_index:
                color = "#A16207"
            selection.format.setBackground(QColor(color))
            selection.format.setForeground(QColor("#111827"))
            selections.append(selection)
        editor.set_search_extra_selections(selections)

    def paste(self):
        if self._compare_visible:
            return
        text = QApplication.clipboard().text()
        if text:
            self.editor.setPlainText(text)
            self._flash(self.tr("已从剪贴板粘贴", "Pasted from clipboard"))

    def _localized_json_error(self, message: str) -> str:
        if self.language != "en":
            return message
        exact = {
            "没有找到完整、有效的 JSON 对象或数组": "No complete, valid JSON object or array was found",
            "字符串包含无效的 Unicode 转义": "The string contains an invalid Unicode escape",
            "字符串缺少结束引号": "The string is missing its closing quote",
            "缺少 JSON 值": "A JSON value is missing",
            "对象缺少结束大括号": "The object is missing its closing brace",
            "数组缺少结束方括号": "The array is missing its closing bracket",
        }
        if message in exact:
            return exact[message]
        match = re.fullmatch(
            r"没有找到完整、有效的 JSON 对象或数组（附近第 (\d+) 行、第 (\d+) 列）",
            message,
        )
        if match:
            return (
                "No complete, valid JSON object or array was found "
                f"(near line {match.group(1)}, column {match.group(2)})"
            )
        match = re.fullmatch(r"字符串包含无效转义：(.+)", message)
        if match:
            return f"The string contains an invalid escape: {match.group(1)}"
        match = re.fullmatch(r"第 (\d+) 个字符附近缺少 (.+)", message)
        if match:
            return f"Missing {match.group(2)} near character {match.group(1)}"
        match = re.fullmatch(r"第 (\d+) 个字符附近不是有效的 JSON 值", message)
        if match:
            return f"Invalid JSON value near character {match.group(1)}"
        match = re.fullmatch(r"第 (\d+) 个字符附近不是有效的属性名", message)
        if match:
            return f"Invalid property name near character {match.group(1)}"
        match = re.fullmatch(r"第 (\d+) 个字符附近缺少逗号或结束大括号", message)
        if match:
            return f"Missing a comma or closing brace near character {match.group(1)}"
        return "Invalid JSON: " + message

    @staticmethod
    def _json_error_location(message: str, text: str) -> tuple[int, int, int] | None:
        """Map a parser's one-based character position to editor coordinates."""
        match = re.match(r"第 (\d+) 个字符附近", message)
        if not match:
            return None
        character = int(match.group(1))
        offset = min(max(character - 1, 0), len(text))
        line = text.count("\n", 0, offset) + 1
        previous_newline = text.rfind("\n", 0, offset)
        column = offset - previous_newline
        return character, line, column

    def _show_json_error(self, message: str, text: str | None = None) -> None:
        """Show parsing failures where they can be read before continuing."""
        localized_message = self._localized_json_error(message)
        if text is not None and (location := self._json_error_location(message, text)):
            character, line, column = location
            localized_message += self.tr(
                "\n\n位置：第 {character} 个字符（第 {line} 行，第 {column} 列）",
                "\n\nLocation: character {character} (line {line}, column {column})",
                character=character,
                line=line,
                column=column,
            )
        self._flash(localized_message, error=True)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("JSON 格式错误", "Invalid JSON"))
        box.setText(localized_message)
        confirm_button = box.addButton(
            self.tr("确认", "OK"), QMessageBox.ButtonRole.AcceptRole,
        )
        box.setDefaultButton(confirm_button)
        box.setEscapeButton(confirm_button)
        box.exec()

    def copy_postman_json(self):
        text = self.editor.toPlainText()
        try:
            if not text.strip():
                QMessageBox.warning(self, APP_NAME, self.tr("请先粘贴 JSON", "Paste JSON first"))
                return
            value = (
                self.current_value
                if self.current_value is not None and text == self.rendered_text
                else parse_json_like(text).value
            )
            output = render_json(value, compact=True, key_style="double", string_quote="double")
        except (JsonToolError, ValueError, RecursionError) as exc:
            QMessageBox.warning(self, APP_NAME, self._localized_json_error(str(exc)))
            return
        QApplication.clipboard().setText(output)
        message = self.tr("已放进剪切板", "Copied to clipboard")
        self._flash(message)
        button = self.copy_postman_button
        QToolTip.showText(
            button.mapToGlobal(button.rect().bottomLeft()), message, button, button.rect(), 3500
        )

    @staticmethod
    def _remove_null_fields(value) -> int:
        """Delete object fields whose value is null, keeping null array items intact."""
        if isinstance(value, dict):
            removed = 0
            for key in list(value):
                if value[key] is None:
                    del value[key]
                    removed += 1
                else:
                    removed += JsonWindow._remove_null_fields(value[key])
            return removed
        if isinstance(value, list):
            return sum(JsonWindow._remove_null_fields(item) for item in value)
        return 0

    def remove_null_fields(self):
        if self._compare_visible:
            return
        text = self.editor.toPlainText()
        if not text.strip():
            QMessageBox.warning(self, APP_NAME, self.tr("请先粘贴 JSON", "Paste JSON first"))
            return
        try:
            value = (
                self.current_value
                if self.current_value is not None and text == self.rendered_text
                else parse_json_like(text).value
            )
            removed = self._remove_null_fields(value)
        except (JsonToolError, ValueError, RecursionError) as exc:
            self._show_json_error(str(exc), text)
            return

        if removed:
            output = render_json(
                value,
                compact=self.compact_mode,
                key_style=self.key_style,
                string_quote="double",
            )
            editor = self.editor
            cursor = editor.textCursor()
            vertical_scroll = editor.verticalScrollBar().value()
            horizontal_scroll = editor.horizontalScrollBar().value()
            self.current_value = value
            self.rendered_text = output
            editor.clear_bookmarks()
            editor.setPlainText(output)
            cursor.setPosition(min(cursor.position(), len(output)))
            editor.setTextCursor(cursor)

            def restore_scroll_position() -> None:
                editor.verticalScrollBar().setValue(vertical_scroll)
                editor.horizontalScrollBar().setValue(horizontal_scroll)

            restore_scroll_position()
            QTimer.singleShot(0, restore_scroll_position)
            count, depth = value_stats(value)
            self.editor.json_stats_state = "computed"
            self.editor.json_stats_counts = (count, depth)
            self.editor.json_stats_text = self._localized_editor_stats(self.editor)
            self.stats_label.setText(self.editor.json_stats_text)
            self.update_path()

        QMessageBox.information(
            self,
            APP_NAME,
            self.tr(
                "已移除 {count} 个 null 值字段",
                "Removed {count} null-valued field(s)",
                count=removed,
            ),
        )

    @staticmethod
    def _sort_object_keys(value, *, reverse: bool) -> None:
        """Sort every object recursively using Python's Unicode code-point order."""
        if isinstance(value, dict):
            items = sorted(value.items(), key=lambda item: item[0], reverse=reverse)
            for _, child in items:
                JsonWindow._sort_object_keys(child, reverse=reverse)
            value.clear()
            value.update(items)
        elif isinstance(value, list):
            for item in value:
                JsonWindow._sort_object_keys(item, reverse=reverse)

    def sort_keys(self, *, reverse: bool):
        if self._compare_visible:
            return
        text = self.editor.toPlainText()
        if not text.strip():
            self._flash(self.tr("请先粘贴 JSON", "Paste JSON first"), error=True)
            return
        try:
            value = (
                self.current_value
                if self.current_value is not None and text == self.rendered_text
                else parse_json_like(text).value
            )
            self._sort_object_keys(value, reverse=reverse)
            output = render_json(
                value,
                compact=self.compact_mode,
                key_style=self.key_style,
                string_quote="double",
            )
        except (JsonToolError, ValueError, RecursionError) as exc:
            self._show_json_error(str(exc), text)
            return

        editor = self.editor
        cursor = editor.textCursor()
        vertical_scroll = editor.verticalScrollBar().value()
        horizontal_scroll = editor.horizontalScrollBar().value()
        self.current_value = value
        self.rendered_text = output
        editor.clear_bookmarks()
        editor.setPlainText(output)
        cursor.setPosition(min(cursor.position(), len(output)))
        editor.setTextCursor(cursor)

        def restore_scroll_position() -> None:
            editor.verticalScrollBar().setValue(vertical_scroll)
            editor.horizontalScrollBar().setValue(horizontal_scroll)

        restore_scroll_position()
        QTimer.singleShot(0, restore_scroll_position)
        count, depth = value_stats(value)
        self.editor.json_stats_state = "computed"
        self.editor.json_stats_counts = (count, depth)
        self.editor.json_stats_text = self._localized_editor_stats(self.editor)
        self.stats_label.setText(self.editor.json_stats_text)
        self._flash(self.tr(
            "已按 Key {order}排序",
            "Keys sorted in {order} order",
            order=self.tr("降序", "descending") if reverse else self.tr("升序", "ascending"),
        ))
        self.update_path()

    def apply_key_initial_case(self, *, uppercase: bool):
        if self._compare_visible:
            return
        text = self.editor.toPlainText()
        if not text.strip():
            self._flash(self.tr("请先粘贴 JSON", "Paste JSON first"), error=True)
            return
        try:
            output, parsed, changed = rewrite_json_like_key_initials(text, uppercase=uppercase)
        except (JsonToolError, ValueError) as exc:
            self._show_json_error(str(exc), text)
            return
        if not changed:
            self._flash(self.tr("没有可转换的 Key", "No keys needed changing"))
            return

        editor = self.editor
        cursor = editor.textCursor()
        vertical_scroll = editor.verticalScrollBar().value()
        horizontal_scroll = editor.horizontalScrollBar().value()
        self.current_value = parsed.value
        self.rendered_text = output
        editor.clear_bookmarks()
        editor.setPlainText(output)
        cursor.setPosition(min(cursor.position(), len(output)))
        editor.setTextCursor(cursor)

        def restore_scroll_position() -> None:
            editor.verticalScrollBar().setValue(vertical_scroll)
            editor.horizontalScrollBar().setValue(horizontal_scroll)

        restore_scroll_position()
        QTimer.singleShot(0, restore_scroll_position)
        count, depth = value_stats(parsed.value)
        self.editor.json_stats_state = "computed"
        self.editor.json_stats_counts = (count, depth)
        self.editor.json_stats_text = self._localized_editor_stats(self.editor)
        self.stats_label.setText(self.editor.json_stats_text)
        self._flash(self.tr(
            "已转换 {count} 个 Key 的首字母",
            "Changed the initial letter of {count} key(s)",
            count=changed,
        ))
        self.update_path()

    def apply_transform(
        self,
        compact: bool,
        style: str,
        preserve_source: bool = False,
        string_quote: str = "double",
        value_quote: str | None = None,
        preserve_presentation: bool = False,
    ):
        if self._compare_visible:
            return
        text = self.editor.toPlainText()
        if not text.strip():
            self._flash(self.tr("请先粘贴 JSON", "Paste JSON first"), error=True)
            return
        if preserve_presentation:
            try:
                parsed = parse_json_like(text)
                output, parsed, escaped_value_count = rewrite_json_like_quotes(
                    text,
                    key_style=None if value_quote is not None else style,
                    value_quote=value_quote,
                    parsed=parsed,
                )
            except (JsonToolError, ValueError) as exc:
                self._show_json_error(str(exc), text)
                return
            if escaped_value_count and not self._confirm_value_quote_change(escaped_value_count, value_quote):
                self._flash(self.tr("已取消，原始内容保持不变", "Cancelled; original content unchanged"))
                return
            value = parsed.value
            prefix, suffix = parsed.start, len(text) - parsed.end
        elif preserve_source:
            try:
                parsed = parse_json_like(text)
                output, parsed = format_json_like(text, parsed)
            except (JsonToolError, ValueError) as exc:
                self._show_json_error(str(exc), text)
                return
            value = parsed.value
            prefix, suffix = parsed.start, len(text) - parsed.end
        elif self.current_value is not None and text == self.rendered_text:
            if compact and json5_minify_risks(text) and not self._confirm_json5_minify():
                self._flash(self.tr("已取消，原始内容保持不变", "Cancelled; original content unchanged"))
                return
            value = self.current_value
            output = render_json(value, compact=compact, key_style=style, string_quote=string_quote)
            prefix = suffix = 0
        else:
            try:
                parsed = parse_json_like(text)
            except (JsonToolError, ValueError) as exc:
                self._show_json_error(str(exc), text)
                return
            if compact and json5_minify_risks(text, parsed) and not self._confirm_json5_minify():
                self._flash(self.tr("已取消，原始内容保持不变", "Cancelled; original content unchanged"))
                return
            if not compact and parsed.mixed and not self._confirm_mixed_mode(parsed.key_styles):
                self._flash(self.tr("已取消，原始内容保持不变", "Cancelled; original content unchanged"))
                return
            value = parsed.value
            prefix, suffix = parsed.start, len(text) - parsed.end
            output = render_json(value, compact=compact, key_style=style, string_quote=string_quote)
        editor = self.editor
        cursor = editor.textCursor()
        vertical_scroll = editor.verticalScrollBar().value()
        horizontal_scroll = editor.horizontalScrollBar().value()
        # Formatting is an explicit request to present the document cleanly.
        # Start at its left edge if it becomes wider than the editor.
        if preserve_source:
            horizontal_scroll = 0
        self.current_value = value
        self.rendered_text = output
        editor.clear_bookmarks()
        editor.setPlainText(output)
        cursor.setPosition(min(cursor.position(), len(output)))
        editor.setTextCursor(cursor)

        def restore_scroll_position() -> None:
            # Setting the cursor makes Qt call ensureCursorVisible(). Restore
            # after the queued layout update so transformations do not move
            # the reader's viewport to the cursor (often near the document end).
            editor.verticalScrollBar().setValue(vertical_scroll)
            editor.horizontalScrollBar().setValue(horizontal_scroll)

        restore_scroll_position()
        QTimer.singleShot(0, restore_scroll_position)
        self.key_style = style
        self.compact_mode = compact
        count, depth = value_stats(value)
        self.editor.json_stats_state = "computed"
        self.editor.json_stats_counts = (count, depth)
        self.editor.json_stats_text = self._localized_editor_stats(self.editor)
        self.stats_label.setText(self.editor.json_stats_text)
        removed = prefix + suffix
        message = (
            self.tr("已压缩 JSON", "JSON minified")
            if compact else self.tr("已格式化 JSON", "JSON formatted")
        )
        if removed:
            message += self.tr(
                "，并移除首尾 {removed} 个字符",
                "; removed {removed} surrounding characters",
                removed=removed,
            )
        if style == "bare":
            message += self.tr("；特殊键名保留引号", "; special keys remain quoted")
        self._flash(message)
        self.update_path()

    def apply_quote_escapes(self, *, target_quote: str | None) -> None:
        if self._compare_visible:
            return
        text = self.editor.toPlainText()
        if not text.strip():
            self._flash(self.tr("请先粘贴 JSON", "Paste JSON first"), error=True)
            return
        try:
            output, parsed = rewrite_json_like_quote_escapes(text, target_quote=target_quote)
        except (JsonToolError, ValueError, RecursionError) as exc:
            self._show_json_error(str(exc), text)
            return
        if output == text:
            self._flash(self.tr("没有需要转换的引号", "No quotes needed changing"))
            return

        editor = self.editor
        cursor = editor.textCursor()
        vertical_scroll = editor.verticalScrollBar().value()
        horizontal_scroll = editor.horizontalScrollBar().value()
        # Escaped delimiters are intentionally not JSON syntax. Never cache them
        # as a parsed rendering for later formatting or sorting operations.
        self.current_value = parsed.value if target_quote is None else None
        self.rendered_text = output if target_quote is None else None
        editor.clear_bookmarks()
        editor.setPlainText(output)
        cursor.setPosition(min(cursor.position(), len(output)))
        editor.setTextCursor(cursor)

        def restore_scroll_position() -> None:
            editor.verticalScrollBar().setValue(vertical_scroll)
            editor.horizontalScrollBar().setValue(horizontal_scroll)

        restore_scroll_position()
        QTimer.singleShot(0, restore_scroll_position)
        if target_quote is None:
            count, depth = value_stats(parsed.value)
            editor.json_stats_state = "computed"
            editor.json_stats_counts = (count, depth)
        else:
            editor.json_stats_state = "modified"
            editor.json_stats_counts = None
        editor.json_stats_text = self._localized_editor_stats(editor)
        self.stats_label.setText(editor.json_stats_text)
        self._flash(
            self.tr("已移除 key/value 引号转义", "Removed key/value quote escapes")
            if target_quote is None else self.tr(
                "已将 key/value 转为{quote}转义",
                "Escaped keys and string values with {quote}",
                quote=self.tr("双引号", "double quotes") if target_quote == "double" else self.tr("单引号", "single quotes"),
            )
        )
        self.update_path()

    def _confirm_value_quote_change(self, count: int, value_quote: str) -> bool:
        quote_name = self.tr("单引号", "single quotes") if value_quote == "single" else self.tr("双引号", "double quotes")
        result = QMessageBox.question(
            self,
            APP_NAME,
            self.tr(
                "有 {count} 个字符串值包含{quote_name}，转换后将自动添加转义符。是否继续？",
                "{count} string value(s) contain {quote_name}; converting them will add escape characters. Continue?",
                count=count,
                quote_name=quote_name,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def _confirm_json5_minify(self) -> bool:
        result = QMessageBox.question(
            self,
            APP_NAME,
            self.tr(
                "当前内容包含 JSON5 写法。压缩后将转换为标准 JSON，注释、尾随逗号及原有的单引号/无引号属性名、数字或字符串写法可能会被改写或移除。是否继续？",
                "This content uses JSON5 syntax. Minifying will convert it to standard JSON; comments, trailing commas, and original quote, unquoted-key, number, or string forms may be changed or removed. Continue?",
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def _confirm_mixed_mode(self, styles) -> bool:
        names = {
            "double": self.tr("双引号", "double quotes"),
            "single": self.tr("单引号", "single quotes"),
            "bare": self.tr("无引号", "unquoted"),
        }
        separator = "、" if self.language == "zh_CN" else ", "
        used = separator.join(names[style] for style in ("double", "single", "bare") if style in styles)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.tr("检测到混合模式", "Mixed Mode Detected"))
        box.setText(self.tr("给定的 JSON 字符串是混合模式", "The JSON string uses mixed key styles"))
        box.setInformativeText(self.tr(
            "检测到属性名同时使用了：{used}。\n\n"
            "选择“净化并继续”会先修正为双引号标准 JSON，再执行刚才的操作。",
            "Property names use: {used}.\n\n"
            'Choose "Normalize and Continue" to convert to standard double-quoted JSON first, '
            "then perform the requested operation.",
            used=used,
        ))
        cancel_button = box.addButton(self.tr("取消", "Cancel"), QMessageBox.ButtonRole.RejectRole)
        continue_button = box.addButton(
            self.tr("净化并继续", "Normalize and Continue"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        box.setDefaultButton(continue_button)
        box.setEscapeButton(cancel_button)
        box.exec()
        return box.clickedButton() is continue_button

    def _update_file_icon(self, editor):
        index = self._document_tab_index(editor)
        if index < 0:
            return
        icon = QIcon()
        if editor.file.path:
            dirty = editor.file.text_digest(self._file_text(editor)) != editor.file.saved_text_digest
            icon = self._unsaved_icon if dirty else self._saved_file_icon
        if self.tab_bar.tabIcon(index).cacheKey() != icon.cacheKey():
            self.tab_bar.setTabIcon(index, icon)
            for row in range(self.document_list.count()):
                item = self.document_list.item(row)
                if item.data(Qt.ItemDataRole.UserRole) == editor.document_id:
                    item.setIcon(icon)
                    break

    def _editor_text_changed(self, editor: QPlainTextEdit):
        text = editor.toPlainText()
        if editor.file.path:
            self._update_file_icon(editor)
        for tab in self._comparisons():
            if editor.document_id in tab.sources:
                tab.widget.update_source(tab.sources.index(editor.document_id), text)
        self._mark_session_dirty()
        if not text:
            editor.json_current_value = None
            editor.json_rendered_text = None
            editor.json_stats_state = "waiting"
            editor.json_stats_counts = None
            editor.json_stats_text = self._localized_editor_stats(editor)
        elif editor.json_rendered_text is not None and text != editor.json_rendered_text:
            editor.json_current_value = None
            editor.json_rendered_text = None
            editor.json_stats_state = "modified"
            editor.json_stats_counts = None
            editor.json_stats_text = self._localized_editor_stats(editor)
        if editor is self.editor:
            self.stats_label.setText(editor.json_stats_text)
            self.update_path()
            self._update_bookmark_status()
            if self.search_bar.isVisible():
                self.perform_search()
            self._update_selection_highlights()

    def _editor_cursor_changed(self, editor: QPlainTextEdit):
        self._mark_session_dirty()
        if editor is self.editor:
            self.update_path()
            self._update_bookmark_status()

    def _editor_selection_changed(self, editor: QPlainTextEdit):
        if editor is self.editor and self.selection_highlight_enabled:
            self._update_selection_highlights()
        if (
            editor is not self.editor
            or not self.search_bar.isVisible()
            or self.selection_button.isChecked()
            or self.selecting_search_match
        ):
            return
        cursor = editor.textCursor()
        if cursor.hasSelection():
            self.search_candidate_selection = (cursor.selectionStart(), cursor.selectionEnd())
        else:
            # A cleared editor selection must not leave a stale range that
            # can be reused the next time Find in Selection is enabled.
            self.search_candidate_selection = None
            self.initial_search_selection = None

    def _refresh_active_status(self):
        editor = self.editor
        if editor is None:
            return
        self.stats_label.setText(editor.json_stats_text)
        self.update_path()
        self._update_bookmark_status()

    def update_path(self):
        cursor = self.editor.textCursor()
        text = self.editor.toPlainText()
        path = path_at_position(text, cursor.position(), True) if text else "$"
        self.path_label.setText(self.tr("路径  {path}", "Path  {path}", path=path))
        self.path_label.setToolTip(path)
        self.position_label.setText(self.tr(
            "行 {line}，列 {column}",
            "Line {line}, Col {column}",
            line=cursor.blockNumber() + 1,
            column=cursor.positionInBlock() + 1,
        ))

    def copy_path(self, include_root: bool):
        text = self.editor.toPlainText()
        path = path_at_position(text, self.editor.textCursor().position(), include_root)
        QApplication.clipboard().setText(path)
        self._flash(self.tr("已复制：{path}", "Copied: {path}", path=path))

    def _flash(self, message: str, error: bool = False):
        self.hint.setText(message)
        self.hint.setProperty("error", error)
        self.hint.style().unpolish(self.hint)
        self.hint.style().polish(self.hint)

        def restore_hint():
            self.hint.setText(self.default_hint)
            self.hint.setProperty("error", False)
            self.hint.style().unpolish(self.hint)
            self.hint.style().polish(self.hint)

        QTimer.singleShot(3500, restore_hint)

    def _localized_editor_stats(self, editor: QPlainTextEdit) -> str:
        state = getattr(editor, "json_stats_state", "waiting")
        if state == "computed" and getattr(editor, "json_stats_counts", None):
            count, depth = editor.json_stats_counts
            return self.tr(
                "{count} 个节点  ·  深度 {depth}",
                "{count} nodes  ·  depth {depth}",
                count=count,
                depth=depth,
            )
        if state == "modified":
            return self.tr("内容已修改", "Modified")
        return self.tr("等待输入", "Waiting for input")

    def apply_language(self, language: str):
        if language not in ("zh_CN", "en"):
            language = "en"
        self.language = language
        self.settings.setValue("language", language)
        self.settings.sync()
        self.default_hint = platform_shortcut_hint(language=language)
        self.documents_button.setText(self.tr("对比文件", "Compare Files"))
        self.documents_label.setText(self.tr("打开的文档", "OPEN DOCUMENTS"))
        modifier = "⌘" if sys.platform == "darwin" else "Ctrl"
        compare_tip = self.tr(
            "在左侧列表中按住 {key} 并点选两个文件，再右键选择“对比”。",
            "Hold {key} and click two files in the sidebar, then right-click and choose Compare.",
            key=modifier,
        )
        self.documents_button.setToolTip(compare_tip)
        self.document_list.setToolTip(compare_tip)
        for tab in self._comparisons():
            tab.widget.retranslate(language)

        self.file_button.setText(self.tr("文件", "File"))
        for action, labels in zip(self.file_actions, (("打开…", "Open…"), ("保存", "Save"), ("另存为…", "Save As…"))):
            action.setText(self.tr(*labels))
        self.subtitle.setText(self.tr("粘贴、整理和定位 JSON", "Paste, format, and navigate JSON"))
        self.settings_button.setText(self.tr("⚙ 设置", "⚙ Settings"))
        self.appearance_section.setText(self.tr("外观", "Appearance"))
        self.dark_action.setText(self.tr("深色主题", "Dark theme"))
        self.light_action.setText(self.tr("浅色主题", "Light theme"))
        self.more_settings_action.setText(self.tr("更多设置", "More Settings"))
        self.about_action.setText(self.tr("关于", "About"))

        self.tab_bar.rename_hint = self.tr(
            "双击标签标题可重命名",
            "Double-click the tab title to rename",
        )
        left_tip = self.tr("向左浏览标签", "Browse tabs to the left")
        right_tip = self.tr("向右浏览标签", "Browse tabs to the right")
        self.tab_left_button.setToolTip(left_tip)
        self.tab_left_button.setAccessibleName(left_tip)
        self.tab_right_button.setToolTip(right_tip)
        self.tab_right_button.setAccessibleName(right_tip)

        self.format_button.setText(self.tr("格式化", "Format"))
        self.format_button.setToolTip(self.tr(
            "格式化 JSON / JSON5，保留注释、引号和数字写法",
            "Format JSON / JSON5 while preserving comments, quotes, and number spelling",
        ))
        self.compact_button.setText(self.tr("压缩JSON", "Minify JSON"))
        self.remove_null_button.setText(self.tr("移除null值", "Remove Null Fields"))
        self.remove_null_button.setToolTip(self.tr(
            "移除所有对象中值为 null 的字段",
            "Remove fields whose value is null from all objects",
        ))
        self.sort_menu_button.setText(self.tr("排序操作", "Sort Actions"))
        self.sort_menu_button.setToolTip(self.tr(
            "按 Unicode 字典顺序排序对象的 Key",
            "Sort object keys by Unicode dictionary order",
        ))
        self.sort_keys_ascending_action.setText(self.tr("按key升序", "Sort Keys Ascending"))
        self.sort_keys_descending_action.setText(self.tr("按key降序", "Sort Keys Descending"))
        self.key_value_menu_button.setText(self.tr("Key-Value 操作", "Key-Value Actions"))
        self.key_value_menu_button.setToolTip(self.tr("转换 Key 和 Value 的引号样式", "Change key and value quote styles"))
        self.bare_action.setText(self.tr("key无引号", "Unquoted Keys"))
        self.double_action.setText(self.tr("key双引号", "Double-Quoted Keys"))
        self.single_action.setText(self.tr("key单引号", "Single-Quoted Keys"))
        self.key_value_double_action.setText(self.tr("value双引号", "Double-Quoted Values"))
        self.key_value_single_action.setText(self.tr("value单引号", "Single-Quoted Values"))
        self.key_initial_upper_action.setText(self.tr("key首字母大写", "Uppercase Key Initials"))
        self.key_initial_lower_action.setText(self.tr("key首字母小写", "Lowercase Key Initials"))
        self.remove_quote_escapes_action.setText(self.tr("移除单/双引号转义", "Remove Single/Double Quote Escapes"))
        self.escape_double_quotes_action.setText(self.tr("key-value双引号转义", "Escape Keys/Values with Double Quotes"))
        self.escape_single_quotes_action.setText(self.tr("key-value单引号转义", "Escape Keys/Values with Single Quotes"))
        self.copy_postman_button.setText(self.tr("拷贝Postman JSON", "Copy Postman JSON"))
        self.copy_postman_button.setToolTip(self.tr(
            "拷贝可作为Postman参数的json,会进行规整化,如去掉json5之类的注释等",
            "Copy JSON for use as Postman parameters. The JSON will be normalized, "
            "removing JSON5 comments and other non-standard syntax.",
        ))
        self.wrap_button.setText(self.tr("换行", "Wrap"))
        self.wrap_button.setToolTip(self.tr("切换过长行是否自动换行", "Toggle wrapping for long lines"))
        self.selection_highlight_button.setText(self.tr("选中高亮", "Selection Highlight"))
        self.selection_highlight_button.setToolTip(self.tr(
            "高亮当前标签页中与选区相同的文本；箭头可设置匹配规则",
            "Highlight text matching the current selection in this tab; use the arrow to set match rules",
        ))
        self.selection_highlight_case_action.setText(self.tr("区分大小写", "Match Case"))
        self.selection_highlight_word_action.setText(self.tr("完整单词", "Whole Word"))
        self._update_focus_mode_button()
        self.paste_button.setText(self.tr("从剪贴板粘贴", "Paste from Clipboard"))
        self.clear_button.setText(self.tr("清空", "Clear"))

        self.search_input.setPlaceholderText(self.tr("查找", "Find"))
        self.case_button.setToolTip(self.tr("大小写敏感", "Match Case"))
        self.word_button.setToolTip(self.tr("全字匹配", "Whole Word"))
        self.selection_button.setToolTip(self.tr("在选区中查找", "Find in Selection"))
        self.search_scope.setItemText(0, self.tr("都搜索", "Search All"))
        self.search_scope.setItemText(1, self.tr("仅属性名", "Keys Only"))
        self.search_scope.setItemText(2, self.tr("仅属性值", "Values Only"))
        self.search_up_button.setToolTip(self.tr("上一个匹配（Shift+Enter）", "Previous Match (Shift+Enter)"))
        self.search_down_button.setToolTip(self.tr("下一个匹配（Enter）", "Next Match (Enter)"))
        self.search_close_button.setToolTip(self.tr("关闭查找（Esc）", "Close Find (Esc)"))

        placeholder = self.tr(
            '在这里粘贴 JSON，例如：\n日志前缀... {"user": {"name": "Alice"}} ...尾部内容',
            'Paste JSON here, for example:\nLog prefix... {"user": {"name": "Alice"}} ...suffix',
        )
        for index in range(self.editor_stack.count()):
            editor = self.editor_stack.widget(index)
            editor.setPlaceholderText(placeholder)
            editor.json_stats_text = self._localized_editor_stats(editor)

        self.copy_path_label.setText(self.tr("复制JSON Path ->", "Copy JSON Path ->"))
        self.copy_full.setText(self.tr("复制 $", "Copy $"))
        self.copy_plain.setText(self.tr("复制无 $", "Copy without $"))
        self._update_bookmark_status()
        self.hint.setText(self.default_hint)
        self._update_fold_button()
        self._update_tab_count_button()
        self._refresh_active_status()

    def _apply_ui_font(self):
        self.ui_font_size = setting_as_int(self.settings, "ui_font_size", system_ui_size(), 9, 24)
        font = QApplication.font()
        font.setPointSize(self.ui_font_size)
        QApplication.setFont(font)
        if hasattr(self, "document_list"):
            font.setPointSize(self.ui_font_size + 1)
            self.document_list.setFont(font)
            self._sync_document_list()
            for tab in self._comparisons():
                tab.widget.set_title_font_size(self.ui_font_size + 1)

    def apply_theme(self, theme: str):
        self.theme = theme
        glyph = QPixmap(32, 32)
        glyph.setDevicePixelRatio(2)
        glyph.fill(Qt.GlobalColor.transparent)
        painter = QPainter(glyph)
        ink = QColor("#AAB7C7" if theme == "dark" else "#64748B")
        for row, width in enumerate((12, 9, 6)):
            painter.fillRect(2, 3 + row * 4, width, 2, ink)
        painter.end()
        self._saved_file_icon = QIcon(glyph)
        badge = QPixmap(32, 32)
        badge.setDevicePixelRatio(2)
        badge.fill(Qt.GlobalColor.transparent)
        painter = QPainter(badge)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        colors = ("#3574B9", "#087F78") if theme == "light" else ("#427BC5", "#168780")
        for x, color in zip((1, 8.5), colors):
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(x, 1.0, 6.5, 14.0, 1.5, 1.5)
            painter.fillRect(round(x + 1), 5, 4, 1, QColor("white"))
            painter.fillRect(round(x + 1), 8, 3, 1, QColor("white"))
        painter.end()
        self._compare_icon = QIcon(badge)
        for tab in self._comparisons():
            self.tab_bar.setTabIcon(self.tabs.index(tab), self._compare_icon)
            tab.widget.set_appearance(theme, self.editor_font_size)
        self.settings.setValue("theme", theme)
        self.dark_action.setChecked(theme == "dark")
        self.light_action.setChecked(theme == "light")
        if hasattr(self, "editor_stack"):
            show_line_numbers = setting_as_bool(
                self.settings,
                "show_line_numbers",
                default_setting("show_line_numbers", True),
            )
            for index in range(self.editor_stack.count()):
                editor = self.editor_stack.widget(index)
                editor.json_highlighter.set_theme(theme)
                editor.set_editor_theme(theme)
                self._update_file_icon(editor)
                editor.set_line_numbers_visible(show_line_numbers)
            self._update_selection_highlights()
        if theme == "light":
            self.setStyleSheet("""
                QMainWindow, QWidget { background: #F4F7FB; color: #1E293B; }
                QLabel#title { font-size: 23px; font-weight: 700; color: #0F172A; }
                QLabel#headerVersion, QLabel#subtitle, QLabel#hint { color: #64748B; }
                QLabel#hint { font-size: 12px; padding-left: 4px; }
                QLabel#hint[error="true"] { color: #BE123C; }
                QFrame#dragBar, QFrame#tabRow { background: #E8EEF6; border: none; }
                QToolButton#addTab { font-size: 16px; padding: 2px 9px; min-width: 44px; }
                QToolButton#tabScrollLeft, QToolButton#tabScrollRight {
                    font-size: 15px; font-weight: 700; padding: 2px 7px; min-width: 20px;
                }
                QFrame#searchBar {
                    background: #FFFFFF; border: 1px solid #94A3B8;
                    border-radius: 6px;
                }
                QFrame#searchBar QLineEdit {
                    background: #FFFFFF; color: #1E293B; border: 1px solid #CBD5E1;
                    border-radius: 4px; padding: 5px 7px;
                }
                QFrame#searchBar QLineEdit:focus { border-color: #0D9488; }
                QFrame#searchBar QToolButton { padding: 2px; border-radius: 4px; }
                QFrame#searchBar QToolButton:checked { background: #99F6E4; border-color: #0D9488; }
                QFrame#searchBar QLabel#matchCount { color: #64748B; font-size: 11px; }
                QFrame#searchBar QComboBox { padding: 4px 6px; min-width: 82px; }
                QFrame#toolbar { background: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 10px; }
                QToolButton#compareFilesButton:disabled { color: #64748B; background: #E2E8F0; border: 1px solid #CBD5E1; }
                QPushButton, QToolButton {
                    background: #F8FAFC; color: #334155; border: 1px solid #CBD5E1;
                    border-radius: 7px; padding: 7px 11px; font-weight: 600;
                }
                QPushButton:hover, QToolButton:hover { background: #E2E8F0; border-color: #94A3B8; }
                QPushButton:pressed, QToolButton:pressed { background: #CCFBF1; }
                QPushButton:checked, QToolButton:checked { background: #CCFBF1; border-color: #0D9488; }
                QPushButton[primary="true"] { background: #0D9488; color: white; border-color: #0F766E; }
                QPushButton[primary="true"]:hover { background: #0F766E; }
                QPlainTextEdit#editor {
                    background: #FFFFFF; color: #1E293B; border: 1px solid #CBD5E1;
                    border-radius: 11px; padding: 14px; selection-background-color: #99F6E4;
                    selection-color: #134E4A;
                }
                QPlainTextEdit#editor:focus { border-color: #0D9488; }
                QStatusBar { background: #FFFFFF; border-top: 1px solid #CBD5E1; color: #64748B; }
                QStatusBar QLabel { background: transparent; padding: 3px 8px; color: #64748B; }
                QStatusBar QLabel#path { color: #0F766E; font-family: monospace; font-weight: 600; }
                QStatusBar QToolButton { padding: 3px 8px; margin: 2px; }
                QMenu { background: #FFFFFF; color: #1E293B; border: 1px solid #CBD5E1; padding: 5px; }
                QMenu::item { padding: 7px 24px; border-radius: 5px; }
                QMenu::item:selected { background: #CCFBF1; }
                QMenu::separator { height: 1px; background: #94A3B8; margin: 4px 10px; }
                QScrollBar:vertical, QScrollBar:horizontal { background: #E2E8F0; }
                QScrollBar:vertical { width: 13px; margin: 1px; }
                QScrollBar:horizontal { height: 13px; margin: 1px; }
                QScrollBar::handle:vertical, QScrollBar::handle:horizontal {
                    background: #64748B; border: 2px solid #E2E8F0; border-radius: 5px;
                    min-height: 28px; min-width: 28px;
                }
                QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover { background: #0D9488; }
                QScrollBar::handle:vertical:pressed, QScrollBar::handle:horizontal:pressed { background: #0F766E; }
                QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
            """)
            self._apply_tab_style_override(theme)
            return
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #0B1120; color: #DDE7F3; }
            QLabel#title { font-size: 23px; font-weight: 700; color: #F8FAFC; }
            QLabel#headerVersion, QLabel#subtitle, QLabel#hint { color: #73849A; }
            QLabel#hint { font-size: 12px; padding-left: 4px; }
            QLabel#hint[error="true"] { color: #FDA4AF; }
            QFrame#dragBar, QFrame#tabRow { background: #0F192B; border: none; }
            QToolButton#addTab { font-size: 16px; padding: 2px 9px; min-width: 44px; }
            QToolButton#tabScrollLeft, QToolButton#tabScrollRight {
                font-size: 15px; font-weight: 700; padding: 2px 7px; min-width: 20px;
            }
            QFrame#searchBar {
                background: #17243A; border: 1px solid #3D5272;
                border-radius: 6px;
            }
            QFrame#searchBar QLineEdit {
                background: #0E1728; color: #D7E0EC; border: 1px solid #3D5272;
                border-radius: 4px; padding: 5px 7px;
            }
            QFrame#searchBar QLineEdit:focus { border-color: #2DD4BF; }
            QFrame#searchBar QToolButton { padding: 2px; border-radius: 4px; }
            QFrame#searchBar QToolButton:checked { background: #0F766E; border-color: #2DD4BF; }
            QFrame#searchBar QLabel#matchCount { color: #AAB8CA; font-size: 11px; }
            QFrame#searchBar QComboBox { padding: 4px 6px; min-width: 82px; }
            QFrame#toolbar { background: #111B2E; border: 1px solid #243149; border-radius: 10px; }
            QToolButton#compareFilesButton:disabled { color: #94A3B8; background: #253142; border: 1px solid #3C495B; }
            QPushButton, QToolButton {
                background: #17243A; color: #C9D5E5; border: 1px solid #2B3A54;
                border-radius: 7px; padding: 7px 11px; font-weight: 600;
            }
            QPushButton:hover, QToolButton:hover { background: #21314B; border-color: #3D5272; }
            QPushButton:pressed, QToolButton:pressed { background: #0F766E; }
            QPushButton:checked, QToolButton:checked { background: #0F766E; border-color: #2DD4BF; }
            QPushButton[primary="true"] { background: #0D9488; color: white; border-color: #14B8A6; }
            QPushButton[primary="true"]:hover { background: #0F766E; }
            QPlainTextEdit#editor {
                background: #0E1728; color: #D7E0EC; border: 1px solid #26344C;
                border-radius: 11px; padding: 14px; selection-background-color: #155E75;
            }
            QPlainTextEdit#editor:focus { border-color: #2DD4BF; }
            QStatusBar { background: #101A2B; border-top: 1px solid #26344C; color: #91A2B8; }
            QStatusBar QLabel { background: transparent; padding: 3px 8px; color: #91A2B8; }
            QStatusBar QLabel#path { color: #5EEAD4; font-family: monospace; font-weight: 600; }
            QStatusBar QToolButton { padding: 3px 8px; margin: 2px; }
            QMenu { background: #111B2E; color: #DDE7F3; border: 1px solid #2B3A54; padding: 5px; }
            QMenu::item { padding: 7px 24px; border-radius: 5px; }
            QMenu::item:selected { background: #21314B; }
            QMenu::separator { height: 1px; background: #3D5272; margin: 4px 10px; }
            QScrollBar:vertical, QScrollBar:horizontal { background: #17243A; }
            QScrollBar:vertical { width: 13px; margin: 1px; }
            QScrollBar:horizontal { height: 13px; margin: 1px; }
            QScrollBar::handle:vertical, QScrollBar::handle:horizontal {
                background: #718096; border: 2px solid #17243A; border-radius: 5px;
                min-height: 28px; min-width: 28px;
            }
            QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover { background: #2DD4BF; }
            QScrollBar::handle:vertical:pressed, QScrollBar::handle:horizontal:pressed { background: #14B8A6; }
            QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
        """)
        self._apply_tab_style_override(theme)

    def _apply_tab_style_override(self, theme: str):
        tab_style = self.settings.value("tab_style", default_setting("tab_style", "practical"))
        if tab_style not in ("practical", "flat"):
            tab_style = "practical"
        self.tab_style = tab_style
        if tab_style == "flat" and theme == "light":
            tab_style_sheet = """
                QTabBar::tab {
                    background: #E2E8F0; color: #475569;
                    border: 1px solid #CBD5E1; border-bottom: none;
                    border-top-left-radius: 8px; border-top-right-radius: 8px;
                    min-width: 105px; max-width: 180px; padding: 7px 12px;
                }
                QTabBar::tab:selected { background: #FFFFFF; color: #0F172A; }
                QTabBar::tab:hover:!selected { background: #D5DEE9; }
            """
        elif tab_style == "flat":
            tab_style_sheet = """
                QTabBar::tab {
                    background: #17243A; color: #91A2B8;
                    border: 1px solid #2B3A54; border-bottom: none;
                    border-top-left-radius: 8px; border-top-right-radius: 8px;
                    min-width: 105px; max-width: 180px; padding: 7px 12px;
                }
                QTabBar::tab:selected { background: #0E1728; color: #F8FAFC; }
                QTabBar::tab:hover:!selected { background: #21314B; }
            """
        elif theme == "light":
            tab_style_sheet = """
                QTabBar::tab {
                    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                                stop:0 #FFFFFF, stop:1 #D9E1EB);
                    color: #475569;
                    border-top: 1px solid #FFFFFF; border-left: 1px solid #FFFFFF;
                    border-right: 2px solid #9AA9BB; border-bottom: 2px solid #9AA9BB;
                    border-radius: 6px; min-width: 105px; max-width: 180px;
                    padding: 7px 12px; margin-top: 0px; margin-bottom: 3px;
                }
                QTabBar::tab:selected {
                    background: #D3DCE7; color: #0F172A;
                    border-top: 2px solid #8797AA; border-left: 2px solid #8797AA;
                    border-right: 1px solid #F8FAFC; border-bottom: 1px solid #F8FAFC;
                    padding-top: 8px; padding-bottom: 6px; margin-top: 3px; margin-bottom: 0px;
                }
                QTabBar::tab:hover:!selected { background: #F1F5F9; color: #1E293B; }
            """
        else:
            tab_style_sheet = """
                QTabBar::tab {
                    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                                                stop:0 #2A3A52, stop:1 #17243A);
                    color: #C0CCDC;
                    border-top: 1px solid #53657E; border-left: 1px solid #53657E;
                    border-right: 2px solid #070C15; border-bottom: 2px solid #070C15;
                    border-radius: 6px; min-width: 105px; max-width: 180px;
                    padding: 7px 12px; margin-top: 0px; margin-bottom: 3px;
                }
                QTabBar::tab:selected {
                    background: #0A1220; color: #F8FAFC;
                    border-top: 2px solid #05080F; border-left: 2px solid #05080F;
                    border-right: 1px solid #40506A; border-bottom: 1px solid #40506A;
                    padding-top: 8px; padding-bottom: 6px; margin-top: 3px; margin-bottom: 0px;
                }
                QTabBar::tab:hover:!selected { background: #30415A; color: #F1F5F9; }
            """
        scale = self.ui_font_size / system_ui_size()
        sheet = re.sub(r"font-size: (\d+)px", lambda match: f"font-size: {round(int(match[1]) * scale)}px",
                       self.styleSheet())
        self.setStyleSheet(sheet + tab_style_sheet)
        if hasattr(self, "search_bar") and self.search_bar.isVisible():
            self._update_search_highlights()


def main():
    configure_process_identity()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(QIcon(str(application_icon_path())))
    app.setStyle("Fusion")
    startup_settings = create_app_settings()
    instance_lock = None
    if setting_as_bool(
        startup_settings,
        "single_instance",
        default_setting("single_instance", True),
    ):
        instance_lock, already_running = acquire_instance_lock()
        if already_running:
            language = startup_settings.value("language", default_setting("language", "en"))
            QMessageBox.information(
                None,
                APP_NAME,
                localized(
                    language,
                    f"{APP_NAME} 已经在运行中。",
                    f"{APP_NAME} is already running.",
                ),
            )
            return 0
    window = JsonWindow()
    # Keep the QLockFile alive for the full lifetime of the process.
    window._instance_lock = instance_lock
    if sys.platform == "win32":
        hwnd = int(window.winId())
        if configure_window_identity(hwnd, bundled_resource_path(), APP_NAME):
            window._taskbar_hwnd = hwnd
    window.show()
    window._schedule_update_checks(delay_ms=5000)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
