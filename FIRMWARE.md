# Anycubic Kobra Neo — Open-Source Firmware & Calibration Guide

The Anycubic Kobra Neo uses an **HDSC HC32F460** MCU (TriGorilla board) with a CH340 USB-to-serial chip (`115200` baud) and an inductive ABL probe.

---

## Recommended Open-Source Firmware Options

### 1. Custom Marlin v1.3.3 (Standalone — No Raspberry Pi Required)
Best drop-in upgrade if you print from a Windows/Linux PC over USB-C or microSD:
- **[ElijahCuff/Kobra_Neo_1.3.3_Firmware](https://github.com/ElijahCuff/Kobra_Neo_1.3.3_Firmware)** — Enables Linear Advance (with TMC2208 fixes), Dark UI, improved probing, and `EMERGENCY_PARSER`.
- **[TheUnlimited64/Kobra_Neo_Firmware](https://github.com/TheUnlimited64/Kobra_Neo_Firmware)** — Community v1.3.3 fork with Linear Advance and faster probing.

Quick download via Makefile:
```bash
make firmware-download
```

### 2. Klipper (Advanced — Best Speed, Input Shaping & Pressure Advance)
- Official mainline **[Klipper3d/klipper](https://github.com/Klipper3d/klipper)** supports the `HC32F460` MCU (`Serial PA3 & PA2`).
- Requires a Linux host (Raspberry Pi, mini-PC, or Linux VM with USB passthrough) and a Kobra Neo `printer.cfg` (e.g., `codeneobee/kobra-neo-klipper-config`).

---

## Flashing `firmware.bin` via microSD
1. Format a microSD card as **FAT32** (≤ 16 GB recommended).
2. Copy `firmware.bin` to the **root directory** of the microSD card (no other `.bin` files).
3. Power **OFF** the printer, insert the microSD card (contacts facing up), and power **ON**.
4. Wait 1–2 minutes until the main menu loads.
5. Power **OFF**, remove the microSD card, and **delete `firmware.bin`** so it doesn't re-flash on future boots.

---

## Crucial Post-Flash Checklist

1. **Reset & Save EEPROM:**
   Send `M502` (load new defaults) followed by `M500` (save to EEPROM) via the web Console or CLI.
2. **Check Linear Advance `K` (`M900`):**
   Some custom builds default to `M900 K0.20` (a Bowden value that causes jerking on direct-drive extruders). For the Kobra Neo's direct-drive extruder with PLA, set `M900 K0.00` (off) or tune around `0.03–0.06`, then save with `M500`.
3. **Run Auto Bed Leveling (`G29`) & Save (`M500`):**
   Use the **Calibrate → Run G29** button in the web UI (or `G28` + `G29` + `M500` at 60°C bed). Inspect the 5×5 heatmap (`make mesh` / `M420 V`).
4. **Calibrate Z-Offset WITH `M420 S1` Enabled:**
   > **Important:** `G28` disables the bed leveling mesh (`M420 S0`). Always enable **`M420 S1`** before doing a paper test—otherwise your Z-offset will be off by the center mesh offset when `G29`/`M420 S1` activates during a print!
   - Use the **Calibrate → Paper-Test Z-Offset Wizard** in the web dashboard (automatically enables `M420 S1`), or run:
     ```bash
     make z-offset Z_OFFSET=-2.85
     ```
