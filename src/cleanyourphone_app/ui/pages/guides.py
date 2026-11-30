"""The phone's own ad switches: numbered guides per brand.

Many ads cannot be stopped from the computer; the person turns them off in the
phone's settings (Xiaomi "Recomendaciones personalizadas", Samsung's
customization service, Realme "Obtener recomendaciones"...). The CLI's ``ads``
command returns one guide per brand with numbered steps (already in the chosen
language) and ``open`` entries: an app and a screen the app can open on the
phone through ``ads open``. This page shows one section per guide and an "Open
on the phone" button per entry. Opening runs off the UI thread and reports a
plain result line; a failed open never blocks anything, the steps stay valid.

A real screenshot is shown under step *n* only when
``resources/ads/<brand>-<n>.png`` exists in the package. Nothing is drawn
otherwise: never a placeholder image.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from cleanyourphone_app.domain.models import AdsData, AdsGuide, AdsOpen
from cleanyourphone_app.services.logging import LOGGER_NAME
from cleanyourphone_app.ui.pages.base import Page
from cleanyourphone_app.ui.workers import BackgroundCall

if TYPE_CHECKING:
    from cleanyourphone_app.services.cli import CliClient
    from cleanyourphone_app.ui.app import AppContext

_TARGET_HEIGHT = 40
_ADS_DIR = Path(__file__).resolve().parents[2] / "resources" / "ads"
_BRAND_SAFE = re.compile(r"[^a-z0-9_-]+")


def screenshot_path(brand: str, number: int) -> Path | None:
    """The bundled screenshot for step *number* of *brand*, if it exists."""
    safe = _BRAND_SAFE.sub("", brand.strip().lower())
    if not safe or number < 1:
        return None
    path = _ADS_DIR / f"{safe}-{number}.png"
    return path if path.is_file() else None


def _clear_layout(layout: QLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()


class OpenEntry(QWidget):
    """An "Open on the phone" button with its result line."""

    def __init__(self, item: AdsOpen, *, tr, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.item = item
        self._tr = tr
        self._status_key: str | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.button = QPushButton(self)
        self.button.setObjectName("guide_open_button")
        self.button.setMinimumHeight(_TARGET_HEIGHT)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.status_label = QLabel(self)
        self.status_label.setObjectName("guide_open_status")
        self.status_label.setProperty("role", "muted")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        layout.addWidget(self.button, 0)
        layout.addWidget(self.status_label, 1)
        self.retranslate()

    @property
    def notifications(self) -> bool:
        return self.item.screen == "notifications"

    def set_status(self, key: str | None) -> None:
        self._status_key = key
        if key is None:
            self.status_label.clear()
            self.status_label.hide()
            return
        text = self._tr(key)
        self.status_label.setText(text)
        self.status_label.setAccessibleName(text)
        self.status_label.show()

    def retranslate(self) -> None:
        self.button.setText(self._tr("guides.open_button"))
        screen = self._tr(
            "guides.screen_notifications" if self.notifications else "guides.screen_app"
        )
        self.button.setAccessibleName(
            self._tr("guides.open_name", screen=screen, package=self.item.package)
        )
        if self._status_key is not None:
            self.set_status(self._status_key)


class GuideSection(QFrame):
    """One brand guide: title, numbered steps, open buttons and screenshots."""

    open_requested = Signal(object)

    def __init__(self, guide: AdsGuide, *, tr, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.guide = guide
        self._tr = tr
        self.setObjectName("PackageRow")
        self.setFrameShape(QFrame.Shape.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.title_label = QLabel(guide.title, self)
        self.title_label.setObjectName("guide_title")
        self.title_label.setProperty("role", "brand")
        self.title_label.setWordWrap(True)
        self.title_label.setAccessibleName(guide.title)
        layout.addWidget(self.title_label)

        self.step_labels: list[QLabel] = []
        self.screenshots: list[QLabel] = []
        for number, step in enumerate(guide.steps, start=1):
            text = f"{number}. {step}"
            label = QLabel(text, self)
            label.setObjectName(f"guide_step_{number}")
            label.setProperty("role", "body")
            label.setWordWrap(True)
            label.setAccessibleName(text)
            layout.addWidget(label)
            self.step_labels.append(label)
            path = screenshot_path(guide.brand, number)
            if path is None:
                continue
            pixmap = QPixmap(str(path))
            if pixmap.isNull():
                continue
            if pixmap.width() > 320:
                pixmap = pixmap.scaledToWidth(
                    320, Qt.TransformationMode.SmoothTransformation
                )
            shot = QLabel(self)
            shot.setObjectName(f"guide_screenshot_{number}")
            shot.setPixmap(pixmap)
            shot.setAccessibleName(text)
            layout.addWidget(shot)
            self.screenshots.append(shot)

        self.entries: list[OpenEntry] = []
        for item in guide.open:
            entry = OpenEntry(item, tr=tr, parent=self)
            entry.button.clicked.connect(
                lambda checked=False, e=entry: self.open_requested.emit(e)
            )
            layout.addWidget(entry)
            self.entries.append(entry)

    def retranslate(self) -> None:
        for entry in self.entries:
            entry.retranslate()


class GuidesPage(Page):
    """List the brand guides and open their screens on the phone."""

    back_requested = Signal()

    def __init__(
        self,
        context: AppContext,
        cli: CliClient | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(context, parent)
        self._cli = cli if cli is not None else context.cli
        self.ads: AdsData | None = None
        self.sections: list[GuideSection] = []
        self._busy = False
        self._loaded_lang: str | None = None
        self._error_key: str | None = None
        self._opening: OpenEntry | None = None
        self._call = BackgroundCall(self)
        self._call.succeeded.connect(self._ads_succeeded)
        self._call.failed.connect(self._ads_failed)
        self._call.finished.connect(self._ads_finished)
        self._open_call = BackgroundCall(self)
        self._open_call.succeeded.connect(self._open_succeeded)
        self._open_call.failed.connect(self._open_failed)
        self._open_call.finished.connect(self._open_finished)
        self._build_ui()
        self.retranslate()

    # ------------------------------------------------------------------ build

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(52, 44, 52, 44)
        layout.setSpacing(12)

        self.title_label = QLabel(self)
        self.title_label.setProperty("role", "title")
        self.title_label.setWordWrap(True)
        self.body_label = QLabel(self)
        self.body_label.setProperty("role", "body")
        self.body_label.setWordWrap(True)
        self.busy_label = QLabel(self)
        self.busy_label.setProperty("role", "muted")
        self.busy_label.hide()
        self.empty_label = QLabel(self)
        self.empty_label.setObjectName("guides_empty")
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.hide()
        self.error_label = QLabel(self)
        self.error_label.setObjectName("guides_error")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("guides_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget(self.scroll)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 8, 0)
        content_layout.setSpacing(10)
        self.sections_layout = QVBoxLayout()
        self.sections_layout.setContentsMargins(0, 0, 0, 0)
        self.sections_layout.setSpacing(10)
        content_layout.addLayout(self.sections_layout)
        content_layout.addStretch(1)
        self.scroll.setWidget(content)

        self.retry_button = QPushButton(self)
        self.retry_button.setObjectName("guides_retry_button")
        self.retry_button.setMinimumHeight(_TARGET_HEIGHT)
        self.retry_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_button.clicked.connect(lambda checked=False: self.run())
        self.retry_button.hide()

        self.back_button = QPushButton(self)
        self.back_button.setObjectName("guides_back_button")
        self.back_button.setProperty("primary", True)
        self.back_button.setMinimumHeight(_TARGET_HEIGHT)
        self.back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_button.clicked.connect(
            lambda checked=False: self.back_requested.emit()
        )
        self.primary_button = self.back_button

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(self.retry_button)
        actions.addStretch(1)
        actions.addWidget(self.back_button)

        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)
        layout.addWidget(self.busy_label)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.error_label)
        layout.addLayout(actions)

    # ---------------------------------------------------------------- actions

    def _lang(self) -> str:
        return "es" if self.context.translator.language == "es" else "en"

    def run(self) -> None:
        """Read the guides from the CLI on the worker thread."""
        if self._busy or self._call.active:
            return
        lang = self._lang()
        self._loaded_lang = lang
        cli = self._cli
        self._set_busy(True)
        if not self._call.start(lambda: cli.ads(lang)):
            self._set_busy(False)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._loaded_lang != self._lang() and not self._busy:
            self.run()
        self.back_button.setFocus()

    def shutdown(self) -> None:
        self._call.shutdown(5000)
        self._open_call.shutdown(5000)

    def reset(self) -> None:
        self._call.shutdown(5000)
        self._open_call.shutdown(5000)
        self._busy = False
        self._loaded_lang = None
        self._opening = None
        self.ads = None
        self.next_page = None
        self._clear_sections()
        self._clear_error()
        self.empty_label.hide()
        self.busy_label.hide()

    def _open_entry(self, entry: OpenEntry) -> None:
        if self._open_call.active:
            return
        self._opening = entry
        entry.button.setEnabled(False)
        entry.set_status("guides.opening")
        cli = self._cli
        package = entry.item.package
        notifications = entry.notifications
        if not self._open_call.start(lambda: cli.ads_open(package, notifications)):
            self._opening = None
            entry.button.setEnabled(True)
            entry.set_status(None)

    # --------------------------------------------------------------- workers

    def _ads_succeeded(self, result: object) -> None:
        if not isinstance(result, AdsData):
            self._show_error("guides.load_failed")
            return
        self.ads = result
        self._clear_error()
        self._rebuild()

    def _ads_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "guides load failed: %s", type(error).__name__
        )
        self._loaded_lang = None
        self._show_error("guides.load_failed")

    def _ads_finished(self) -> None:
        self._set_busy(False)

    def _open_succeeded(self, result: object) -> None:
        entry = self._opening
        if entry is None:
            return
        ok = bool(getattr(result, "ok", False))
        entry.set_status("guides.opened" if ok else "guides.open_failed")

    def _open_failed(self, error: object) -> None:
        logging.getLogger(LOGGER_NAME).warning(
            "guide open failed: %s", type(error).__name__
        )
        if self._opening is not None:
            self._opening.set_status("guides.open_failed")

    def _open_finished(self) -> None:
        if self._opening is not None:
            self._opening.button.setEnabled(True)
        self._opening = None

    # ----------------------------------------------------------------- state

    def _rebuild(self) -> None:
        self._clear_sections()
        ads = self.ads
        if ads is None:
            return
        for guide in ads.guides:
            section = GuideSection(guide, tr=self.tr, parent=self)
            section.open_requested.connect(self._open_entry)
            self.sections_layout.addWidget(section)
            self.sections.append(section)
        self.scroll.setVisible(bool(self.sections))
        self.empty_label.setVisible(not self.sections)

    def _clear_sections(self) -> None:
        self.sections.clear()
        _clear_layout(self.sections_layout)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.busy_label.setVisible(busy)
        if busy:
            self._clear_error()
        self.retry_button.setEnabled(not busy)

    def _show_error(self, key: str) -> None:
        self._error_key = key
        self.error_label.setText(self.tr(key))
        self.error_label.show()
        self.retry_button.show()

    def _clear_error(self) -> None:
        self._error_key = None
        self.error_label.clear()
        self.error_label.hide()
        self.retry_button.hide()

    # ------------------------------------------------------------ translation

    def retranslate(self) -> None:
        self.title_label.setText(self.tr("guides.title"))
        self.body_label.setText(self.tr("guides.body"))
        self.busy_label.setText(self.tr("guides.loading"))
        self.empty_label.setText(self.tr("guides.empty"))
        self.retry_button.setText(self.tr("guides.retry"))
        self.back_button.setText(self.tr("guides.back"))
        if self._error_key is not None:
            self.error_label.setText(self.tr(self._error_key))
        for section in self.sections:
            section.retranslate()
        for widget in (
            self.title_label,
            self.body_label,
            self.busy_label,
            self.empty_label,
            self.retry_button,
            self.back_button,
        ):
            widget.setAccessibleName(widget.text())
        # The CLI steps are in the language they were fetched with; refetch.
        if (
            self.ads is not None
            and self._loaded_lang not in (None, self._lang())
            and self.isVisible()
        ):
            self.run()


__all__ = ["GuidesPage", "GuideSection", "OpenEntry", "screenshot_path"]
