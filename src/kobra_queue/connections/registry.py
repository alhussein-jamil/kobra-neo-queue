"""Discover built-in and external connection extensions."""

from __future__ import annotations

from importlib.metadata import entry_points

from .base import ConnectionProfile
from .stub import PROFILE as STUB_PROFILE
from .usb_serial import PROFILE as USB_SERIAL_PROFILE

ENTRY_POINT_GROUP = "kobra_queue.connections"


def _builtin_profiles() -> dict[str, ConnectionProfile]:
    return {
        USB_SERIAL_PROFILE.id: USB_SERIAL_PROFILE,
        STUB_PROFILE.id: STUB_PROFILE,
    }


def list_connection_profiles() -> list[ConnectionProfile]:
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
        candidates = loaded.PROFILES if hasattr(loaded, "PROFILES") else (loaded,)
        for candidate in candidates:
            if isinstance(candidate, ConnectionProfile):
                if not candidate.id:
                    raise ValueError(
                        f"Connection extension {entry_point.name} has no id."
                    )
                profiles[candidate.id] = candidate
    return sorted(profiles.values(), key=lambda profile: profile.name.casefold())


def get_connection_profile(connection_id: str | None = None) -> ConnectionProfile:
    requested = connection_id or USB_SERIAL_PROFILE.id
    for profile in list_connection_profiles():
        if profile.id == requested:
            return profile
    available = ", ".join(
        profile.id for profile in list_connection_profiles()
    )
    raise ValueError(
        f"Unknown connection extension '{requested}'. "
        f"Available: {available or 'none'}"
    )
