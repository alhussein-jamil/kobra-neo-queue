"""Contracts for printer extensions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, TypedDict


class SerialPortInfo(TypedDict):
    device: str
    description: str
    hwid: str
    vid: int | None
    pid: int | None
    printer: bool


class PrinterSession(Protocol):
    port: str
    baud: int
    pipeline: bool

    def connect(self) -> None: ...

    def close(self) -> None: ...

    def detach(self) -> None: ...

    def send_command(
        self,
        cmd: str,
        max_resends: int = 5,
        *,
        on_temp: object = None,
        require_numbered: bool = False,
    ) -> list[str]: ...

    def get_temperatures(self) -> object: ...

    def get_firmware_info(self) -> list[str]: ...

    def emergency_stop(self) -> None: ...

    def safe_stop(self) -> None: ...


@dataclass(frozen=True)
class ExtensionProfile:
    id: str
    name: str
    description: str
    parent_id: str | None = field(default=None, kw_only=True)
    hierarchy: tuple[str, ...] = field(default=(), kw_only=True)

    def public_data(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "parent_id": self.parent_id,
            "hierarchy": list(self.hierarchy),
        }


@dataclass(frozen=True)
class PrinterProfile(ExtensionProfile):
    """Metadata and factories for one supported printer implementation."""

    factory: Callable[..., PrinterSession]
    list_ports: Callable[[], list[SerialPortInfo]]
    resolve_port: Callable[[str | None], str]
    default_baud: int = 115200
    build_volume: tuple[int, int, int] = (220, 220, 250)
    max_nozzle_temp: int = 260
    max_bed_temp: int = 110
    supports_sd: bool = True
    supports_usb_stream: bool = True
    connection_ids: tuple[str, ...] = ("usb-serial",)

    def public_data(self) -> dict[str, object]:
        data = super().public_data()
        data["default_baud"] = self.default_baud
        data["build_volume"] = list(self.build_volume)
        data["max_nozzle_temp"] = self.max_nozzle_temp
        data["max_bed_temp"] = self.max_bed_temp
        data["supports_sd"] = self.supports_sd
        data["supports_usb_stream"] = self.supports_usb_stream
        data["connection_ids"] = list(self.connection_ids)
        return data


class PrinterExtensionError(RuntimeError):
    """Raised for invalid printer extensions or printer selection errors."""
