"""Own the printer connection, queue state, and operator actions."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from .connections import (
    DEFAULT_CONNECTION_ID,
    ConnectionProfile,
    get_connection_profile,
)
from .gcode import (
    GcodePreview,
    command_word,
    parse_gcode_preview,
    strip_gcode_line,
    validate_command,
)
from .marlin import (
    BedMesh,
    MarlinCommandError,
    MarlinError,
    MarlinPrinter,
    SDBatchError,
    Temperatures,
    parse_bed_mesh,
)
from .power import prevent_windows_sleep
from .printers import (
    DEFAULT_PRINTER_ID,
    PrinterProfile,
    get_printer_profile,
)
from .runner import (
    SweepConfig,
    cooldown_and_eject,
    execute_dry_sweep,
    park_after_print,
    print_file,
    recover_sd_layer_positions,
    send,
    shutdown_heaters,
    stage_print_file,
    stop_after_failure,
    wait_for_cooling,
)
from .sd import SDPrint, SDUploadCancelled, card_ready, delete_staged_file, sd_status

logger = logging.getLogger(__name__)
MAX_COPIES = 999
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
LIVE_COMMANDS = {
    "M104",
    "M105",
    "M106",
    "M107",
    "M114",
    "M140",
    "M220",
    "M221",
    "M290",
    "M500",
    "M900",
}


class OperatorError(RuntimeError):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class PrintCancelled(SDUploadCancelled):
    """The operator requested a stop at the next stream boundary."""


class OperationCancelled(Exception):
    """The operator cancelled a calibration or maintenance operation."""


@dataclass
class QueueItem:
    id: str
    filename: str
    filepath: str
    repeat_count: int
    submitted_by: str
    file_version: tuple[int, int, int]
    total_commands: int
    total_layers: int
    filament_mm: float
    completed_copies: int = 0
    status: str = "queued"
    elapsed_seconds: float = 0
    completed_at: str | None = None
    created_at: str = field(
        default_factory=lambda: datetime.now().isoformat(timespec="seconds")
    )

    def public_data(self) -> dict[str, object]:
        return {
            key: value
            for key, value in asdict(self).items()
            if key not in {"filepath", "file_version"}
        }


@dataclass
class QueueOptions:
    auto_push: bool = False
    recalibrate_g29: bool = False
    pause_after_job: bool = False
    auto_start: bool = False
    cooldown_before_manual_clear: bool = False


@dataclass(frozen=True)
class SDRecovery:
    port: str | None = None
    baud: int | None = None
    sd_file: str = ""
    filename: str = ""


class PrinterManager:
    def __init__(
        self,
        port: str | None = None,
        baud: int = 115200,
        sweep: SweepConfig | None = None,
        upload_dir: Path = Path("queue"),
        sliced_dir: Path = Path("sliced_gripper"),
        *,
        printer_factory: Callable[..., MarlinPrinter] = MarlinPrinter,
        simulated: bool = False,
        pipeline: bool = False,
        usb_stream: bool = False,
        printer_profile: PrinterProfile | str | None = None,
        printer_id: str = DEFAULT_PRINTER_ID,
        connection_profile: ConnectionProfile | str | None = None,
        connection_id: str = DEFAULT_CONNECTION_ID,
    ) -> None:
        if isinstance(printer_profile, str):
            printer_profile = get_printer_profile(printer_profile)
        elif printer_profile is None:
            printer_profile = get_printer_profile(printer_id)
        if isinstance(connection_profile, str):
            connection_profile = get_connection_profile(connection_profile)
        elif connection_profile is None:
            connection_profile = get_connection_profile(connection_id)
        if connection_profile.id not in printer_profile.connection_ids:
            connection_profile = get_connection_profile(
                printer_profile.connection_ids[0]
                if printer_profile.connection_ids
                else DEFAULT_CONNECTION_ID
            )
        if printer_factory is MarlinPrinter:
            printer_factory = connection_profile.factory
        self.port = port
        self.baud = baud
        self.printer_profile = printer_profile
        self.connection_profile = connection_profile
        self.sweep = sweep or SweepConfig()
        self.options = QueueOptions()
        self.upload_dir = upload_dir.resolve()
        self.sliced_dir = sliced_dir.resolve()
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self._factory = printer_factory
        self.simulated = simulated
        self.pipeline = pipeline
        self.usb_stream = usb_stream
        self.use_sd = printer_profile.supports_sd and not (
            usb_stream or pipeline or simulated
        )
        self.sd_card = "unknown"
        self.sd_progress: SDPrint | None = None
        self._sd_external_id: str | None = None
        self._sd_external_file = ""
        self._sd_external_paused = False
        self._sd_preview_id: str | None = None
        self._sd_preview_positions: tuple[int, ...] | None = None
        self._sd_preview_filament = 0.0
        self._batch_sd_upload = True
        self._sd_bed_check = self.upload_dir / ".sd-print"
        self._sd_recovery = self._read_sd_recovery() if self._monitor_sd else None
        self._reconnect_sd = self._sd_recovery is not None
        self._auto_reconnect = False
        self._retry_count = 0
        self._next_retry = 0.0
        self._next_sd_probe = 0.0
        self._skip_cooldown = threading.Event()
        self._condition = threading.Condition()
        self._io = threading.Lock()
        self._files = threading.RLock()
        self._printer: MarlinPrinter | None = None
        self._thread: threading.Thread | None = None
        self._poller: threading.Thread | None = None
        self._closing = threading.Event()
        self._stop = threading.Event()
        self._users: dict[str, str] = {}
        self._pending: deque[str] = deque()
        self._last_poll = 0.0
        self._temp_sample_time: float | None = None
        self._snapshot_sequence = 0
        self._studio_id = uuid.uuid4().hex
        self._log_sequence = 0
        self._preview_cache: dict[Path, tuple[tuple[int, int, int], GcodePreview]] = {}
        self.queue: list[QueueItem] = []
        self.history: deque[QueueItem] = deque(maxlen=50)
        self.active: QueueItem | None = None
        self.state = "disconnected"
        self.last_error = ""
        self.clear_prompt = ""
        self._bed_clear_id: str | None = None
        self.firmware = ""
        self.paper_test_active = False
        self.z_offset = 0.0
        self.bed_mesh: BedMesh | None = None
        self.tune: dict[str, float | int] = {
            "speed_pct": 100,
            "flow_pct": 100,
            "fan_pct": 0,
            "linear_advance_k": 0.0,
        }
        self.temps: dict[str, float] = dict.fromkeys(
            ("hotend", "hotend_target", "bed", "bed_target"), 0.0
        )
        self.temp_history: deque[dict[str, float | str]] = deque(maxlen=120)
        self.logs: deque[dict[str, object]] = deque(maxlen=100)
        self.pos: dict[str, float] = dict.fromkeys(("x", "y", "z"), 0.0)
        self.sent_cmds = self.current_layer = 0
        self.upload_sent_lines = 0
        self.upload_total_lines = 0
        self.upload_sent_bytes = 0
        self.upload_total_bytes = 0
        self.job_started_at = 0.0

    def _log(self, message: str, level: str = "INFO") -> None:
        logger.log(getattr(logging, level), "%s", message)
        with self._condition:
            self._log_sequence += 1
            self.logs.append(
                {
                    "id": self._log_sequence,
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "level": level,
                    "msg": message,
                }
            )

    def start_monitor(self) -> bool:
        with self._condition:
            if self._poller is None:
                self._poller = threading.Thread(target=self._monitor, daemon=True)
                self._poller.start()
            return self._reconnect_sd

    def _monitor(self) -> None:
        while not self._closing.wait(1):
            now = time.monotonic()
            with self._condition:
                reconnect_sd = (
                    self._reconnect_sd
                    and self.state == "disconnected"
                    and self._thread is None
                    and now >= self._next_retry
                )
                retry_auto = (
                    self._auto_reconnect
                    and self.state == "disconnected"
                    and self._thread is None
                    and now >= self._next_retry
                )
                recovery = self._sd_recovery
            if reconnect_sd or retry_auto:
                try:
                    self.connect(
                        recovery.port if recovery else None,
                        recovery.baud if recovery else None,
                    )
                except (OperatorError, InterruptedError):
                    pass  # The connection error is available in the dashboard while retrying.
                continue
            if not self._io.acquire(blocking=False):
                continue
            try:
                with self._condition:
                    printer = (
                        self._printer
                        if self.state in {"idle", "awaiting_clear", "sd_external"}
                        else None
                    )
                if printer is not None:
                    try:
                        if self._monitor_sd:
                            self._check_sd(printer)
                        self._record_temp(printer.get_temperatures())
                        if self.state == "sd_external":
                            try:
                                self._record_position_reply(printer.send_command("M114"))
                            except MarlinCommandError as exc:
                                logger.debug("M114 read unavailable: %s", exc)
                    except Exception as exc:  # noqa: BLE001
                        if self._monitor_sd:
                            self._lose_connection(printer, exc)
                        else:
                            self._fail(printer, exc)
            finally:
                self._io.release()
            self._load_external_sd_preview()

    def _read_sd_recovery(self) -> SDRecovery | None:
        try:
            data = self._sd_bed_check.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        try:
            return SDRecovery(**json.loads(data)) if data else SDRecovery()
        except (ValueError, TypeError):
            return SDRecovery()

    def _remember_sd_print(
        self, printer: MarlinPrinter, sd_file: str = "", filename: str = ""
    ) -> None:
        recovery = SDRecovery(printer.port, printer.baud, sd_file, filename)
        staging: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.upload_dir, delete=False
            ) as file:
                staging = Path(file.name)
                json.dump(asdict(recovery), file)
            staging.replace(self._sd_bed_check)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)
        self._sd_recovery = recovery

    def _clear_sd_recovery(self) -> None:
        self._sd_bed_check.unlink(missing_ok=True)
        self._sd_recovery = None

    @property
    def _monitor_sd(self) -> bool:
        return self.printer_profile.supports_sd and not self.simulated

    def _check_sd(self, printer: MarlinPrinter) -> None:
        with self._condition:
            probe = (
                self.state in {"connecting", "sd_external"}
                or time.monotonic() >= self._next_sd_probe
            )
            card = self.sd_card
        try:
            status = sd_status(printer, include_filename=True)
        except MarlinCommandError:
            if printer.sd_print_active:
                raise
            card = "unsupported"
            status = None
        else:
            if status is not None:
                card = "ready"
            else:
                if printer.sd_print_active or (
                    self.state == "connecting" and self._sd_recovery is not None
                ):
                    printer.send_command("M400")
                if probe:
                    card = "ready" if card_ready(printer) else "missing"
        with self._condition:
            if self.state not in {
                "connecting",
                "idle",
                "starting",
                "awaiting_clear",
                "sd_external",
            }:
                return
            previous = self.sd_progress
            printer.sd_print_active = status is not None
            self.sd_card = card
            self.sd_progress = status
            if probe:
                self._next_sd_probe = time.monotonic() + (15 if card == "ready" else 3)
            if status is not None:
                if self._sd_recovery is None:
                    self._remember_sd_print(printer)
                recovery = self._sd_recovery
                selected = status.filename.lstrip("/")
                same_file = (
                    self.state == "sd_external"
                    and (
                        not selected or not self._sd_external_file
                        or selected.casefold() == self._sd_external_file.casefold()
                    )
                    and (
                        status.paused or previous is None or not previous.size
                        or (status.size == previous.size and status.position >= previous.position)
                    )
                )
                if not same_file:
                    self._sd_external_id = uuid.uuid4().hex
                    self._sd_external_file = ""
                if selected:
                    self._sd_external_file = selected
                self._sd_external_paused = status.paused
                if (
                    recovery
                    and recovery.filename
                    and self._sd_external_file.casefold() == recovery.sd_file.casefold()
                ):
                    self.sd_progress = replace(status, filename=recovery.filename)
                    if (printer.port, printer.baud) != (recovery.port, recovery.baud):
                        self._remember_sd_print(
                            printer, recovery.sd_file, recovery.filename
                        )
                if status.paused and same_file and previous is not None:
                    self.sd_progress = replace(
                        self.sd_progress, position=previous.position, size=previous.size
                    )
                self.state = "sd_external"
            elif self.state == "sd_external" or (
                self._sd_recovery is not None and not self.clear_prompt
            ):
                self._require_bed_clear(
                    "Inspect the bed after the SD print and confirm it is clear."
                )
                self._sd_external_id = None
                self.state = "awaiting_clear"

    def _load_external_sd_preview(self) -> None:
        with self._condition:
            job_id = self._sd_external_id
            status = self.sd_progress
            recovery = self._sd_recovery
            if (
                self.state != "sd_external" or not job_id or job_id == self._sd_preview_id
                or not status or not status.size or not recovery or not recovery.filename
                or self._sd_external_file.casefold() != recovery.sd_file.casefold()
            ):
                return
        positions = None
        filament = 0.0
        try:
            with self._files:
                path = self._find_file(recovery.filename)
                version = self._file_version(path)
                preview = self.get_preview(path)
                positions = recover_sd_layer_positions(
                    path, recovery.sd_file, status.size,
                    sorted(layer["cmd_end"] for layer in preview["layers"]),
                )
                if self._file_version(path) != version:
                    positions = None
                filament = preview["estimated_filament_mm"]
        except (OSError, OperatorError, ValueError) as exc:
            logger.debug("SD print preview unavailable: %s", exc)
        with self._condition:
            if self._sd_external_id == job_id:
                self._sd_preview_id = job_id
                self._sd_preview_positions = positions
                self._sd_preview_filament = filament

    def _lose_connection(self, printer: MarlinPrinter, exc: BaseException) -> None:
        with self._condition:
            if self._printer is not printer or self.state in {
                "stopping",
                "stopped",
                "disconnecting",
            }:
                return
            try:
                printer.close()
            except OSError as close_error:
                logger.debug("Error closing lost serial connection: %s", close_error)
            self._printer = None
            self.sd_card = "unknown"
            self.sd_progress = None
            self.state = "disconnected"
            self.last_error = str(exc)
            self._reconnect_sd = self._sd_recovery is not None
            self._auto_reconnect = True
            self._retry_count = 0
            self._next_retry = time.monotonic() + 1.0
        self._log(str(exc), "ERROR")

    def shutdown(self) -> None:
        with self._condition:
            self._closing.set()
            printer = self._printer
            detach = printer is not None and (
                printer.sd_print_active
                or self.state == "uploading"
                or (
                    self._monitor_sd
                    and self.state in {"connecting", "idle", "awaiting_clear"}
                )
            )
            if detach:
                self.state = "disconnecting"
                if printer is not None:
                    printer.detach()
            self._condition.notify_all()
        try:
            if not detach:
                self._stop_session(only_if_active=True, controlled=True)
        except (OSError, MarlinError) as exc:
            self._log(f"Shutdown could not stop safely: {exc}", "ERROR")
        for thread in (self._thread, self._poller):
            if thread is not None:
                thread.join(timeout=3)
        if self._io.acquire(timeout=2):
            try:
                with self._condition:
                    if self._printer is not None:
                        self._printer.close()
                        self._printer = None
            finally:
                self._io.release()

    def _record_temp(self, temperatures: Temperatures) -> None:
        with self._condition:
            self._temp_sample_time = time.monotonic()
            self.temps = asdict(temperatures)
            self.temp_history.append(
                {
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "h": temperatures.hotend,
                    "ht": temperatures.hotend_target,
                    "b": temperatures.bed,
                    "bt": temperatures.bed_target,
                }
            )

    def _record_pos(self, x: float, y: float, z: float) -> None:
        with self._condition:
            self.pos = {"x": x, "y": y, "z": z}

    def _record_position_reply(self, lines: list[str]) -> None:
        for line in lines:
            values = re.findall(
                r"\b([XYZ]):\s*([+-]?\d+(?:\.\d+)?)", line.split(" Count", 1)[0]
            )
            if len(values) == 3:
                with self._condition:
                    self.pos = {axis.lower(): float(value) for axis, value in values}
                return

    def select_printer(self, printer_id: str) -> dict[str, object]:
        with self._condition:
            if self._printer is not None or self.state not in {
                "disconnected",
                "stopped",
                "error",
            }:
                raise OperatorError(
                    "Disconnect the printer before changing printer extensions.",
                    409,
                )
        profile = get_printer_profile(printer_id)
        connection_id = (
            self.connection_profile.id
            if self.connection_profile.id in profile.connection_ids
            else (
                profile.connection_ids[0]
                if profile.connection_ids
                else DEFAULT_CONNECTION_ID
            )
        )
        connection = get_connection_profile(connection_id)
        with self._condition:
            self.printer_profile = profile
            self.connection_profile = connection
            if not self.simulated:
                self._factory = connection.factory
                self.use_sd = profile.supports_sd and not (
                    self.usb_stream or self.pipeline
                )
            self.bed_mesh = None
            self.firmware = ""
            self.last_error = ""
        return profile.public_data()

    def select_connection(self, connection_id: str) -> dict[str, object]:
        with self._condition:
            if self._printer is not None or self.state not in {
                "disconnected",
                "stopped",
                "error",
            }:
                raise OperatorError(
                    "Disconnect the printer before changing connection extensions.",
                    409,
                )
        if (
            self.printer_profile.connection_ids
            and connection_id not in self.printer_profile.connection_ids
        ):
            raise OperatorError(
                f"{self.printer_profile.name} does not support connection '{connection_id}'.",
                409,
            )
        connection = get_connection_profile(connection_id)
        with self._condition:
            self.connection_profile = connection
            if not self.simulated:
                self._factory = connection.factory
            self.last_error = ""
        return connection.public_data()

    def connect(
        self,
        port: str | None = None,
        baud: int | None = None,
        printer_id: str | None = None,
        connection_id: str | None = None,
    ) -> str:
        with self._condition:
            if self.state == "idle" and self._printer is not None:
                return self._printer.port
            if self.state != "disconnected" or self._closing.is_set():
                raise OperatorError(
                    "Disconnect the previous session before connecting."
                )
        if printer_id:
            self.select_printer(printer_id)
        if connection_id:
            self.select_connection(connection_id)
        with self._condition:
            self.state = "connecting"
            self._auto_reconnect = True
            self._retry_count = 0
            self._next_retry = 0.0
            self._temp_sample_time = None
            self._stop.clear()
        printer = None
        with self._io:
            try:
                resolved = (
                    "Simulator"
                    if self.simulated
                    else self.connection_profile.resolve_address(port or self.port)
                )
                printer = self._factory(resolved, baud=baud or self.baud)
                printer.pipeline = self.pipeline
                printer.on_temperature = self._record_temp
                with self._condition:
                    if self._stop.is_set() or self._closing.is_set():
                        raise InterruptedError("Printer stopped.")
                    self._printer = printer
                printer.connect()
                firmware_info = printer.get_firmware_info()
                firmware = next(
                    (
                        line.partition("FIRMWARE_NAME:")[2]
                        .split("SOURCE_CODE_URL:", 1)[0]
                        .strip()
                        for line in firmware_info
                        if "FIRMWARE_NAME:" in line
                    ),
                    "",
                )
                if not firmware:
                    raise MarlinError("M115 did not identify a firmware.")
                if "Cap:AUTOREPORT_TEMP:1" in firmware_info:
                    try:
                        printer.send_command("M155 S2")
                    except MarlinCommandError as exc:
                        logger.debug("Temperature auto-reporting unavailable: %s", exc)
                self._record_temp(printer.get_temperatures())
                with self._condition:
                    self.bed_mesh = None
                    self.z_offset = 0.0
                try:
                    self._update_z_offset(printer.send_command("M851"))
                except MarlinCommandError as exc:
                    logger.debug("M851 read unavailable: %s", exc)
                try:
                    mesh = parse_bed_mesh(printer.send_command("M420 V"))
                except MarlinCommandError as exc:
                    logger.debug("M420 V read unavailable: %s", exc)
                    mesh = None
                if self._monitor_sd:
                    self._check_sd(printer)
                with self._condition:
                    self._check_stopped()
                    self.last_error = ""
                    self._reconnect_sd = False
                    self.port = resolved
                    self._retry_count = 0
                    self._next_retry = 0.0
                    self.firmware = firmware
                    self.bed_mesh = mesh
                    if self.state == "connecting":
                        self.state = "awaiting_clear" if self.clear_prompt else "idle"
            except BaseException as exc:
                if printer is not None:
                    printer.close()
                with self._condition:
                    self._printer = None
                    self.last_error = str(exc)
                    if self.state not in {"stopped", "stopping"}:
                        self.state = "disconnected"
                    if isinstance(exc, (OSError, MarlinError)):
                        self._retry_count += 1
                        delay = min(
                            10.0,
                            1.5 * (2 ** min(self._retry_count - 1, 3)),
                        )
                        self._next_retry = time.monotonic() + delay
                if isinstance(exc, (OSError, MarlinError)):
                    raise OperatorError(str(exc), 503) from exc
                raise
        self._log(f"Connected to {resolved}")
        return resolved

    def disconnect(self) -> None:
        with self._condition:
            printer = self._printer
            detach = (
                printer is not None
                and printer.sd_print_active
                and self.state
                in {
                    "printing",
                    "paused",
                    "sd_external",
                }
            )
            if not detach and (
                self.state
                not in {"idle", "disconnected", "awaiting_clear", "stopped", "error"}
                or self._thread is not None
                or self.paper_test_active
            ):
                raise OperatorError(
                    "Finish or stop the active operation before disconnecting."
                )
            self.state = "disconnecting"
            self._reconnect_sd = False
            self._auto_reconnect = False
            self._retry_count = 0
            self._next_retry = 0.0
            if detach:
                if printer is not None:
                    printer.detach()
                self._condition.notify_all()
        if not detach:
            with self._io:
                if printer is not None:
                    self._safe_stop_if_empty(printer)
        with self._io, self._condition:
            try:
                if self._printer is not None:
                    self._printer.close()
            finally:
                self._printer = None
                self.sd_card = "unknown"
                self.sd_progress = None
                self.state = "disconnected"

    def _stop_session(
        self,
        *,
        only_if_active: bool = False,
        controlled: bool = False,
    ) -> None:
        with self._condition:
            printer = self._printer
            if self.state in {"stopping", "stopped"} or (
                only_if_active and (printer is None or self.state == "error")
            ):
                return
            if printer is None and self.state != "connecting":
                raise OperatorError("Printer is disconnected.")
            self._stop.set()
            self._skip_cooldown.set()
            self._pending.clear()
            self.paper_test_active = False
            if self.active is not None:
                self._require_bed_clear(
                    "Inspect the bed after the interrupted print. Confirm it is clear."
                )
            self.state = "stopping"
            self._condition.notify_all()
        try:
            if printer is not None:
                if controlled:
                    printer.safe_stop()
                else:
                    printer.emergency_stop()
        except (OSError, MarlinError) as exc:
            with self._condition:
                self.last_error = f"M112 write failed: {exc}"
            raise
        finally:
            with self._condition:
                self.state = "stopped"
        self._log("Emergency stop requested.", "WARNING")

    def emergency_stop(self) -> None:
        self._stop_session()

    def _safe_stop_if_empty(self, printer: MarlinPrinter) -> bool:
        with self._condition:
            if self.queue:
                return False
        try:
            printer.safe_stop()
        except (OSError, MarlinError, InterruptedError) as exc:
            with self._condition:
                self.last_error = f"Safe stop failed: {exc}"
            self._log(f"Safe stop failed: {exc}", "ERROR")
            return False
        self._log("Printer stopped safely and parked at X0 Y0.")
        return True

    def _fail(self, printer: MarlinPrinter, exc: BaseException) -> None:
        with self._condition:
            if self._stop.is_set():
                return
            lost_connection = isinstance(exc, (OSError, MarlinError)) and not isinstance(
                exc, MarlinCommandError
            )
            if not lost_connection:
                self.last_error = str(exc)
                self._stop.set()
                self.paper_test_active = False
                self.state = "error"
        if lost_connection:
            self._lose_connection(printer, exc)
            return
        self._safe_stop_if_empty(printer)
        stop_after_failure(printer)
        self._log(str(exc), "ERROR")

    def _idle(self, *, paper: bool = False) -> MarlinPrinter:
        if self._closing.is_set() or self.state != "idle" or self._thread is not None:
            raise OperatorError(f"Printer is {self.state.replace('_', ' ')}.")
        if self.paper_test_active != paper:
            raise OperatorError(
                "Finish the paper test first."
                if not paper
                else "Start the paper test first."
            )
        assert self._printer is not None
        return self._printer

    @contextmanager
    def _manual(self, *, paper: bool = False):
        with self._condition:
            printer = self._idle(paper=paper)
            self.state = "working"
        try:
            with self._io:
                try:
                    yield printer
                except (MarlinCommandError, ValueError):
                    raise
                except Exception as exc:
                    self._fail(printer, exc)
                    raise
        finally:
            with self._condition:
                if self.state == "working":
                    self.state = "idle"

    def _action(
        self, action: Callable[[MarlinPrinter], None], *, paper: bool = False
    ) -> None:
        with self._condition:
            printer = self._idle(paper=paper)
            self.state = "calibrating"

            def run() -> None:
                try:
                    with self._io, prevent_windows_sleep():
                        printer.before_command = self._check_operation_cancelled
                        try:
                            self._check_operation_cancelled()
                            action(printer)
                            with self._condition:
                                self._check_operation_cancelled()
                                self.state = "idle"
                        finally:
                            printer.before_command = None
                except OperationCancelled:
                    try:
                        with self._io:
                            printer.send_command("M400")
                            shutdown_heaters(printer)
                            self._record_temp(printer.get_temperatures())
                            send(printer, "G90", "M82")
                            try:
                                self._update_z_offset(printer.send_command("M851"))
                            except MarlinCommandError:
                                pass
                            try:
                                mesh = parse_bed_mesh(printer.send_command("M420 V"))
                            except MarlinCommandError:
                                mesh = None
                            with self._condition:
                                self.bed_mesh = mesh
                            printer.safe_stop()
                        self._log("Calibration or maintenance cancelled.")
                    except (OSError, MarlinError) as exc:
                        self._fail(printer, exc)
                    finally:
                        with self._condition:
                            self.paper_test_active = False
                except Exception as exc:  # noqa: BLE001
                    self._fail(printer, exc)
                finally:
                    with self._condition:
                        self._thread = None
                        if self.state in {"calibrating", "cancelling_operation"}:
                            self.state = "idle"

            self._thread = threading.Thread(target=run, daemon=True)
            self._thread.start()

    def _check_operation_cancelled(self) -> None:
        with self._condition:
            self._check_stopped()
            if self.state == "cancelling_operation":
                raise OperationCancelled()

    def cancel_operation(self) -> None:
        with self._condition:
            if self.state == "cancelling_operation":
                return
            if self.state == "idle" and self.paper_test_active:
                self._action(lambda _: None, paper=True)
            elif self.state != "calibrating":
                raise OperatorError(
                    "No calibration or maintenance operation is active."
                )
            self.state = "cancelling_operation"

    @staticmethod
    def _filename(name: str) -> str:
        if (
            not name
            or len(name.encode("utf-8")) > 240
            or "/" in name
            or "\\" in name
            or ":" in name
            or any(ord(char) < 32 for char in name)
            or Path(name).suffix.lower() != ".gcode"
        ):
            raise OperatorError("Expected a plain .gcode filename.", 400)
        return name

    def _library_files(self, folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        return sorted(
            (
                path
                for path in folder.iterdir()
                if path.suffix.lower() == ".gcode"
                and not path.is_symlink()
                and path.is_file()
            ),
            key=lambda path: path.name.casefold(),
        )

    def files(self) -> dict[str, object]:
        with self._files:
            queued = self._library_files(self.upload_dir)
            sliced = self._library_files(self.sliced_dir)
            by_name = {path.name: path for path in (*sliced, *queued)}
            return {
                "sliced_gripper": [path.name for path in sliced],
                "queue_dir": [path.name for path in queued],
                "files": [
                    {
                        "name": name,
                        "size_mb": round(path.stat().st_size / 1048576, 2),
                        "source": path.parent.name,
                    }
                    for name, path in sorted(
                        by_name.items(), key=lambda item: item[0].casefold()
                    )
                ],
            }

    def _find_file(self, name: str) -> Path:
        name = self._filename(name)
        for folder in (self.upload_dir, self.sliced_dir):
            path = folder / name
            if not path.is_symlink() and path.is_file():
                return path
        raise OperatorError(f"G-code file not found: {name}", 404)

    @staticmethod
    def _file_version(path: Path) -> tuple[int, int, int]:
        info = path.stat()
        return info.st_ino, info.st_mtime_ns, info.st_size

    def get_preview(self, path: Path) -> GcodePreview:
        with self._files:
            key = self._file_version(path)
            cached = self._preview_cache.get(path)
            if cached and cached[0] == key:
                return cached[1]
            preview = parse_gcode_preview(path)
            if key != self._file_version(path):
                raise OperatorError("G-code changed while it was being read.")
            if len(self._preview_cache) >= 8:
                self._preview_cache.pop(next(iter(self._preview_cache)))
            self._preview_cache[path] = key, preview
            return preview

    def preview(self, name: str) -> GcodePreview:
        with self._files:
            return self.get_preview(self._find_file(name))

    def delete_file(self, name: str) -> None:
        with self._files:
            path = self._find_file(name)
            with self._condition:
                if any(job.filepath == str(path) for job in self.queue):
                    raise OperatorError("Remove this file's queued jobs first.")
            path.unlink()
            self._preview_cache.pop(path, None)

    def _add_job(
        self, path: Path, copies: int, user: str, preview: GcodePreview
    ) -> QueueItem:
        if not 1 <= copies <= MAX_COPIES or not preview["total_commands"]:
            raise OperatorError("Need nonempty G-code and 1–999 copies.", 400)
        job = QueueItem(
            uuid.uuid4().hex,
            path.name,
            str(path),
            copies,
            user.strip()[:80] or "User",
            self._file_version(path),
            preview["total_commands"],
            preview["total_layers"],
            preview["estimated_filament_mm"],
        )
        with self._condition:
            self.queue.append(job)
        self._log(f"Queued {job.filename} ×{job.repeat_count}")
        return replace(job)

    def queue_file(self, name: str, copies: int, user: str) -> QueueItem:
        with self._files:
            path = self._find_file(name)
            return self._add_job(path, copies, user, self.get_preview(path))

    @contextmanager
    def _stage_upload(self, name: str, file: BinaryIO):
        name = self._filename(name)
        with self._files:
            path = self.upload_dir / name
            if any(
                (folder / name).exists() or (folder / name).is_symlink()
                for folder in (self.upload_dir, self.sliced_dir)
            ):
                path = path.with_name(
                    f"{path.stem[:40]}-{uuid.uuid4().hex[:12]}{path.suffix}"
                )
            with tempfile.NamedTemporaryFile(dir=self.upload_dir, delete=False) as temp:
                staging = Path(temp.name)
                try:
                    size = file.seek(0, 2)
                    if size > MAX_UPLOAD_BYTES:
                        raise OperatorError("G-code upload exceeds 100 MiB.", 413)
                    file.seek(0)
                    shutil.copyfileobj(file, temp)
                    temp.close()
                    preview = parse_gcode_preview(staging)
                    if not preview["total_commands"]:
                        raise OperatorError("G-code file contains no commands.", 400)
                    yield staging, path, preview
                finally:
                    temp.close()
                    staging.unlink(missing_ok=True)

    def save_upload(self, name: str, file: BinaryIO) -> str:
        with self._stage_upload(name, file) as (staging, path, _):
            os.link(staging, path)
            return path.name

    def upload(
        self,
        name: str,
        file: BinaryIO,
        copies: int,
        user: str,
        *,
        start_now: bool = False,
    ) -> QueueItem:
        if not 1 <= copies <= MAX_COPIES:
            raise OperatorError("Repeat count must be between 1 and 999.", 400)
        with (
            self._stage_upload(name, file) as (staging, path, preview),
            self._condition,
        ):
            bed_clear_pending = start_now and bool(self.clear_prompt)
            if start_now and not bed_clear_pending:
                self._idle()
                self._require_sd_card()
            # Publish the complete file without replacing any existing upload.
            os.link(staging, path)
            job = self._add_job(path, copies, user, preview)
            if bed_clear_pending:
                raise OperatorError(
                    f"Bed clearance required. {job.filename} is already queued. "
                    "Confirm Bed is clear in ForgeQueue."
                )
            if start_now:
                self.start_job(job.id)
            return job

    def _queued(self, job_id: str) -> QueueItem:
        for job in self.queue:
            if job.id == job_id:
                if job is self.active:
                    raise OperatorError("Active jobs cannot be changed.")
                return job
        raise OperatorError("Job not found.", 404)

    def remove_job(self, job_id: str) -> None:
        with self._condition:
            self.queue.remove(self._queued(job_id))

    def update_job_qty(self, job_id: str, delta: int) -> None:
        with self._condition:
            job = self._queued(job_id)
            job.repeat_count = min(
                MAX_COPIES, max(job.completed_copies + 1, job.repeat_count + delta)
            )

    def move_job(self, job_id: str, direction: int | None) -> None:
        with self._condition:
            job = self._queued(job_id)
            index = self.queue.index(job)
            first = 1 if self.active is not None else 0
            target = (
                first
                if direction is None
                else min(len(self.queue) - 1, max(first, index + direction))
            )
            self.queue.insert(target, self.queue.pop(index))

    def reorder_queue(self, order: list[str]) -> None:
        with self._condition:
            available = {job.id: job for job in self.queue if job is not self.active}
            requested = [
                available.pop(job_id)
                for job_id in dict.fromkeys(order)
                if job_id in available
            ]
            self.queue[:] = (
                ([self.active] if self.active else [])
                + requested
                + list(available.values())
            )

    def requeue_history(self, job_id: str, user: str) -> QueueItem:
        with self._files:
            with self._condition:
                job = next(
                    (entry for entry in self.history if entry.id == job_id), None
                )
            if job is None:
                raise OperatorError("History entry not found.", 404)
            path = Path(job.filepath)
            if not path.is_file() or path.is_symlink():
                raise OperatorError("The original G-code file is missing.", 404)
            if self._file_version(path) != job.file_version:
                raise OperatorError(
                    "The original G-code file changed. Queue the current file from the library."
                )
            return self._add_job(path, 1, user, self.get_preview(path))

    def start_job(self, job_id: str) -> None:
        with self._condition:
            self._idle()
            self._require_sd_card()
            self.move_job(job_id, None)
            self.start_queue()

    def queue_and_start(self, name: str, copies: int, user: str) -> QueueItem:
        with self._files:
            path = self._find_file(name)
            preview = self.get_preview(path)
            with self._condition:
                self._idle()
                self._require_sd_card()
                job = self._add_job(path, copies, user, preview)
                self.start_job(job.id)
                return job

    def start_queue(self) -> None:
        with self._condition:
            if self._thread is not None and self.state in {
                "starting",
                "uploading",
                "printing",
                "paused",
                "finishing",
                "cooldown",
                "ejecting",
                "awaiting_clear",
            }:
                return
            printer = self._idle()
            if not self.queue:
                raise OperatorError("Queue is empty.", 400)
            self._require_sd_card()
            self._stop.clear()
            self.state = "starting"
            self._thread = threading.Thread(
                target=self._run_queue, args=(printer,), daemon=True
            )
            self._thread.start()

    def set_print_mode(self, mode: str) -> None:
        with self._condition:
            if self._thread is not None or self.state not in {
                "idle", "disconnected", "awaiting_clear", "sd_external"
            }:
                raise OperatorError("Finish the active operation before changing print mode.")
            if mode == "sd" and not self._monitor_sd:
                raise OperatorError("This printer does not support SD printing.")
            if mode == "usb" and not self.printer_profile.supports_usb_stream:
                raise OperatorError("This printer does not support USB streaming.")
            self.use_sd = mode == "sd"
            self.usb_stream = mode == "usb"

    def _require_sd_card(self) -> None:
        if self.use_sd and self.sd_card != "ready":
            raise OperatorError(
                "Insert a readable SD card in the printer before starting."
            )

    def pause(self) -> None:
        with self._condition:
            external_id = self._sd_external_id if self.state == "sd_external" else None
            if external_id is None:
                if self.state != "printing":
                    raise OperatorError("The printer is not printing a job.")
                self.state = "paused"
                self._condition.notify_all()
                return
        self._set_external_pause(external_id, True)

    def resume(self) -> None:
        with self._condition:
            external_id = self._sd_external_id if self.state == "sd_external" else None
            if external_id is None:
                if self.state != "paused":
                    raise OperatorError("The print is not paused.")
                self.state = "printing"
                self._condition.notify_all()
                return
        self._set_external_pause(external_id, False)

    @contextmanager
    def _external_sd_control(self, job_id: str) -> Iterator[MarlinPrinter]:
        with self._io:
            with self._condition:
                printer = self._printer
                if printer is None or self.state != "sd_external" or self._closing.is_set():
                    raise OperatorError("This SD print is no longer active.")
            try:
                self._check_sd(printer)
                with self._condition:
                    if self.state != "sd_external" or self._sd_external_id != job_id:
                        raise OperatorError("This SD print is no longer active.")
                yield printer
            except MarlinCommandError as exc:
                raise OperatorError(str(exc)) from exc
            except (OSError, MarlinError) as exc:
                self._lose_connection(printer, exc)
                raise OperatorError(str(exc), 503) from exc

    def _set_external_pause(self, job_id: str, pause: bool) -> None:
        with self._external_sd_control(job_id) as printer:
            if self._sd_external_paused == pause:
                return
            printer.send_command("M25" if pause else "M24")
            deadline = time.monotonic() + 2
            while True:
                self._check_sd(printer)
                with self._condition:
                    if self.state != "sd_external" or self._sd_external_id != job_id:
                        raise OperatorError("This SD print is no longer active.")
                    if self._sd_external_paused == pause:
                        return
                if time.monotonic() >= deadline:
                    raise OperatorError("The printer did not confirm the requested SD print state.")
                time.sleep(0.1)

    def cancel_job(self, job_id: str) -> None:
        with self._condition:
            if self.state != "sd_external":
                if self.active is None or self.active.id != job_id:
                    raise OperatorError("This job is no longer active.")
                if self.state == "cancelling":
                    return
                if self.state not in {"printing", "paused"} and not self._can_cancel_upload():
                    raise OperatorError("This job cannot be cancelled at its current stage.")
                self.state = "cancelling"
                self._pending.clear()
                self._condition.notify_all()
                return
        with self._external_sd_control(job_id) as printer:
            self._abort_sd_print(printer)
            self._check_sd(printer)
            self._log("SD print cancelled. Inspect the bed before starting another job.")

    def _can_cancel_upload(self) -> bool:
        return bool(
            self.state == "uploading" and self._printer and not self._printer.sd_print_active
        )

    def _abort_sd_print(self, printer: MarlinPrinter) -> None:
        printer.send_command("M524")
        deadline = time.monotonic() + 5
        while sd_status(printer) is not None:
            if time.monotonic() >= deadline:
                raise MarlinCommandError("The printer did not confirm the SD print was cancelled.")
            time.sleep(0.1)
        printer.sd_print_active = False
        with self._condition:
            remaining = bool(self.queue)
        if remaining:
            printer.send_command("M400")
            shutdown_heaters(printer)
            printer.send_command("M107")
        else:
            printer.safe_stop()

    def _require_bed_clear(self, prompt: str) -> None:
        self.clear_prompt = prompt
        self._bed_clear_id = uuid.uuid4().hex

    def confirm_bed_clear(self, clear_id: str | None = None) -> None:
        with self._condition:
            if self.state != "awaiting_clear" or not self.clear_prompt:
                raise OperatorError("No bed-clear confirmation is pending.")
            if clear_id is not None and clear_id != self._bed_clear_id:
                raise OperatorError(
                    "The bed-clear request changed. Inspect the bed and confirm the current prompt."
                )
            self._clear_sd_recovery()
            self.clear_prompt = ""
            self._bed_clear_id = None
            self.state = "starting" if self._thread is not None else "idle"
            self._condition.notify_all()

    def skip_cooldown(self) -> None:
        with self._condition:
            if self.state != "cooldown":
                raise OperatorError("The printer is not cooling after a print.")
            self._skip_cooldown.set()
        self._log("Operator ended the current cooldown wait.", "WARNING")

    def clear_history(self, completed_only: bool = False) -> None:
        with self._condition:
            remaining = [
                entry
                for entry in self.history
                if completed_only and entry.status != "done"
            ]
            self.history.clear()
            self.history.extend(remaining)

    def _check_stopped(self) -> None:
        if self._stop.is_set() or self.state == "disconnecting":
            raise InterruptedError("Printer stopped.")
        if self.state == "cancelling":
            raise PrintCancelled()

    def _service_print(
        self, printer: MarlinPrinter, *, wait_while_paused: bool = True
    ) -> None:
        while True:
            with self._condition:
                self._check_stopped()
                commands = list(self._pending)
                self._pending.clear()
                paused = self.state == "paused"
            for command in commands:
                self._check_stopped()
                try:
                    self._send_live_command(printer, command)
                except MarlinCommandError as exc:
                    self._log(f"{command}: {exc}", "WARNING")
            if time.monotonic() - self._last_poll >= 3:
                self._record_temp(printer.get_temperatures())
                if printer.sd_print_active:
                    try:
                        self._record_position_reply(printer.send_command("M114"))
                    except MarlinCommandError as exc:
                        logger.debug("M114 read unavailable: %s", exc)
                self._last_poll = time.monotonic()
            with self._condition:
                if not wait_while_paused or not paused or self.state != "paused":
                    self._check_stopped()
                    return
                self._condition.wait(timeout=0.25)

    def _send_live_command(self, printer: MarlinPrinter, command: str) -> list[str]:
        lines = printer.send_command(command, on_temp=self._record_temp)
        word = command_word(command)
        if word == "M290" and (match := re.search(r"Z\s*([+-]?\d+(?:\.\d+)?)", command)):
            with self._condition:
                self.z_offset = round(self.z_offset + float(match[1]), 3)
        if word == "M114":
            self._record_position_reply(lines)
        self._log(f"{command} → {' | '.join(lines)}")
        return lines

    def _run_queue(self, printer: MarlinPrinter) -> None:
        try:
            with prevent_windows_sleep(), self._io:
                if self._monitor_sd:
                    self._check_sd(printer)
                    with self._condition:
                        if self.state == "sd_external":
                            self._log("The printer already has an SD job open. Queue held.")
                            return
                while True:
                    with self._condition:
                        self._condition.wait_for(
                            lambda: (
                                not self.clear_prompt
                                or self._stop.is_set()
                                or self._closing.is_set()
                            )
                        )
                        self._check_stopped()
                        if not self.queue or self._closing.is_set():
                            break
                        job = self.active = self.queue[0]
                        job.status = self.state = (
                            "uploading" if self.use_sd else "printing"
                        )
                        self.job_started_at = time.monotonic()
                        self.sent_cmds = self.current_layer = 0
                        self.sd_progress = None
                        options, sweep = replace(self.options), self.sweep
                    self._print_copy(printer, job, options, sweep)
                    with self._condition:
                        self._check_stopped()
                        job.completed_copies += 1
                        job.elapsed_seconds += time.monotonic() - self.job_started_at
                        if job.completed_copies >= job.repeat_count:
                            self.queue.remove(job)
                            job.status = "done"
                            job.completed_at = datetime.now().isoformat(
                                timespec="seconds"
                            )
                            self.history.appendleft(job)
                        else:
                            job.status = "queued"
                        self.active = None
                        if not options.auto_push:
                            self._require_bed_clear(
                                f"Remove {job.filename}, then confirm the bed is clear."
                            )
                        elif self.use_sd:
                            self._clear_sd_recovery()
                        pause_after = self.options.pause_after_job
                        self.options.pause_after_job = False
                        self.state = (
                            "awaiting_clear" if self.clear_prompt else "starting"
                        )
                        stop_queue = pause_after or not self.queue
                    if stop_queue and not self.queue:
                        self._safe_stop_if_empty(printer)
                    if stop_queue:
                        break
        except Exception as exc:  # noqa: BLE001
            cancelled = isinstance(exc, PrintCancelled)
            with self._condition:
                sd_unverified = printer.sd_print_active and not self._stop.is_set()
                before_sd_start = (
                    self.active is not None
                    and self.active.status == "uploading" and not printer.sd_print_active
                )
                detaching = self.state == "disconnecting"
                if self.active is not None:
                    if not before_sd_start:
                        self._require_bed_clear(
                            "Inspect the bed after the interrupted print. Confirm it is clear."
                        )
                    self.active.status = (
                        "unverified"
                        if sd_unverified
                        else "cancelled"
                        if cancelled or self._stop.is_set()
                        else "failed"
                    )
                    self.active.elapsed_seconds += (
                        time.monotonic() - self.job_started_at
                    )
                    self.active.completed_at = datetime.now().isoformat(
                        timespec="seconds"
                    )
                    self.queue.remove(self.active)
                    self.history.appendleft(self.active)
                    self.active = None
            if detaching:
                pass
            elif sd_unverified or (
                before_sd_start
                and isinstance(exc, (OSError, MarlinError))
                and not isinstance(exc, MarlinCommandError)
            ):
                if before_sd_start:
                    if isinstance(exc, SDBatchError):
                        self._batch_sd_upload = False
                        exc = MarlinError(
                            f"{exc} Retry from History to upload one command at a time."
                        )
                    exc = MarlinError(
                        f"SD upload interrupted before the print started. {exc}"
                    )
                self._lose_connection(printer, exc)
            elif before_sd_start:
                if cancelled:
                    self._log("SD upload cancelled before printing started.")
                    self._safe_stop_if_empty(printer)
                else:
                    with self._condition:
                        self.last_error = str(exc)
                    self._log(str(exc), "ERROR")
            elif cancelled and not self._stop.is_set():
                try:
                    if not self.use_sd:
                        with self._io:
                            if not self._safe_stop_if_empty(printer):
                                printer.send_command("M400")
                                shutdown_heaters(printer)
                                printer.send_command("M107")
                except (OSError, MarlinError) as cleanup_error:
                    self._fail(printer, cleanup_error)
                else:
                    self._log(
                        "Print cancelled. Confirm the bed is clear before starting the queue."
                    )
            elif not self._stop.is_set():
                self._fail(printer, exc)
        finally:
            with self._condition:
                self._thread = None
                self._pending.clear()
                if self.state != "sd_external":
                    self.sd_progress = None
                if self._printer is printer and self.state not in {
                    "stopping",
                    "stopped",
                    "error",
                    "disconnecting",
                    "sd_external",
                }:
                    self.state = "awaiting_clear" if self.clear_prompt else "idle"

    def _print_copy(
        self,
        printer: MarlinPrinter,
        job: QueueItem,
        options: QueueOptions,
        sweep: SweepConfig,
    ) -> None:
        action = "Uploading to SD" if self.use_sd else "Printing"
        self._log(
            f"{action}: {job.filename} ({job.completed_copies + 1}/{job.repeat_count})"
        )
        path = Path(job.filepath)
        with self._files:
            if path.is_symlink() or self._file_version(path) != job.file_version:
                raise OperatorError(
                    "Queued G-code changed. Queue the current file from the library."
                )
            preview = self.get_preview(path)
        ends = sorted(layer["cmd_end"] for layer in preview["layers"])
        with self._condition:
            job.total_commands = preview["total_commands"]
            job.total_layers = preview["total_layers"]
            recalibrate_g29 = options.recalibrate_g29 or self.bed_mesh is None
            self.upload_sent_lines = 0
            self.upload_sent_bytes = 0
            self.upload_total_lines = preview["total_commands"]
            self.upload_total_bytes = path.stat().st_size

        def progress(sent: int) -> None:
            with self._condition:
                self.sent_cmds = sent
                while (
                    self.current_layer < len(ends) and sent >= ends[self.current_layer]
                ):
                    self.current_layer += 1

        if self.use_sd:
            self._print_sd_copy(printer, path, recalibrate_g29, ends)
        else:
            print_file(
                printer,
                path,
                recalibrate_g29=recalibrate_g29,
                before_send=lambda: self._service_print(printer),
                on_sent=progress,
                on_temp=self._record_temp,
                on_pos=self._record_pos,
            )
        while True:
            self._service_print(printer)
            with self._condition:
                self._check_stopped()
                if not self._pending and self.state != "paused":
                    self._skip_cooldown.clear()
                    self.state = (
                        "cooldown"
                        if options.auto_push or options.cooldown_before_manual_clear
                        else "finishing"
                    )
                    break

        def wait(seconds: float) -> None:
            self._skip_cooldown.wait(seconds)
            self._check_stopped()

        if options.auto_push:

            def ejecting() -> None:
                with self._condition:
                    self._check_stopped()
                    self.state = "ejecting"

            cooldown_and_eject(
                printer,
                sweep,
                wait=wait,
                on_temp=self._record_temp,
                before_eject=ejecting,
                skip=self._skip_cooldown.is_set,
            )
        else:
            if options.cooldown_before_manual_clear:
                shutdown_heaters(printer)
                wait_for_cooling(
                    printer,
                    sweep,
                    wait=wait,
                    on_temp=self._record_temp,
                    skip=self._skip_cooldown.is_set,
                )
                self._check_stopped()
            park_after_print(printer, sweep, auto_push=False)

    def _print_sd_copy(
        self,
        printer: MarlinPrinter,
        path: Path,
        recalibrate_g29: bool,
        layer_ends: list[int],
    ) -> None:
        if sd_status(printer) is not None:
            raise MarlinCommandError("The printer already has an SD print open.")
        ready = card_ready(printer)
        with self._condition:
            self.sd_card = "ready" if ready else "missing"
        if not ready:
            raise MarlinCommandError(
                "Insert a readable SD card in the printer before starting."
            )

        offsets: list[tuple[int, int]] = []

        def uploaded(count: int, length: int, lines: int) -> None:
            with self._condition:
                self._check_stopped()
                self.sent_cmds = count
                self.upload_sent_lines = count
                self.upload_sent_bytes = length
            while len(offsets) < len(layer_ends) and count >= layer_ends[len(offsets)]:
                offsets.append((length, lines))

        staged = stage_print_file(
            printer,
            path,
            recalibrate_g29=recalibrate_g29,
            batch=self._batch_sd_upload and self.printer_profile.id == "kobra-neo",
            on_written=uploaded,
        )
        layer_positions = [
            length + lines * staged.line_ending_bytes for length, lines in offsets
        ]
        try:
            with self._condition:
                self._check_stopped()
                if self._closing.is_set():
                    raise InterruptedError("Studio is shutting down.")
                self._remember_sd_print(printer, staged.filename, path.name)
                # A lost acknowledgement can mean Marlin received M24 and started the print.
                printer.sd_print_active = True
                self.sd_progress = SDPrint(size=staged.size)
                self.job_started_at = time.monotonic()
        except PrintCancelled:
            delete_staged_file(printer, staged.filename)
            raise
        printer.send_command("M24")
        firmware_paused = False
        try:
            while True:
                with self._condition:
                    self._check_stopped()
                    want_pause = self.state == "paused"
                if want_pause != firmware_paused:
                    printer.send_command("M25" if want_pause else "M24")
                    firmware_paused = want_pause
                status = sd_status(printer)
                if status is None:
                    printer.send_command("M400")
                    if not printer.sd_completed:
                        raise MarlinCommandError(
                            "The SD print ended without reporting completion. Inspect the printer."
                        )
                    break
                if not status.paused and status.size != staged.size:
                    raise MarlinCommandError(
                        "The printer reported a different SD print. Inspect the printer."
                    )
                with self._condition:
                    self._check_stopped()
                    if self.state == "uploading":
                        self.state = "paused" if status.paused else "printing"
                        if self.active is not None:
                            self.active.status = self.state
                        firmware_paused = status.paused
                        self._log(f"SD print confirmed for {path.name}.")
                    if (
                        status.paused
                        and not firmware_paused
                        and self.state == "printing"
                    ):
                        self.state = "paused"
                        firmware_paused = True
                    if not status.paused:
                        self.sd_progress = status
                        self.current_layer = bisect_right(
                            layer_positions, status.position
                        )
                self._service_print(printer, wait_while_paused=False)
                with self._condition:
                    self._check_stopped()
                    self._condition.wait(timeout=2)
        except PrintCancelled:
            self._abort_sd_print(printer)
            delete_staged_file(printer, staged.filename)
            raise
        with self._condition:
            self._check_stopped()
            printer.sd_print_active = False
            self.sd_progress = SDPrint(position=staged.size, size=staged.size)
            self.current_layer = len(layer_positions)
            self.state = "finishing"
        delete_staged_file(printer, staged.filename)

    def send_manual_gcode(self, command: str) -> list[str]:
        clean = strip_gcode_line(command)
        if not clean or any(char in command for char in "\n\r\0"):
            raise OperatorError("Enter one G-code command.", 400)
        word = validate_command(clean)
        with self._condition:
            external_id = self._sd_external_id if self.state == "sd_external" else None
            if self.state in {"printing", "paused", "sd_external"}:
                if word not in LIVE_COMMANDS:
                    raise OperatorError(
                        "Only live tuning and status commands are available during a print."
                    )
                if external_id is None:
                    if len(self._pending) >= 32:
                        raise OperatorError("Printer control queue is full.", 429)
                    self._pending.append(clean)
                    self._condition.notify_all()
                    return ["Queued for the next command boundary."]
        if external_id is not None:
            with self._external_sd_control(external_id) as printer:
                return self._send_live_command(printer, clean)
        with self._manual() as printer:
            lines = printer.send_command(clean)
            if word == "G28":
                lines += printer.send_command("M114")
            if word in {"G28", "M114"}:
                self._record_position_reply(lines)
            if word == "M851":
                self._update_z_offset(lines)
            if command_word(clean) == "M420" and (mesh := parse_bed_mesh(lines)):
                with self._condition:
                    self.bed_mesh = mesh
            self._log(f"{clean} → {' | '.join(lines)}")
            return lines

    def apply_live_tune(self, values: Mapping[str, float | int]) -> list[str]:
        commands = []
        for tune_field, value in values.items():
            template = {
                "speed_pct": "M220 S{}",
                "flow_pct": "M221 S{}",
                "fan_pct": "M106 S{}",
                "hotend_target": "M104 S{}",
                "bed_target": "M140 S{}",
                "babystep_z": "M290 Z{}",
                "linear_advance_k": "M900 K{}",
            }[tune_field]
            sent = template.format(
                round(value * 255 / 100) if tune_field == "fan_pct" else value
            )
            if tune_field == "babystep_z":
                with self._condition:
                    printing = self.state in {"printing", "paused", "sd_external"}
                if not printing:
                    with self._manual() as printer:
                        self._update_z_offset(printer.send_command("M851"))
                        offset = round(self.z_offset + value, 3)
                        sent = f"M851 Z{offset:.3f}"
                        printer.send_command(sent)
                        with self._condition:
                            self.z_offset = offset
                    commands.append(sent)
                    continue
            self.send_manual_gcode(sent)
            commands.append(sent)
            with self._condition:
                if tune_field in self.tune:
                    self.tune[tune_field] = value
        return commands

    def jog(self, axis: str, delta: float, feed: int) -> list[str]:
        axis = axis.upper()
        limit = 100 if axis == "E" else 25
        if (
            axis not in {"X", "Y", "Z", "E"}
            or not -limit <= delta <= limit
            or not 1 <= feed <= 3000
        ):
            raise OperatorError("Invalid jog axis, distance, or feed rate.", 400)
        with self._manual() as printer:
            if axis == "E":
                if printer.get_temperatures().hotend < 170:
                    raise ValueError(
                        "Heat the hotend to at least 170°C before extruding."
                    )
                send(printer, "G21", "M83")
            else:
                send(printer, "G21", "G91")
            try:
                lines = printer.send_command(f"G1 {axis}{delta:.3f} F{feed}")
            finally:
                send(printer, "G90", "M82", "M400")
            if axis != "E":
                with self._condition:
                    self.pos = {
                        **self.pos,
                        axis.lower(): self.pos[axis.lower()] + delta,
                    }
            return lines

    def refresh_mesh(self) -> BedMesh | None:
        with self._manual() as printer:
            mesh = parse_bed_mesh(printer.send_command("M420 V"))
            with self._condition:
                self.bed_mesh = mesh
            return mesh

    def start_autolevel(self) -> None:
        def action(printer: MarlinPrinter) -> None:
            send(
                printer,
                "G21",
                "M140 S60",
                "M104 S120",
                "M190 S60",
                "G28",
                "G29",
                "M500",
            )
            shutdown_heaters(printer)
            mesh = parse_bed_mesh(printer.send_command("M420 V"))
            with self._condition:
                self.bed_mesh = mesh

        self._action(action)

    def _update_z_offset(self, lines: list[str]) -> None:
        if match := re.search(r"\bZ\s*([+-]?\d+(?:\.\d+)?)", " ".join(lines)):
            with self._condition:
                self.z_offset = float(match[1])

    @staticmethod
    def _paper_position(printer: MarlinPrinter) -> None:
        send(
            printer,
            "G28",
            "M420 S1",
            "G90",
            "G1 Z10 F600",
            "G1 X110 Y110 F3000",
            "G1 Z0 F200",
            "M400",
        )

    def start_paper_test(self) -> None:
        def action(printer: MarlinPrinter) -> None:
            self._update_z_offset(printer.send_command("M851"))
            send(printer, "G21", "M140 S60", "M104 S120", "M190 S60")
            self._paper_position(printer)
            with self._condition:
                self._check_stopped()
                self.paper_test_active = True

        self._action(action)

    def step_paper_test(self, delta: float) -> None:
        if not -0.1 <= delta <= 0.1:
            raise OperatorError("Paper-test steps must be within ±0.1 mm.", 400)

        def action(printer: MarlinPrinter) -> None:
            offset = round(self.z_offset + delta, 3)
            send(printer, f"M851 Z{offset:.3f}")
            self._paper_position(printer)
            with self._condition:
                self.z_offset = offset

        self._action(action, paper=True)

    def finish_paper_test(self) -> None:
        def action(printer: MarlinPrinter) -> None:
            send(printer, "G90", "G1 Z15 F600", "M400")
            shutdown_heaters(printer)
            send(printer, "M500")
            with self._condition:
                self.paper_test_active = False

        self._action(action, paper=True)

    def run_filament_macro(self, operation: str) -> None:
        if operation not in {"load", "unload"}:
            raise OperatorError("Choose load or unload.", 400)

        def action(printer: MarlinPrinter) -> None:
            send(printer, "G21", "M109 S205", "M83")
            if operation == "load":
                send(printer, "G1 E45 F300", "G1 E15 F150")
            else:
                send(printer, "G1 E5 F200", "G1 E-60 F600")
            send(printer, "M400", "M82", "M104 S0")

        self._action(action)

    def run_pid(self, heater: str) -> None:
        if heater not in {"hotend", "bed"}:
            raise OperatorError("Choose hotend or bed.", 400)
        target = "E0 S205" if heater == "hotend" else "E-1 S60"

        def action(printer: MarlinPrinter) -> None:
            lines = printer.send_command(
                f"M303 {target} C8 U1", on_temp=self._record_temp
            )
            shutdown_heaters(printer)
            self._log(f"PID autotune: {' | '.join(lines)}")

        self._action(action)

    def run_dry_sweep(self) -> None:
        with self._condition:
            sweep = self.sweep
        self._action(lambda printer: execute_dry_sweep(printer, sweep))

    def update_options(self, changes: Mapping[str, bool]) -> dict[str, bool]:
        with self._condition:
            self.options = replace(self.options, **changes)
            return asdict(self.options)

    def update_sweep(self, changes: Mapping[str, float]) -> dict[str, float]:
        with self._condition:
            self.sweep = replace(self.sweep, **changes)
            return asdict(self.sweep)

    def register_ws_user(self, client: str, user: str) -> None:
        with self._condition:
            self._users[client] = user.strip()[:80] or "Guest"

    def unregister_ws_user(self, client: str) -> None:
        with self._condition:
            self._users.pop(client, None)

    def position_update(self, previous: dict[str, float]) -> dict[str, object] | None:
        with self._condition:
            if self.pos == previous:
                return None
            self._snapshot_sequence += 1
            return {
                "type": "position",
                "studio_id": self._studio_id,
                "sequence": self._snapshot_sequence,
                "pos": self.pos.copy(),
            }

    def snapshot(self) -> dict[str, object]:
        with self._condition:
            self._snapshot_sequence += 1
            job = self.active
            total = job.total_commands if job else 0
            elapsed = time.monotonic() - self.job_started_at if job else 0
            pct = min(100, 100 * self.sent_cmds / total) if total else 0
            sd = self.sd_progress
            upload_progress = None
            if self.state == "uploading":
                upload_total = max(
                    self.upload_total_lines,
                    total,
                )
                upload_sent = min(
                    max(0, self.upload_sent_lines),
                    upload_total,
                )
                pct = (
                    round(min(100, 100 * upload_sent / upload_total), 1)
                    if upload_total
                    else 0
                )
                upload_progress = {
                    "active": True,
                    "sent": upload_sent,
                    "total": upload_total,
                    "percent": pct,
                    "sent_bytes": self.upload_sent_bytes,
                    "total_bytes": self.upload_total_bytes,
                }
            recovered_layers = (
                self._sd_preview_positions
                if self.state == "sd_external" and self._sd_preview_id == self._sd_external_id
                else None
            )
            if sd is not None and sd.size and self.state != "uploading":
                # Marlin reports its read position, which can run ahead of queued moves.
                pct = (
                    min(99.9, 100 * sd.position / sd.size)
                    if self.state in {"printing", "sd_external"}
                    else (100 * sd.position / sd.size)
                )
            return {
                "studio_id": self._studio_id,
                "sequence": self._snapshot_sequence,
                "simulated": self.simulated,
                "printer": self.printer_profile.public_data(),
                "connection": self.connection_profile.public_data(),
                "state": self.state,
                "port": self._printer.port if self._printer else None,
                "firmware": self.firmware,
                "last_error": self.last_error,
                "print_mode": "sd" if self.use_sd else "usb",
                "can_change_print_mode": self._monitor_sd and self._thread is None
                and self.state in {"idle", "disconnected", "awaiting_clear", "sd_external"},
                "sd_card": self.sd_card,
                "reconnecting": (
                    self._reconnect_sd
                    or (self._auto_reconnect and bool(self.last_error))
                )
                and self.state in {"connecting", "disconnected"},
                "auto_reconnect": self._auto_reconnect,
                "sd_external": {
                    **asdict(sd),
                    "id": self._sd_external_id,
                    "paused": self._sd_external_paused,
                    "total_layers": len(recovered_layers) if recovered_layers is not None else None,
                    "current_layer": bisect_right(recovered_layers, sd.position)
                    if recovered_layers is not None else None,
                    "filament_mm": self._sd_preview_filament if recovered_layers is not None else None,
                }
                if self.state == "sd_external" and sd is not None
                else None,
                "can_detach": bool(
                    self._printer
                    and self._printer.sd_print_active
                    and self.state
                    in {
                        "printing",
                        "paused",
                        "sd_external",
                    }
                ),
                "clear_prompt": self.clear_prompt,
                "clear_id": self._bed_clear_id,
                "paper_test_active": self.paper_test_active,
                "can_cancel_operation": self.state == "calibrating"
                or (
                    self.state == "idle"
                    and self.paper_test_active
                    and self._thread is None
                ),
                "z_offset": self.z_offset,
                "pos": self.pos.copy(),
                "bed_mesh": self.bed_mesh,
                "tune": self.tune.copy(),
                "options": asdict(self.options),
                "sweep": asdict(self.sweep),
                "temps": self.temps.copy(),
                "temp_history": list(self.temp_history),
                "temp_age_s": round(time.monotonic() - self._temp_sample_time, 1)
                if self._temp_sample_time is not None
                else None,
                "logs": list(self.logs),
                "connected_users": sorted(set(self._users.values())),
                "connected_count": len(self._users),
                "active_job": job.public_data() if job else None,
                "can_cancel": self.state == "sd_external" or (
                    job is not None and (
                        self.state in {"printing", "paused"} or self._can_cancel_upload()
                    )
                ),
                "worker_running": self._thread is not None,
                "active_copy": job.completed_copies + 1 if job else 0,
                "sent_cmds": self.sent_cmds if job else 0,
                "total_cmds": total,
                "progress_pct": round(pct, 1),
                "upload_progress": upload_progress,
                "current_layer": self.current_layer if job else 0,
                "total_layers": job.total_layers if job else 0,
                "elapsed_s": round(elapsed, 1),
                "eta_s": round(elapsed * (100 - pct) / pct)
                if pct > 1 and elapsed > 5
                else None,
                "queue": [entry.public_data() for entry in self.queue],
                "history": [entry.public_data() for entry in self.history],
                "usb_stats": {
                    "in_flight": self._printer.in_flight_count if self._printer else 0,
                    "resends": self._printer.resend_count if self._printer else 0,
                    "cmds_per_sec": round(self.sent_cmds / elapsed, 1)
                    if elapsed
                    else 0,
                },
            }
