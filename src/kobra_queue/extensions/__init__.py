"""Public namespace for printer and connection extensions."""

from ..connections import (
    ConnectionProfile,
    get_connection_profile,
    list_connection_profiles,
)
from ..printers import (
    PrinterProfile,
    get_printer_profile,
    list_printer_profiles,
)

__all__ = [
    "ConnectionProfile",
    "PrinterProfile",
    "get_connection_profile",
    "get_printer_profile",
    "list_connection_profiles",
    "list_printer_profiles",
]
