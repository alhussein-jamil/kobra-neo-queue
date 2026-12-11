"""Shared print workflow and headless queue entry points."""

from __future__ import annotations

import logging
import math
import shutil
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from .connections import DEFAULT_CONNECTION_ID, get_connection_profile
from .gcode import analyze_gcode, command_word, iter_gcode_commands
from .marlin import MarlinCommandError, MarlinPrinter, Temperatures
from .power import prevent_windows_sleep
from .printers import DEFAULT_PRINTER_ID, get_printer_profile
from .sd import SDFile, sd_print_footer, stage_print

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SweepConfig:
    eject_temp: float = 28.0
    sweep_z: float = 2.0
    sweep_x: float = 110.0
    sweep_y_back: float = 215.0
    poll_interval: float = 5.0

    def __post_init__(self) -> None:
        for name, low, high in (
            ("eject_temp", 0, 60),
            ("sweep_z", 0.1, 30),
            ("sweep_x", 0, 220),
            ("sweep_y_back", 1, 220),
            ("poll_interval", 0.1, 60),
        ):
            value = getattr(self, name)
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{name} must be between {low} and {high}.")


def send(printer: MarlinPrinter, *commands: str) -> None:
    for command in commands:
        printer.send_command(command)


def shutdown_heaters(printer: MarlinPrinter) -> None:
    send(printer, "M104 S0", "M140 S0")


def check_printer(
    port: str | None = None,
    baud: int = 115200,
    printer_id: str = DEFAULT_PRINTER_ID,
    connection_id: str = DEFAULT_CONNECTION_ID,
) -> None:
    profile = get_printer_profile(printer_id)
    if connection_id not in profile.connection_ids:
        raise ValueError(
            f"{profile.name} does not support connection '{connection_id}'."
        )
    connection = get_connection_profile(connection_id)
    with connection.factory(
        connection.resolve_address(port),
        baud=baud,
    ) as printer:
        for line in printer.get_firmware_info():
            logger.info("%s", line)
        logger.info("Temperatures: %s", printer.get_temperatures())


def _execute_push_off_sweep(printer: MarlinPrinter, sweep: SweepConfig) -> None:
    send(
        printer,
        "G21",
        "G90",
        f"G1 X{sweep.sweep_x:.2f} Y{sweep.sweep_y_back:.2f} F3000",
        f"G1 Z{sweep.sweep_z:.2f} F600",
        "G1 Y0 F1200",
        "G1 Z30 F600",
        "M400",
    )


def execute_dry_sweep(printer: MarlinPrinter, sweep: SweepConfig) -> None:
    shutdown_heaters(printer)
    send(printer, "M107", "G21", "G28", "G90", "G1 Z15 F600", "M400")
    _execute_push_off_sweep(printer, sweep)


def dry_sweep(
    port: str | None = None,
    baud: int = 115200,
    sweep: SweepConfig = SweepConfig(),
    printer_id: str = DEFAULT_PRINTER_ID,
    connection_id: str = DEFAULT_CONNECTION_ID,
) -> None:
    profile = get_printer_profile(printer_id)
    if connection_id not in profile.connection_ids:
        raise ValueError(
            f"{profile.name} does not support connection '{connection_id}'."
        )
    connection = get_connection_profile(connection_id)
    with connection.factory(
        connection.resolve_address(port),
        baud=baud,
    ) as printer:
        try:
            execute_dry_sweep(printer, sweep)
        except BaseException:
            stop_after_failure(printer)
            raise


def filter_gcode_for_options(
    commands: Iterable[str], recalibrate_g29: bool
) -> Iterable[str]:
    for command in commands:
        yield (
            "M420 S1"
            if command_word(command) == "G29" and not recalibrate_g29
            else command
        )


def print_file(
    printer: MarlinPrinter,
    path: Path,
    *,
    prepare_for_park: bool = True,
    recalibrate_g29: bool = True,
    before_send: Callable[[], None] | None = None,
    on_sent: Callable[[int], None] | None = None,
    on_temp: Callable[[Temperatures], None] | None = None,
    on_pos: Callable[[float, float, float], None] | None = None,
) -> None:
    analysis = analyze_gcode(path)
    if not analysis.total_commands:
        raise ValueError(f"No G-code commands in {path.name}.")
    if before_send:
        before_send()
    # Establish a baseline independent of the preceding file or a manual jog.
    send(printer, *_print_setup(analysis.has_g28))
    commands = _file_commands(path, recalibrate_g29, prepare_for_park)
    printer.stream_commands(
        commands,
        on_sent=on_sent,
        on_temp=on_temp,
        on_pos=on_pos,
        before_send=before_send,
    )
    if before_send:
        before_send()
    printer.send_command("M400")


def _print_setup(has_g28: bool) -> tuple[str, ...]:
    return ("G21", "G90", "M82") if has_g28 else ("G21", "G90", "M82", "G28", "M400")


def _file_commands(
    path: Path, recalibrate_g29: bool, prepare_for_park: bool
) -> Iterable[str]:
    commands = filter_gcode_for_options(iter_gcode_commands(path), recalibrate_g29)
    for command in commands:
        # Keep axes referenced until the shared parking/ejection workflow finishes.
        yield (
            ""
            if prepare_for_park and command_word(command) in {"M18", "M84"}
            else command
        )


def stage_print_file(
    printer: MarlinPrinter,
    path: Path,
    *,
    prepare_for_park: bool = True,
    recalibrate_g29: bool = True,
    batch: bool = False,
    on_written: Callable[[int, int, int], None] | None = None,
) -> SDFile:
    analysis = analyze_gcode(path)
    if not analysis.total_commands:
        raise ValueError(f"No G-code commands in {path.name}.")
    setup = _print_setup(analysis.has_g28)

    def progress(index: int, length: int, lines: int) -> None:
        if on_written is not None and index > len(setup):
            on_written(index - len(setup), length, lines)

    return stage_print(
        printer,
        chain(setup, _file_commands(path, recalibrate_g29, prepare_for_park)),
        batch=batch,
        on_written=progress,
    )


def recover_sd_layer_positions(
    path: Path, filename: str, size: int, layer_ends: list[int]
) -> tuple[int, ...] | None:
    setup = _print_setup(analyze_gcode(path).has_g28)
    footer = sd_print_footer(filename)
    candidates = set()
    for recalibrate_g29 in (False, True):
        length = sum(map(len, setup))
        lines = len(setup)
        offsets: list[tuple[int, int]] = []
        for index, command in enumerate(_file_commands(path, recalibrate_g29, True), 1):
            if command:
                length += len(command)
                lines += 1
            while len(offsets) < len(layer_ends) and index >= layer_ends[len(offsets)]:
                offsets.append((length, lines))
        length += sum(map(len, footer))
        lines += len(footer)
        for newline in (1, 2):
            if length + newline * lines == size:
                candidates.add(tuple(length + newline * lines for length, lines in offsets))
    return candidates.pop() if len(candidates) == 1 else None


def park_after_print(
    printer: MarlinPrinter, sweep: SweepConfig, *, auto_push: bool
) -> None:
    temperature = printer.get_temperatures()
    shutdown_heaters(printer)
    printer.send_command("G21")
    if temperature.hotend >= 170:
        send(printer, "M83", "G1 E-2 F1800")
    send(printer, "G91", "G1 Z15 F600", "G90", "M82")
    if auto_push:
        printer.send_command("M106 S255")
    else:
        send(printer, "M107", f"G1 Y{sweep.sweep_y_back:.2f} F3000", "M400")
        for command in ("M117 Remove part!", "M300 S1500 P250", "M300 S2000 P250"):
            try:
                printer.send_command(command)
            except MarlinCommandError as exc:
                logger.debug("%s: %s", command, exc)


def cooldown_and_eject(
    printer: MarlinPrinter,
    sweep: SweepConfig,
    *,
    wait: Callable[[float], object] = time.sleep,
    on_temp: Callable[[Temperatures], None] | None = None,
    before_eject: Callable[[], None] | None = None,
    skip: Callable[[], bool] | None = None,
) -> None:
    park_after_print(printer, sweep, auto_push=True)
    wait_for_cooling(printer, sweep, wait=wait, on_temp=on_temp, skip=skip)
    if before_eject:
        before_eject()
    printer.send_command("M107")
    _execute_push_off_sweep(printer, sweep)


def wait_for_cooling(
    printer: MarlinPrinter,
    sweep: SweepConfig,
    *,
    wait: Callable[[float], object],
    on_temp: Callable[[Temperatures], None] | None = None,
    skip: Callable[[], bool] | None = None,
) -> None:
    deadline = time.monotonic() + 3600
    while True:
        temperatures = printer.get_temperatures()
        if on_temp:
            on_temp(temperatures)
        if temperatures.bed <= sweep.eject_temp or (skip is not None and skip()):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                "Bed did not reach the cooling threshold within one hour."
            )
        wait(sweep.poll_interval)


def stop_after_failure(printer: MarlinPrinter) -> None:
    try:
        printer.emergency_stop()
    except (OSError, RuntimeError) as exc:
        logger.error("Could not send M112: %s", exc)


def _run_jobs(
    jobs: Iterator[tuple[Path, bool]],
    port: str | None,
    baud: int,
    sweep: SweepConfig,
    done_dir: Path | None = None,
    *,
    pipeline: bool = False,
    printer_id: str = DEFAULT_PRINTER_ID,
    connection_id: str = DEFAULT_CONNECTION_ID,
) -> None:
    first = next(jobs, None)
    if first is None:
        logger.info("Queue is empty.")
        return
    profile = get_printer_profile(printer_id)
    if connection_id not in profile.connection_ids:
        raise ValueError(
            f"{profile.name} does not support connection '{connection_id}'."
        )
    connection = get_connection_profile(connection_id)
    with (
        prevent_windows_sleep(),
        connection.factory(
            connection.resolve_address(port),
            baud=baud,
            pipeline=pipeline,
        ) as printer,
    ):
        try:
            for path, eject in chain((first,), jobs):
                logger.info("Printing %s", path.name)
                print_file(printer, path, prepare_for_park=eject)
                if eject:
                    cooldown_and_eject(printer, sweep)
                else:
                    shutdown_heaters(printer)
                    printer.send_command("M107")
                if done_dir is not None:
                    dest = done_dir / path.name
                    if dest.exists():
                        dest = done_dir / f"{path.stem}_{uuid.uuid4().hex}{path.suffix}"
                    shutil.move(str(path), str(dest))
                logger.info("Finished %s", path.name)
        except BaseException:
            stop_after_failure(printer)
            raise


def run_explicit_queue(
    jobs: Sequence[tuple[Path, int]],
    port: str | None = None,
    baud: int = 115200,
    sweep: SweepConfig = SweepConfig(),
    skip_final_eject: bool = False,
    *,
    pipeline: bool = False,
    printer_id: str = DEFAULT_PRINTER_ID,
    connection_id: str = DEFAULT_CONNECTION_ID,
) -> None:
    for path, count in jobs:
        if not path.is_file():
            raise FileNotFoundError(f"G-code file not found: {path}")
        if count < 1:
            raise ValueError("Repeat count must be positive.")
    total = sum(count for _, count in jobs)
    copies = (path for path, count in jobs for _ in range(count))
    _run_jobs(
        (
            (path, not (skip_final_eject and index == total))
            for index, path in enumerate(copies, 1)
        ),
        port,
        baud,
        sweep,
        pipeline=pipeline,
        printer_id=printer_id,
        connection_id=connection_id,
    )


def run_folder_queue(
    queue_dir: Path,
    done_dir: Path,
    port: str | None = None,
    baud: int = 115200,
    sweep: SweepConfig = SweepConfig(),
    watch: bool = False,
    watch_interval: float = 5.0,
    *,
    pipeline: bool = False,
    printer_id: str = DEFAULT_PRINTER_ID,
    connection_id: str = DEFAULT_CONNECTION_ID,
) -> None:
    if queue_dir.resolve() == done_dir.resolve():
        raise ValueError("Queue and done directories must be different.")
    queue_dir.mkdir(parents=True, exist_ok=True)
    done_dir.mkdir(parents=True, exist_ok=True)

    def jobs() -> Iterable[tuple[Path, bool]]:
        while True:
            files = sorted(
                (
                    path
                    for path in queue_dir.iterdir()
                    if path.suffix.lower() == ".gcode" and path.is_file()
                ),
                key=lambda path: path.name.casefold(),
            )
            if files:
                yield files[0], True
            elif watch:
                time.sleep(watch_interval)
            else:
                return

    _run_jobs(
        iter(jobs()),
        port,
        baud,
        sweep,
        done_dir,
        pipeline=pipeline,
        printer_id=printer_id,
        connection_id=connection_id,
    )
