"""Transfer G-code to Marlin's onboard media and watch the firmware run it."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .gcode import validate_command
from .marlin import MarlinCommandError, MarlinError, MarlinPrinter

logger = logging.getLogger(__name__)

_POSITION = re.compile(r"SD printing byte\s+(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_FILE_OPENED = re.compile(r"File opened:\s*(\S+)\s+Size:\s*(\d+)", re.IGNORECASE)
_MEDIA_COMMANDS = {
    "M21",
    "M22",
    "M23",
    "M24",
    "M25",
    "M26",
    "M28",
    "M29",
    "M30",
    "M32",
    "M524",
    "M808",
    "M928",
}


@dataclass(frozen=True)
class SDPrint:
    position: int = 0
    size: int = 0
    filename: str = ""

    @property
    def paused(self) -> bool:
        return not self.size


@dataclass(frozen=True)
class SDFile:
    filename: str
    size: int
    line_ending_bytes: int


class SDUploadCancelled(Exception):
    """Stop writing a staged file before it starts printing."""


def sd_status(
    printer: MarlinPrinter, *, include_filename: bool = False
) -> SDPrint | None:
    lines = printer.send_command("M27")
    for line in lines:
        if match := _POSITION.search(line):
            position, size = map(int, match.groups())
            if size > 0 and 0 <= position <= size:
                try:
                    filename = _sd_filename(printer) if include_filename else ""
                except MarlinCommandError:
                    filename = ""
                return SDPrint(position, size, filename)
    if not any("not sd printing" in line.lower() for line in lines):
        raise MarlinCommandError("The firmware did not report SD print status.")
    # Some Marlin builds report a paused file as "Not SD printing".
    filename = _sd_filename(printer)
    return SDPrint(filename=filename) if filename else None


def _sd_filename(printer: MarlinPrinter) -> str:
    for line in printer.send_command("M27 C"):
        if "current file:" in line.lower():
            filename = line.split(":", 1)[1].strip()
            return "" if filename.lower() == "(no file)" else filename
    return ""


def card_ready(printer: MarlinPrinter) -> bool:
    """Mount and detect the card. Only call this when no SD job is open."""
    try:
        return any(
            re.search(r"\bSD card ok\b", line, re.IGNORECASE)
            for line in printer.send_command("M21")
        )
    except MarlinCommandError:
        return False


def delete_staged_file(printer: MarlinPrinter, filename: str) -> None:
    try:
        printer.send_command(f"M30 /{filename}")
    except MarlinCommandError as exc:
        logger.warning("Could not remove temporary SD file %s: %s", filename, exc)


def sd_print_footer(filename: str) -> tuple[str, ...]:
    return ("M400", "M104 S0", "M140 S0", "M107", f"M118 ForgeQueue finished {filename}")


def stage_print(
    printer: MarlinPrinter,
    commands: Iterable[str],
    *,
    batch: bool = False,
    on_written: Callable[[int, int, int], None] | None = None,
) -> SDFile:
    # A short name works on stock Marlin. A non-G-code extension keeps a partial
    # upload out of the printer's normal file browser.
    filename = f"FQ{uuid.uuid4().hex[:6].upper()}.TMP"
    message = f"ForgeQueue finished {filename}"
    if not any(
        line.removeprefix("echo:").strip() == "ForgeQueue SD"
        for line in printer.send_command("M118 ForgeQueue SD")
    ):
        raise MarlinCommandError(
            "The firmware did not acknowledge the SD completion message."
        )
    lines = printer.send_command(f"M28 /{filename}")
    if not any(
        "writing to file:" in line.lower() and filename in line.upper()
        for line in lines
    ):
        printer.send_command("M29")
        raise MarlinCommandError(
            "The printer could not open a file for writing on its SD card."
        )
    length = lines_written = 0

    def write(command: str) -> None:
        nonlocal length, lines_written
        printer.send_command(command)
        length += len(command)
        lines_written += 1

    def validated_commands() -> Iterable[str]:
        for command in commands:
            if command and (
                validate_command(command) in _MEDIA_COMMANDS
                or re.search(r"M29(?![0-9])", command, re.IGNORECASE)
                or "\\" in command
            ):
                raise ValueError(f"G-code is incompatible with SD transfer: {command}")
            yield command

    try:
        for index, command in enumerate(
            printer.write_sd_commands(validated_commands(), batch=batch), 1
        ):
            if command:
                length += len(command)
                lines_written += 1
            if on_written:
                on_written(index, length, lines_written)
        for command in sd_print_footer(filename):
            write(command)
    except (ValueError, MarlinCommandError, SDUploadCancelled):
        printer.send_command("M29")
        delete_staged_file(printer, filename)
        raise
    if not any(
        "done saving file" in line.lower() or "file saved" in line.lower()
        for line in printer.send_command("M29")
    ):
        raise MarlinError("The printer did not confirm that the SD file was saved.")
    for line in printer.send_command(f"M23 /{filename}"):
        if (match := _FILE_OPENED.search(line)) and match[1].lstrip(
            "/"
        ).upper() == filename:
            size = int(match[2])
            if size in (length + lines_written, length + 2 * lines_written):
                printer.sd_completion_message = message
                printer.sd_completed = False
                return SDFile(filename, size, (size - length) // lines_written)
    delete_staged_file(printer, filename)
    raise MarlinCommandError(
        "The printer could not verify the uploaded SD file. The print did not start."
    )
