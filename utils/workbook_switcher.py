"""Metadata-only helpers for the Admin original/updated workbook switcher."""
from __future__ import annotations

from dataclasses import dataclass
import re


ORIGINAL = "original"
UPDATED = "updated"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class WorkbookIdentity:
    """A display identity retained separately from workbook contents."""

    version: str
    filename: str
    checksum: str = ""

    @property
    def display_name(self) -> str:
        if self.version == UPDATED:
            return "Updated Master Packout Analysis"
        if self.version == ORIGINAL:
            return "Original Packout Analysis"
        return self.filename or "Unidentified workbook"


def identify_workbook(filename: object, checksum: object = "") -> WorkbookIdentity:
    """Identify one of the two supported workbook families from saved metadata.

    The immutable source checksum travels with the identity for traceability;
    the version name is inferred from the validated source filename rather than
    from the current user's selected view or a hard-coded namespace assumption.
    """
    clean_filename = str(filename or "").strip()
    normalized = re.sub(r"[^a-z0-9]+", " ", clean_filename.casefold()).strip()
    if "packout analysis" in normalized and "updated" in normalized and "master" in normalized:
        version = UPDATED
    elif "packout analysis" in normalized:
        version = ORIGINAL
    else:
        version = UNKNOWN
    return WorkbookIdentity(version, clean_filename, str(checksum or "").strip())


def counterpart_version(version: str) -> str:
    if version == ORIGINAL:
        return UPDATED
    if version == UPDATED:
        return ORIGINAL
    return UNKNOWN


def available_counterpart(
    current: WorkbookIdentity,
    *,
    current_source: str,
    official: WorkbookIdentity,
    private: WorkbookIdentity,
) -> WorkbookIdentity | None:
    """Return the saved opposite version, never the dataset already viewed.

    A private upload with the same version as the published snapshot is not a
    switch target: it is a duplicate that must not produce a misleading
    button labelled with the currently viewed version.
    """
    expected = counterpart_version(current.version)
    if expected == UNKNOWN:
        return None
    candidate = private if current_source != "private" else official
    return candidate if candidate.version == expected else None


def expected_filename(version: str) -> str:
    if version == ORIGINAL:
        return "Packout Analysis - 2026 Crop Year.xlsx"
    if version == UPDATED:
        return "Updated - Master - Packout Analysis - 2026 Crop Year.xlsx"
    return "a supported Packout Analysis workbook"
