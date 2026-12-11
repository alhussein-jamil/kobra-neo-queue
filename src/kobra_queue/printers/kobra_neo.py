"""Anycubic Kobra Neo Marlin printer extension."""

from __future__ import annotations

from ..marlin import (
    MarlinPrinter,
    list_serial_ports,
    resolve_printer_port,
)
from .base import PrinterProfile

PROFILE = PrinterProfile(
    id="kobra-neo",
    name="Anycubic Kobra Neo",
    description="Marlin printer with CH340 USB serial and microSD support",
    factory=MarlinPrinter,
    list_ports=list_serial_ports,
    resolve_port=resolve_printer_port,
    default_baud=115200,
    build_volume=(220, 220, 250),
    max_nozzle_temp=260,
    max_bed_temp=110,
    supports_sd=True,
    supports_usb_stream=True,
    parent_id="anycubic",
    hierarchy=("anycubic", "kobra", "kobra-neo"),
    connection_ids=("usb-serial",),
)
