"""Draw a QR matrix black on white with a quiet zone, whatever the theme.

The modules are held only while a code is on screen; ``set_modules(None)``
drops them. Nothing here logs or stores the matrix anywhere else.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QPainter, QPalette, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

QUIET_ZONE = 4
MIN_SIZE = 280
FOCUS_MARGIN = 4  # device pixels kept free around the code for the focus ring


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

    @staticmethod
    def layout_for(
        count: int, width: int, height: int, ratio: float
    ) -> tuple[int, int, int, int]:
        """Return ``(scale, span, left, top)`` in device pixels.

        Whole device pixels per module keep every edge hard on scaled displays.
        """
        total = count + 2 * QUIET_ZONE
        side = int(min(width, height) * ratio) - 2 * FOCUS_MARGIN
        scale = max(1, side // total)
        span = scale * total
        left = (int(width * ratio) - span) // 2
        top = (int(height * ratio) - span) // 2
        return scale, span, left, top

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        modules = self._modules
        if modules is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        ratio = self.devicePixelRatioF()
        painter.scale(1 / ratio, 1 / ratio)
        scale, span, left, top = self.layout_for(
            len(modules), self.width(), self.height(), ratio
        )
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
        if self.hasFocus():
            # Outside the quiet zone so the focus ring never touches the code.
            pen = QPen(self.palette().color(QPalette.ColorRole.Highlight))
            pen.setWidth(max(2, int(round(2 * ratio))))
            pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            width = pen.width()
            painter.drawRect(
                width // 2,
                width // 2,
                int(self.width() * ratio) - width,
                int(self.height() * ratio) - width,
            )


__all__ = ["QrView", "QUIET_ZONE", "MIN_SIZE"]
