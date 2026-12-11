"""Connection transport extensions."""

from .base import ConnectionPortInfo, ConnectionProfile
from .registry import (
    ENTRY_POINT_GROUP,
    get_connection_profile,
    list_connection_profiles,
)

DEFAULT_CONNECTION_ID = "usb-serial"

__all__ = [
    "DEFAULT_CONNECTION_ID",
    "ENTRY_POINT_GROUP",
    "ConnectionPortInfo",
    "ConnectionProfile",
    "get_connection_profile",
    "list_connection_profiles",
]
