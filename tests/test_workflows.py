"""Regression coverage for queue transitions, files, and numbered serial framing."""

import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from kobra_queue.connections import get_connection_profile, list_connection_profiles
from kobra_queue.controller import PrinterManager
from kobra_queue.extensions import (
    get_printer_profile,
    list_printer_profiles,
)
from kobra_queue.gcode import parse_gcode_preview
from kobra_queue.marlin import (
    MarlinError,
    MarlinPrinter,
    Temperatures,
    _marlin_checksum,
)
from kobra_queue.runner import SweepConfig, run_folder_queue
from kobra_queue.server import create_app

GCODE = b"G28\nG1 X20 Y20 Z0.2\nM83\nG1 X40 E1\nM84\n"


class Firmware:
    """Serial peer that checks each frame and returns Marlin-style responses."""

    def __init__(self, **options):
        self.frames = []
        self.responses = deque()
        self.closed = False
        self.resend = True
        self.bad_resend = False
        self.has_mesh = False
        self.auto_temperature = False
        self.block_stream = threading.Event()
        self.block_stream.set()
        self.waiting = threading.Event()

    def reset_input_buffer(self):
        self.responses.clear()

    def open(self):
        self.closed = False

    def write(self, data):
        if data == b"\nM112\n":
            self.frames.append("M112")
            return len(data)
        payload, checksum = data.decode("ascii").strip().split("*")
        assert int(checksum) == _marlin_checksum(payload)
        number, command = payload.split(" ", 1)
        self.frames.append(command)
        if command == "M115":
            self.responses.append(
                b"FIRMWARE_NAME:Marlin Kobra Neo SOURCE_CODE_URL:test\n"
            )
            if self.auto_temperature:
                self.responses.append(b"Cap:AUTOREPORT_TEMP:1\n")
        if command == "M420 V" and self.has_mesh:
            self.responses.extend(
                (b"Bilinear Leveling Grid:\n", b"0 -0.02 0.01\n", b"1 0.01 0.02\n")
            )
        if command == "M105":
            self.responses.append(f"ok {number} T:23.0 /0 B:24.0 /0\n".encode())
        elif command == "G1 X40 E1" and self.bad_resend:
            self.responses.extend((b"Resend: 1\n", b"ok\n"))
        elif command == "G1 X40 E1" and self.resend:
            self.resend = False
            self.responses.extend(
                (
                    b"Error:checksum mismatch\n",
                    f"Resend: {number[1:]}\n".encode(),
                    b"ok\n",
                )
            )
        elif (
            command in {"G1 X40 E1", "G29"} or command.startswith("M303 ")
        ) and not self.block_stream.is_set():
            self.waiting.set()
        else:
            self.responses.append(f"ok {number} P7 B3\n".encode())
        return len(data)

    def readline(self, size):
        if self.responses:
            return self.responses.popleft()
        time.sleep(0.005)
        return b""

    def close(self):
        self.closed = True


class SDFirmware(Firmware):
    def __init__(self):
        super().__init__()
        self.card_inserted = True
        self.write_fails = False
        self.drop_usb = False
        self.sd_commands = []
        self.sd_file = ""
        self.sd_saving = self.sd_active = self.sd_paused = False
        self.sd_finished = False
        self.sd_batches = []

    def write(self, data):
        if self.drop_usb:
            raise OSError("USB was disconnected")
        frames = data.lstrip(b"\n").splitlines(keepends=True)
        if self.sd_saving and len(frames) > 1:
            self.sd_batches.append((len(data), len(frames)))
            for frame in frames:
                self.write_sd_frame(frame)
            return len(data)
        return self.write_sd_frame(data)

    def write_sd_frame(self, data):
        command = data.decode("ascii").strip().partition(" ")[2].split("*", 1)[0]
        if command == "M21":
            self.responses.append(
                b"echo:SD card ok\n" if self.card_inserted else b"echo:SD init fail\n"
            )
        elif command == "M29" and self.sd_saving:
            self.sd_saving = False
            self.responses.append(b"Done saving file.\n")
        elif self.sd_saving:
            self.sd_commands.append(command)
            self.frames.append(command)
            self.responses.append(b"ok\n")
            return len(data)
        elif command.startswith("M28 "):
            if not self.write_fails:
                self.sd_saving = True
                self.sd_file = command.split("/", 1)[1]
                self.sd_commands.clear()
                self.responses.append(f"Writing to file: {self.sd_file}\n".encode())
        elif command.startswith("M23 "):
            size = sum(len(line) + 2 for line in self.sd_commands)
            self.responses.append(
                f"File opened: {self.sd_file} Size: {size}\n".encode()
            )
        elif command == "M24":
            self.sd_active = True
            self.sd_paused = False
        elif command == "M25":
            self.sd_paused = True
        elif command == "M524":
            self.sd_active = self.sd_paused = False
        elif command == "M27":
            if self.sd_active and self.sd_finished:
                self.sd_active = False
                self.responses.append(
                    self.sd_commands[-1].removeprefix("M118 ").encode() + b"\n"
                )
            if self.sd_active and not self.sd_paused:
                size = sum(len(line) + 2 for line in self.sd_commands)
                self.responses.append(f"SD printing byte {size // 2}/{size}\n".encode())
            else:
                self.responses.append(b"Not SD printing\n")
        elif command == "M27 C":
            filename = self.sd_file if self.sd_active else "(no file)"
            self.responses.append(f"Current file: {filename}\n".encode())
        elif command.startswith("M118 "):
            self.responses.append(command.removeprefix("M118 ").encode() + b"\n")
        return super().write(data)


@pytest.fixture
def printer(monkeypatch):
    firmware = Firmware()
    monkeypatch.setattr("kobra_queue.marlin.serial.Serial", lambda **options: firmware)
    original_wait = threading.Event.wait

    def fast_boot(event, timeout=None):
        if timeout == 2.5:
            return event.is_set()
        return original_wait(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", fast_boot)
    return firmware


@pytest.fixture
def sd_printer(printer, monkeypatch):
    firmware = SDFirmware()
    monkeypatch.setattr("kobra_queue.marlin.serial.Serial", lambda **options: firmware)
    return firmware


def wait_state(client, expected, timeout=3):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        state = client.get("/api/state").json()
        if state["state"] == expected:
            return state
        time.sleep(0.01)
    pytest.fail(f"Expected {expected}, got {state['state']}: {state['last_error']}")


def test_printer_and_connection_extension_registry():
    profiles = {profile.id: profile for profile in list_printer_profiles()}
    connections = {
        profile.id: profile for profile in list_connection_profiles()
    }

    kobra = get_printer_profile("kobra-neo")
    assert kobra.name == "Anycubic Kobra Neo"
    assert kobra.hierarchy == ("anycubic", "kobra", "kobra-neo")
    assert kobra.connection_ids == ("usb-serial",)
    assert profiles["kobra-neo"] is kobra

    stub = get_printer_profile("stub")
    assert stub.supports_sd is False
    assert stub.connection_ids == ("stub",)
    assert get_connection_profile("stub").id == "stub"
    assert connections["usb-serial"].hierarchy == (
        "usb",
        "serial",
        "usb-serial",
    )


def test_extension_api_can_select_stub(tmp_path):
    manager = PrinterManager(
        upload_dir=tmp_path,
        printer_profile="kobra-neo",
        connection_profile="usb-serial",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        result = client.post(
            "/api/printer/select",
            json={
                "printer_id": "stub",
                "connection_id": "stub",
            },
        )
        assert result.status_code == 200
        data = result.json()
        assert data["printer"]["id"] == "stub"
        assert data["connection"]["id"] == "stub"

        connect = client.post(
            "/api/printer/connect",
            params={
                "printer_id": "stub",
                "connection_id": "stub",
            },
        )
        assert connect.status_code == 503
        assert "Stub" in connect.json()["detail"]


def start_sd_print(client):
    client.post("/api/printer/connect").raise_for_status()
    assert client.get("/api/state").json()["sd_card"] == "ready"
    client.post("/api/upload", files={"file": ("part.gcode", GCODE)}).raise_for_status()
    client.post("/api/queue/start").raise_for_status()
    return wait_state(client, "printing")["active_job"]


def test_sd_print_survives_disconnect_and_server_restart(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        start_sd_print(client)
        client.post("/api/printer/disconnect").raise_for_status()
        assert sd_printer.sd_active and sd_printer.closed
        assert not client.get("/api/state").json()["reconnecting"]
        client.post("/api/printer/connect").raise_for_status()
        state = wait_state(client, "sd_external")
        assert 49 < state["progress_pct"] < 51
        assert client.post("/api/queue/start").status_code == 409
    assert sd_printer.sd_active and sd_printer.closed
    assert "M112" not in sd_printer.frames
    # Finish while the host is offline. A fresh server still requires bed clearance.
    sd_printer.sd_active = False
    with TestClient(
        create_app(PrinterManager(upload_dir=tmp_path)), base_url="http://localhost"
    ) as client:
        assert wait_state(client, "awaiting_clear", timeout=8)["clear_prompt"]
        assert sd_printer.port == "TEST"


def test_sd_print_survives_usb_loss(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        start_sd_print(client)
        sd_printer.drop_usb = True
        state = wait_state(client, "disconnected")
        assert state["history"][0]["status"] == "unverified"
        assert state["reconnecting"]
        assert sd_printer.sd_active
        sd_printer.drop_usb = False
        state = wait_state(client, "sd_external", timeout=8)
        assert state["sd_external"]["filename"] == "part.gcode"
        assert not state["reconnecting"]
        assert sd_printer.frames.count("M24") == 1
    assert "M112" not in sd_printer.frames


def test_recovered_sd_print_has_controls_after_restart(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        start_sd_print(client)

    # Recovery must still work when the next queued jobs will use USB.
    with TestClient(
        create_app(PrinterManager(upload_dir=tmp_path, usb_stream=True)),
        base_url="http://localhost",
    ) as client:
        state = wait_state(client, "sd_external", timeout=8)
        job = state["sd_external"]
        assert state["print_mode"] == "usb" and state["can_cancel"]
        assert job["filename"] == "part.gcode" and not job["paused"]
        deadline = time.monotonic() + 3
        while job["total_layers"] is None and time.monotonic() < deadline:
            time.sleep(0.02)
            job = client.get("/api/state").json()["sd_external"]
        assert job["total_layers"] > 0
        assert 0 <= job["current_layer"] <= job["total_layers"]

        client.post("/api/printer/pause").raise_for_status()
        assert sd_printer.sd_paused
        paused = client.get("/api/state").json()["sd_external"]
        assert paused["paused"] and paused["position"] == job["position"]
        client.post("/api/printer/tune", json={"speed_pct": 85, "babystep_z": 0.02}).raise_for_status()
        assert {"M220 S85", "M290 Z0.02"}.issubset(sd_printer.frames)
        assert client.post("/api/printer/gcode", json={"command": "G28"}).status_code == 409

        client.post("/api/printer/resume").raise_for_status()
        assert not sd_printer.sd_paused
        assert client.post("/api/queue/stale/cancel").status_code == 409
        assert sd_printer.sd_active and "M524" not in sd_printer.frames
        client.post(f"/api/queue/{job['id']}/cancel").raise_for_status()
        assert wait_state(client, "awaiting_clear")["clear_prompt"]
        assert not sd_printer.sd_active
        assert sd_printer.frames.count("M524") == 1
        assert {
            "M104 S0",
            "M140 S0",
            "M107",
            "G28 X Y Z",
            "G1 Z30 F600",
            "G1 X0 Y0 F3000",
            "M84",
        }.issubset(sd_printer.frames)
        assert "M112" not in sd_printer.frames


def test_printer_started_sd_job_can_pause_after_connect(tmp_path, sd_printer):
    sd_printer.sd_file = "external part.gco"
    sd_printer.sd_commands = ["G28", "G1 X40 E1"]
    sd_printer.sd_active = sd_printer.sd_paused = True
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path, usb_stream=True)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        state = wait_state(client, "sd_external")
        assert state["sd_external"]["filename"] == "external part.gco"
        assert state["sd_external"]["paused"]
        assert state["sd_external"]["total_layers"] is None
        client.post("/api/printer/resume").raise_for_status()
        assert not client.get("/api/state").json()["sd_external"]["paused"]
        client.post("/api/printer/pause").raise_for_status()
        assert sd_printer.sd_paused
        client.post(f"/api/queue/{state['sd_external']['id']}/cancel").raise_for_status()
        assert f"M30 /{sd_printer.sd_file}" not in sd_printer.frames


def test_idle_usb_loss_retries_without_manual_connect(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        sd_printer.drop_usb = True
        state = wait_state(client, "disconnected")
        assert state["reconnecting"]
        sd_printer.drop_usb = False
        state = wait_state(client, "idle", timeout=8)
        assert state["port"] == "TEST"
        assert not state["reconnecting"]


def test_printer_ports_lists_multiple_devices(tmp_path, monkeypatch):
    ports = [
        SimpleNamespace(
            device="/dev/ttyUSB0",
            description="USB-Serial CH340",
            hwid="USB VID:PID=1A86:7523",
            vid=0x1A86,
            pid=0x7523,
        ),
        SimpleNamespace(
            device="/dev/ttyUSB1",
            description="USB-Serial CH340",
            hwid="USB VID:PID=1A86:7523",
            vid=0x1A86,
            pid=0x7523,
        ),
    ]
    monkeypatch.setattr(
        "kobra_queue.marlin.serial.tools.list_ports.comports",
        lambda: ports,
    )
    with TestClient(
        create_app(PrinterManager(upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        response = client.get("/api/printer/ports")
        assert response.status_code == 200
        data = response.json()
        assert [port["device"] for port in data["ports"]] == [
            "/dev/ttyUSB0",
            "/dev/ttyUSB1",
        ]
        assert all(port["printer"] for port in data["ports"])


def test_sd_print_survives_host_shutdown_with_managed_job(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        start_sd_print(client)
    assert sd_printer.sd_active and sd_printer.closed
    sd_printer.drop_usb = True
    app = create_app(PrinterManager(upload_dir=tmp_path), auto_connect=True)
    with TestClient(app, base_url="http://localhost") as client:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            state = client.get("/api/state").json()
            if "USB was disconnected" in state["last_error"]:
                break
            time.sleep(0.02)
        assert state["reconnecting"] and "USB was disconnected" in state["last_error"]
        sd_printer.drop_usb = False
        state = wait_state(client, "sd_external", timeout=8)
        assert state["sd_external"]["filename"] == "part.gcode"
        assert sd_printer.port == "TEST"
        assert sd_printer.frames.count("M24") == 1
    assert "M112" not in sd_printer.frames


def test_sd_print_runs_uploaded_file_and_finishes(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        start_sd_print(client)
        assert sd_printer.sd_commands[:4] == ["G21", "G90", "M82", "G28"]
        assert (
            "G1 X40 E1" in sd_printer.sd_commands
            and "M84" not in sd_printer.sd_commands
        )
        assert sd_printer.sd_commands[-5:-1] == ["M400", "M104 S0", "M140 S0", "M107"]
        assert sd_printer.sd_batches
        assert all(
            size <= 96 and 1 < count <= 4 for size, count in sd_printer.sd_batches
        )
        assert sd_printer.frames.index("M29") < sd_printer.frames.index("M24")
        sd_printer.sd_finished = True
        state = wait_state(client, "awaiting_clear")
        assert state["history"][0]["status"] == "done"
        assert f"M30 /{sd_printer.sd_file}" in sd_printer.frames
    assert "M112" not in sd_printer.frames


def test_sd_detach_waits_for_firmware_confirmation(tmp_path, sd_printer, monkeypatch):
    status_requested = threading.Event()
    allow_status = threading.Event()
    write = sd_printer.write

    def delay_first_print_status(data):
        if sd_printer.sd_active and b" M27*" in data:
            status_requested.set()
            assert allow_status.wait(timeout=3)
        return write(data)

    monkeypatch.setattr(sd_printer, "write", delay_first_print_status)
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post("/api/upload", files={"file": ("part.gcode", GCODE)}).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        try:
            assert status_requested.wait(timeout=3)
            state = client.get("/api/state").json()
            assert state["state"] == "uploading"
            assert not state["can_detach"]
            assert state["upload_progress"]["active"]
            assert state["upload_progress"]["total"] > 0
            assert 0 <= state["upload_progress"]["sent"] <= state["upload_progress"]["total"]
        finally:
            allow_status.set()
        assert wait_state(client, "printing")["can_detach"]


def test_sd_pause_resume_and_cancel_use_firmware_controls(tmp_path, sd_printer):
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        job = start_sd_print(client)
        client.post("/api/printer/pause").raise_for_status()
        deadline = time.monotonic() + 2
        while not sd_printer.sd_paused and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sd_printer.sd_paused
        client.post("/api/printer/resume").raise_for_status()
        deadline = time.monotonic() + 2
        while sd_printer.sd_paused and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not sd_printer.sd_paused
        client.post(f"/api/queue/{job['id']}/cancel").raise_for_status()
        state = wait_state(client, "awaiting_clear")
        assert state["history"][0]["status"] == "cancelled"
        assert "M524" in sd_printer.frames
    assert "M112" not in sd_printer.frames


def test_sd_missing_and_failed_write_never_start_usb_print(tmp_path, sd_printer):
    sd_printer.card_inserted = False
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        assert client.get("/api/state").json()["sd_card"] == "missing"
        client.post(
            "/api/upload", files={"file": ("part.gcode", GCODE)}
        ).raise_for_status()
        assert client.post("/api/queue/start").status_code == 409
        client.post("/api/printer/disconnect").raise_for_status()
        sd_printer.card_inserted = True
        sd_printer.write_fails = True
        client.post("/api/printer/connect").raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        assert wait_state(client, "idle")["history"][0]["status"] == "failed"
        assert not {"G28", "G1 X40 E1", "M24", "M112"}.intersection(sd_printer.frames)


def test_usb_print_mode_starts_without_sd_upload(tmp_path, sd_printer):
    sd_printer.card_inserted = False
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post("/api/settings/print-mode?mode=usb").raise_for_status()
        assert client.get("/api/state").json()["print_mode"] == "usb"
        client.post("/api/upload", files={"file": ("part.gcode", GCODE)}).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        state = wait_state(client, "awaiting_clear")
        assert state["history"][0]["status"] == "done"
        assert "G1 X40 E1" in sd_printer.frames
        assert all(not cmd.startswith("M28") for cmd in sd_printer.frames)
        client.post("/api/settings/print-mode?mode=sd").raise_for_status()
        assert client.get("/api/state").json()["print_mode"] == "sd"


def test_cancel_sd_upload_before_any_print_command_runs(tmp_path, sd_printer, monkeypatch):
    uploading = threading.Event()
    release = threading.Event()
    write = sd_printer.write

    def delay_upload(data):
        if sd_printer.sd_saving and b"G1 X40 E1" in data:
            uploading.set()
            assert release.wait(3)
        return write(data)

    monkeypatch.setattr(sd_printer, "write", delay_upload)
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post("/api/upload", files={"file": ("part.gcode", GCODE)}).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        try:
            assert uploading.wait(3)
            state = client.get("/api/state").json()
            assert state["can_cancel"]
            client.post(f"/api/queue/{state['active_job']['id']}/cancel").raise_for_status()
        finally:
            release.set()
        assert wait_state(client, "idle")["history"][0]["status"] == "cancelled"
        assert "M29" in sd_printer.frames and "M24" not in sd_printer.frames
        assert f"M30 /{sd_printer.sd_file}" in sd_printer.frames


def test_sd_interrupted_upload_can_reconnect_without_starting_partial_job(
    tmp_path, sd_printer, monkeypatch
):
    write = sd_printer.write

    def interrupt_transfer(data):
        if sd_printer.sd_saving and b"G1 X40 E1" in data:
            raise OSError("USB was disconnected during upload")
        return write(data)

    monkeypatch.setattr(sd_printer, "write", interrupt_transfer)
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post(
            "/api/upload", files={"file": ("part.gcode", GCODE)}
        ).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        state = wait_state(client, "disconnected")
        assert state["history"][0]["status"] == "failed"
        assert state["last_error"].startswith(
            "SD upload interrupted before the print started."
        )
        assert any(log["msg"].startswith("Uploading to SD: ") for log in state["logs"])
        assert not any(log["msg"].startswith("Printing ") for log in state["logs"])
        assert sd_printer.sd_saving and not sd_printer.sd_active
        client.post("/api/printer/connect").raise_for_status()
        assert wait_state(client, "idle")["sd_card"] == "ready"
        assert not sd_printer.sd_saving
        assert "M24" not in sd_printer.frames and "M112" not in sd_printer.frames


def test_sd_rejected_batch_requires_reupload_without_batching(
    tmp_path, sd_printer, monkeypatch
):
    write = sd_printer.write
    batches = []

    def reject_batch(data):
        if sd_printer.sd_saving and len(data.lstrip(b"\n").splitlines()) > 1:
            line = data.partition(b" ")[0][1:]
            batches.append(line)
            sd_printer.responses.extend((b"Resend: " + line + b"\n", b"ok\n"))
            return len(data)
        return write(data)

    monkeypatch.setattr(sd_printer, "write", reject_batch)
    with TestClient(
        create_app(PrinterManager(port="TEST", upload_dir=tmp_path)),
        base_url="http://localhost",
    ) as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post(
            "/api/upload", files={"file": ("part.gcode", GCODE)}
        ).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        state = wait_state(client, "disconnected")
        assert "Retry from History to upload one command at a time" in state["last_error"]
        assert "M24" not in sd_printer.frames
        failed_id = state["history"][0]["id"]
        client.post("/api/printer/connect").raise_for_status()
        client.post(f"/api/history/{failed_id}/requeue").raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        wait_state(client, "printing")
        assert len(batches) == 1
        assert sd_printer.frames.count("M24") == 1


def test_serial_resends_current_frame_and_latches_stop(printer):
    with MarlinPrinter("TEST", ack_timeout=0.25) as session:
        assert session.get_temperatures() == Temperatures(23, 0, 24, 0)
        session.send_command("G1 X40 E1")
        assert printer.frames.count("G1 X40 E1") == 2
        assert session.resend_count == 1
        printer.bad_resend = True
        with pytest.raises(MarlinError, match="Unexpected Marlin response"):
            session.send_command("G1 X40 E1")
        with pytest.raises(MarlinError, match="needs reconnecting"):
            session.send_command("M105")
        session.emergency_stop()
        with pytest.raises(InterruptedError):
            session.send_command("G28")
        assert printer.frames[-1] == "M112"


def test_safe_stop_homes_axes_parks_and_disables_motors(printer):
    with MarlinPrinter("TEST", ack_timeout=0.25) as session:
        session.safe_stop()
        assert {
            "M400",
            "M104 S0",
            "M140 S0",
            "M107",
            "G28 X Y Z",
            "G1 Z30 F600",
            "G1 X0 Y0 F3000",
            "M84",
        }.issubset(printer.frames)


def test_cancel_last_usb_job_parks_without_m112(tmp_path, printer):
    printer.block_stream.clear()
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        client.post("/api/printer/connect").raise_for_status()
        job = client.post(
            "/api/upload", files={"file": ("part.gcode", GCODE)}
        ).json()["job"]
        client.post("/api/queue/start").raise_for_status()
        assert printer.waiting.wait(timeout=2)
        client.post(f"/api/queue/{job['id']}/cancel").raise_for_status()
        printer.responses.append(b"ok\n")
        state = wait_state(client, "awaiting_clear")
        assert not state["queue"]
        assert state["history"][0]["status"] == "cancelled"
        assert {
            "G28 X Y Z",
            "G1 Z30 F600",
            "G1 X0 Y0 F3000",
            "M84",
        }.issubset(printer.frames)
        assert "M112" not in printer.frames


def test_api_upload_queue_gate_and_history(tmp_path, printer):
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path / "queue",
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/studio.js").status_code == 200
        assert client.post("/api/printer/connect").status_code == 200
        bad = client.post("/api/upload", files={"file": ("../escape.gcode", GCODE)})
        assert bad.status_code == 400
        bad = client.post("/api/upload", files={"file": ("reserved.gcode", b"M112\n")})
        assert bad.status_code == 400
        assert not list(manager.upload_dir.iterdir())
        reply = client.post(
            "/api/upload",
            files={"file": ("part.GCODE", GCODE)},
            data={"repeat_count": 2},
        )
        assert reply.status_code == 200
        first = reply.json()["job"]
        second = client.post(
            "/api/upload", files={"file": ("part.GCODE", b"G28\n")}
        ).json()["job"]
        assert first["filename"] != second["filename"]
        assert (manager.upload_dir / "part.GCODE").read_bytes() == GCODE
        assert client.delete("/api/files/part.GCODE").status_code == 409
        assert (
            client.post("/api/queue", json={"filename": "../part.GCODE"}).status_code
            == 400
        )
        assert client.post("/api/queue/bed-clear").status_code == 409
        assert (
            client.put(
                "/api/queue/reorder",
                json={"order": [first["id"], first["id"], second["id"]]},
            ).status_code
            == 200
        )
        assert client.post("/api/queue/start").status_code == 200
        previous_clear_id = None
        for expected in [2, 1, 0]:
            state = wait_state(client, "awaiting_clear")
            assert (
                sum(
                    job["repeat_count"] - job["completed_copies"]
                    for job in state["queue"]
                )
                == expected
            )
            clear_id = state["clear_id"]
            assert clear_id != previous_clear_id
            if previous_clear_id:
                stale = client.post(
                    "/api/queue/bed-clear", json={"clear_id": previous_clear_id}
                )
                assert stale.status_code == 409
            assert (
                client.post(
                    "/api/queue/bed-clear", json={"clear_id": clear_id}
                ).status_code
                == 200
            )
            previous_clear_id = clear_id
        state = wait_state(client, "idle")
        assert [item["completed_copies"] for item in state["history"]] == [1, 2]
        assert "M84" in printer.frames
        assert "G1 Z30 F600" in printer.frames
        assert "G1 X0 Y0 F3000" in printer.frames
        assert client.post(f"/api/history/{first['id']}/requeue").status_code == 200
        assert (
            client.post(
                "/api/queue/start", headers={"Origin": "http://evil.example"}
            ).status_code
            == 403
        )
        assert (
            client.get("/api/state", headers={"Host": "evil.example"}).status_code
            == 403
        )
        with client.websocket_connect("ws://localhost/ws?user=Desk") as ws:
            assert ws.receive_json()["connected_users"] == ["Desk"]

        with client.websocket_connect("ws://localhost/ws?motion=true") as ws:
            initial = ws.receive_json()
            manager._record_pos(15.0, 16.0, 2.0)
            update = ws.receive_json()
            assert update == {
                "type": "position",
                "studio_id": initial["studio_id"],
                "sequence": initial["sequence"] + 1,
                "pos": {"x": 15.0, "y": 16.0, "z": 2.0},
            }
            following = ws.receive_json()
            assert following["pos"] == update["pos"]
            assert following["sequence"] > update["sequence"]
            assert "queue" in following


@pytest.mark.parametrize(
    ("has_mesh", "force_probe", "expected"),
    [
        (True, False, "M420 S1"),
        (False, False, "G29"),
        (True, True, "G29"),
    ],
)
def test_queue_bed_leveling(tmp_path, printer, has_mesh, force_probe, expected):
    printer.has_mesh = has_mesh
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path / "queue",
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(
        create_app(manager, auto_connect=True), base_url="http://localhost"
    ) as client:
        assert client.get("/api/state").json()["options"]["recalibrate_g29"] is False
        if force_probe:
            client.post(
                "/api/settings/options", json={"recalibrate_g29": True}
            ).raise_for_status()
        client.post(
            "/api/files/local",
            files={"file": ("level.gcode", b"G28\nG29\nG1 X20\n")},
            data={"print": "true"},
        ).raise_for_status()
        wait_state(client, "awaiting_clear")
        assert [
            command for command in printer.frames if command in {"G29", "M420 S1"}
        ] == [expected]
        assert printer.frames.index("G28") < printer.frames.index(expected)


def test_orcaslicer_upload_and_print(tmp_path, printer):
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path / "queue",
        sliced_dir=tmp_path / "sliced",
    )
    endpoint = "/api/files/local"
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        assert client.get("/api/version").json()["text"].startswith("OctoPrint")
        manager.update_options({"auto_start": True})
        upload = {"file": ("orca.gcode", GCODE)}
        response = client.post(endpoint, files=upload, data={"print": "false"})
        assert response.status_code == 201
        assert response.json()["files"]["local"]["name"] == "orca.gcode"
        assert client.get("/api/state").json()["queue"] == []

        assert (
            client.post(endpoint, files=upload, data={"path": "nested"}).status_code
            == 400
        )
        assert (
            client.post(endpoint, files=upload, data={"print": "true"}).status_code
            == 409
        )
        assert [path.name for path in manager.upload_dir.iterdir()] == ["orca.gcode"]

        assert client.post("/api/printer/connect").status_code == 200
        queued = client.post("/api/queue", json={"filename": "orca.gcode"}).json()[
            "job"
        ]
        response = client.post(endpoint, files=upload, data={"print": "true"})
        assert response.status_code == 201
        assert response.json()["printStarted"] is True
        filename = response.json()["files"]["local"]["name"]
        assert filename != "orca.gcode"
        state = wait_state(client, "awaiting_clear")
        assert state["history"][0]["filename"] == filename
        assert state["queue"][0]["id"] == queued["id"]
        response = client.post(endpoint, files=upload, data={"print": "true"})
        assert response.status_code == 409
        assert "already queued" in response.json()["detail"]
        blocked = client.get("/api/state").json()
        assert blocked["state"] == "awaiting_clear"
        assert blocked["clear_id"] == state["clear_id"]
        assert blocked["active_job"] is None
        assert len(blocked["queue"]) == 2
        assert blocked["queue"][0]["id"] == queued["id"]
        deferred = blocked["queue"][1]
        assert (manager.upload_dir / deferred["filename"]).read_bytes() == GCODE
        assert client.delete(f"/api/queue/{queued['id']}").status_code == 200
        assert (
            client.post(
                "/api/queue/bed-clear", json={"clear_id": state["clear_id"]}
            ).status_code
            == 200
        )
        finished = wait_state(client, "awaiting_clear")
        assert finished["clear_id"] != state["clear_id"]
        assert finished["history"][0]["id"] == deferred["id"]
        assert finished["history"][0]["submitted_by"] == "OrcaSlicer"

        assert (
            client.post(endpoint, files=upload, data={"print": "true"}).status_code
            == 409
        )
        waiting = client.get("/api/state").json()
        assert waiting["worker_running"] is False
        assert len(waiting["queue"]) == 1
        assert (
            client.post(
                "/api/queue/bed-clear", json={"clear_id": waiting["clear_id"]}
            ).status_code
            == 200
        )
        assert wait_state(client, "idle")["queue"][0]["id"] == waiting["queue"][0]["id"]


@pytest.mark.parametrize("operation", ["autolevel", "pid/hotend"])
def test_cancel_calibration_waits_for_current_command(tmp_path, printer, operation):
    printer.block_stream.clear()
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(
        create_app(manager, auto_connect=True), base_url="http://localhost"
    ) as client:
        client.post(f"/api/printer/{operation}").raise_for_status()
        assert printer.waiting.wait(timeout=2)
        assert client.get("/api/state").json()["can_cancel_operation"]
        client.post("/api/printer/cancel-operation").raise_for_status()
        assert client.get("/api/state").json()["state"] == "cancelling_operation"
        printer.responses.append(b"ok\n")

        state = wait_state(client, "idle")
        assert state["port"] == "TEST"
        assert not state["last_error"]
        assert not state["can_cancel_operation"]
        assert "M104 S0" in printer.frames
        assert "M140 S0" in printer.frames
        assert "M500" not in printer.frames
        assert "M112" not in printer.frames


def test_cancel_paper_test_between_steps(tmp_path, printer):
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(
        create_app(manager, auto_connect=True), base_url="http://localhost"
    ) as client:
        client.post("/api/calibrate/paper/start").raise_for_status()
        assert wait_state(client, "idle")["paper_test_active"]
        client.post("/api/printer/cancel-operation").raise_for_status()
        assert not wait_state(client, "idle")["paper_test_active"]
        assert "M104 S0" in printer.frames
        assert "M140 S0" in printer.frames
        assert "M500" not in printer.frames
        assert "M112" not in printer.frames


@pytest.mark.parametrize("auto_temperature", [False, True])
def test_temperature_reports_while_calibration_waits_for_ack(
    tmp_path, printer, auto_temperature
):
    printer.auto_temperature = auto_temperature
    printer.block_stream.clear()
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(
        create_app(manager, auto_connect=True), base_url="http://localhost"
    ) as client:
        assert ("M155 S2" in printer.frames) == auto_temperature
        client.post("/api/printer/autolevel").raise_for_status()
        assert printer.waiting.wait(timeout=2)
        printer.responses.append(b"T:119.8 /120 B:60.4 /60\n")

        until = time.monotonic() + 2
        while time.monotonic() < until:
            state = client.get("/api/state").json()
            if state["temps"]["hotend"] == 119.8:
                break
            time.sleep(0.01)
        assert state["temps"]["hotend"] == 119.8
        assert state["temp_age_s"] < 2
        assert state["state"] == "calibrating"
        assert printer.frames[-1] == "G29"
        printer.responses.append(b"ok\n")
        wait_state(client, "idle")


@pytest.mark.parametrize("paused", [False, True])
def test_cancel_keeps_printer_connected_and_holds_queue(tmp_path, printer, paused):
    printer.block_stream.clear()
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(
        create_app(manager, auto_connect=True), base_url="http://localhost"
    ) as client:
        fixture = GCODE.replace(b"M84", b"G1 X60 E1\nM84")
        job = client.post(
            "/api/upload", files={"file": ("active.gcode", fixture)}
        ).json()["job"]
        next_job = client.post(
            "/api/upload", files={"file": ("next.gcode", GCODE)}
        ).json()["job"]
        client.post("/api/queue/start").raise_for_status()
        assert printer.waiting.wait(timeout=2)
        if paused:
            client.post("/api/printer/pause").raise_for_status()
        assert client.get("/api/state").json()["can_cancel"]
        assert client.post(f"/api/queue/{next_job['id']}/cancel").status_code == 409
        client.post(f"/api/queue/{job['id']}/cancel").raise_for_status()
        assert client.get("/api/state").json()["state"] == "cancelling"
        printer.responses.append(b"ok\n")

        state = wait_state(client, "awaiting_clear")
        assert state["port"] == "TEST"
        assert not state["last_error"]
        assert state["history"][0]["id"] == job["id"]
        assert state["history"][0]["status"] == "cancelled"
        assert [item["id"] for item in state["queue"]] == [next_job["id"]]
        assert printer.frames[-4:] == ["M400", "M104 S0", "M140 S0", "M107"]
        assert "M112" not in printer.frames
        assert "G1 X60 E1" not in printer.frames
        assert client.post("/api/queue/start").status_code == 409
        client.post(
            "/api/queue/bed-clear", json={"clear_id": state["clear_id"]}
        ).raise_for_status()
        assert wait_state(client, "idle")["queue"][0]["id"] == next_job["id"]


def test_emergency_stop_interrupts_in_flight_reply(tmp_path, printer):
    printer.block_stream.clear()
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post(
            "/api/upload", files={"file": ("part.gcode", GCODE)}
        ).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        assert printer.waiting.wait(timeout=2)
        assert client.post("/api/printer/estop").status_code == 200
        assert client.post("/api/queue/start").status_code == 409
        assert printer.frames[-1] == "M112"
        for _ in range(50):
            state = client.get("/api/state").json()
            if state["history"]:
                break
            time.sleep(0.01)
        assert state["state"] == "stopped"
        assert state["history"][0]["status"] == "cancelled"
        assert "Inspect the bed" in state["clear_prompt"]


def test_folder_cli_archives_only_after_ejection(tmp_path, printer):
    queue = tmp_path / "queue"
    done = tmp_path / "done"
    queue.mkdir()
    done.mkdir()
    (done / "part.gcode").write_text("previous print")
    (queue / "part.gcode").write_bytes(GCODE)
    run_folder_queue(queue, done, port="TEST", sweep=SweepConfig(poll_interval=0.1))
    assert not list(queue.iterdir())
    assert (done / "part.gcode").read_text() == "previous print"
    assert len(list(done.iterdir())) == 2
    assert printer.frames.index("M140 S0") < printer.frames.index("G1 Y0 F1200")
    assert printer.frames[-1] == "M400"


def test_preview_tracks_compact_modal_commands_and_caps_segments(tmp_path: Path):
    path = tmp_path / "part.gcode"
    path.write_text("G90\nG1X20Y20Z.2\nG1X21E1\nG1X22E2\nG91\nG1X1E1\n")
    preview = parse_gcode_preview(path, max_total_segments=2)
    assert preview["estimated_filament_mm"] == 3
    assert preview["bounds"]["max_x"] == 23
    assert len(preview["layers"][0]["segments"]) <= 8


def test_pausing_blocks_following_commands_and_resume_drains(tmp_path, printer):
    printer.block_stream.clear()
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        client.post("/api/printer/connect").raise_for_status()
        fixture = GCODE.replace(b"M84", b"G1 X60 E1\nM84")
        client.post(
            "/api/upload", files={"file": ("part.gcode", fixture)}
        ).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        assert printer.waiting.wait(timeout=2)
        client.post("/api/printer/pause").raise_for_status()
        assert (
            client.post("/api/printer/gcode", json={"command": "G28"}).status_code
            == 409
        )
        client.post("/api/printer/tune", json={"speed_pct": 75}).raise_for_status()
        printer.responses.append(b"ok\n")
        until = time.monotonic() + 2
        while "M220 S75" not in printer.frames and time.monotonic() < until:
            time.sleep(0.01)
        assert "M220 S75" in printer.frames
        assert "G1 X60 E1" not in printer.frames
        client.post("/api/printer/resume").raise_for_status()
        wait_state(client, "awaiting_clear")
        assert "G1 X60 E1" in printer.frames


def test_changed_library_file_is_never_streamed(tmp_path, printer):
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post(
            "/api/upload", files={"file": ("part.gcode", GCODE)}
        ).raise_for_status()
        (tmp_path / "part.gcode").write_text("G28\nG1 X99\n")
        client.post("/api/queue/start").raise_for_status()
        state = wait_state(client, "error")
        assert "Queued G-code changed" in state["last_error"]
        assert "G1 X99" not in printer.frames
        assert not state["queue"]
        assert state["history"][0]["status"] == "failed"


def test_motion_pipeline_replays_only_unaccepted_tail(monkeypatch, printer):
    writes = []
    ordinary_write = printer.write

    def write(data):
        frames = data.lstrip(b"\n").splitlines(keepends=True)
        writes.append((len(data), len(frames)))
        if len(frames) == 1:
            return ordinary_write(data)
        # Marlin rejects line two before consuming the previously accepted line.
        printer.responses.extend(
            (b"Error:checksum mismatch\n", b"Resend: 2\n", b"ok\n")
        )
        ordinary_write(frames[0])
        return len(data)

    monkeypatch.setattr(printer, "write", write)
    with MarlinPrinter("TEST", ack_timeout=0.25, pipeline=True) as session:
        sent = []
        session.stream_commands(
            ["G1 X1", "G1 X2", "G1 X3", "M400", "G1 X4", "G1 X5"], on_sent=sent.append
        )
        assert sent == list(range(1, 7))
        assert writes[1][1] == 3 and writes[1][0] <= 96
        assert all(count == 1 for _, count in writes[2:])
        assert printer.frames == [
            "M110 N0",
            "G1 X1",
            "G1 X2",
            "G1 X3",
            "M400",
            "G1 X4",
            "G1 X5",
        ]


def test_print_now_pid_and_simulator(tmp_path):
    from kobra_queue.simulator import SimulatedPrinter

    manager = PrinterManager(
        simulated=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
        printer_factory=SimulatedPrinter,
    )
    with TestClient(
        create_app(manager, auto_connect=True), base_url="http://localhost"
    ) as client:
        assert client.get("/api/state").json()["simulated"]
        client.post("/api/printer/pid/hotend").raise_for_status()
        assert "Simulated PID autotune finished" in str(
            wait_state(client, "idle")["logs"]
        )
        first = client.post(
            "/api/upload", files={"file": ("queued.gcode", GCODE)}
        ).json()["job"]
        now = client.post(
            "/api/upload", files={"file": ("priority.gcode", GCODE)}
        ).json()["job"]
        client.post(f"/api/queue/{now['id']}/start").raise_for_status()
        state = wait_state(client, "awaiting_clear")
        assert state["queue"][0]["id"] == first["id"]
        assert state["history"][0]["id"] == now["id"]
        client.delete("/api/history").raise_for_status()
        assert not client.get("/api/state").json()["history"]


def test_skip_cooldown_applies_to_one_copy(tmp_path, printer, monkeypatch):
    writer = printer.write

    def warm_bed(data):
        result = writer(data)
        if b" M105*" in data:
            printer.responses[-1] = printer.responses[-1].replace(b"B:24.0", b"B:45.0")
        return result

    monkeypatch.setattr(printer, "write", warm_bed)
    manager = PrinterManager(
        port="TEST",
        usb_stream=True,
        upload_dir=tmp_path,
        sliced_dir=tmp_path / "sliced",
    )
    with TestClient(create_app(manager), base_url="http://localhost") as client:
        client.post("/api/printer/connect").raise_for_status()
        client.post(
            "/api/settings/options", json={"auto_push": True}
        ).raise_for_status()
        client.post(
            "/api/upload",
            data={"repeat_count": 2},
            files={"file": ("part.gcode", GCODE)},
        ).raise_for_status()
        client.post("/api/queue/start").raise_for_status()
        wait_state(client, "cooldown")
        assert "G1 Y0 F1200" not in printer.frames
        client.post("/api/printer/skip-cooldown").raise_for_status()
        until = time.monotonic() + 2
        while time.monotonic() < until:
            state = client.get("/api/state").json()
            if state["state"] == "cooldown" and state["active_copy"] == 2:
                break
            time.sleep(0.01)
        assert state["active_copy"] == 2
        assert printer.frames.count("G1 Y0 F1200") == 1
        client.post("/api/printer/estop").raise_for_status()
