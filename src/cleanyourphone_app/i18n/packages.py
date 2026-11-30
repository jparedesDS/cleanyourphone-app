"""Spanish package details with a safe English fallback.

The CLI ships the plan's ``why`` and ``breaks`` copy in English. This module
keeps a bundled Spanish catalog for the packages the four device profiles can
offer, so the review screen can explain every row without inventing a
translation at runtime. ``lookup`` never hides a package: when the catalog has
no text for that field it returns the English copy and ``False``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

PACKAGE_FIELDS: tuple[str, ...] = ("why", "breaks")
DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "packages_es.json"


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise OSError(f"could not read package catalog {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"package catalog {path} is not valid JSON: {error}") from error


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _cli_entry(
    row: object,
) -> tuple[str, dict[str, str] | None, dict[str, str]] | None:
    """One CLI catalog row -> (id, why/breaks Spanish or None, names)."""
    if not isinstance(row, Mapping):
        return None
    package_id = _text(row.get("package"))
    if not package_id:
        return None

    def pair(key: str) -> dict[str, str]:
        value = row.get(key)
        if not isinstance(value, Mapping):
            return {}
        return {lang: t for lang in ("en", "es") if (t := _text(value.get(lang)))}

    what, breaks = pair("what").get("es"), pair("breaks").get("es")
    entry = {"why": what, "breaks": breaks} if what and breaks else None
    return package_id, entry, pair("name")


class PackageCatalog:
    """Package id to Spanish ``why``/``breaks`` details."""

    def __init__(
        self,
        entries: Mapping[str, Mapping[str, str]],
        names: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self._names = MappingProxyType(
            {pid: MappingProxyType(dict(n)) for pid, n in (names or {}).items()}
        )
        normalized: dict[str, dict[str, str]] = {}
        for package_id, entry in entries.items():
            normalized[package_id] = {field: entry[field] for field in PACKAGE_FIELDS}
        self._entries = MappingProxyType(
            {
                package_id: MappingProxyType(entry)
                for package_id, entry in normalized.items()
            }
        )

    @classmethod
    def from_dict(cls, payload: object) -> PackageCatalog:
        """Build a catalog from a JSON-shaped mapping, validating every entry."""
        if not isinstance(payload, Mapping):
            raise ValueError("package catalog must be a JSON object")
        entries: dict[str, dict[str, str]] = {}
        for package_id, value in payload.items():
            if not isinstance(package_id, str) or not package_id.strip():
                raise ValueError("package catalog ids must be non-empty strings")
            if not isinstance(value, Mapping):
                raise ValueError(f"{package_id} must be a JSON object")
            entry: dict[str, str] = {}
            for field in PACKAGE_FIELDS:
                text = value.get(field)
                if not isinstance(text, str) or not text.strip():
                    raise ValueError(
                        f"{package_id}.{field} must be a non-empty string"
                    )
                entry[field] = text.strip()
            entries[package_id] = entry
        return cls(entries)

    @classmethod
    def from_file(cls, path: str | Path) -> PackageCatalog:
        """Load a catalog from *path*."""
        return cls.from_dict(_read_json(Path(path)))

    @classmethod
    def default(cls) -> PackageCatalog:
        """Load the bundled Spanish catalog, cached once per process."""
        return default_package_catalog()

    @classmethod
    def with_cli_catalog(
        cls, base: PackageCatalog, directory: str | Path | None
    ) -> PackageCatalog:
        """Layer the CLI's ``packages.json`` and ``ads.json`` over *base*.

        A catalog entry wins over the built-in one; a missing, unreadable or
        invalid file (or entry) is skipped and the built-in entries stay.
        """
        if directory is None:
            return base
        entries = {pid: dict(entry) for pid, entry in base._entries.items()}
        names: dict[str, dict[str, str]] = {
            pid: dict(n) for pid, n in base._names.items()
        }
        for filename in ("packages.json", "ads.json"):
            try:
                payload = _read_json(Path(directory) / filename)
            except (OSError, ValueError):
                continue
            rows = payload.get("entries") if isinstance(payload, Mapping) else None
            if not isinstance(rows, list):
                continue
            for row in rows:
                parsed = _cli_entry(row)
                if parsed is None:
                    continue
                package_id, entry, name = parsed
                if entry is not None:
                    entries[package_id] = entry
                if name:
                    names[package_id] = name
        return cls(entries, names)

    def name(self, package_id: str, language: str) -> str | None:
        """The catalog's plain name for *package_id* in *language*, if any."""
        entry = self._names.get(package_id)
        if entry is None:
            return None
        return entry.get(language) or entry.get("en") or None

    def package_ids(self) -> tuple[str, ...]:
        """Return every package id in stable sorted order."""
        return tuple(sorted(self._entries))

    def lookup(
        self, package_id: str, field: str, english: str
    ) -> tuple[str, bool]:
        """Return Spanish text when known, else the English copy and ``False``."""
        if field not in PACKAGE_FIELDS:
            raise ValueError(f"unknown package detail field: {field}")
        entry = self._entries.get(package_id)
        if entry is not None:
            text = entry.get(field, "")
            if text.strip():
                return text, True
        return english, False

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, package_id: object) -> bool:
        return isinstance(package_id, str) and package_id in self._entries


@lru_cache(maxsize=4)
def default_package_catalog(cli_catalog_dir: Path | None = None) -> PackageCatalog:
    """Return the bundled catalog, loaded at most once per process.

    With *cli_catalog_dir* (the CLI's bundled ``catalog`` folder) its entries
    win over the built-in ones.
    """
    base = PackageCatalog.from_file(DEFAULT_CATALOG_PATH)
    return PackageCatalog.with_cli_catalog(base, cli_catalog_dir)


__all__ = [
    "DEFAULT_CATALOG_PATH",
    "PACKAGE_FIELDS",
    "PackageCatalog",
    "default_package_catalog",
]
