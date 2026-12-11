"""Printer extensions and registry."""

from .base import (
    PrinterExtensionError,
    PrinterProfile,
    PrinterSession,
    SerialPortInfo,
)
from .registry import (
    ENTRY_POINT_GROUP,
    get_printer_profile,
    list_printer_profiles,
)

DEFAULT_PRINTER_ID = "kobra-neo"

__all__ = [
    "DEFAULT_PRINTER_ID",
    "ENTRY_POINT_GROUP",
    "PrinterExtensionError",
    "PrinterProfile",
    "PrinterSession",
    "SerialPortInfo",
    "get_printer_profile",
    "list_printer_profiles",
]
