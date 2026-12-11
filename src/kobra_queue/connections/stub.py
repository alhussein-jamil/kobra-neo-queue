"""Placeholder connection extension."""

from __future__ import annotations

from ..marlin import MarlinError, MarlinPrinter
from .base import ConnectionPortInfo, ConnectionProfile


class StubConnectionPrinter(MarlinPrinter):
    def connect(self) -> None:
        raise MarlinError(
            "Stub connection transport is not implemented."
        )


def list_stub_ports() -> list[ConnectionPortInfo]:
    return []


def resolve_stub_address(preferred: str | None = None) -> str:
    return preferred or "stub"


PROFILE = ConnectionProfile(
    id="stub",
    name="Stub Connection",
    description="Placeholder connection transport; no hardware",
    factory=StubConnectionPrinter,
    list_ports=list_stub_ports,
    resolve_address=resolve_stub_address,
    parent_id="examples",
    hierarchy=("examples", "stub", "stub"),
)
