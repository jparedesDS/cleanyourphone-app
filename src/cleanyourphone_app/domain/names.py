"""Human app names for package ids, gathered from what the CLI already said.

Sources, in the order they are trusted: the ``ads`` rows (their ``name``), then
a plan or import row ``why`` written as ``"Name: ..."`` (the text before the
colon). The bisect wizard and the launch banner also fetch ``ads`` read-only on
a worker thread so the names survive an app restart. An unknown package keeps
its id: the app never invents a name.
"""

from __future__ import annotations

import html
from collections.abc import Callable, Iterable
from typing import Any

from .models import AdsData

# A ``why`` prefix longer than this is a sentence, not a name.
_MAX_NAME = 40


def name_from_why(why: str) -> str | None:
    """``"Mi Browser: news pushes"`` -> ``"Mi Browser"``; otherwise ``None``."""
    if not isinstance(why, str) or ":" not in why:
        return None
    name = why.split(":", 1)[0].strip()
    if not name or len(name) > _MAX_NAME:
        return None
    return name


class PackageNames:
    """A small package id -> name table shared by the pages of one window."""

    def __init__(self) -> None:
        self._names: dict[str, str] = {}
        self._weak: dict[str, str] = {}
        self.ads_loaded = False
        self._catalog: Any = None
        self._language: Callable[[], str] = lambda: "en"

    def use_catalog(self, catalog: Any, language: Callable[[], str]) -> None:
        """Fall back to the CLI catalog's names (in the current language)."""
        self._catalog = catalog
        self._language = language

    def remember_ads(self, ads: AdsData) -> None:
        if not isinstance(ads, AdsData):
            return
        for row in ads.rows:
            name = row.name.strip()
            if name and name != row.package:
                self._names[row.package] = name
        self.ads_loaded = True

    def remember_why(self, rows: Iterable[object]) -> None:
        """Learn names from rows with ``package`` and ``why`` (plan or import)."""
        for row in rows:
            package = getattr(row, "package", "")
            name = name_from_why(getattr(row, "why", ""))
            if isinstance(package, str) and package and name and name != package:
                self._weak.setdefault(package, name)

    def remember(self, package: str, name: str) -> None:
        if isinstance(name, str) and name.strip() and name.strip() != package:
            self._names[package] = name.strip()

    def name_for(self, package: str) -> str | None:
        known = self._names.get(package)
        if known:
            return known
        if self._catalog is not None:
            name = self._catalog.name(package, self._language())
            if name and name != package:
                return name
        return self._weak.get(package)

    def label(self, package: str) -> str:
        """Plain text: ``"Name (package)"``, or the id when the name is unknown."""
        name = self.name_for(package)
        return f"{name} ({package})" if name else package

    def label_html(self, package: str) -> str:
        """Rich text: the name, with the package id in small text after it."""
        name = self.name_for(package)
        if not name:
            return html.escape(package)
        return f"{html.escape(name)} <small>({html.escape(package)})</small>"


__all__ = ["PackageNames", "name_from_why"]
