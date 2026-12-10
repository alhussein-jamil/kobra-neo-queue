"""Unit tests for G-code parsing, queue args, and Marlin protocol helpers."""

from __future__ import annotations

from pathlib import Path

from kobra_queue.gcode import analyze_gcode, parse_gcode_preview, parse_queue_args, strip_gcode_line
from kobra_queue.marlin import _marlin_checksum, parse_bed_mesh, parse_temperatures
from kobra_queue.server import filter_gcode_for_options


def test_strip_gcode_line() -> None:
    assert strip_gcode_line("G28 ; home all axes\n") == "G28"
    assert strip_gcode_line("   ; pure comment") == ""
    assert strip_gcode_line("   \r\n") == ""
    assert strip_gcode_line("G1 X10 Y20 F3000") == "G1 X10 Y20 F3000"


def test_parse_queue_args_repeats() -> None:
    parsed = parse_queue_args(["partA.gcode", "x3", "partB.gcode", "x2", "partC.gcode"])
    assert parsed == [
        (Path("partA.gcode"), 3),
        (Path("partB.gcode"), 2),
        (Path("partC.gcode"), 1),
    ]

    parsed_inline = parse_queue_args(["partA.gcode:2", "partB.gcode*4"])
    assert parsed_inline == [
        (Path("partA.gcode"), 2),
        (Path("partB.gcode"), 4),
    ]


def test_analyze_gcode(tmp_path: Path) -> None:
    g1 = tmp_path / "with_g28_m84.gcode"
    g1.write_text("; header\nG28\nG1 X10 Y10\nM104 S0\nM84\n", encoding="utf-8")
    a1 = analyze_gcode(g1)
    assert a1.total_commands == 4
    assert a1.has_g28 is True
    assert a1.ends_with_m84 is True

    g2 = tmp_path / "no_g28.gcode"
    g2.write_text("G90\nG1 X50 Y50\n", encoding="utf-8")
    a2 = analyze_gcode(g2)
    assert a2.total_commands == 2
    assert a2.has_g28 is False
    assert a2.ends_with_m84 is False


def test_parse_temperatures() -> None:
    resp = "ok T:210.50 /215.00 (123.4) B:60.25 /60.00 (456.7) @:127 B@:64"
    t = parse_temperatures(resp)
    assert t is not None
    assert t.hotend == 210.50
    assert t.hotend_target == 215.00
    assert t.bed == 60.25
    assert t.bed_target == 60.00


def test_marlin_checksum() -> None:
    payload = "N1 M115"
    cs = _marlin_checksum(payload)
    expected = 0
    for b in payload.encode("ascii"):
        expected ^= b
    assert cs == expected


def test_parse_gcode_preview_leading_dot_and_z_lift(tmp_path: Path) -> None:
    g = tmp_path / "sample.gcode"
    g.write_text(
        "\n".join(
            [
                "G90",
                "M83",
                "G1 Z5 F5000",
                "G1 X10 Y5 Z0.3 F1800",
                "G1 X60 Y5 E20 F500",
                "G1 X100 Y100 Z0.24 F3000",
                "G1 X120 Y100 E.5 F1200",
                "G1 X120 Y120 E.5 F1200",
                "G1 Z0.44 F600",
                "G1 X100 Y120 E.5 F1200",
            ]
        ),
        encoding="utf-8",
    )
    prev = parse_gcode_preview(g)
    assert prev["total_layers"] == 2
    assert [ly["z"] for ly in prev["layers"]] == [0.24, 0.44]
    assert prev["bounds"]["min_x"] == 100.0
    assert prev["bounds"]["max_x"] == 120.0


def test_parse_bed_mesh() -> None:
    lines = [
        "Bilinear Leveling Grid:",
        "      0      1      2",
        " 0 -0.500 -0.250 +0.100",
        " 1 -0.400 -0.100 +0.200",
        "echo:Bed Leveling ON",
        "ok",
    ]
    mesh = parse_bed_mesh(lines)
    assert mesh is not None
    assert mesh["rows"] == 2
    assert mesh["cols"] == 3
    assert mesh["min"] == -0.5
    assert mesh["max"] == 0.2
    assert mesh["range"] == 0.7
    assert mesh["enabled"] is True


def test_filter_gcode_for_options() -> None:
    cmds = ["G28", "G29", "G1 X10 Y10"]
    assert list(filter_gcode_for_options(iter(cmds), recalibrate_g29=False)) == [
        "G28",
        "M420 S1",
        "G1 X10 Y10",
    ]
    assert list(filter_gcode_for_options(iter(cmds), recalibrate_g29=True)) == cmds


