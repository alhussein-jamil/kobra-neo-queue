# ForgeQueue

Run a local print queue for supported 3D printers. The built-in Anycubic Kobra Neo profile uses Marlin, USB serial, and the printer microSD card. Use the web studio to monitor and control a printer or use the CLI to stream a batch of G-code files or watch a folder.

## Start the web studio

```bash
make install
make web
```

Run `make` for the common commands and the grouped list of printer, batch, and development tools.

Open [localhost:8765](http://127.0.0.1:8765). The web studio starts CH340 detection automatically and retries while disconnected. Use **Settings → Serial Port** to choose a detected device when multiple printers are attached. Use **Queue → Add G-code** to upload a sliced file, then click **Start** in **Monitor**.

Leave a readable microSD card in the printer and look for **SD ready** in the header. ForgeQueue shows **Uploading to SD** and live command-by-command transfer progress while it copies the complete job over USB. The printer takes over once the dashboard shows **Printing**. From then on, the printer can finish with the browser closed, the server stopped, or USB unplugged. Keep the printer powered and the card inserted. [Marlin media printing](https://marlinfw.org/docs/features/media_printing.html)

ForgeQueue sends Kobra Neo SD uploads in small batches. If the printer rejects a batch, wait for ForgeQueue to reconnect, then requeue the job from History. The retry uploads one command at a time.

Choose **USB streaming** in **Queue → Print mode** to start without copying the file to the card. Keep ForgeQueue and USB connected throughout a streamed print. Choose **Standalone SD** when the printer needs to finish independently. The launch flags set the initial mode when ForgeQueue restarts.

If USB drops, ForgeQueue retries the connection and checks for a running SD print. **Disconnect** intentionally stops retries until you click **Connect**. Monitor can pause, resume, cancel, and tune SD jobs after reconnect, including prints started from the printer. Inspect and clear the bed before starting another job. Follow-up copies, cooldown, and automatic push-off require the original queue worker to stay connected.

![ForgeQueue dashboard during a simulated print](docs/screenshots/dashboard-dark.png)

[Light theme](docs/screenshots/dashboard-light.png) · [Phone layout](docs/screenshots/mobile.png)

Web prints default to manual clearing. After each copy, remove the part and click **Bed is clear**. If the queue is still running, it starts the next copy automatically. **Stop queue after current copy** leaves any remaining copies queued. Uploads stay in `queue/` by default. Web queue, history, and settings live in memory and reset when the server restarts.

Use one host process per printer. To use the studio from another device on a trusted LAN, run `make web HOST=0.0.0.0` and open the host's IP address on port 8765. Anyone with network access to that port can control the printer. The server requires no internet connection and the browser UI loads all assets locally. **Settings** stores each browser's operator name, printer label and optional baud override. The header cycles through system, dark and light themes.

Use **Print now** to prioritize a file or queued job while idle. Drag queue rows to reorder them or use the arrow buttons. The file library supports drag-and-drop, filename and material filters, and grid or list view. In the 3D view, orbit by dragging or use two fingers to zoom and pan. The print panel shows commanded position, layer progress, elapsed time, ETA, and USB stats.

Run `make simulate` to try the same controls against a virtual printer. The demo has its own file library and runs without opening a serial port.

## OrcaSlicer

ForgeQueue reuses the printer's existing mesh by default, replacing the slicer's `G29` with `M420 S1` after homing. If the printer reports no mesh, ForgeQueue keeps the slicer's leveling command. Enable **Recalibrate Bed (G29)** in the web queue settings to probe on each copy.

Enable **Anycubic Kobra Neo** with the 0.4 mm nozzle in OrcaSlicer's printer setup, then run `make orca`. Reopen OrcaSlicer and select **Anycubic Kobra Neo - ForgeQueue**. The command installs the bundled preset in the active user profile and preserves any existing preset with that name. Use the built-in Kobra Neo process and filament presets as your starting point.

For a portable install or when both native and Flatpak configs are present, set `ORCA_CONFIG` to the directory that contains `OrcaSlicer.conf`. You can find it through **Help → Show Configuration Folder**. You can also import the JSON from [orca/](orca/) through **File → Import → Import Configs**. [OrcaSlicer profile locations](https://github.com/OrcaSlicer/OrcaSlicer/wiki/user_profiles)

The preset uses OrcaSlicer's **OctoPrint** host with `http://127.0.0.1:8765` for both the upload and Device URLs. For a different local port, use the same `WEB_PORT` when running `make orca` and `make web`. Click **Test** in the printer's connection settings to check the host, then use **Device → Connect** to open the printer's USB connection. For a studio running on another computer, set both URLs to that computer's LAN IP and port. Use the LAN setup above.

Slice a plate and choose **Send** from the print/export menu. Send plain `.gcode` to the root of the file library.

- **Upload** saves the file under **Device → Files**. From there you can preview it, set copies, queue it, or print it.
- **Upload and Print** starts one copy at the front of the queue when the printer is idle. If bed-clear confirmation is pending, ForgeQueue saves the file, adds a job at the end of the queue, and reports a conflict in OrcaSlicer. Confirm **Bed is clear** in ForgeQueue, then click **Start** if the queue is stopped. A busy or disconnected printer without a bed-clear prompt rejects the upload. ForgeQueue tracks bed-clear confirmation through the queue and has no physical part sensor.
- **Device** shows live progress, temperatures, queue and history. Use the studio controls there for pause, resume, live tuning, calibration, bed-clear confirmation, and emergency stop. If OrcaSlicer displays a separate web tab, use **Device Web**. The same studio is also available in a browser.

Use the printer preset's connection settings to change host URLs. The built-in profiles and firmware remain managed through OrcaSlicer and the printer respectively.

## Push-off and emergency stop

Use **Monitor → Motion and extrusion → Test Dry-Sweep** with an empty bed and check clearance over the entire sweep. Automatic push-off moves behind the part, lowers to the configured sweep height, pushes toward Y=0, and lifts clear. Verify the setup with the actual plate and parts under supervision before enabling **Automatic push-off** in web queue settings or using the CLI's ejection modes. The default cooling threshold is 28 °C and the default sweep height is 2 mm. The workflow turns off the heaters and waits for the threshold before moving to eject. **Skip cooldown** allows an operator to authorize early ejection for the current copy.

**Cancel** requests a firmware abort during an SD print. ForgeQueue turns off the heaters and part fan after the printer confirms the stop. Clear the bed, then start the remaining queue when ready.

When a controlled stop completes and no queued jobs remain, ForgeQueue drains buffered commands, turns off heaters and fan, retracts hot filament, lifts Z, homes all axes, parks at X0/Y0 with Z at 30 mm, and disables motors. It does this for final queue completion and last-job cancellation. When jobs remain, it stops the current job without parking so the bed-clear workflow can continue safely.

**Cancel operation** appears while calibration or maintenance is active, including between paper-test steps. ForgeQueue lets the current firmware command finish, skips the remaining commands, and turns off both heaters. A running PID tune or probing command can take time to finish.

**Emergency stop** writes `M112`, stops the host queue, and latches the session. Reset the printer and disconnect and reconnect the studio before continuing. Inspect the bed after an interrupted print. Firmware with Marlin's emergency parser can process `M112` during blocking commands. Use the printer's physical controls or power switch if firmware or USB stops responding.

## CLI

```bash
make check PORT=COM3
make dry-sweep PORT=COM3 SWEEP_Z=2.0
make run PORT=COM3
make watch PORT=COM3

uv run kobra-queue run part-a.gcode x3 part-b.gcode:2 --skip-final-eject
uv run kobra-queue run --queue-dir queue --done-dir done --watch
uv run kobra-queue web --host 127.0.0.1 --web-port 8765
```

CLI queue mode uses automatic ejection. `--skip-final-eject` skips ejection on the last copy of an explicit batch. Folder mode moves files to `done/` after printing and ejection. To feed watch mode, finish copying each file under a temporary extension and rename it to `.gcode` when ready.

**Pause** asks the printer to pause reading from its SD card. The printer can still execute buffered moves while they drain. The console supports one G-code command per submission. During printing, only status and live tuning commands are accepted. Use **Calibration** for bed mesh, auto-level, paper-test offset, PID autotune, and filament service. Jogging and EEPROM save are under **Monitor → Motion and extrusion**. Use the up and down arrow keys in the console to recall commands. Features depend on the firmware build. See [FIRMWARE.md](FIRMWARE.md).

## Printer and connection extensions

Printer implementations live in `src/kobra_queue/printers/`; connection transports live in `src/kobra_queue/connections/`. Profiles support nested `parent_id` and `hierarchy` metadata, such as `Anycubic / Kobra / Kobra Neo` or `USB / Serial / USB Serial`.

- `kobra-neo` is the default built-in printer profile.
- `usb-serial` is the default built-in connection profile.
- `stub` is a selectable placeholder in both extension registries. It fails clearly and opens no hardware connection.

Select extensions in the web Studio settings or on the CLI:

```bash
uv run kobra-queue web --printer kobra-neo --connection usb-serial
uv run kobra-queue web --printer stub --connection stub
make web PRINTER=kobra-neo CONNECTION=usb-serial
```

Third-party packages can register `kobra_queue.printers` and `kobra_queue.connections` entry points. Each entry point may expose one `PrinterProfile`/`ConnectionProfile` or a `PROFILES` iterable. The built-in profiles remain the fallback and default.

## Development

Requires Python 3.10+ and `uv`. Run `make test` for parser, serial protocol, CLI, HTTP, WebSocket, and queue regression tests.

- `gcode.py` parses slicer files and builds the sampled extrusion preview. Arc moves appear as straight segments between endpoints.
- `marlin.py` owns serial framing, acknowledgments, bounded same-line resend, and emergency stop. `sd.py` handles file transfer and verifies the saved file before the printer starts. The web server’s `--usb-stream` and `--pipeline` flags select USB streaming, which requires the host connection throughout the print.
- `runner.py` shares print, parking, cooldown, and ejection logic between the CLI and web app.
- `controller.py` coordinates connection state, job copies, calibration, and file operations.
- `server.py` serves the HTTP API, WebSocket updates, and frontend.

The ForgeQueue layout, themes, and canvases are served locally. To regenerate the utility stylesheet after editing dashboard classes, run this from the repository root.

```bash
npm exec --yes --package=tailwindcss@3.4.17 -- tailwindcss --config scripts/tailwind.config.cjs --input scripts/tailwind.css --output src/kobra_queue/static/tailwind.css --minify
```
