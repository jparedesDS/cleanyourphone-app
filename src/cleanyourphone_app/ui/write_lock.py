"""One lock for every write to the phone, shared by the pages of one window.

Backup, Apply, the bisect steps, Done's undo and the launch banner's actions
all change the phone through the CLI. Two of them at once would race on the
same journal, so each writer acquires this lock before it starts and releases
it when its worker finishes. While another owner holds it, a page disables its
write buttons and shows a short "wait" note; listeners are told on every
change. All calls happen on the UI thread.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable


class PhoneWriteLock:
    """At most one phone write at a time; ``owner`` is the page (or window)."""

    def __init__(self) -> None:
        self._owner: object | None = None
        self._listeners: list[weakref.ref] = []

    @property
    def busy(self) -> bool:
        return self._owner is not None

    def held_by(self, owner: object) -> bool:
        return self._owner is owner

    def held_by_other(self, owner: object) -> bool:
        return self._owner is not None and self._owner is not owner

    def acquire(self, owner: object) -> bool:
        """Take the lock for ``owner``; ``False`` when someone else holds it."""
        if self.held_by_other(owner):
            return False
        changed = self._owner is None
        self._owner = owner
        if changed:
            self._notify()
        return True

    def release(self, owner: object) -> None:
        if self._owner is owner:
            self._owner = None
            self._notify()

    def subscribe(self, callback: Callable[[], None]) -> None:
        """Call ``callback`` after every change; bound methods are held weakly."""
        try:
            ref: weakref.ref = weakref.WeakMethod(callback)  # type: ignore[arg-type]
        except TypeError:
            ref = weakref.ref(callback)
        self._listeners.append(ref)

    def _notify(self) -> None:
        alive: list[weakref.ref] = []
        for ref in self._listeners:
            callback = ref()
            if callback is None:
                continue
            alive.append(ref)
            try:
                callback()
            except RuntimeError:
                # The widget behind a bound method was already deleted by Qt.
                continue
        self._listeners = alive


__all__ = ["PhoneWriteLock"]
