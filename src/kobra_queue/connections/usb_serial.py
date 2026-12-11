"""USB serial connection extension."""

from __future__ import annotations

from ..marlin import (
    MarlinPrinter,
    list_serial_ports,
    resolve_printer_port,
)
from .base import ConnectionProfile

PROFILE = ConnectionProfile(
    id="usb-serial",
    name="USB Serial",
    description="USB-to-serial printer connection",
    factory=MarlinPrinter,
    list_ports=list_serial_ports,
    resolve_address=resolve_printer_port,
    parent_id="usb",
    hierarchy=("usb", "serial", "usb-serial"),
)
