# Anycubic Kobra Neo — Continuous Print Queue & Live Web Dashboard
# Usage: make <target> [VAR=value]

PORT       ?=
BAUD       ?= 115200
WEB_PORT   ?= 8765
HOST       ?= 127.0.0.1
PIPELINE   ?=
EJECT_TEMP ?= 28.0
SWEEP_Z    ?= 2.0
Z_OFFSET   ?= -3.00

PORT_FLAG  := $(if $(PORT),--port $(PORT),)
PIPE_FLAG  := $(if $(filter 1,$(PIPELINE)),--pipeline,)

.DEFAULT_GOAL := help
.PHONY: help install check dry-sweep web web-local run watch test mesh z-offset stop firmware-download firewall clean simulate

help: ## Show available make targets
	@echo "Anycubic Kobra Neo Queue & Live Dashboard"
	@echo "========================================="
	@echo "  make install           Install dependencies via uv"
	@echo "  make check             Verify CH340 COM port, M115 firmware, and M105 temps"
	@echo "  make dry-sweep         Home (G28) and test push-off sweep at Z=$(SWEEP_Z)mm (heaters OFF)"
	@echo "  make web               Start live web dashboard on http://$(HOST):$(WEB_PORT) (set HOST=0.0.0.0 for LAN)"
	@echo "  make simulate          Start the web studio with a virtual printer"
	@echo "  make web-local         Start web dashboard on localhost only (127.0.0.1:$(WEB_PORT))"
	@echo "  make run               Drain all .gcode files in queue/ -> done/ with cooldown & push-off"
	@echo "  make watch             Continuously watch queue/ for newly dropped .gcode files"
	@echo "  make test              Run pytest unit test suite"
	@echo "  make mesh              Read current 5x5 M420 V bed leveling mesh from EEPROM"
	@echo "  make z-offset          Save Z-offset to EEPROM (usage: make z-offset Z_OFFSET=-2.85)"
	@echo "  make stop              Send M112 through a free serial port"
	@echo "  make firmware-download Download custom Marlin v1.3.3 firmware.bin into firmware/"
	@echo "  make firewall          Print Windows Firewall rule to allow phone/LAN access on $(WEB_PORT)"
	@echo "  make clean             Remove caches and temporary logs"

install: ## Sync Python environment and dependencies with uv
	uv sync --locked

check: ## Verify COM port, M115 firmware info, and M105 temperatures
	uv run kobra-queue check $(PORT_FLAG) --baud $(BAUD)

dry-sweep: ## Home (G28) and run push-off sweep with heaters off
	uv run kobra-queue dry-sweep $(PORT_FLAG) --baud $(BAUD) --sweep-z $(SWEEP_Z)

web: ## Start live multi-user web dashboard (LAN + mobile accessible)
	uv run kobra-queue web $(PIPE_FLAG) $(PORT_FLAG) --baud $(BAUD) --host $(HOST) --web-port $(WEB_PORT) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z)

web-local: ## Start live web dashboard on localhost only
	uv run kobra-queue web $(PIPE_FLAG) $(PORT_FLAG) --baud $(BAUD) --host 127.0.0.1 --web-port $(WEB_PORT) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z)

simulate: ## Launch the studio with an isolated virtual printer
	uv run kobra-queue web --simulate --web-port $(WEB_PORT)

run: ## Run folder queue (queue/ -> done/) with automated cooldown & push-off
	uv run kobra-queue run $(PIPE_FLAG) $(PORT_FLAG) --baud $(BAUD) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z)

watch: ## Watch queue/ continuously for new .gcode files
	uv run kobra-queue run $(PIPE_FLAG) $(PORT_FLAG) --baud $(BAUD) --eject-temp $(EJECT_TEMP) --sweep-z $(SWEEP_Z) --watch

test: ## Run unit test suite
	uv run --locked pytest -q

mesh: ## Print current M420 V bed leveling mesh from printer
	uv run python -c "from kobra_queue.marlin import MarlinPrinter, find_ch340_port; p = MarlinPrinter('$(PORT)' or find_ch340_port(), $(BAUD)); p.connect(); print('\n'.join(p.send_command('M420 V'))); p.close()"

z-offset: ## Set and save Z-offset (e.g. make z-offset Z_OFFSET=-2.85)
	uv run python -c "from kobra_queue.marlin import MarlinPrinter, find_ch340_port; p = MarlinPrinter('$(PORT)' or find_ch340_port(), $(BAUD)); p.connect(); p.send_command('M851 Z$(Z_OFFSET)'); p.send_command('M500'); print('\n'.join(p.send_command('M851'))); p.close()"

stop: ## Send M112 through a free serial port
	uv run python -c "from kobra_queue.marlin import MarlinPrinter, find_ch340_port; p = MarlinPrinter('$(PORT)' or find_ch340_port(), $(BAUD)); p.connect(); p.emergency_stop(); p.close()"

firmware-download: ## Download Kobra Neo v1.3.3 Linear Advance firmware.bin to firmware/
	uv run python -c "import json, pathlib, urllib.request; rel = json.loads(urllib.request.urlopen('https://api.github.com/repos/ElijahCuff/Kobra_Neo_1.3.3_Firmware/releases/latest').read()); url = next(a['browser_download_url'] for a in rel['assets'] if a['name']=='firmware.bin'); out = pathlib.Path('firmware/firmware.bin'); out.parent.mkdir(exist_ok=True); urllib.request.urlretrieve(url, out); print(f'Downloaded {out} ({out.stat().st_size} bytes)')"

firewall: ## Show Admin PowerShell command to allow phone/LAN access on Windows
	@echo Run in an Administrator PowerShell:
	@echo New-NetFirewallRule -DisplayName "Kobra Neo Web UI ($(WEB_PORT))" -Direction Inbound -Protocol TCP -LocalPort $(WEB_PORT) -Action Allow -Profile Private

clean: ## Clean pytest cache and log files
	uv run python -c "import shutil, pathlib; [shutil.rmtree(p, ignore_errors=True) for p in (pathlib.Path('.pytest_cache'), pathlib.Path('logs'))]"
