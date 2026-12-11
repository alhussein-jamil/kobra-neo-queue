"""Explicit hardware-free printer for exercising the complete web workflow."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from .gcode import MotionState, command_word, validate_command
from .marlin import MarlinPrinter, Temperatures


class SimulatedPrinter(MarlinPrinter):
    def __init__(self, port: str, baud: int = 115200) -> None:
        super().__init__(port, baud)
        self.hotend = self.bed = 23.0
        self.hotend_target = self.bed_target = 0.0
        self.offset = -2.0
        self.motion = MotionState()
        self.updated = time.monotonic()

    def connect(self) -> None:
        self._usable = True

    def get_temperatures(self) -> Temperatures:
        now = time.monotonic()
        change = (now - self.updated) * 25
        self.updated = now
        for sensor in ("hotend", "bed"):
            current = getattr(self, sensor)
            target = max(23, getattr(self, f"{sensor}_target"))
            setattr(
                self,
                sensor,
                round(current + min(change, max(-change, target - current)), 2),
            )
        return Temperatures(self.hotend, self.hotend_target, self.bed, self.bed_target)

    def send_command(
        self,
        cmd: str,
        max_resends: int = 5,
        *,
        on_temp: Callable[[Temperatures], None] | None = None,
        require_numbered: bool = False,
    ) -> list[str]:
        if self.before_command:
            self.before_command()
        validate_command(cmd)
        if self._stopped.wait(0.06):
            raise InterruptedError("Simulated printer stopped.")
        word = command_word(cmd)
        lines = []
        self.motion.apply(cmd)
        if word == "G28":
            self.motion.x = self.motion.y = self.motion.z = 0.0
        if word == "M114":
            lines.append(
                f"X:{self.motion.x:.2f} Y:{self.motion.y:.2f} Z:{self.motion.z:.2f}"
            )
        if word == "M115":
            lines.append("FIRMWARE_NAME:Marlin simulation")
        elif word in {"M104", "M109", "M140", "M190"}:
            match = re.search(r"S\s*(\d+(?:\.\d+)?)", cmd)
            if match:
                sensor = "hotend" if word in {"M104", "M109"} else "bed"
                setattr(self, f"{sensor}_target", float(match[1]))
                if word in {"M109", "M190"}:
                    setattr(self, sensor, float(match[1]))
        elif word == "M105":
            t = self.get_temperatures()
            lines.append(
                f"T:{t.hotend:.2f} /{t.hotend_target:.2f} B:{t.bed:.2f} /{t.bed_target:.2f}"
            )
        elif word == "M420":
            lines.extend(
                [
                    "Bilinear Leveling Grid:",
                    "0 -0.020 0.000 0.010",
                    "1 0.000 0.010 0.030",
                    "2 -0.010 0.000 0.040",
                    "echo:Bed Leveling ON",
                ]
            )
        elif word == "M851":
            if match := re.search(r"Z\s*([+-]?\d+(?:\.\d+)?)", cmd):
                self.offset = float(match[1])
            lines.append(f"M851 Z{self.offset:.3f}")
        elif word == "M303":
            lines.append("Simulated PID autotune finished.")
        if on_temp:
            on_temp(self.get_temperatures())
        return [*lines, "ok"]
