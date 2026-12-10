# Kobra Neo Queue & Live Print Studio

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-000000?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/FastAPI-WebSocket-000000?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI & WebSocket" />
  <img src="https://img.shields.io/badge/Firmware-Marlin%20USB%20115200-000000?style=flat-square" alt="Marlin USB 115200" />
  <img src="https://img.shields.io/badge/Theme-Black%20%2F%20White%20(System)-000000?style=flat-square" alt="Black / White System Theme" />
  <img src="https://img.shields.io/badge/Tests-pytest-000000?style=flat-square&logo=pytest&logoColor=white" alt="pytest" />
</p>

A local, multi-user **continuous 3D printing queue runner**, **automated cooldown & push-off ejector**, and **pure monochrome (Black / White) live 3D web dashboard** for the **Anycubic Kobra Neo** and compatible Marlin bedslingers over CH340 USB-to-serial (`115200` baud).

<p align="center">
  <img src="docs/screenshots/dashboard-dark.png" alt="Dashboard in Pure Black Mode" width="100%" />
</p>

---

## Key Features

- **Pipelined Marlin USB Streaming:** Keeps Marlin's serial RX buffer saturated (up to 6 commands / 96 bytes in-flight) with `N<line> <cmd>*<checksum>` framing, automatic `Resend:` replay, `echo:busy:` keepalive handling, and 600s timeouts for `G28`/`G29`/`M109`/`M190`/`M400` — eliminating USB curve stuttering.
- **Automated Cooldown & Gantry Push-Off Ejection:**
  - Retracts, lifts Z clear, shuts heaters off (`M104 S0` / `M140 S0`), cools at 100% part fan (`M106 S255`), and polls `M105` until bed `<= eject_temp` (default `28°C` / configurable in UI or CLI).
  - Sweeps the finished part off the front of the PEI sheet (`X110 Y215 -> Z2.0 -> Y0 -> Z30`, configurable via `--sweep-z`).
- **Safe Manual-Clear Gate (`Bed Cleared`):**
  - When **Require "Bed Cleared" Gate** is enabled, the printer presents the bed forward (`G1 Y215`), double-beeps (`M300`), displays `M117 Remove part!`, and pauses the queue until you confirm the plate is clear.
- **Pure Monochrome Web Studio (Follows System Dark/Light + `SYS / BLK / WHT` Toggle):**
  - **Interactive 3D G-Code Toolpath Visualizer:** Perspective 3D canvas with live nozzle cone, `Iso / Top / Front / Fit` presets, `+ / −` zoom, layer scrubber, **Follow** live-layer tracking, and mobile touch gestures (1-finger orbit, 2-finger pinch-zoom & pan).
  - **Live Mid-Print Priority Tuning:** Speed `10–300%` (`M220`), Flow (`M221`), Fan (`M106`), Live Temps (`M104`/`M140`), Linear Advance `K` (`M900`), and BabyStepping (`M290` + `M500`).
  - **Calibration Suite:** 5×5 Bed Leveling Mesh Heatmap (`M420 V`), one-click `G29` Auto-Level, Guided Paper-Test Z-Offset Wizard, PLA Load/Unload, and Hotend/Bed PID Autotune (`M303`).
  - **Multi-User LAN Sync:** WebSocket broadcast keeps desktop and phone clients synced with live user presence, drag-and-drop `.gcode` uploads, drag-to-reorder queue, and history re-queue.
- **Windows Host Safety:** Prevents Windows sleep/USB suspend (`SetThreadExecutionState`) while printing, and provides instant E-STOP (`M112` / heaters off + Z lift).

---

## Screenshots

### Pure Monochrome Theme — Black (`BLK`) & White (`WHT`)
Follows your OS/browser `prefers-color-scheme` automatically (`SYS`), or toggle between `#000000` Black and `#ffffff` White at any time.

| Pure Black (`BLK`) | Pure White (`WHT`) |
| :---: | :---: |
| ![Dashboard Dark](docs/screenshots/dashboard-dark.png) | ![Dashboard Light](docs/screenshots/dashboard-light.png) |

### Interactive 3D Toolpath Visualizer & Motion / Z-Offset Control
Inspect any queued or library `.gcode` file layer-by-layer in 3D, follow the live print layer, jog axes, baby-step Z-offset with `Save M500`, test dry-sweep, and tune Linear Advance `K` (`M900`).

<p align="center">
  <img src="docs/screenshots/dashboard-3d-motion.png" alt="3D Toolpath Visualizer and Motion Controls" width="100%" />
</p>

### Continuous Print Queue & Automation Rules
Drag-and-drop `.gcode` files, adjust copy quantities, reorder jobs, toggle `Recalibrate Bed (G29)` vs saved `M420 S1`, and configure auto-push `Eject Temp` and `Sweep Z`.

<p align="center">
  <img src="docs/screenshots/queue.png" alt="Print Queue and Automation Controls" width="100%" />
</p>

### Calibration — 5×5 Bed Mesh (`M420 V`), Paper-Test Wizard & Maintenance
Inspect bed flatness at a glance, run `G29` auto-leveling, step through the guided A4 paper Z-offset wizard, load/unload PLA, and run PID autotune.

<p align="center">
  <img src="docs/screenshots/calibration.png" alt="Calibration View with 5x5 Bed Mesh and Paper-Test Wizard" width="100%" />
</p>

### File Library & Live G-Code Serial Console
Search and filter `.gcode` files, click **3D** to preview any file immediately, or send raw Marlin G-code commands with `↑`/`↓` history and quick macros.

| File Library | G-Code Console & Quick Macros |
| :---: | :---: |
| ![File Library](docs/screenshots/files.png) | ![G-Code Console](docs/screenshots/console.png) |

### Mobile Responsive UI
Full touch support (1-finger 3D orbit, 2-finger pinch-zoom & pan) and a fixed bottom navigation bar for controlling your printer from your phone over LAN.

<p align="center">
  <img src="docs/screenshots/mobile.png" alt="Mobile Responsive Dashboard and 3D Toolpath" width="320" />
</p>

---

## Quick Start

Requires **Python 3.10+** and [`uv`](https://docs.astral.sh/uv/) (plus `make` if using Makefile targets).

```bash
# 1. Install dependencies
make install

# 2. Verify CH340 COM port, M115 firmware, and M105 temperatures
make check

# 3. Test push-off clearance (heaters OFF, Z=2.0mm) before real prints
make dry-sweep

# 4. Launch the live web dashboard (PC + phone on LAN)
make web
```

Open **http://127.0.0.1:8765** on your PC, or **`http://<YOUR-PC-LAN-IP>:8765`** on your phone (run `make firewall` if Windows Firewall blocks port `8765`).

---

## Makefile Commands

| Command | Description |
| --- | --- |
| `make help` | Show all available targets |
| `make install` | Sync Python dependencies via `uv` |
| `make check` | Auto-detect CH340 COM port, verify `M115` & `M105` |
| `make dry-sweep SWEEP_Z=2.0` | Home (`G28`) and test push-off sweep with heaters off |
| `make web WEB_PORT=8765` | Start multi-user web dashboard (`0.0.0.0:8765`) |
| `make web-local` | Start web dashboard on `127.0.0.1` only |
| `make run` | Drain `.gcode` files from `queue/` -> `done/` |
| `make watch` | Continuously watch `queue/` for newly dropped `.gcode` files |
| `make mesh` | Print current 5×5 `M420 V` bed leveling mesh |
| `make z-offset Z_OFFSET=-2.85` | Set `M851 Z` and save to EEPROM (`M500`) |
| `make stop` | Emergency stop (heaters off + lift Z+10 mm) |
| `make firmware-download` | Download custom Marlin v1.3.3 `firmware.bin` to `firmware/` |
| `make test` | Run `pytest` unit tests |
| `make clean` | Clean caches and logs |

---

## CLI Usage (Without `make`)

```bash
# Explicit files with repeat counts
uv run kobra-queue run partA.gcode x3 partB.gcode x2 --eject-temp 28.0 --sweep-z 2.0

# Folder queue mode
uv run kobra-queue run --queue-dir queue --done-dir done --watch

# Web dashboard
uv run kobra-queue web --host 0.0.0.0 --web-port 8765 --auto-connect
```

---

## Architecture & Project Structure

```text
kobra-neo-queue/
├── src/kobra_queue/
│   ├── marlin.py          # CH340 auto-detect, pipelined checksum serial streamer, M420 V mesh parser
│   ├── gcode.py           # Comment stripping, repeat parser, 3D layer preview geometry parser
│   ├── runner.py          # Cooldown polling, gantry push-off sweep, continuous CLI queue runner
│   ├── server.py          # FastAPI REST + WebSocket multi-user printer & queue manager
│   ├── power.py           # Windows sleep/USB suspend prevention (SetThreadExecutionState)
│   ├── cli.py             # CLI entry point (check, dry-sweep, run, web)
│   └── static/index.html  # Single-file monochrome web studio (3D Canvas, Queue, Calibration, Console)
├── tests/                 # pytest unit tests for G-code parsing, Marlin checksums, mesh & options
├── docs/screenshots/      # UI screenshots for documentation
├── FIRMWARE.md            # Custom Marlin v1.3.3 & Klipper flashing and Z-offset calibration guide
├── Makefile               # Developer and operator command shortcuts
└── pyproject.toml         # Package metadata and dependencies
```

---

## Firmware & Calibration

See **[FIRMWARE.md](FIRMWARE.md)** for open-source firmware upgrades (Custom Marlin v1.3.3 with Linear Advance & Klipper on `HC32F460`), microSD flashing steps, and `M420 S1`-aware Z-offset calibration.

---

## Testing

```bash
uv run --with pytest pytest -v
```
