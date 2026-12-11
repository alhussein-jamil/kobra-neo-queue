"""Placeholder printer extension for future implementations."""

from __future__ import annotations

from ..marlin import MarlinError, MarlinPrinter
from .base import PrinterProfile, SerialPortInfo


class StubPrinter(MarlinPrinter):
    """No-op transport stub: clear error instead of pretending to connect."""

    def connect(self) -> None:
        raise MarlinError(
            "Stub printer transport is not implemented. Select a real printer extension."
        )


def list_stub_ports() -> list[SerialPortInfo]:
    return []


def resolve_stub_port(preferred: str | None = None) -> str:
    return preferred or "stub"


PROFILE = PrinterProfile(
    id="stub",
    name="Stub Printer",
    description="Placeholder printer extension; no hardware transport",
    factory=StubPrinter,
    list_ports=list_stub_ports,
    resolve_port=resolve_stub_port,
    default_baud=115200,
    build_volume=(220, 220, 250),
    max_nozzle_temp=260,
    max_bed_temp=110,
    supports_sd=False,
    supports_usb_stream=False,
    parent_id="examples",
    hierarchy=("examples", "stub", "stub"),
    connection_ids=("stub",),
)
