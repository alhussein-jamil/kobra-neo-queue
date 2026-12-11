"""Discover built-in and external printer extensions."""

from __future__ import annotations

from importlib.metadata import entry_points

from .base import PrinterExtensionError, PrinterProfile
from .kobra_neo import PROFILE as KOBRA_NEO_PROFILE
from .stub import PROFILE as STUB_PROFILE

ENTRY_POINT_GROUP = "kobra_queue.printers"


def _builtin_profiles() -> dict[str, PrinterProfile]:
    return {
        KOBRA_NEO_PROFILE.id: KOBRA_NEO_PROFILE,
        STUB_PROFILE.id: STUB_PROFILE,
    }


def list_printer_profiles() -> list[PrinterProfile]:
    """Return built-in profiles plus external entry-point profiles."""
    profiles = _builtin_profiles()
    try:
        discovered = entry_points(group=ENTRY_POINT_GROUP)
    except TypeError:
        all_entry_points = entry_points()
        discovered = (
            all_entry_points.select(group=ENTRY_POINT_GROUP)
            if hasattr(all_entry_points, "select")
            else all_entry_points.get(ENTRY_POINT_GROUP, ())
        )
    for entry_point in discovered:
        loaded = entry_point.load()
        candidates = (
            loaded.PROFILES
            if hasattr(loaded, "PROFILES")
            else (loaded,)
        )
        for candidate in candidates:
            if isinstance(candidate, PrinterProfile):
                if not candidate.id:
                    raise PrinterExtensionError(
                        f"Printer extension {entry_point.name} has no id."
                    )
                profiles[candidate.id] = candidate
    return sorted(profiles.values(), key=lambda profile: profile.name.casefold())


def get_printer_profile(printer_id: str | None = None) -> PrinterProfile:
    """Resolve a printer id, falling back to the Kobra Neo compatibility profile."""
    requested = printer_id or KOBRA_NEO_PROFILE.id
    for profile in list_printer_profiles():
        if profile.id == requested:
            return profile
    available = ", ".join(profile.id for profile in list_printer_profiles())
    raise PrinterExtensionError(
        f"Unknown printer extension '{requested}'. Available: {available or 'none'}"
    )
