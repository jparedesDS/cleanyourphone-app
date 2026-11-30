"""Keep a widget's accessible name in step with its visible text.

Pages mirror a label's or button's text into its accessible name so screen
readers read exactly what is shown. ``set_text`` changes both at once, so a
text set outside ``retranslate()`` never leaves the old words behind for a
screen reader.
"""

from __future__ import annotations

from PySide6.QtWidgets import QWidget


def set_text(widget: QWidget, text: str) -> None:
    """Set the visible text and the accessible name to the same words."""
    widget.setText(text)
    widget.setAccessibleName(widget.text())


__all__ = ["set_text"]
