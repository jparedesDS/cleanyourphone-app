"""Draw a QR matrix black on white with a quiet zone, whatever the theme.

The modules are held only while a code is on screen; ``set_modules(None)``
drops them. Nothing here logs or stores the matrix anywhere else.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

QUIET_ZONE = 4
MIN_SIZE = 280


def _valid(modules: object) -> bool:
    if not isinstance(modules, tuple) or not modules:
        return False
    size = len(modules)
    return all(
        isinstance(row, tuple)
        and len(row) == size
        and all(cell in (0, 1) for cell in row)
        for row in modules
    )


class QrView(QWidget):
    """A square QR code with hard pixel edges so a phone camera can read it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._modules: tuple[tuple[int, ...], ...] | None = None
        self.setMinimumSize(MIN_SIZE, MIN_SIZE)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

    @property
    def modules(self) -> tuple[tuple[int, ...], ...] | None:
        return self._modules

    def set_modules(self, modules: tuple[tuple[int, ...], ...] | None) -> None:
        self._modules = modules if _valid(modules) else None
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        modules = self._modules
        if modules is None:
            painter.fillRect(self.rect(), QColor(0, 0, 0, 0))
            return
        total = len(modules) + 2 * QUIET_ZONE
        side = min(self.width(), self.height())
        scale = max(1, side // total)
        span = scale * total
        left = (self.width() - span) // 2
        top = (self.height() - span) // 2
        white = QColor(255, 255, 255)
        black = QColor(0, 0, 0)
        painter.fillRect(QRect(left, top, span, span), white)
        for y, row in enumerate(modules):
            for x, cell in enumerate(row):
                if cell:
                    painter.fillRect(
                        left + (x + QUIET_ZONE) * scale,
                        top + (y + QUIET_ZONE) * scale,
                        scale,
                        scale,
                        black,
                    )


__all__ = ["QrView", "QUIET_ZONE", "MIN_SIZE"]
