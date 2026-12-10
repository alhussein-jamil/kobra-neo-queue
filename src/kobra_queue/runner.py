"""Queue orchestration, cooldown/ejection sequence, and safe test modes."""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from .gcode import GcodeAnalysis, analyze_gcode, iter_gcode_commands
from .marlin import MarlinError, MarlinPrinter, find_ch340_port
from .power import prevent_windows_sleep

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SweepConfig:
    """Parameters for automated cooldown and gantry push-off."""

    eject_temp: float = 28.0
    sweep_z: float = 2.0
    sweep_x: float = 110.0
    sweep_y_back: float = 215.0
    poll_interval: float = 5.0


def _resolve_port(port: Optional[str]) -> str:
    return port if port else find_ch340_port()


def check_printer(port: Optional[str] = None, baud: int = 115200) -> None:
    """Verify COM port, Marlin M115 firmware info, and M105 temperatures."""
    resolved = _resolve_port(port)
    with MarlinPrinter(resolved, baud=baud) as printer:
        fw_lines = printer.get_firmware_info()
        logger.info("=== Firmware Info (M115) ===")
        for line in fw_lines:
            logger.info("  %s", line)
        temps = printer.get_temperatures()
        logger.info(
            "=== Temperatures (M105) === Hotend: %.2f°C (target %.2f°C) | Bed: %.2f°C (target %.2f°C)",
            temps.hotend,
            temps.hotend_target,
            temps.bed,
            temps.bed_target,
        )


def dry_sweep(
    port: Optional[str] = None,
    baud: int = 115200,
    sweep: SweepConfig = SweepConfig(),
) -> None:
    """Home and run only the push-off sweep with heaters off to verify clearance."""
    resolved = _resolve_port(port)
    with MarlinPrinter(resolved, baud=baud) as printer:
        try:
            logger.info("Starting DRY-SWEEP mode (heaters OFF, sweep Z=%.2f mm)...", sweep.sweep_z)
            printer.send_command("M104 S0")
            printer.send_command("M140 S0")
            printer.send_command("M107")
            logger.info("Homing axes (G28)...")
            printer.send_command("G28")
            printer.send_command("M400")

            _execute_push_off_sweep(printer, sweep)
            logger.info("Dry-sweep complete.")
        except KeyboardInterrupt:
            logger.warning("Dry-sweep interrupted by user (Ctrl+C).")
            printer.emergency_stop()
            raise


def _execute_push_off_sweep(printer: MarlinPrinter, sweep: SweepConfig) -> None:
    """Move behind part, drop to sweep_z, retract bed to push part off, lift clear."""
    logger.info(
        "Executing push-off sweep (X=%.1f, Y=%.1f -> Y=0 at Z=%.2f mm)...",
        sweep.sweep_x,
        sweep.sweep_y_back,
        sweep.sweep_z,
    )
    commands = [
        "G90",
        f"G1 X{sweep.sweep_x:.2f} Y{sweep.sweep_y_back:.2f} F3000",
        f"G1 Z{sweep.sweep_z:.2f} F600",
        "G1 Y0 F1200",
        "G1 Z30 F600",
        "M400",
    ]
    for cmd in commands:
        printer.send_command(cmd)


def cooldown_and_eject(printer: MarlinPrinter, sweep: SweepConfig) -> None:
    """Retract, cool bed to eject_temp with 100% fan, then push part off bed."""
    logger.info("Starting post-print cooldown & ejection sequence...")
    for cmd in ("G91", "G1 E-2 F1800", "G1 Z10 F600", "G90"):
        printer.send_command(cmd)

    printer.send_command("M104 S0")
    printer.send_command("M140 S0")
    printer.send_command("M106 S255")

    logger.info(
        "Waiting for bed temperature <= %.1f°C (polling M105 every %.0fs)...",
        sweep.eject_temp,
        sweep.poll_interval,
    )
    while True:
        temps = printer.get_temperatures()
        logger.info(
            "Cooldown: Bed %.2f°C / target <= %.1f°C | Hotend %.2f°C",
            temps.bed,
            sweep.eject_temp,
            temps.hotend,
        )
        if temps.bed <= sweep.eject_temp:
            logger.info("Bed cooled to %.2f°C (<= %.1f°C).", temps.bed, sweep.eject_temp)
            break
        time.sleep(sweep.poll_interval)

    printer.send_command("M107")
    _execute_push_off_sweep(printer, sweep)
    logger.info("Cooldown & ejection sequence complete.")


def _stream_gcode_file(
    printer: MarlinPrinter,
    gcode_path: Path,
    analysis: GcodeAnalysis,
    prev_ended_with_m84: bool,
) -> None:
    """Stream a single G-code file to Marlin with safety checks and progress logs."""
    if not analysis.has_g28:
        if prev_ended_with_m84:
            logger.warning(
                "Previous job ended with M84/M18 and '%s' has no G28; homing safely before start.",
                gcode_path.name,
            )
        else:
            logger.warning(
                "'%s' does not contain G28; homing safely before start.",
                gcode_path.name,
            )
        printer.send_command("G28")
        printer.send_command("G90")
        printer.send_command("M400")

    total = max(analysis.total_commands, 1)
    next_pct = 10
    started = time.monotonic()

    def _on_sent(sent: int) -> None:
        nonlocal next_pct
        pct = int((sent * 100) / total)
        if pct >= next_pct:
            elapsed = time.monotonic() - started
            logger.info(
                "Progress [%s]: %d%% (%d/%d commands, %.0fs elapsed)",
                gcode_path.name,
                pct,
                sent,
                total,
                elapsed,
            )
            next_pct += 10

    logger.info("Streaming '%s' (%d commands)...", gcode_path.name, analysis.total_commands)
    printer.stream_commands(iter_gcode_commands(gcode_path), on_sent=_on_sent)

    printer.send_command("M400")
    elapsed = time.monotonic() - started
    logger.info("Finished '%s' in %.1fs.", gcode_path.name, elapsed)


def _move_to_done(src: Path, done_dir: Path) -> Path:
    done_dir.mkdir(parents=True, exist_ok=True)
    dest = done_dir / src.name
    if dest.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = done_dir / f"{src.stem}_{stamp}{src.suffix}"
    shutil.move(str(src), str(dest))
    logger.info("Moved '%s' -> '%s'", src.name, dest)
    return dest


def _list_queue_files(queue_dir: Path) -> list[Path]:
    if not queue_dir.exists():
        return []
    files = [
        p
        for p in queue_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".gcode"
    ]
    return sorted(files, key=lambda p: p.name.lower())


def run_explicit_queue(
    jobs: Sequence[tuple[Path, int]],
    port: Optional[str] = None,
    baud: int = 115200,
    sweep: SweepConfig = SweepConfig(),
    skip_final_eject: bool = False,
) -> None:
    """Run an explicit list of (gcode_path, repeat_count) jobs."""
    expanded: list[tuple[Path, int, int]] = []
    for path, count in jobs:
        if not path.is_file():
            raise FileNotFoundError(f"G-code file not found: {path}")
        for idx in range(1, count + 1):
            expanded.append((path, idx, count))

    if not expanded:
        logger.info("No jobs in queue.")
        return

    resolved = _resolve_port(port)
    total_jobs = len(expanded)
    logger.info("Starting explicit queue (%d total print job(s)) on %s.", total_jobs, resolved)

    with prevent_windows_sleep():
        with MarlinPrinter(resolved, baud=baud) as printer:
            prev_ended_with_m84 = False
            try:
                for job_idx, (path, rep_idx, rep_total) in enumerate(expanded, start=1):
                    logger.info(
                        "=== Job %d/%d: %s (copy %d/%d) ===",
                        job_idx,
                        total_jobs,
                        path.name,
                        rep_idx,
                        rep_total,
                    )
                    analysis = analyze_gcode(path)
                    _stream_gcode_file(printer, path, analysis, prev_ended_with_m84)
                    prev_ended_with_m84 = analysis.ends_with_m84

                    is_last = job_idx == total_jobs
                    if is_last and skip_final_eject:
                        logger.info("Skipping final ejection (--skip-final-eject).")
                        printer.send_command("M104 S0")
                        printer.send_command("M140 S0")
                    else:
                        cooldown_and_eject(printer, sweep)
                logger.info("All %d queued print job(s) completed!", total_jobs)
            except KeyboardInterrupt:
                logger.warning("Queue interrupted by user (Ctrl+C).")
                printer.emergency_stop()
                raise
            except MarlinError:
                logger.exception("Fatal printer error during queue.")
                printer.emergency_stop()
                raise


def run_folder_queue(
    queue_dir: Path,
    done_dir: Path,
    port: Optional[str] = None,
    baud: int = 115200,
    sweep: SweepConfig = SweepConfig(),
    watch: bool = False,
    watch_interval: float = 5.0,
) -> None:
    """Continuously drain .gcode files from queue_dir and move finished ones to done_dir."""
    queue_dir.mkdir(parents=True, exist_ok=True)
    done_dir.mkdir(parents=True, exist_ok=True)

    initial = _list_queue_files(queue_dir)
    if not initial and not watch:
        logger.info("Queue folder '%s' is empty. Drop .gcode files there or pass file paths.", queue_dir)
        return

    resolved = _resolve_port(port)
    logger.info(
        "Starting folder queue on %s (queue='%s', done='%s', watch=%s).",
        resolved,
        queue_dir,
        done_dir,
        watch,
    )

    with prevent_windows_sleep():
        with MarlinPrinter(resolved, baud=baud) as printer:
            prev_ended_with_m84 = False
            completed = 0
            try:
                while True:
                    files = _list_queue_files(queue_dir)
                    if not files:
                        if not watch:
                            break
                        logger.info("Queue empty; watching '%s' for new .gcode files...", queue_dir)
                        while not files:
                            time.sleep(watch_interval)
                            files = _list_queue_files(queue_dir)

                    current = files[0]
                    completed += 1
                    logger.info(
                        "=== Folder Job #%d: %s (%d remaining in queue) ===",
                        completed,
                        current.name,
                        len(files) - 1,
                    )
                    analysis = analyze_gcode(current)
                    _stream_gcode_file(printer, current, analysis, prev_ended_with_m84)
                    prev_ended_with_m84 = analysis.ends_with_m84

                    cooldown_and_eject(printer, sweep)
                    _move_to_done(current, done_dir)

                logger.info("Folder queue finished (%d job(s) completed).", completed)
            except KeyboardInterrupt:
                logger.warning("Folder queue interrupted by user (Ctrl+C).")
                printer.emergency_stop()
                raise
            except MarlinError:
                logger.exception("Fatal printer error during folder queue.")
                printer.emergency_stop()
                raise
