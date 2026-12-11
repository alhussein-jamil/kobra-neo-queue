"""Contracts for printer connection transports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypedDict


class ConnectionPortInfo(TypedDict):
    device: str
    description: str
    hwid: str
    vid: int | None
    pid: int | None
    printer: bool


@dataclass(frozen=True)
class ConnectionProfile:
    """One connection transport and any address/port discovery it needs."""

    id: str
    name: str
    description: str
    factory: Callable[..., object]
    list_ports: Callable[[], list[ConnectionPortInfo]]
    resolve_address: Callable[[str | None], str]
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
