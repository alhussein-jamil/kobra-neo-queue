"""G-code parsing, comment stripping, and queue argument helpers."""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

_REPEAT_TOKEN_RE = re.compile(r"^[xX*](\d+)$")
_PAREN_COMMENT_RE = re.compile(r"\([^()]*\)")
_INLINE_REPEAT_RE = re.compile(r"^(.+?)(?::(\d+)|\*(\d+))$")


@dataclass(frozen=True)
class GcodeAnalysis:
    """Summary of safety-relevant commands in a G-code file."""

    total_commands: int
    has_g28: bool
    ends_with_m84: bool


class GcodePreviewLayer(TypedDict):
    z: float
    segments: list[float]
    cmd_end: int


class GcodePreviewBounds(TypedDict):
    min_x: float
    max_x: float
    min_y: float
    max_y: float
    min_z: float
    max_z: float


class GcodePreview(TypedDict):
    filename: str
    total_commands: int
    total_layers: int
    estimated_filament_mm: float
    bounds: GcodePreviewBounds
    layers: list[GcodePreviewLayer]


class _GcodePreviewLayerInternal(TypedDict):
    z: float
    segments: list[tuple[int, tuple[float, ...]]]
    cmd_end: int


def strip_gcode_line(raw_line: str) -> str:
    """Remove Marlin comments (`;...`) and surrounding whitespace."""
    return (
        _PAREN_COMMENT_RE.sub("", raw_line)
        .partition(";")[0]
        .strip()
        .lstrip("\ufeff")
        .strip()
    )


def iter_gcode_commands(path: Path) -> Iterator[str]:
    """Yield cleaned, non-empty G-code commands from a file."""
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            cmd = strip_gcode_line(line)
            if cmd:
                yield cmd


def analyze_gcode(path: Path) -> GcodeAnalysis:
    """Inspect a G-code file for G28 homing and trailing M84/M18 motor disable."""
    total = 0
    homes_before_motion = False
    seen_motion = False
    tail: deque[str] = deque(maxlen=10)
    for cmd in iter_gcode_commands(path):
        total += 1
        word = validate_command(cmd)
        if word == "G28" and not seen_motion and not cmd[len(word) :].strip():
            homes_before_motion = True
        if word in {"G0", "G1", "G2", "G3", "G5"}:
            seen_motion = True
        tail.append(word)
    return GcodeAnalysis(
        total, homes_before_motion, any(word in {"M84", "M18"} for word in tail)
    )


def parse_queue_args(tokens: Sequence[str]) -> list[tuple[Path, int]]:
    """Parse CLI file tokens with optional repeat counts.

    Supports:
      - `partA.gcode x3 partB.gcode x2`
      - `partA.gcode:3` or `partA.gcode*3`
      - `partA.gcode partB.gcode`
    """
    items: list[tuple[Path, int]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        m_repeat = _REPEAT_TOKEN_RE.match(tok)
        if m_repeat:
            if not items:
                raise ValueError(f"Repeat modifier '{tok}' must follow a .gcode file.")
            count = int(m_repeat.group(1))
            if count < 1:
                raise ValueError(f"Repeat count must be >= 1, got '{tok}'.")
            prev_path, _ = items[-1]
            items[-1] = (prev_path, count)
            i += 1
            continue

        m_inline = _INLINE_REPEAT_RE.match(tok)
        if m_inline and not Path(tok).exists():
            file_str = m_inline.group(1)
            count = int(m_inline.group(2) or m_inline.group(3))
            if count < 1:
                raise ValueError(f"Repeat count must be >= 1 in '{tok}'.")
            items.append((Path(file_str), count))
            i += 1
            continue

        items.append((Path(tok), 1))
        i += 1

    return items


_COMMAND_RE = re.compile(r"^([GMT])\s*(\d+)(\.\d+)?", re.IGNORECASE | re.ASCII)
_PARAM_RE = re.compile(
    r"([XYZE])\s*([+-]?(?:\d+\.?\d*|\.\d+))", re.IGNORECASE | re.ASCII
)


def validate_command(command: str) -> str:
    word = command_word(command)
    if (
        not word
        or word in {"M110", "M112", "M999"}
        or any(char in command for char in "\n\r*\0")
    ):
        raise ValueError(f"Invalid or reserved G-code command: {command[:100]!r}")
    # Stock Marlin commonly keeps 96 bytes per command, including framing.
    if not command.isascii() or len(command) > 80:
        raise ValueError("G-code command must be ASCII and at most 80 characters.")
    return word


def command_word(command: str) -> str:
    match = _COMMAND_RE.match(command)
    return f"{match[1].upper()}{int(match[2])}{match[3] or ''}" if match else ""


@dataclass
class MotionState:
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    e: float = 0.0
    relative: bool = False
    relative_e: bool = False
    scale: float = 1.0

    def apply(self, command: str) -> bool:
        word = command_word(command)
        if word in {"G20", "G21"}:
            self.scale = 25.4 if word == "G20" else 1.0
        if word in {"G90", "G91"}:
            self.relative = self.relative_e = word == "G91"
        if word in {"M82", "M83"}:
            self.relative_e = word == "M83"
        if word not in {"G0", "G1", "G2", "G3", "G5", "G92"}:
            return False
        for axis, value in _PARAM_RE.findall(command):
            name = axis.lower()
            position = float(value) * self.scale
            relative = self.relative_e if name == "e" else self.relative
            if relative and word != "G92":
                position += getattr(self, name)
            if not math.isfinite(position):
                raise ValueError(f"Nonfinite G-code coordinate: {value}")
            setattr(self, name, position)
        return True


def parse_gcode_preview(path: Path, max_total_segments: int = 45000) -> GcodePreview:
    """Summarize extruding moves and sample at most max_total_segments for display."""
    if max_total_segments < 1:
        raise ValueError("Preview segment limit must be positive.")
    motion = MotionState()
    layers: dict[float, _GcodePreviewLayerInternal] = {}
    total_commands = total_segments = 0
    stride = 1
    filament = 0.0
    bounds: dict[str, float] = {
        f"{kind}_{axis}": value
        for kind, value in (("min", math.inf), ("max", -math.inf))
        for axis in "xyz"
    }
    for total_commands, command in enumerate(iter_gcode_commands(path), 1):
        x, y, e = motion.x, motion.y, motion.e
        word = validate_command(command)
        motion.apply(command)
        if word not in {"G0", "G1", "G2", "G3", "G5"}:
            continue
        extruded = motion.e - e
        if extruded <= 0 or (motion.x, motion.y) == (x, y):
            continue
        filament += extruded
        if not 0 < motion.z <= 250 or (total_commands < 60 and max(y, motion.y) <= 6.5):
            continue
        z = round(motion.z, 2)
        layer = layers.setdefault(z, {"z": z, "segments": [], "cmd_end": 0})
        layer["cmd_end"] = total_commands
        for axis, start, end in (("x", x, motion.x), ("y", y, motion.y), ("z", z, z)):
            bounds[f"min_{axis}"] = min(bounds[f"min_{axis}"], start, end)
            bounds[f"max_{axis}"] = max(bounds[f"max_{axis}"], start, end)
        total_segments += 1
        # Keep a uniform sample without storing all extruding moves.
        if total_segments // stride > max_total_segments:
            stride *= 2
            for entry in layers.values():
                entry["segments"] = [
                    segment for segment in entry["segments"] if segment[0] % stride == 0
                ]
        if total_segments % stride == 0:
            layer["segments"].append(
                (total_segments, tuple(round(v, 2) for v in (x, y, motion.x, motion.y)))
            )
    output_layers: list[GcodePreviewLayer] = []
    for z in sorted(layers):
        layer = layers[z]
        output_layers.append(
            {
                "z": layer["z"],
                "segments": [
                    value
                    for _, segment in layer["segments"]
                    if segment
                    for value in segment
                ],
                "cmd_end": layer["cmd_end"],
            }
        )
    return {
        "filename": path.name,
        "total_commands": total_commands,
        "total_layers": len(layers),
        "estimated_filament_mm": round(filament, 1),
        "bounds": GcodePreviewBounds(
            min_x=round(bounds["min_x"], 2) if layers else 0.0,
            max_x=round(bounds["max_x"], 2) if layers else 0.0,
            min_y=round(bounds["min_y"], 2) if layers else 0.0,
            max_y=round(bounds["max_y"], 2) if layers else 0.0,
            min_z=round(bounds["min_z"], 2) if layers else 0.0,
            max_z=round(bounds["max_z"], 2) if layers else 0.0,
        ),
        "layers": output_layers,
    }
