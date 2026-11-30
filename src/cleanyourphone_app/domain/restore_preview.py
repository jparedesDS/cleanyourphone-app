"""Read the CLI's ``restore --dry-run`` output into what undo would change.

The CLI prints one English line per package (``tools/phone.py`` ``cmd_restore``)::

    WOULD UNSILENCE <package>
    WOULD ENABLE <package>
    SKIP <package>: not disabled
    NOTE <package>: its notification permission is not listed; keeping its record
    Dry run. Nothing changed.

Only the ``WOULD`` lines describe a change; every other line is context the app
does not show. The Done page turns the result into its own words, so the raw
English never reaches a Spanish screen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# A package id as the CLI prints it: no spaces, no colon.
_WOULD = re.compile(r"^WOULD (ENABLE|UNSILENCE) ([A-Za-z0-9_.]+)$")


@dataclass(frozen=True)
class RestorePreview:
    """The packages a confirmed undo would turn back on, in CLI order."""

    enable: tuple[str, ...] = ()
    unsilence: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.enable and not self.unsilence


def parse_restore_preview(text: str) -> RestorePreview:
    """Collect the ``WOULD ENABLE`` and ``WOULD UNSILENCE`` packages.

    Unknown lines are ignored; a package named twice is listed once.
    """
    enable: list[str] = []
    unsilence: list[str] = []
    for line in str(text or "").splitlines():
        match = _WOULD.match(line.strip())
        if match is None:
            continue
        verb, package = match.groups()
        target = enable if verb == "ENABLE" else unsilence
        if package not in target:
            target.append(package)
    return RestorePreview(enable=tuple(enable), unsilence=tuple(unsilence))


__all__ = ["RestorePreview", "parse_restore_preview"]
