"""Marlin serial protocol client and CH340 COM port auto-detection."""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
import threading
from typing import Callable, Iterable, Optional

from .gcode import MotionState, command_word, strip_gcode_line, validate_command

import serial
import serial.tools.list_ports

logger = logging.getLogger(__name__)

CH340_VID = 0x1A86
CH340_PID = 0x7523

_TEMP_RE = re.compile(
    r"T(?:0)?:(?P<hotend>-?\d+(?:\.\d+)?)\s*/(?P<hotend_target>-?\d+(?:\.\d+)?)"
    r".*?B:(?P<bed>-?\d+(?:\.\d+)?)\s*/(?P<bed_target>-?\d+(?:\.\d+)?)"
)
_RESEND_RE = re.compile(r"^(?:Resend:|rs)\s*(\d+)", re.IGNORECASE)
_MESH_ROW_RE = re.compile(r"^\s*(\d+)\s+([+-]?\d+\.\d+(?:\s+[+-]?\d+\.\d+)+)\s*$")


def parse_bed_mesh(lines: list[str]) -> Optional[dict]:
    """Parse Marlin `M420 V` bilinear leveling grid output into a structured dict."""
    rows: dict[int, list[float]] = {}
    enabled: Optional[bool] = None
    for line in lines:
        low = line.lower()
        if "bed leveling on" in low:
            enabled = True
        elif "bed leveling off" in low:
            enabled = False
        m = _MESH_ROW_RE.match(line)
        if m:
            idx = int(m.group(1))
            vals = [round(float(v), 3) for v in m.group(2).split()]
            rows[idx] = vals
    if not rows:
        return None
    grid = [rows[k] for k in sorted(rows)]
    if len({len(row) for row in grid}) != 1:
        return None
    flat = [v for r in grid for v in r]
    mn, mx = min(flat), max(flat)
    return {
        "rows": len(grid),
        "cols": len(grid[0]) if grid else 0,
        "grid": grid,
        "min": round(mn, 3),
        "max": round(mx, 3),
        "range": round(mx - mn, 3),
        "enabled": enabled if enabled is not None else True,
    }


class MarlinError(RuntimeError):
    """Raised on fatal Marlin or serial communication errors."""


@dataclass(frozen=True)
class Temperatures:
    """Parsed hotend and heated bed temperatures in Celsius."""

    hotend: float
    hotend_target: float
    bed: float
    bed_target: float


def parse_temperatures(text: str) -> Optional[Temperatures]:
    """Extract hotend and bed temperatures from a Marlin M105 or auto-report line."""
    m = _TEMP_RE.search(text)
    if not m:
        return None
    return Temperatures(
        hotend=float(m.group("hotend")),
        hotend_target=float(m.group("hotend_target")),
        bed=float(m.group("bed")),
        bed_target=float(m.group("bed_target")),
    )


def find_ch340_port() -> str:
    """Auto-detect the CH340 USB-to-serial COM port on Windows."""
    ports = list(serial.tools.list_ports.comports())
    matches = [
        p
        for p in ports
        if (p.vid == CH340_VID and p.pid == CH340_PID)
        or "CH340" in (p.description or "").upper()
        or "CH340" in (p.hwid or "").upper()
    ]

    if len(matches) == 1:
        p = matches[0]
        logger.info("Detected CH340 printer on %s (%s)", p.device, p.description)
        return p.device

    if len(matches) > 1:
        names = ", ".join(f"{p.device} ({p.description})" for p in matches)
        raise MarlinError(
            f"Multiple CH340 devices found: {names}. Specify one with --port."
        )

    available = ", ".join(f"{p.device} ({p.description})" for p in ports) or "none"
    raise MarlinError(
        f"No CH340 serial device found (available ports: {available}). "
        "Check USB-C cable, printer power, and CH340 driver in Device Manager."
    )


def _marlin_checksum(payload: str) -> int:
    cs = 0
    for ch in payload.encode("ascii", errors="replace"):
        cs ^= ch
    return cs


_LONG_COMMANDS = {"G4", "G28", "G29", "M109", "M190", "M303", "M400", "M600"}


class MarlinPrinter:
    """Numbered Marlin session with optional bounded motion batches."""

    def __init__(
        self, port: str, baud: int = 115200, read_timeout: float = 0.2,
        ack_timeout: float = 60.0, long_ack_timeout: float = 600.0,
        *, pipeline: bool = False,
    ) -> None:
        self.port = port
        self.baud = baud
        self.read_timeout = read_timeout
        self.ack_timeout = ack_timeout
        self.long_ack_timeout = long_ack_timeout
        self._ser: Optional[serial.Serial] = None
        self._write_lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._stopped = threading.Event()
        self._usable = False
        self._line_no = 1
        self.pipeline = pipeline
        self._numbered_ack = False
        self._rx_buf = bytearray()
        self.on_temperature: Optional[Callable[[Temperatures], None]] = None
        self.before_command: Optional[Callable[[], None]] = None
        self.resend_count = 0
        self.in_flight_count = 0

    def connect(self) -> None:
        try:
            options = {"exclusive": True} if os.name == "posix" else {}
            self._ser = serial.Serial(
                port=self.port, baudrate=self.baud, timeout=self.read_timeout,
                write_timeout=1.0, **options,
            )
            if self._stopped.wait(2.5):
                raise InterruptedError("Printer stopped.")
            self._ser.reset_input_buffer()
            self._rx_buf.clear()
            self._line_no = 1
            self.resend_count = 0
            reset = "N0 M110 N0"
            self._write(f"{reset}*{_marlin_checksum(reset)}\n".encode("ascii"))
            lines, _ = self._response(self.ack_timeout)
            self._numbered_ack = any(re.match(r"ok\s+N0\b", line, re.IGNORECASE) for line in lines)
            self._usable = True
        except (OSError, MarlinError) as exc:
            self.close()
            if isinstance(exc, InterruptedError):
                raise
            raise MarlinError(f"Could not connect to {self.port}: {exc}") from exc
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self._write_lock:
            self._usable = False
            if self._ser is not None:
                self._ser.close()
                self._ser = None

    def __enter__(self) -> MarlinPrinter:
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _write(self, frame: bytes) -> None:
        with self._write_lock:
            if self._stopped.is_set():
                raise InterruptedError("Printer stopped.")
            if self._ser is None or self._ser.write(frame) != len(frame):
                raise MarlinError("Incomplete serial write.")

    def _response(
        self, timeout: float, number: Optional[int] = None,
        on_temp: Optional[Callable[[Temperatures], None]] = None,
        *, batch_end: int | None = None,
    ) -> tuple[list[str], int | None]:
        connection = self._ser
        if connection is None:
            raise MarlinError("Serial connection is closed.")
        deadline = time.monotonic() + timeout
        lines: list[str] = []
        error = ""
        resend = None
        while time.monotonic() < deadline:
            if self._stopped.is_set():
                raise InterruptedError("Printer stopped.")
            self._rx_buf.extend(connection.readline(4096))
            if len(self._rx_buf) > 4096:
                raise MarlinError("Oversized response from Marlin.")
            if not self._rx_buf.endswith(b"\n"):
                continue
            line = self._rx_buf.decode("utf-8", errors="replace").strip()
            self._rx_buf.clear()
            lower = line.lower()
            if lower == "start" and number is not None:
                raise MarlinError("Marlin restarted during the serial session.")
            request = _RESEND_RE.match(line)
            if request:
                requested = int(request[1])
                if number is None or not number <= requested <= (batch_end or number):
                    raise MarlinError(f"Unexpected Marlin response: {line}")
                # Marlin sends an unnumbered acknowledgement after its resend request.
                resend = requested
                continue
            if lower.startswith("error:"):
                error = line
                if "halt" in lower or "kill()" in lower:
                    raise MarlinError(error)
            if lower.startswith("echo:unknown command"):
                error = line
            if lower.startswith("echo:busy:"):
                continue
            # M105 callers already publish the temperature from their own acknowledged reply.
            listener = on_temp or (self.on_temperature if not lower.startswith("ok") else None)
            if listener and (temperatures := parse_temperatures(line)):
                listener(temperatures)
            if line and len(lines) < 1024:
                lines.append(line)
            if lower == "ok" or lower.startswith("ok "):
                acknowledged = re.match(r"ok\s+N(\d+)", line, re.IGNORECASE)
                if resend is not None:
                    if acknowledged:
                        raise MarlinError(f"Expected an unnumbered resend acknowledgment: {line}")
                    return [], resend
                if batch_end is not None and not acknowledged:
                    raise MarlinError(f"Expected a numbered acknowledgment: {line}")
                if acknowledged and number is not None and int(acknowledged[1]) != number:
                    raise MarlinError(f"Unexpected acknowledgment: {line}")
                if error:
                    raise MarlinCommandError(error)
                return lines, None
        raise MarlinError(f"Timed out after {timeout:g}s waiting for Marlin 'ok'.")

    def send_command(
        self, cmd: str, max_resends: int = 5,
        *, on_temp: Optional[Callable[[Temperatures], None]] = None, require_numbered: bool = False,
    ) -> list[str]:
        clean = strip_gcode_line(cmd)
        if not clean:
            return []
        word = validate_command(clean)
        with self._command_lock:
            if self.before_command:
                self.before_command()
            if self._stopped.is_set():
                raise InterruptedError("Printer stopped.")
            if not self._usable:
                raise MarlinError("Serial session needs reconnecting.")
            frame = self._frame(self._line_no, clean)
            timeout = self.long_ack_timeout if word in _LONG_COMMANDS else self.ack_timeout
            self.in_flight_count = 1
            try:
                for _ in range(max_resends + 1):
                    self._write(frame)
                    lines, resend = self._response(
                        timeout, self._line_no, on_temp,
                        batch_end=self._line_no if require_numbered else None,
                    )
                    if resend is None:
                        self._line_no += 1
                        return lines
                    self.resend_count += 1
                raise MarlinError(f"Exceeded resend limit at line {self._line_no}.")
            except MarlinCommandError:
                self._line_no += 1
                raise
            except InterruptedError:
                self._usable = False
                raise
            except (OSError, MarlinError) as exc:
                self._usable = False
                raise MarlinError(str(exc)) from exc
            finally:
                self.in_flight_count = 0

    @staticmethod
    def _frame(number: int, command: str) -> bytes:
        payload = f"N{number} {command}"
        return f"{payload}*{_marlin_checksum(payload)}\n".encode("ascii")

    def _motion_batch(self, commands, on_temp, acknowledged) -> None:
        with self._command_lock:
            if not self._usable or self._stopped.is_set():
                raise MarlinError("Serial session needs reconnecting.")
            start = self._line_no
            end = start + len(commands) - 1
            self.in_flight_count = len(commands)
            try:
                self._write(b"".join(self._frame(start + index, cmd) for index, (_, cmd) in enumerate(commands)))
                resend_from = None
                while self._line_no <= end and self._line_no != resend_from:
                    _, resend = self._response(
                        self.ack_timeout, self._line_no, on_temp, batch_end=end,
                    )
                    if resend is not None:
                        if resend_from is not None:
                            raise MarlinError("Multiple resend requests while draining a motion batch.")
                        resend_from = resend
                        self.resend_count += 1
                        continue
                    acknowledged(*commands[self._line_no - start])
                    self._line_no += 1
                    self.in_flight_count -= 1
            except (OSError, MarlinError):
                self._usable = False
                raise
            finally:
                self.in_flight_count = 0

        if resend_from is not None:
            # Marlin discarded frames beginning with the requested line.
            # Replay those frames one at a time after draining accepted predecessors.
            self._numbered_ack = False
            for index, command in commands[resend_from - start:]:
                self.send_command(command, on_temp=on_temp, require_numbered=True)
                acknowledged(index, command)

    def stream_commands(
        self, commands: Iterable[str], on_sent: Optional[Callable[[int], None]] = None,
        on_temp: Optional[Callable[[Temperatures], None]] = None,
        on_pos: Optional[Callable[[float, float, float], None]] = None,
        *, before_send: Optional[Callable[[], None]] = None,
    ) -> None:
        motion = MotionState()

        def acknowledged(index: int, command: str) -> None:
            if command and on_pos and motion.apply(command):
                on_pos(motion.x, motion.y, motion.z)
            if on_sent:
                on_sent(index)

        pending = iter(enumerate(commands, 1))
        item = next(pending, None)
        while item is not None:
            if before_send:
                before_send()
            index, command = item
            item = next(pending, None)
            if command and self.pipeline and self._numbered_ack and command_word(command) in {"G0", "G1"}:
                batch = [(index, command)]
                length = len(self._frame(self._line_no, command))
                while len(batch) < 6 and item is not None:
                    _, candidate = item
                    size = len(candidate) + len(str(self._line_no + len(batch))) + 7
                    if command_word(candidate) not in {"G0", "G1"} or length + size > 96:
                        break
                    batch.append(item)
                    length += size
                    item = next(pending, None)
                if len(batch) > 1:
                    for _, batched in batch:
                        validate_command(batched)
                    self._motion_batch(batch, on_temp, acknowledged)
                    continue
            if command:
                self.send_command(command, on_temp=on_temp)
            acknowledged(index, command)


    def get_firmware_info(self) -> list[str]:
        return self.send_command("M115")

    def get_temperatures(self) -> Temperatures:
        lines = self.send_command("M105")
        for line in reversed(lines):
            if temperatures := parse_temperatures(line):
                return temperatures
        raise MarlinError("Could not parse M105 temperature response.")

    def emergency_stop(self) -> None:
        """Invalidate the session before sending the firmware emergency command."""
        self._stopped.set()
        with self._write_lock:
            self._usable = False
            if self._ser is not None and self._ser.write(b"\nM112\n") != 6:
                raise MarlinError("Incomplete emergency stop write.")


class MarlinCommandError(MarlinError):
    """Marlin acknowledged a rejected command without losing serial framing."""
