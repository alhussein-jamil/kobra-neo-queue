"""CLI entry point for kobra-queue."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from .gcode import parse_queue_args
from .marlin import MarlinError
from .printers import DEFAULT_PRINTER_ID, PrinterExtensionError
from .runner import (
    SweepConfig,
    check_printer,
    dry_sweep,
    run_explicit_queue,
    run_folder_queue,
)

GRIPPER_PARTS_REMAINING: list[tuple[str, int]] = [
    ("01a_winch_base_v3.gcode", 3),
    ("01b_winch_motor_clamp_v3.gcode", 3),
    ("02a_spool_body_v3.gcode", 3),
    ("02b_spool_cap_v3.gcode", 3),
    ("03_ceiling_anchor_v3.gcode", 3),
    ("04a_effector_deck_v31.gcode", 1),
    ("04b_electronics_lid_v3.gcode", 1),
    ("04c_gripper_dual_sg90_plate_v32.gcode", 1),
    ("05a_direct_arm_left_v32.gcode", 1),
    ("05b_direct_arm_right_v32.gcode", 1),
    ("06a_spork_tip_left_v3.gcode", 1),
    ("06b_spork_tip_right_v3.gcode", 1),
]


def _setup_logging(log_dir: Path, verbose: bool = False) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"kobra_queue_{stamp}.log"

    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(logging.Formatter(fmt, datefmt=datefmt))

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(fmt, datefmt=datefmt))

    root.addHandler(stream_handler)
    root.addHandler(file_handler)

    logging.getLogger(__name__).info("Logging to %s", log_path)
    return log_path


def _add_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--printer",
        default=DEFAULT_PRINTER_ID,
        help="Printer extension id (default: kobra-neo).",
    )
    parser.add_argument(
        "--connection",
        default="usb-serial",
        help="Connection extension id (default: usb-serial).",
    )
    parser.add_argument(
        "--port",
        default=None,
        help="Connection address or serial port. Auto-detects when omitted.",
    )
    parser.add_argument(
        "--baud",
        type=int,
        default=115200,
        help="Serial baud rate (default: 115200).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("logs"),
        help="Directory for timestamped log files (default: logs/).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )


def _add_sweep_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--eject-temp",
        type=float,
        default=28.0,
        help="Bed temperature (°C) to wait for before push-off sweep (default: 28.0).",
    )
    parser.add_argument(
        "--sweep-z",
        type=float,
        default=2.0,
        help="Z height (mm) for push-off sweep (default: 2.0).",
    )
    parser.add_argument(
        "--sweep-x",
        type=float,
        default=110.0,
        help="X position (mm) for push-off sweep (default: 110.0).",
    )
    parser.add_argument(
        "--sweep-y-back",
        type=float,
        default=215.0,
        help="Back Y position (mm) behind part before sweeping to Y=0 (default: 215.0).",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kobra-queue",
        description="Extensible print queue runner for supported 3D printer extensions.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser(
        "check", help="Verify COM port, M115 firmware info, and M105 temps."
    )
    _add_connection_args(p_check)

    p_dry = sub.add_parser(
        "dry-sweep",
        help="Home (G28) and run only the push-off sweep with heaters off.",
    )
    _add_connection_args(p_dry)
    _add_sweep_args(p_dry)

    p_run = sub.add_parser(
        "run",
        help="Run a print queue from explicit files (with optional xN repeats) or from queue/ folder.",
    )
    _add_connection_args(p_run)
    _add_sweep_args(p_run)
    p_run.add_argument(
        "--pipeline",
        action="store_true",
        help="Batch short moves when firmware supports numbered ACKs.",
    )
    p_run.add_argument(
        "files",
        nargs="*",
        help="Optional .gcode files with optional repeat counts (e.g. partA.gcode x3 partB.gcode x2). "
        "If omitted, drains --queue-dir.",
    )
    p_run.add_argument(
        "--queue-dir",
        type=Path,
        default=Path("queue"),
        help="Folder to pull .gcode files from when no files are passed (default: queue/).",
    )
    p_run.add_argument(
        "--done-dir",
        type=Path,
        default=Path("done"),
        help="Folder to move completed .gcode files into in folder mode (default: done/).",
    )
    p_run.add_argument(
        "--watch",
        action="store_true",
        help="In folder mode, keep waiting for new .gcode files instead of exiting when empty.",
    )
    p_run.add_argument(
        "--skip-final-eject",
        action="store_true",
        help="In explicit file mode, skip cooldown/push-off after the last job.",
    )

    p_web = sub.add_parser(
        "web",
        help="Launch the multi-user localhost 3D print monitor & control server.",
    )
    _add_connection_args(p_web)
    _add_sweep_args(p_web)
    transport = p_web.add_mutually_exclusive_group()
    transport.add_argument(
        "--usb-stream",
        action="store_true",
        help="Stream prints over USB instead of the printer SD card.",
    )
    transport.add_argument(
        "--pipeline",
        action="store_true",
        help="Stream prints over USB with batched moves when supported.",
    )
    p_web.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (default: 127.0.0.1). Set 0.0.0.0 for trusted LAN access.",
    )
    p_web.add_argument(
        "--web-port",
        type=int,
        default=8765,
        help="HTTP/WebSocket port (default: 8765).",
    )
    p_web.add_argument(
        "--simulate",
        action="store_true",
        help="Run the web studio with a virtual printer.",
    )
    p_web.add_argument(
        "--preload-gripper",
        action="store_true",
        help="Queue known gripper parts from sliced_gripper/.",
    )
    p_web.add_argument(
        "--auto-connect",
        action="store_true",
        dest="auto_connect",
        default=True,
        help="Retry printer connection automatically (default).",
    )
    p_web.add_argument(
        "--no-auto-connect",
        action="store_false",
        dest="auto_connect",
        help="Disable automatic printer connection retries.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.log_dir, verbose=args.verbose)
    logger = logging.getLogger(__name__)

    try:
        if args.command == "check":
            check_printer(
                port=args.port,
                baud=args.baud,
                printer_id=args.printer,
                connection_id=args.connection,
            )
            return 0

        sweep = SweepConfig(
            eject_temp=args.eject_temp,
            sweep_z=args.sweep_z,
            sweep_x=args.sweep_x,
            sweep_y_back=args.sweep_y_back,
        )

        if args.command == "dry-sweep":
            dry_sweep(
                port=args.port,
                baud=args.baud,
                sweep=sweep,
                printer_id=args.printer,
                connection_id=args.connection,
            )
            return 0

        if args.command == "run":
            if args.files:
                jobs = parse_queue_args(args.files)
                run_explicit_queue(
                    jobs=jobs,
                    port=args.port,
                    baud=args.baud,
                    sweep=sweep,
                    skip_final_eject=args.skip_final_eject,
                    pipeline=args.pipeline,
                    printer_id=args.printer,
                    connection_id=args.connection,
                )
            else:
                run_folder_queue(
                    queue_dir=args.queue_dir,
                    done_dir=args.done_dir,
                    port=args.port,
                    baud=args.baud,
                    sweep=sweep,
                    watch=args.watch,
                    pipeline=args.pipeline,
                    printer_id=args.printer,
                    connection_id=args.connection,
                )
            return 0

        if args.command == "web":
            import uvicorn

            from .connections import get_connection_profile
            from .marlin import MarlinPrinter
            from .printers import get_printer_profile
            from .server import PrinterManager, create_app
            from .simulator import SimulatedPrinter

            printer_profile = get_printer_profile(args.printer)
            connection_profile = get_connection_profile(args.connection)
            manager = PrinterManager(
                port=args.port,
                baud=args.baud,
                sweep=sweep,
                simulated=args.simulate,
                pipeline=args.pipeline,
                usb_stream=args.usb_stream,
                printer_factory=SimulatedPrinter if args.simulate else MarlinPrinter,
                printer_profile=printer_profile,
                connection_profile=connection_profile,
                upload_dir=Path("simulation_queue" if args.simulate else "queue"),
                sliced_dir=Path(
                    "simulation_queue/sliced" if args.simulate else "sliced_gripper"
                ),
            )
            if args.preload_gripper:
                for name, copies in GRIPPER_PARTS_REMAINING:
                    path = Path("sliced_gripper") / name
                    if path.is_file():
                        if args.simulate:
                            with path.open("rb") as file:
                                manager.upload(name, file, copies, "Gripper")
                        else:
                            manager.queue_file(name, copies, "Gripper")
            app = create_app(manager, auto_connect=args.auto_connect or args.simulate)
            logger.info(
                "Starting web UI on http://127.0.0.1:%d (bind %s)",
                args.web_port,
                args.host,
            )
            uvicorn.run(app, host=args.host, port=args.web_port, log_level="warning")
            return 0

        parser.print_help()
        return 2
    except KeyboardInterrupt:
        logger.warning("Exited cleanly after interrupt.")
        return 130
    except (OSError, ValueError, MarlinError, PrinterExtensionError) as exc:
        logger.error("%s", exc)
        return 1
