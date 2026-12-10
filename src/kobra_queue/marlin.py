"""Marlin serial protocol client and CH340 COM port auto-detection."""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass
import threading
from typing import Callable, Iterable, Optional

import serial
import serial.tools.list_ports

logger = logging.getLogger(__name__)

CH340_VID = 0x1A86
CH340_PID = 0x7523

_TEMP_RE = re.compile(
    r"T:(?P<hotend>-?\d+(?:\.\d+)?)\s*/(?P<hotend_target>-?\d+(?:\.\d+)?)"
    r".*?B:(?P<bed>-?\d+(?:\.\d+)?)\s*/(?P<bed_target>-?\d+(?:\.\d+)?)"
)
_RESEND_RE = re.compile(r"^(?:Resend:|rs)\s*(\d+)", re.IGNORECASE)
_XYZ_RE = re.compile(r"([XYZ])(-?(?:\d+\.?\d*|\.\d+))", re.IGNORECASE)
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


_LONG_COMMANDS = ("G28", "G29", "M109", "M190", "M400")


class MarlinPrinter:
    """Thread-safe-ish single-session Marlin serial client with checksums and resend."""

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        read_timeout: float = 2.0,
        ack_timeout: float = 60.0,
        long_ack_timeout: float = 600.0,
    ) -> None:
        self.port = port
        self.baud = baud
        self.read_timeout = read_timeout
        self.ack_timeout = ack_timeout
        self.long_ack_timeout = long_ack_timeout
        self._ser: Optional[serial.Serial] = None
        self._line_no = 1
        self._history: dict[int, str] = {}
        self._last_busy_log = 0.0
        self._rx_buf = bytearray()
        self._priority_lock = threading.Lock()
        self._priority_cmds: deque[str] = deque()
        self.resend_count: int = 0
        self.in_flight_count: int = 0

    def inject_command(self, cmd: str) -> None:
        """Queue a priority command (e.g. M220/M221/M106/M290/M104) to send mid-print."""
        clean = cmd.strip()
        if clean:
            with self._priority_lock:
                self._priority_cmds.append(clean)

    def connect(self) -> None:
        """Open serial port, wait for Marlin boot, and sync line numbers."""
        logger.info("Connecting to %s at %d baud...", self.port, self.baud)
        self._ser = serial.Serial(
            port=self.port,
            baudrate=self.baud,
            timeout=self.read_timeout,
            write_timeout=5.0,
        )
        # Opening the port toggles DTR on CH340 and resets Marlin; wait for boot.
        time.sleep(2.5)
        self._rx_buf.clear()
        self._ser.reset_input_buffer()
        self._reset_line_numbers()

    def close(self) -> None:
        """Close the serial port if open."""
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self) -> "MarlinPrinter":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ensure_open(self) -> serial.Serial:
        if self._ser is None or not self._ser.is_open:
            raise MarlinError("Serial connection is not open.")
        return self._ser

    def _reset_line_numbers(self) -> None:
        ser = self._ensure_open()
        ser.write(b"M110 N0\n")
        ser.flush()
        self._wait_for_ok(allow_resend=False)
        self._line_no = 1
        self._history.clear()

    def send_command(self, cmd: str, max_resends: int = 5) -> list[str]:
        """Send a single G-code command with line number + checksum and wait for ok."""
        clean = cmd.strip()
        if not clean:
            return []

        line_no = self._line_no
        self._line_no += 1
        self._history[line_no] = clean
        if len(self._history) > 250:
            oldest = min(self._history)
            del self._history[oldest]

        return self._send_numbered(line_no, clean, max_resends=max_resends)

    def _send_numbered(
        self, line_no: int, cmd: str, max_resends: int
    ) -> list[str]:
        ser = self._ensure_open()
        payload = f"N{line_no} {cmd}"
        frame = f"{payload}*{_marlin_checksum(payload)}\n"
        word = cmd.upper().split(None, 1)[0]
        timeout = self.long_ack_timeout if word in _LONG_COMMANDS else self.ack_timeout

        attempts = 0
        while True:
            ser.write(frame.encode("ascii", errors="replace"))
            ser.flush()
            lines, resend_from = self._wait_for_ok(allow_resend=True, timeout=timeout)
            if resend_from is None:
                return lines

            attempts += 1
            if attempts > max_resends:
                raise MarlinError(
                    f"Exceeded {max_resends} resend attempts at line {line_no} ({cmd})."
                )
            logger.warning(
                "Marlin requested Resend from line %d (attempt %d/%d)",
                resend_from,
                attempts,
                max_resends,
            )
            if resend_from == line_no:
                continue
            if resend_from in self._history:
                # Replay missed lines up to line_no - 1, then retry current line.
                for replay_no in range(resend_from, line_no):
                    replay_cmd = self._history.get(replay_no)
                    if replay_cmd is not None:
                        self._send_numbered(replay_no, replay_cmd, max_resends=max_resends)
                continue
            # If requested line is no longer in history, resync with M110.
            logger.warning("Line %d not in history; resyncing with M110 N0.", resend_from)
            self._reset_line_numbers()
            line_no = self._line_no
            self._line_no += 1
            self._history[line_no] = cmd
            payload = f"N{line_no} {cmd}"
            frame = f"{payload}*{_marlin_checksum(payload)}\n"

    def _read_complete_line(self, ser: serial.Serial) -> Optional[str]:
        chunk = ser.readline()
        if not chunk:
            return None
        self._rx_buf.extend(chunk)
        if not self._rx_buf.endswith(b"\n"):
            return None
        line = self._rx_buf.decode("utf-8", errors="replace").strip()
        self._rx_buf.clear()
        return line

    def _wait_for_ok(
        self, allow_resend: bool, timeout: Optional[float] = None
    ) -> tuple[list[str], Optional[int]]:
        ser = self._ensure_open()
        wait_s = self.ack_timeout if timeout is None else timeout
        collected: list[str] = []
        deadline = time.monotonic() + wait_s

        while True:
            line = self._read_complete_line(ser)
            if line is None:
                if time.monotonic() >= deadline:
                    raise MarlinError(
                        f"Timed out after {wait_s:.0f}s waiting for Marlin 'ok'."
                    )
                continue

            if not line:
                continue

            lower = line.lower()

            if lower.startswith("echo:busy:"):
                deadline = time.monotonic() + wait_s
                now = time.monotonic()
                if now - self._last_busy_log >= 10.0:
                    logger.info("Printer busy: %s", line)
                    self._last_busy_log = now
                continue

            if "resend:" in lower or lower.startswith("rs "):
                m = _RESEND_RE.search(line)
                if allow_resend and m:
                    resend_no = int(m.group(1))
                    # Marlin typically follows Resend with an 'ok'; drain briefly.
                    drain_end = time.monotonic() + 0.25
                    while time.monotonic() < drain_end:
                        extra = ser.readline().decode("utf-8", errors="replace").strip()
                        if not extra or extra.lower().startswith("ok"):
                            break
                    return collected, resend_no

            if lower.startswith("error:"):
                logger.error("Marlin %s", line)
                if "kill()" in lower or "printer halted" in lower:
                    raise MarlinError(f"Printer halted: {line}")
                collected.append(line)
                continue

            # Unsolicited temperature updates during M109/M190 heating
            if (line.startswith("T:") or " T:" in line) and not lower.startswith("ok"):
                deadline = time.monotonic() + wait_s
                now = time.monotonic()
                if now - self._last_busy_log >= 5.0:
                    logger.info("Heating: %s", line)
                    self._last_busy_log = now
                collected.append(line)
                continue

            collected.append(line)

            if lower == "ok" or lower.startswith("ok "):
                return collected, None

    def stream_commands(
        self,
        commands: Iterable[str],
        on_sent: Optional[Callable[[int], None]] = None,
        on_temp: Optional[Callable[[Temperatures], None]] = None,
        on_pos: Optional[Callable[[float, float, float], None]] = None,
        pause_event: Optional[threading.Event] = None,
        stop_event: Optional[threading.Event] = None,
        max_in_flight_bytes: int = 96,
        max_in_flight_cmds: int = 6,
        max_resends: int = 5,
    ) -> int:
        """Stream G-code commands with RX-buffer pipelining to avoid planner starvation."""
        ser = self._ensure_open()
        in_flight: deque[tuple[int, str, int]] = deque()
        in_flight_bytes = 0
        sent_count = 0
        resend_attempts = 0
        last_poll_temp = time.monotonic()
        abs_xyz = True
        pos_x = pos_y = pos_z = 0.0

        def _update_pos(cmd_str: str) -> None:
            nonlocal abs_xyz, pos_x, pos_y, pos_z
            parts = cmd_str.split(None, 1)
            w = parts[0].upper()
            if w == "G90":
                abs_xyz = True
                return
            if w == "G91":
                abs_xyz = False
                return
            if w == "G28":
                pos_x = pos_y = pos_z = 0.0
                if on_pos:
                    on_pos(pos_x, pos_y, pos_z)
                return
            if w in ("G0", "G1", "G92") and len(parts) > 1:
                changed = False
                for ax, val_s in _XYZ_RE.findall(parts[1]):
                    v = float(val_s)
                    a = ax.upper()
                    if a == "X":
                        pos_x = v if (abs_xyz or w == "G92") else pos_x + v
                        changed = True
                    elif a == "Y":
                        pos_y = v if (abs_xyz or w == "G92") else pos_y + v
                        changed = True
                    elif a == "Z":
                        pos_z = v if (abs_xyz or w == "G92") else pos_z + v
                        changed = True
                if changed and on_pos:
                    on_pos(pos_x, pos_y, pos_z)

        def _pop_priority() -> Optional[str]:
            with self._priority_lock:
                if self._priority_cmds:
                    return self._priority_cmds.popleft()
            return None

        def _consume_one_response(timeout_s: float) -> None:
            nonlocal in_flight_bytes, resend_attempts
            deadline = time.monotonic() + timeout_s
            while True:
                if stop_event and stop_event.is_set():
                    raise InterruptedError("Print stopped by user.")
                line = self._read_complete_line(ser)
                if line is None:
                    if time.monotonic() >= deadline:
                        raise MarlinError(
                            f"Timed out after {timeout_s:.0f}s waiting for Marlin 'ok'."
                        )
                    continue
                if not line:
                    continue
                lower = line.lower()
                if lower.startswith("echo:busy:"):
                    deadline = time.monotonic() + timeout_s
                    continue
                if "resend:" in lower or lower.startswith("rs "):
                    m = _RESEND_RE.search(line)
                    if m:
                        resend_no = int(m.group(1))
                        resend_attempts += 1
                        self.resend_count += 1
                        if resend_attempts > max_resends:
                            raise MarlinError(
                                f"Exceeded {max_resends} resend attempts at line {resend_no}."
                            )
                        logger.warning("Pipelined Resend requested from line %d", resend_no)
                        drain_end = time.monotonic() + 0.2
                        while time.monotonic() < drain_end:
                            extra = self._read_complete_line(ser)
                            if extra and extra.lower().startswith("ok"):
                                break
                        replay = [
                            (ln, c, bl) for (ln, c, bl) in in_flight if ln >= resend_no
                        ]
                        in_flight.clear()
                        in_flight_bytes = 0
                        self.in_flight_count = 0
                        for ln, c, _ in replay:
                            self._send_numbered(ln, c, max_resends=max_resends)
                        return
                if lower.startswith("error:"):
                    logger.error("Marlin %s", line)
                    if "kill()" in lower or "printer halted" in lower:
                        raise MarlinError(f"Printer halted: {line}")
                    continue
                if (line.startswith("T:") or " T:" in line) and not lower.startswith("ok"):
                    deadline = time.monotonic() + timeout_s
                    if on_temp:
                        parsed_t = parse_temperatures(line)
                        if parsed_t:
                            on_temp(parsed_t)
                    continue
                if lower == "ok" or lower.startswith("ok "):
                    if in_flight:
                        _, _, bl = in_flight.popleft()
                        in_flight_bytes -= bl
                        self.in_flight_count = len(in_flight)
                    if on_temp and "T:" in line:
                        parsed_t = parse_temperatures(line)
                        if parsed_t:
                            on_temp(parsed_t)
                    resend_attempts = 0
                    return

        def _drain_available() -> None:
            while ser.in_waiting > 0 and in_flight:
                _consume_one_response(self.ack_timeout)

        def _send_priority_pending() -> None:
            while True:
                pcmd = _pop_priority()
                if pcmd is None:
                    break
                while in_flight:
                    _consume_one_response(self.ack_timeout)
                logger.info("Injecting live command: %s", pcmd)
                self.send_command(pcmd, max_resends=max_resends)

        for raw_cmd in commands:
            if stop_event and stop_event.is_set():
                raise InterruptedError("Print stopped by user.")

            _send_priority_pending()

            if pause_event and pause_event.is_set():
                while in_flight:
                    _consume_one_response(self.ack_timeout)
                while pause_event.is_set():
                    if stop_event and stop_event.is_set():
                        raise InterruptedError("Print stopped by user.")
                    _send_priority_pending()
                    time.sleep(0.25)

            clean = raw_cmd.strip()
            if not clean:
                continue

            now = time.monotonic()
            if on_temp and now - last_poll_temp >= 4.0 and not in_flight:
                last_poll_temp = now
                try:
                    t_now = self.get_temperatures()
                    on_temp(t_now)
                except Exception:  # noqa: BLE001
                    pass

            _update_pos(clean)

            word = clean.upper().split(None, 1)[0]
            if word in _LONG_COMMANDS:
                while in_flight:
                    _consume_one_response(self.ack_timeout)
                self.send_command(clean, max_resends=max_resends)
                sent_count += 1
                if on_sent:
                    on_sent(sent_count)
                continue

            line_no = self._line_no
            self._line_no += 1
            self._history[line_no] = clean
            if len(self._history) > 250:
                del self._history[min(self._history)]

            payload = f"N{line_no} {clean}"
            frame = f"{payload}*{_marlin_checksum(payload)}\n".encode("ascii", errors="replace")
            frame_len = len(frame)

            while in_flight and (
                len(in_flight) >= max_in_flight_cmds
                or in_flight_bytes + frame_len > max_in_flight_bytes
            ):
                _consume_one_response(self.ack_timeout)

            ser.write(frame)
            in_flight.append((line_no, clean, frame_len))
            in_flight_bytes += frame_len
            self.in_flight_count = len(in_flight)
            sent_count += 1
            if on_sent:
                on_sent(sent_count)
            _drain_available()

        while in_flight:
            _consume_one_response(self.ack_timeout)
        self.in_flight_count = 0

        return sent_count

    def get_firmware_info(self) -> list[str]:
        """Send M115 and return firmware capability lines."""
        return self.send_command("M115")

    def get_temperatures(self) -> Temperatures:
        """Send M105 and parse current hotend/bed temperatures."""
        lines = self.send_command("M105")
        joined = " ".join(lines)
        temps = parse_temperatures(joined)
        if temps is None:
            raise MarlinError(f"Could not parse M105 temperature response: {joined!r}")
        return temps

    def emergency_stop(self) -> None:
        """Attempt to safely stop heaters and lift Z by 10 mm on interrupt."""
        if self._ser is None or not self._ser.is_open:
            logger.warning("Serial port closed; cannot send emergency stop commands.")
            return

        logger.warning("Sending emergency stop sequence (heaters off + Z+10mm)...")
        # M108 breaks out of M109/M190 wait loops when EMERGENCY_PARSER is enabled.
        for raw_cmd in ("M108", "M104 S0", "M140 S0", "G91", "G1 Z10 F600", "G90"):
            try:
                self._ser.write((raw_cmd + "\n").encode("ascii"))
                self._ser.flush()
                time.sleep(0.05)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed sending '%s' during emergency stop: %s", raw_cmd, exc)
        # Drain briefly so commands are processed before closing.
        time.sleep(0.3)
