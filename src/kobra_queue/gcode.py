"""G-code parsing, comment stripping, and queue argument helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

_REPEAT_TOKEN_RE = re.compile(r"^[xX*](\d+)$")
_INLINE_REPEAT_RE = re.compile(r"^(.+?)(?::(\d+)|\*(\d+))$")


@dataclass(frozen=True)
class GcodeAnalysis:
    """Summary of safety-relevant commands in a G-code file."""

    total_commands: int
    has_g28: bool
    ends_with_m84: bool


def strip_gcode_line(raw_line: str) -> str:
    """Remove Marlin comments (`;...`) and surrounding whitespace."""
    if ";" in raw_line:
        raw_line = raw_line.split(";", 1)[0]
    return raw_line.strip()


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
    has_g28 = False
    tail: list[str] = []

    for cmd in iter_gcode_commands(path):
        total += 1
        upper = cmd.upper()
        # Check command word (first whitespace-separated token)
        word = upper.split(None, 1)[0]
        if word == "G28":
            has_g28 = True
        tail.append(word)
        if len(tail) > 10:
            tail.pop(0)

    ends_with_m84 = any(w in ("M84", "M18") for w in tail)
    return GcodeAnalysis(
        total_commands=total,
        has_g28=has_g28,
        ends_with_m84=ends_with_m84,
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


_PARAM_RE = re.compile(r"([XYZE])(-?(?:\d+\.?\d*|\.\d+))", re.IGNORECASE)


def parse_gcode_preview(path: Path, max_total_segments: int = 45000) -> dict:
    """Parse a G-code file into layer-indexed 3D extrusion segments for web preview."""
    abs_xyz = True
    abs_e = False
    x = y = z = e_abs = 0.0

    # Group extruded segments by quantized Z height so start-gcode Z-lifts don't corrupt layers
    layer_map: dict[float, list[float]] = {}
    layer_cmd_end: dict[float, int] = {}
    cmd_idx = 0
    total_e = 0.0
    total_segs = 0

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            cmd = strip_gcode_line(raw)
            if not cmd:
                continue
            cmd_idx += 1
            parts = cmd.split(None, 1)
            word = parts[0].upper()

            if word == "G90":
                abs_xyz = True
                continue
            if word == "G91":
                abs_xyz = False
                continue
            if word == "M82":
                abs_e = True
                continue
            if word == "M83":
                abs_e = False
                continue
            if word == "G92":
                if len(parts) > 1:
                    for axis, val_s in _PARAM_RE.findall(parts[1]):
                        val = float(val_s)
                        ax = axis.upper()
                        if ax == "X":
                            x = val
                        elif ax == "Y":
                            y = val
                        elif ax == "Z":
                            z = val
                        elif ax == "E":
                            e_abs = val
                continue

            if word not in ("G0", "G1"):
                continue

            nx, ny, nz = x, y, z
            de = 0.0
            has_xy = False
            if len(parts) > 1:
                for axis, val_s in _PARAM_RE.findall(parts[1]):
                    val = float(val_s)
                    ax = axis.upper()
                    if ax == "X":
                        nx = val if abs_xyz else x + val
                        has_xy = True
                    elif ax == "Y":
                        ny = val if abs_xyz else y + val
                        has_xy = True
                    elif ax == "Z":
                        nz = val if abs_xyz else z + val
                    elif ax == "E":
                        if abs_e:
                            de = val - e_abs
                            e_abs = val
                        else:
                            de = val

            if de > 0 and has_xy and 0.0 < nz <= 250.0:
                total_e += de
                # Skip the front purge line (Y <= 6.5 on first few commands) from model bounds
                is_purge = cmd_idx < 60 and y <= 6.5 and ny <= 6.5
                if not is_purge:
                    lz = round(nz, 2)
                    segs = layer_map.setdefault(lz, [])
                    segs.extend((round(x, 2), round(y, 2), round(nx, 2), round(ny, 2)))
                    layer_cmd_end[lz] = cmd_idx
                    total_segs += 1
                    min_x = min(min_x, x, nx)
                    max_x = max(max_x, x, nx)
                    min_y = min(min_y, y, ny)
                    max_y = max(max_y, y, ny)
                    min_z = min(min_z, nz)
                    max_z = max(max_z, nz)

            x, y, z = nx, ny, nz

    sorted_zs = sorted(layer_map.keys())
    stride = max(1, total_segs // max_total_segments) if total_segs > max_total_segments else 1

    layers: list[dict] = []
    for lz in sorted_zs:
        segs = layer_map[lz]
        if stride > 1:
            decimated: list[float] = []
            for i in range(0, len(segs), 4 * stride):
                decimated.extend(segs[i : i + 4])
            segs = decimated
        layers.append(
            {
                "z": lz,
                "cmd_end": layer_cmd_end[lz],
                "segments": segs,
            }
        )

    if not layers:
        min_x = min_y = min_z = 0.0
        max_x = max_y = max_z = 0.0

    return {
        "filename": path.name,
        "total_commands": cmd_idx,
        "total_layers": len(layers),
        "estimated_filament_mm": round(total_e, 1),
        "bounds": {
            "min_x": round(min_x, 2),
            "max_x": round(max_x, 2),
            "min_y": round(min_y, 2),
            "max_y": round(max_y, 2),
            "min_z": round(min_z, 2),
            "max_z": round(max_z, 2),
        },
        "layers": layers,
    }
