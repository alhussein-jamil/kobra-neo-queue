# ForgeQueue — Extensible Printer Queue & Live Web Dashboard
# Usage: make <target> [VAR=value]

PORT       ?=
BAUD       ?= 115200
PRINTER    ?= kobra-neo
CONNECTION ?= usb-serial
WEB_PORT   ?= 8765
HOST       ?= 127.0.0.1
PIPELINE   ?=
EJECT_TEMP ?= 28.0
SWEEP_Z    ?= 2.0
Z_OFFSET   ?= -3.00

PORT_FLAG  := $(if $(PORT),--port $(PORT),)
PRINTER_FLAG := --printer $(PRINTER)
CONNECTION_FLAG := --connection $(CONNECTION)
PIPE_FLAG  := $(if $(filter 1,$(PIPELINE)),--pipeline,)

.DEFAULT_GOAL := help
.PHONY: help install orca web web-local simulate run watch check dry-sweep mesh z-offset stop firmware-download firewall test clean

define HELP_TEXT
ForgeQueue
  make install     Set up Python dependencies
  make web         Start ForgeQueue on port $(WEB_PORT)
  make orca        Install the OrcaSlicer printer preset
  make simulate    Try ForgeQueue with a virtual printer

More targets (run with make TARGET)
  Batch printing   run, watch
  Printer tools    check, dry-sweep, mesh, z-offset, stop
  Setup tools      firmware-download, firewall
  Development      test, clean
endef

help:
	$(info $(HELP_TEXT))
	@cd .

# Setup and dashboard

install: ## Sync Python environment and dependencies with uv
	uv sync --locked

orca: export WEB_PORT := $(WEB_PORT)
orca: ## Install the preset in the active OrcaSlicer profile
	uv run --locked python scripts/install_orca_preset.py

web: ## Start live multi-user web dashboard (LAN + mobile accessible)
	uv run kobra-queue web $(PIPE_FLAG) $(PORT_FLAG) $(PRINTER_FLAG) $(CONNECTION_FLAG) --baud $(BAUD) --host $(HOST) --web-port $(WEB_PORT) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z)

web-local: ## Start live web dashboard on localhost only
	uv run kobra-queue web $(PIPE_FLAG) $(PORT_FLAG) $(PRINTER_FLAG) $(CONNECTION_FLAG) --baud $(BAUD) --host 127.0.0.1 --web-port $(WEB_PORT) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z)

simulate: ## Launch the studio with an isolated virtual printer
	uv run kobra-queue web --simulate --web-port $(WEB_PORT)

# Batch printing

run: ## Run folder queue (queue/ -> done/) with automated cooldown & push-off
	uv run kobra-queue run $(PIPE_FLAG) $(PORT_FLAG) $(PRINTER_FLAG) $(CONNECTION_FLAG) --baud $(BAUD) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z)

watch: ## Watch queue/ continuously for new .gcode files
	uv run kobra-queue run $(PIPE_FLAG) $(PORT_FLAG) $(PRINTER_FLAG) $(CONNECTION_FLAG) --baud $(BAUD) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z) --watch

# Printer tools

check: ## Verify COM port, M115 firmware info, and M105 temperatures
	uv run kobra-queue check $(PORT_FLAG) $(PRINTER_FLAG) $(CONNECTION_FLAG) --baud $(BAUD)

dry-sweep: ## Home (G28) and run push-off sweep with heaters off
	uv run kobra-queue dry-sweep $(PORT_FLAG) $(PRINTER_FLAG) $(CONNECTION_FLAG) --baud $(BAUD) --sweep-z $(SWEEP_Z)

mesh: ## Print current M420 V bed leveling mesh from printer
	uv run python -c "from kobra_queue.marlin import MarlinPrinter, find_ch340_port; p = MarlinPrinter('$(PORT)' or find_ch340_port(), $(BAUD)); p.connect(); print('\n'.join(p.send_command('M420 V'))); p.close()"

z-offset: ## Set and save Z-offset (e.g. make z-offset Z_OFFSET=-2.85)
	uv run python -c "from kobra_queue.marlin import MarlinPrinter, find_ch340_port; p = MarlinPrinter('$(PORT)' or find_ch340_port(), $(BAUD)); p.connect(); p.send_command('M851 Z$(Z_OFFSET)'); p.send_command('M500'); print('\n'.join(p.send_command('M851'))); p.close()"

stop: ## Send M112 through a free serial port
	uv run python -c "from kobra_queue.marlin import MarlinPrinter, find_ch340_port; p = MarlinPrinter('$(PORT)' or find_ch340_port(), $(BAUD)); p.connect(); p.emergency_stop(); p.close()"

# Setup tools

firmware-download: ## Download Kobra Neo v1.3.3 Linear Advance firmware.bin to firmware/
	uv run python -c "import json, pathlib, urllib.request; rel = json.loads(urllib.request.urlopen('https://api.github.com/repos/ElijahCuff/Kobra_Neo_1.3.3_Firmware/releases/latest').read()); url = next(a['browser_download_url'] for a in rel['assets'] if a['name']=='firmware.bin'); out = pathlib.Path('firmware/firmware.bin'); out.parent.mkdir(exist_ok=True); urllib.request.urlretrieve(url, out); print(f'Downloaded {out} ({out.stat().st_size} bytes)')"

firewall: ## Show Admin PowerShell command to allow phone/LAN access on Windows
	@echo Run in an Administrator PowerShell:
	@echo New-NetFirewallRule -DisplayName "Kobra Neo Web UI ($(WEB_PORT))" -Direction Inbound -Protocol TCP -LocalPort $(WEB_PORT) -Action Allow -Profile Private

# Development

test: ## Run unit test suite
	uv run --locked pytest -q

clean: ## Clean pytest cache and log files
	uv run python -c "import shutil, pathlib; [shutil.rmtree(p, ignore_errors=True) for p in (pathlib.Path('.pytest_cache'), pathlib.Path('logs'))]"
