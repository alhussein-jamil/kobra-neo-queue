"""Marlin serial protocol client and CH340 COM port auto-detection."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from types import TracebackType
from typing import TypedDict

import serial
import serial.tools.list_ports

from .gcode import MotionState, command_word, strip_gcode_line, validate_command

logger = logging.getLogger(__name__)

CH340_VID = 0x1A86
CH340_PID = 0x7523

_TEMP_RE = re.compile(
    r"T(?:0)?:(?P<hotend>-?\d+(?:\.\d+)?)\s*/(?P<hotend_target>-?\d+(?:\.\d+)?)"
    r".*?B:(?P<bed>-?\d+(?:\.\d+)?)\s*/(?P<bed_target>-?\d+(?:\.\d+)?)"
)
_RESEND_RE = re.compile(r"^(?:Resend:|rs)\s*(\d+)", re.IGNORECASE)
_MESH_ROW_RE = re.compile(r"^\s*(\d+)\s+([+-]?\d+\.\d+(?:\s+[+-]?\d+\.\d+)+)\s*$")


class BedMesh(TypedDict):
    rows: int
    cols: int
    grid: list[list[float]]
    min: float
    max: float
    range: float
    enabled: bool


class SerialPortInfo(TypedDict):
    device: str
    description: str
    hwid: str
    vid: int | None
    pid: int | None
    printer: bool


def parse_bed_mesh(lines: list[str]) -> BedMesh | None:
    """Parse Marlin `M420 V` bilinear leveling grid output into a structured dict."""
    rows: dict[int, list[float]] = {}
    enabled: bool | None = None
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


def parse_temperatures(text: str) -> Temperatures | None:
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


def is_ch340_port(port: object) -> bool:
    vid = getattr(port, "vid", None)
    pid = getattr(port, "pid", None)
    description = getattr(port, "description", "") or ""
    hwid = getattr(port, "hwid", "") or ""
    return (
        (vid == CH340_VID and pid == CH340_PID)
        or "CH340" in description.upper()
        or "CH340" in hwid.upper()
    )


def list_serial_ports() -> list[SerialPortInfo]:
    """List every system serial port with CH340 printer detection."""
    ports: list[SerialPortInfo] = []
    for port in serial.tools.list_ports.comports():
        device = str(port.device)
        description = str(getattr(port, "description", "") or "")
        hwid = str(getattr(port, "hwid", "") or "")
        if (
            device.startswith("/dev/ttyS")
            and description.lower() in {"", "n/a"}
            and hwid.lower() in {"", "n/a"}
        ):
            continue
        printer = is_ch340_port(port)
        ports.append(
            {
                "device": device,
                "description": description,
                "hwid": hwid,
                "vid": getattr(port, "vid", None),
                "pid": getattr(port, "pid", None),
                "printer": printer,
            }
        )
    ports.sort(key=lambda item: (not item["printer"], item["device"].casefold()))
    return ports


def find_ch340_ports() -> list[SerialPortInfo]:
    """Return serial ports identified as CH340 printer adapters."""
    return [port for port in list_serial_ports() if port["printer"]]


def find_ch340_port() -> str:
    """Auto-detect a single CH340 printer port."""
    ports = list_serial_ports()
    matches = [port for port in ports if port["printer"]]

    if len(matches) == 1:
        port = matches[0]
        logger.info(
            "Detected CH340 printer on %s (%s)",
            port["device"],
            port["description"],
        )
        return port["device"]

    if len(matches) > 1:
        names = ", ".join(
            f"{port['device']} ({port['description']})" for port in matches
        )
        raise MarlinError(
            f"Multiple CH340 devices found: {names}. Choose one in the studio."
        )

    available = ", ".join(
        f"{port['device']} ({port['description']})" for port in ports
    ) or "none"
    raise MarlinError(
        f"No CH340 serial device found (available ports: {available}). "
        "Check USB-C cable, printer power, and CH340 driver."
    )


def resolve_printer_port(preferred: str | None = None) -> str:
    """Resolve a previous choice or smartly switch to the only printer port."""
    ports = list_serial_ports()
    devices = {port["device"] for port in ports}
    matches = [port for port in ports if port["printer"]]

    if preferred and preferred in devices:
        return preferred
    system_port = bool(
        preferred
        and (
            preferred.startswith("/dev/")
            or re.fullmatch(r"(?i)com\d+", preferred)
        )
    )
    if len(matches) == 1 and (preferred is None or system_port):
        port = matches[0]["device"]
        logger.info("Using detected CH340 printer on %s", port)
        return port
    if len(matches) > 1 and (preferred is None or system_port):
        names = ", ".join(
            f"{port['device']} ({port['description']})" for port in matches
        )
        raise MarlinError(
            f"Multiple CH340 devices found: {names}. Choose one in the studio."
        )
    if preferred:
        return preferred
    return find_ch340_port()


def _marlin_checksum(payload: str) -> int:
    cs = 0
    for ch in payload.encode("ascii", errors="replace"):
        cs ^= ch
    return cs


_LONG_COMMANDS = {"G4", "G28", "G29", "M109", "M190", "M303", "M400", "M600"}


class MarlinPrinter:
    """Numbered Marlin session with optional bounded motion batches."""

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        read_timeout: float = 0.2,
        ack_timeout: float = 60.0,
        long_ack_timeout: float = 600.0,
        *,
        pipeline: bool = False,
    ) -> None:
        self.port = port
        self.baud = baud
        self.read_timeout = read_timeout
        self.ack_timeout = ack_timeout
        self.long_ack_timeout = long_ack_timeout
        self._ser: serial.Serial | None = None
        self._write_lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._stopped = threading.Event()
        self._usable = False
        self._line_no = 1
        self.pipeline = pipeline
        self._numbered_ack = False
        self._rx_buf = bytearray()
        self.sd_completion_message = ""
        self.sd_completed = False
        self.sd_print_active = False
        self._sd_saving = False
        self.on_temperature: Callable[[Temperatures], None] | None = None
        self.before_command: Callable[[], None] | None = None
        self.resend_count = 0
        self.in_flight_count = 0

    def connect(self) -> None:
        try:
            options = {"exclusive": True} if os.name == "posix" else {}
            self._ser = serial.Serial(
                port=None,
                baudrate=self.baud,
                timeout=self.read_timeout,
                write_timeout=1.0,
                **options,
            )
            # Opening the monitor connection should not pulse a printer reset.
            self._ser.dtr = self._ser.rts = False
            self._ser.port = self.port
            self._ser.open()
            if self._stopped.wait(2.5):
                raise InterruptedError("Printer stopped.")
            self._ser.reset_input_buffer()
            self._rx_buf.clear()
            self._line_no = 1
            self.resend_count = 0
            reset = "N0 M110 N0"
            self._write(f"\n{reset}*{_marlin_checksum(reset)}\n".encode("ascii"))
            lines, _ = self._response(self.ack_timeout)
            self._numbered_ack = any(
                re.match(r"ok\s+N0\b", line, re.IGNORECASE) for line in lines
            )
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

    def detach(self) -> None:
        """Stop waiting for serial replies and release USB without sending G-code."""
        self._stopped.set()

    def __enter__(self) -> MarlinPrinter:  # noqa: PYI034
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _write(self, frame: bytes) -> None:
        with self._write_lock:
            if self._stopped.is_set():
                raise InterruptedError("Printer stopped.")
            if self._ser is None or self._ser.write(frame) != len(frame):
                raise MarlinError("Incomplete serial write.")

    def _response(
        self,
        timeout: float,
        number: int | None = None,
        on_temp: Callable[[Temperatures], None] | None = None,
        *,
        batch_end: int | None = None,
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
            if (
                self.sd_completion_message
                and line.removeprefix("echo:").strip() == self.sd_completion_message
            ):
                self.sd_completed = True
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
            listener = on_temp or (
                self.on_temperature if not lower.startswith("ok") else None
            )
            if listener and (temperatures := parse_temperatures(line)):
                listener(temperatures)
            if line and len(lines) < 1024:
                lines.append(line)
            if lower == "ok" or lower.startswith("ok "):
                acknowledged = re.match(r"ok\s+N(\d+)", line, re.IGNORECASE)
                if resend is not None:
                    if acknowledged:
                        raise MarlinError(
                            f"Expected an unnumbered resend acknowledgment: {line}"
                        )
                    return [], resend
                if batch_end is not None and not acknowledged:
                    raise MarlinError(f"Expected a numbered acknowledgment: {line}")
                if (
                    acknowledged
                    and number is not None
                    and int(acknowledged[1]) != number
                ):
                    raise MarlinError(f"Unexpected acknowledgment: {line}")
                if error:
                    raise MarlinCommandError(error)
                return lines, None
        raise MarlinError(f"Timed out after {timeout:g}s waiting for Marlin 'ok'.")

    def send_command(
        self,
        cmd: str,
        max_resends: int = 5,
        *,
        on_temp: Callable[[Temperatures], None] | None = None,
        require_numbered: bool = False,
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
            timeout = (
                self.long_ack_timeout
                if self.sd_print_active or word in _LONG_COMMANDS
                else self.ack_timeout
            )
            self.in_flight_count = 1
            try:
                if word == "M28":
                    self._sd_saving = True
                for _ in range(max_resends + 1):
                    self._write(frame)
                    lines, resend = self._response(
                        timeout,
                        self._line_no,
                        on_temp,
                        batch_end=self._line_no if require_numbered else None,
                    )
                    if resend is None:
                        self._line_no += 1
                        if word == "M29":
                            self._sd_saving = False
                        return lines
                    self.resend_count += 1
                raise MarlinError(f"Exceeded resend limit at line {self._line_no}.")
            except MarlinCommandError:
                self._line_no += 1
                if word == "M29":
                    self._sd_saving = False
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

    def write_sd_commands(
        self, commands: Iterable[str], *, batch: bool
    ) -> Iterable[str]:
        pending = iter(commands)
        command = next(pending, None)
        while command is not None:
            if not batch or not command:
                if command:
                    self.send_command(command)
                yield command
                command = next(pending, None)
                continue

            group = [command]
            frames = self._frame(self._line_no, command)
            command = next(pending, None)
            # The stock Kobra Neo has a four-command queue and 128-byte USB RX buffer.
            while command and len(group) < 4:
                frame = self._frame(self._line_no + len(group), command)
                if len(frames) + len(frame) > 96:
                    break
                frames += frame
                group.append(command)
                command = next(pending, None)
            if len(group) == 1:
                self.send_command(group[0])
            else:
                self._write_sd_batch(frames, len(group))
            yield from group

    def _write_sd_batch(self, frames: bytes, count: int) -> None:
        with self._command_lock:
            if not self._usable or not self._sd_saving:
                raise MarlinError("No writable SD transfer is open.")
            self.in_flight_count = count
            try:
                self._write(frames)
                for _ in range(count):
                    _, resend = self._response(min(self.ack_timeout, 5), self._line_no)
                    if resend is not None:
                        self.resend_count += 1
                        raise MarlinError(
                            f"Marlin requested SD upload line {resend} again."
                        )
                    self._line_no += 1
                    self.in_flight_count -= 1
            except OSError:
                self._usable = False
                raise
            except MarlinError as exc:
                self._usable = False
                raise SDBatchError(str(exc)) from exc
            finally:
                self.in_flight_count = 0

    def _motion_batch(
        self,
        commands: list[tuple[int, str]],
        on_temp: Callable[[Temperatures], None] | None,
        acknowledged: Callable[[int, str], None],
    ) -> None:
        with self._command_lock:
            if not self._usable or self._stopped.is_set():
                raise MarlinError("Serial session needs reconnecting.")
            start = self._line_no
            end = start + len(commands) - 1
            self.in_flight_count = len(commands)
            try:
                self._write(
                    b"".join(
                        self._frame(start + index, cmd)
                        for index, (_, cmd) in enumerate(commands)
                    )
                )
                resend_from = None
                while self._line_no <= end and self._line_no != resend_from:
                    _, resend = self._response(
                        self.ack_timeout,
                        self._line_no,
                        on_temp,
                        batch_end=end,
                    )
                    if resend is not None:
                        if resend_from is not None:
                            raise MarlinError(
                                "Multiple resend requests while draining a motion batch."
                            )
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
            for index, command in commands[resend_from - start :]:
                self.send_command(command, on_temp=on_temp, require_numbered=True)
                acknowledged(index, command)

    def stream_commands(
        self,
        commands: Iterable[str],
        on_sent: Callable[[int], None] | None = None,
        on_temp: Callable[[Temperatures], None] | None = None,
        on_pos: Callable[[float, float, float], None] | None = None,
        *,
        before_send: Callable[[], None] | None = None,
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
            if (
                command
                and self.pipeline
                and self._numbered_ack
                and command_word(command) in {"G0", "G1"}
            ):
                batch = [(index, command)]
                length = len(self._frame(self._line_no, command))
                while len(batch) < 6 and item is not None:
                    _, candidate = item
                    size = len(candidate) + len(str(self._line_no + len(batch))) + 7
                    if (
                        command_word(candidate) not in {"G0", "G1"}
                        or length + size > 96
                    ):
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
        lines = self.send_command("M115")
        if not any("FIRMWARE_NAME:" in line for line in lines):
            # After an interrupted upload, Marlin may still be writing commands to the file.
            try:
                self.send_command("M29")
            except MarlinCommandError:
                pass
            lines = self.send_command("M115")
        return lines

    def get_temperatures(self) -> Temperatures:
        lines = self.send_command("M105")
        for line in reversed(lines):
            if temperatures := parse_temperatures(line):
                return temperatures
        raise MarlinError("Could not parse M105 temperature response.")

    def emergency_stop(self) -> None:
        """Invalidate the session before sending the firmware emergency command."""
        self._stopped.set()
        if self._sd_saving:
            # Marlin captures commands and disables its emergency parser while saving.
            with self._command_lock, self._write_lock:
                if self._ser is not None and self._sd_saving:
                    self._ser.write(b"\nM29\n")
                    deadline = time.monotonic() + 1
                    while time.monotonic() < deadline:
                        if b"saving file" in self._ser.readline(4096).lower():
                            break
                    self._sd_saving = False
        with self._write_lock:
            self._usable = False
            if self._ser is not None and self._ser.write(b"\nM112\n") != 6:
                raise MarlinError("Incomplete emergency stop write.")

    def safe_stop(self) -> None:
        """Stop motion, shut down heaters/fan, home axes, and park safely."""
        self.send_command("M400")
        self.send_command("M104 S0")
        self.send_command("M140 S0")
        self.send_command("M107")
        try:
            temperature = self.get_temperatures()
        except MarlinError:
            temperature = None
        if temperature is not None and temperature.hotend >= 170:
            self.send_command("M83")
            self.send_command("G1 E-2 F1800")
        self.send_command("G91")
        self.send_command("G1 Z15 F600")
        self.send_command("G90")
        self.send_command("G28 X Y Z")
        self.send_command("G1 Z30 F600")
        self.send_command("G1 X0 Y0 F3000")
        self.send_command("M84")


class MarlinCommandError(MarlinError):
    """Marlin acknowledged a rejected command without losing serial framing."""


class SDBatchError(MarlinError):
    """A batch reply was ambiguous and the partial SD transfer must be abandoned."""
