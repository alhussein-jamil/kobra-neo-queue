"""Multi-user FastAPI + WebSocket server for Kobra Neo print queue & 3D monitor."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .gcode import analyze_gcode, iter_gcode_commands, parse_gcode_preview
from .marlin import MarlinError, MarlinPrinter, Temperatures, find_ch340_port, parse_bed_mesh
from .power import prevent_windows_sleep
from .runner import SweepConfig, _execute_push_off_sweep

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

GRIPPER_PARTS_REMAINING: list[tuple[str, int]] = [
    ("01a_winch_base_v3.gcode", 3),
    ("01b_winch_motor_clamp_v3.gcode", 3),
    ("02a_spool_body_v3.gcode", 3),
    ("02b_spool_cap_v3.gcode", 3),
    ("03_ceiling_anchor_v3.gcode", 3),
    ("04a_effector_deck_v31.gcode", 1),
    ("04b_electronics_lid_v3.gcode", 1),
    ("04c_gripper_dual_sg90_plate_v32.gcode", 1),
    ("05a_direct_arm_left_v32.gcode", 1),
    ("05b_direct_arm_right_v32.gcode", 1),
    ("06a_spork_tip_left_v3.gcode", 1),
    ("06b_spork_tip_right_v3.gcode", 1),
]


def filter_gcode_for_options(commands: Iterator[str], recalibrate_g29: bool) -> Iterator[str]:
    """Optionally replace G29 with M420 S1 so prints reuse the saved EEPROM mesh."""
    for cmd in commands:
        word = cmd.split(None, 1)[0].upper()
        if word == "G29" and not recalibrate_g29:
            yield "M420 S1"
        else:
            yield cmd


class _WebLogHandler(logging.Handler):
    """Captures logs into a bounded ring buffer for WebSocket broadcast."""

    def __init__(self, buf: deque[dict[str, str]]) -> None:
        super().__init__()
        self._buf = buf

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buf.append(
                {
                    "ts": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                    "level": record.levelname,
                    "msg": record.getMessage(),
                }
            )
        except Exception:  # noqa: BLE001
            pass


@dataclass
class QueueItem:
    id: str
    filename: str
    filepath: str
    repeat_count: int = 1
    completed_copies: int = 0
    submitted_by: str = "User"
    status: str = "queued"
    total_commands: int = 0
    total_layers: int = 0
    filament_mm: float = 0.0
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))


@dataclass
class QueueOptions:
    auto_push: bool = True
    recalibrate_g29: bool = False
    pause_after_job: bool = False


class PrinterManager:
    """Thread-safe coordinator for serial printer, multi-user queue, live tuning, and 3D previews."""

    def __init__(
        self,
        port: Optional[str] = None,
        baud: int = 115200,
        sweep: SweepConfig = SweepConfig(),
        upload_dir: Path = Path("queue"),
        sliced_dir: Path = Path("sliced_gripper"),
    ) -> None:
        self.port = port
        self.baud = baud
        self.sweep = sweep
        self.options = QueueOptions()
        self.upload_dir = upload_dir
        self.sliced_dir = sliced_dir
        self.upload_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._io_lock = threading.RLock()
        self._printer: Optional[MarlinPrinter] = None
        self._connected_port: Optional[str] = None
        self._firmware: str = ""

        # disconnected|idle|printing|paused|cooldown|ejecting|awaiting_clear|calibrating|error
        self.state: str = "disconnected"
        self.last_error: str = ""
        self.clear_prompt: str = ""
        self.z_offset: float = 0.0
        self.bed_mesh: Optional[dict[str, Any]] = None
        self.paper_test_active: bool = False

        self.pos: dict[str, float] = {"x": 0.0, "y": 0.0, "z": 0.0}
        self.tune: dict[str, Any] = {
            "speed_pct": 100,
            "flow_pct": 100,
            "fan_pct": 0,
            "linear_advance_k": 0.0,
        }
        self.temps: dict[str, float] = {
            "hotend": 0.0,
            "hotend_target": 0.0,
            "bed": 0.0,
            "bed_target": 0.0,
        }
        self.temp_history: deque[dict[str, Any]] = deque(maxlen=120)
        self.logs: deque[dict[str, str]] = deque(maxlen=300)

        self.queue: list[QueueItem] = []
        self.history: list[QueueItem] = []
        self.active_job_id: Optional[str] = None
        self.active_copy: int = 0
        self.sent_cmds: int = 0
        self.total_cmds: int = 0
        self.current_layer: int = 0
        self.total_layers: int = 0
        self.job_started_at: Optional[float] = None

        self.cooldown_skip = threading.Event()
        self._bed_clear_event = threading.Event()
        self._pause_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._bg_action_thread: Optional[threading.Thread] = None
        self._preview_cache: dict[str, tuple[float, dict]] = {}
        self._layer_ends: list[int] = []
        self._ws_users: dict[str, str] = {}

        handler = _WebLogHandler(self.logs)
        handler.setLevel(logging.INFO)
        logging.getLogger().addHandler(handler)

        self._poller_stop = threading.Event()
        self._poller_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poller_thread.start()

    def register_ws_user(self, client_id: str, username: str) -> None:
        with self._lock:
            self._ws_users[client_id] = username.strip() or "Guest"

    def unregister_ws_user(self, client_id: str) -> None:
        with self._lock:
            self._ws_users.pop(client_id, None)

    def _poll_loop(self) -> None:
        while not self._poller_stop.is_set():
            time.sleep(3.0)
            with self._lock:
                can_poll = self._printer is not None and self.state in ("idle", "awaiting_clear")
            if can_poll:
                try:
                    with self._io_lock:
                        if self._printer is not None and self.state in ("idle", "awaiting_clear"):
                            t = self._printer.get_temperatures()
                            self._record_temp(t)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Printer disconnected during idle poll: %s", exc)
                    with self._io_lock:
                        if self._printer is not None:
                            try:
                                self._printer.close()
                            except Exception:  # noqa: BLE001
                                pass
                        with self._lock:
                            self._printer = None
                            self._connected_port = None
                            self.state = "disconnected"
                            self.last_error = "USB serial disconnected"

    def _record_temp(self, t: Temperatures) -> None:
        with self._lock:
            self.temps = {
                "hotend": round(t.hotend, 2),
                "hotend_target": round(t.hotend_target, 2),
                "bed": round(t.bed, 2),
                "bed_target": round(t.bed_target, 2),
            }
            self.temp_history.append(
                {
                    "ts": datetime.now().strftime("%H:%M:%S"),
                    "h": self.temps["hotend"],
                    "ht": self.temps["hotend_target"],
                    "b": self.temps["bed"],
                    "bt": self.temps["bed_target"],
                }
            )

    def _record_pos(self, x: float, y: float, z: float) -> None:
        with self._lock:
            self.pos = {"x": round(x, 2), "y": round(y, 2), "z": round(z, 2)}

    def get_preview(self, filepath: Path) -> dict:
        key = str(filepath.resolve())
        mtime = filepath.stat().st_mtime
        with self._lock:
            cached = self._preview_cache.get(key)
            if cached and cached[0] == mtime:
                return cached[1]
        data = parse_gcode_preview(filepath)
        with self._lock:
            self._preview_cache[key] = (mtime, data)
        return data

    def connect(self, port: Optional[str] = None) -> None:
        with self._io_lock:
            if self._printer is not None:
                return
            resolved = port or self.port or find_ch340_port()
            printer = MarlinPrinter(resolved, baud=self.baud)
            printer.connect()
            fw_lines = printer.get_firmware_info()
            t = printer.get_temperatures()
            m851 = " ".join(printer.send_command("M851"))
            z_off = 0.0
            for tok in m851.split():
                if tok.startswith("Z"):
                    try:
                        z_off = float(tok[1:])
                    except ValueError:
                        pass
            mesh = parse_bed_mesh(printer.send_command("M420 V"))
            fw_raw = fw_lines[0] if fw_lines else "Marlin"
            if "FIRMWARE_NAME:" in fw_raw:
                fw_short = fw_raw.split("FIRMWARE_NAME:", 1)[1].split("SOURCE_CODE_URL:", 1)[0].strip()
            else:
                fw_short = fw_raw
            with self._lock:
                self._printer = printer
                self._connected_port = resolved
                self._firmware = fw_short
                self.z_offset = z_off
                self.bed_mesh = mesh
                self.state = "idle"
                self.last_error = ""
                self.clear_prompt = ""
            self._record_temp(t)

    def disconnect(self) -> None:
        with self._io_lock:
            if self.state in ("printing", "paused", "cooldown", "ejecting", "calibrating"):
                raise HTTPException(status_code=409, detail="Stop active operation before disconnecting.")
            if self._printer is not None:
                try:
                    self._printer.close()
                finally:
                    with self._lock:
                        self._printer = None
                        self._connected_port = None
                        self.state = "disconnected"
                        self.clear_prompt = ""

    def _require_idle_printer(self) -> MarlinPrinter:
        if self._printer is None:
            raise HTTPException(status_code=400, detail="Printer is not connected.")
        if self.state not in ("idle", "error", "awaiting_clear"):
            raise HTTPException(
                status_code=409,
                detail=f"Printer is busy ({self.state}). Pause or stop first.",
            )
        return self._printer

    def send_manual_gcode(self, cmd: str) -> list[str]:
        clean = cmd.strip()
        if not clean:
            return []
        if self._printer is None:
            raise HTTPException(status_code=400, detail="Printer is not connected.")
        if self.state in ("printing", "paused"):
            self._printer.inject_command(clean)
            return ["queued (mid-print)"]
        with self._io_lock:
            p = self._require_idle_printer()
            res = p.send_command(clean)
            upper = clean.upper()
            if upper.startswith("M851"):
                for tok in " ".join(res).split():
                    if tok.startswith("Z"):
                        try:
                            self.z_offset = float(tok[1:])
                        except ValueError:
                            pass
            elif upper.startswith("M420"):
                mesh = parse_bed_mesh(res)
                if mesh:
                    with self._lock:
                        self.bed_mesh = mesh
            return res

    def apply_live_tune(
        self,
        speed_pct: Optional[int] = None,
        flow_pct: Optional[int] = None,
        fan_pct: Optional[int] = None,
        hotend_target: Optional[float] = None,
        bed_target: Optional[float] = None,
        babystep_z: Optional[float] = None,
        linear_advance_k: Optional[float] = None,
    ) -> list[str]:
        """Apply live tuning commands both mid-print (via priority queue) and while idle."""
        if self._printer is None:
            raise HTTPException(status_code=400, detail="Printer is not connected.")

        cmds: list[str] = []
        with self._lock:
            if speed_pct is not None:
                val = max(10, min(300, int(speed_pct)))
                self.tune["speed_pct"] = val
                cmds.append(f"M220 S{val}")
            if flow_pct is not None:
                val = max(50, min(150, int(flow_pct)))
                self.tune["flow_pct"] = val
                cmds.append(f"M221 S{val}")
            if fan_pct is not None:
                pct = max(0, min(100, int(fan_pct)))
                self.tune["fan_pct"] = pct
                cmds.append("M107" if pct == 0 else f"M106 S{int(round(pct * 2.55))}")
            if hotend_target is not None:
                val = max(0, min(260, int(round(hotend_target))))
                self.temps["hotend_target"] = float(val)
                cmds.append(f"M104 S{val}")
            if bed_target is not None:
                val = max(0, min(110, int(round(bed_target))))
                self.temps["bed_target"] = float(val)
                cmds.append(f"M140 S{val}")
            if babystep_z is not None:
                delta = round(float(babystep_z), 3)
                self.z_offset = round(self.z_offset + delta, 3)
                if self.state in ("printing", "paused"):
                    cmds.append(f"M290 Z{delta:.3f}")
                else:
                    cmds.append(f"M851 Z{self.z_offset:.2f}")
            if linear_advance_k is not None:
                k = max(0.0, min(0.5, round(float(linear_advance_k), 3)))
                self.tune["linear_advance_k"] = k
                cmds.append(f"M900 K{k:.3f}")

        if not cmds:
            return []

        if self.state in ("printing", "paused"):
            for c in cmds:
                self._printer.inject_command(c)
        else:
            with self._io_lock:
                for c in cmds:
                    self._printer.send_command(c)
        return cmds

    def jog(self, axis: str, delta: float, feed: int = 1800) -> list[str]:
        ax = axis.upper()
        if ax not in ("X", "Y", "Z", "E"):
            raise HTTPException(status_code=400, detail=f"Invalid axis: {axis}")
        with self._io_lock:
            p = self._require_idle_printer()
            p.send_command("G91")
            res = p.send_command(f"G1 {ax}{delta:.2f} F{feed}")
            p.send_command("G90")
            with self._lock:
                if ax == "X":
                    self.pos["x"] = round(max(0.0, min(220.0, self.pos["x"] + delta)), 2)
                elif ax == "Y":
                    self.pos["y"] = round(max(0.0, min(220.0, self.pos["y"] + delta)), 2)
                elif ax == "Z":
                    self.pos["z"] = round(max(0.0, min(250.0, self.pos["z"] + delta)), 2)
            return res

    def refresh_mesh(self) -> Optional[dict[str, Any]]:
        with self._io_lock:
            p = self._require_idle_printer()
            mesh = parse_bed_mesh(p.send_command("M420 V"))
            with self._lock:
                self.bed_mesh = mesh
            return mesh

    def _run_bg_action(self, name: str, fn) -> None:
        with self._lock:
            if self._bg_action_thread and self._bg_action_thread.is_alive():
                raise HTTPException(status_code=409, detail="Another calibration/maintenance action is running.")
            if self._printer is None:
                raise HTTPException(status_code=400, detail="Printer is not connected.")
            if self.state not in ("idle", "error"):
                raise HTTPException(status_code=409, detail=f"Printer is busy ({self.state}).")
            self.state = "calibrating"
        logger.info("Starting background action: %s", name)

        def _wrapper() -> None:
            try:
                with self._io_lock:
                    fn()
            except Exception as exc:  # noqa: BLE001
                logger.exception("Action '%s' failed: %s", name, exc)
                with self._lock:
                    self.last_error = str(exc)
            finally:
                with self._lock:
                    if self.state == "calibrating":
                        self.state = "idle" if self._printer is not None else "disconnected"

        self._bg_action_thread = threading.Thread(target=_wrapper, daemon=True)
        self._bg_action_thread.start()

    def start_autolevel(self) -> None:
        def _do() -> None:
            p = self._printer
            assert p is not None
            p.send_command("M140 S60")
            p.send_command("M104 S120")
            p.send_command("M190 S60")
            p.send_command("G28")
            p.send_command("G29")
            p.send_command("M500")
            mesh = parse_bed_mesh(p.send_command("M420 V"))
            p.send_command("M104 S0")
            p.send_command("M140 S0")
            with self._lock:
                self.bed_mesh = mesh
            logger.info("Auto-leveling G29 complete and saved to EEPROM.")

        self._run_bg_action("G29 Auto-Level", _do)

    def start_paper_test(self) -> None:
        def _do() -> None:
            p = self._printer
            assert p is not None
            p.send_command("M140 S60")
            p.send_command("M104 S120")
            p.send_command("M190 S60")
            p.send_command("G28")
            p.send_command("M420 S1")
            p.send_command("G90")
            p.send_command("G1 Z10 F600")
            p.send_command("G1 X110 Y110 F3000")
            p.send_command("G1 Z0 F200")
            p.send_command("M400")
            self._record_pos(110.0, 110.0, 0.0)
            with self._lock:
                self.paper_test_active = True
            logger.info("Paper test ready at X110 Y110 Z0 (M851 Z%.2f).", self.z_offset)

        self._run_bg_action("Paper Test Start", _do)

    def step_paper_test(self, delta: float) -> None:
        def _do() -> None:
            p = self._printer
            assert p is not None
            with self._lock:
                self.z_offset = round(self.z_offset + delta, 2)
                z_val = self.z_offset
            p.send_command(f"M851 Z{z_val:.2f}")
            p.send_command("M500")
            p.send_command("G28")
            p.send_command("M420 S1")
            p.send_command("G90")
            p.send_command("G1 Z10 F600")
            p.send_command("G1 X110 Y110 F3000")
            p.send_command("G1 Z0 F200")
            p.send_command("M400")
            self._record_pos(110.0, 110.0, 0.0)
            logger.info("Paper test stepped to M851 Z%.2f.", z_val)

        self._run_bg_action("Paper Test Step", _do)

    def finish_paper_test(self) -> None:
        with self._io_lock:
            p = self._require_idle_printer()
            p.send_command("M500")
            p.send_command("G90")
            p.send_command("G1 Z15 F600")
            p.send_command("M104 S0")
            p.send_command("M140 S0")
            with self._lock:
                self.paper_test_active = False
            logger.info("Paper test finished. Saved M851 Z%.2f.", self.z_offset)

    def run_filament_macro(self, action: str) -> None:
        if action not in ("load", "unload"):
            raise HTTPException(status_code=400, detail="Action must be 'load' or 'unload'.")

        def _do() -> None:
            p = self._printer
            assert p is not None
            p.send_command("M104 S205")
            p.send_command("M109 S205")
            p.send_command("G91")
            p.send_command("M83")
            if action == "load":
                p.send_command("G1 E45 F300")
                p.send_command("G1 E15 F150")
            else:
                p.send_command("G1 E5 F200")
                p.send_command("G1 E-60 F600")
            p.send_command("G90")
            p.send_command("M400")
            logger.info("Filament %s complete.", action)

        self._run_bg_action(f"Filament {action}", _do)

    def run_dry_sweep(self) -> None:
        def _do() -> None:
            p = self._printer
            assert p is not None
            p.send_command("M104 S0")
            p.send_command("M140 S0")
            p.send_command("M107")
            p.send_command("G28")
            p.send_command("M400")
            _execute_push_off_sweep(p, self.sweep)

        self._run_bg_action("Dry-Sweep", _do)

    def add_job(self, filepath: Path, repeat_count: int = 1, submitted_by: str = "User") -> QueueItem:
        if not filepath.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {filepath}")
        preview = self.get_preview(filepath)
        item = QueueItem(
            id=uuid.uuid4().hex[:8],
            filename=filepath.name,
            filepath=str(filepath.resolve()),
            repeat_count=max(1, repeat_count),
            submitted_by=submitted_by.strip() or "User",
            total_commands=preview["total_commands"],
            total_layers=preview["total_layers"],
            filament_mm=preview["estimated_filament_mm"],
        )
        with self._lock:
            self.queue.append(item)
        logger.info("Queued '%s' x%d (by %s)", item.filename, item.repeat_count, item.submitted_by)
        return item

    def load_gripper_remaining(self, submitted_by: str = "Alhus") -> list[QueueItem]:
        added: list[QueueItem] = []
        for fname, qty in GRIPPER_PARTS_REMAINING:
            fpath = self.sliced_dir / fname
            if fpath.is_file():
                added.append(self.add_job(fpath, repeat_count=qty, submitted_by=submitted_by))
        return added

    def remove_job(self, job_id: str) -> None:
        with self._lock:
            for idx, item in enumerate(self.queue):
                if item.id == job_id:
                    if item.id == self.active_job_id:
                        raise HTTPException(status_code=409, detail="Cannot remove actively printing job.")
                    self.queue.pop(idx)
                    return
        raise HTTPException(status_code=404, detail="Job not found in queue.")

    def update_job_qty(self, job_id: str, delta: int) -> None:
        with self._lock:
            for item in self.queue:
                if item.id == job_id:
                    min_qty = max(1, item.completed_copies + (1 if item.id == self.active_job_id else 0))
                    item.repeat_count = max(min_qty, item.repeat_count + delta)
                    return
        raise HTTPException(status_code=404, detail="Job not found.")

    def move_job(self, job_id: str, direction: int) -> None:
        with self._lock:
            for idx, item in enumerate(self.queue):
                if item.id == job_id:
                    new_idx = idx + direction
                    if 0 <= new_idx < len(self.queue):
                        if self.queue[new_idx].id == self.active_job_id or item.id == self.active_job_id:
                            return
                        self.queue[idx], self.queue[new_idx] = self.queue[new_idx], self.queue[idx]
                    return

    def move_job_to_top(self, job_id: str) -> None:
        with self._lock:
            for idx, item in enumerate(self.queue):
                if item.id == job_id:
                    if item.id == self.active_job_id:
                        return
                    target = 1 if (self.queue and self.queue[0].id == self.active_job_id) else 0
                    self.queue.pop(idx)
                    self.queue.insert(target, item)
                    return

    def reorder_queue(self, order_ids: list[str]) -> None:
        with self._lock:
            by_id = {j.id: j for j in self.queue}
            reordered = [by_id[jid] for jid in order_ids if jid in by_id]
            seen = {j.id for j in reordered}
            for j in self.queue:
                if j.id not in seen:
                    reordered.append(j)
            self.queue = reordered

    def requeue_history(self, job_id: str, submitted_by: str = "User") -> QueueItem:
        with self._lock:
            found = next((h for h in self.history if h.id == job_id), None)
        if not found:
            raise HTTPException(status_code=404, detail="History item not found.")
        return self.add_job(Path(found.filepath), repeat_count=1, submitted_by=submitted_by)

    def start_queue(self) -> None:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                return
            if not self.queue:
                raise HTTPException(status_code=400, detail="Queue is empty.")
            self._stop_event.clear()
            self._pause_event.clear()
            self._bed_clear_event.clear()
            self._worker_thread = threading.Thread(target=self._queue_worker, daemon=True)
            self._worker_thread.start()

    def pause(self) -> None:
        self._pause_event.set()
        with self._lock:
            if self.state == "printing":
                self.state = "paused"
        logger.warning("Print paused by user.")

    def resume(self) -> None:
        self._pause_event.clear()
        with self._lock:
            if self.state == "paused":
                self.state = "printing"
        logger.info("Print resumed by user.")

    def skip_cooldown(self) -> None:
        self.cooldown_skip.set()

    def confirm_bed_clear(self) -> None:
        with self._lock:
            self.clear_prompt = ""
        self._bed_clear_event.set()
        logger.info("User confirmed bed is clear; continuing queue.")

    def emergency_stop(self) -> None:
        self._stop_event.set()
        self._pause_event.clear()
        self.cooldown_skip.set()
        self._bed_clear_event.set()
        if self._printer is not None:
            self._printer.emergency_stop()
        with self._lock:
            if self.active_job_id:
                for item in self.queue:
                    if item.id == self.active_job_id:
                        item.status = "cancelled"
            self.active_job_id = None
            self.clear_prompt = ""
            self.state = "idle" if self._printer is not None else "disconnected"
        logger.warning("Emergency stop triggered from web UI.")

    def _has_more_work(self, current_item: QueueItem, copy_i: int) -> bool:
        with self._lock:
            if copy_i < current_item.repeat_count:
                return True
            return any(j.status == "queued" and j.id != current_item.id for j in self.queue)

    def _queue_worker(self) -> None:
        try:
            if self._printer is None:
                self.connect()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state = "error"
                self.last_error = str(exc)
            logger.exception("Failed to connect before starting queue.")
            return

        prev_m84 = False
        with prevent_windows_sleep():
            while not self._stop_event.is_set():
                with self._lock:
                    next_item = next((j for j in self.queue if j.status == "queued"), None)
                    if next_item is None:
                        break
                    self.active_job_id = next_item.id
                    next_item.status = "printing"

                fpath = Path(next_item.filepath)
                preview = self.get_preview(fpath)
                self._layer_ends = [ly["cmd_end"] for ly in preview["layers"]]
                analysis = analyze_gcode(fpath)

                try:
                    for copy_i in range(next_item.completed_copies + 1, next_item.repeat_count + 1):
                        if self._stop_event.is_set():
                            raise InterruptedError("Stopped")

                        with self._lock:
                            self.state = "printing"
                            self.clear_prompt = ""
                            self.active_copy = copy_i
                            self.sent_cmds = 0
                            self.total_cmds = analysis.total_commands
                            self.current_layer = 0
                            self.total_layers = len(self._layer_ends)
                            self.job_started_at = time.monotonic()
                            recal = self.options.recalibrate_g29

                        with self._io_lock:
                            printer = self._printer
                            assert printer is not None
                            if not analysis.has_g28:
                                if prev_m84:
                                    logger.warning("Homing safely (previous job ended with M84).")
                                printer.send_command("G28")
                                printer.send_command("G90")
                                printer.send_command("M400")

                            def _on_sent(n: int) -> None:
                                self.sent_cmds = n
                                while (
                                    self.current_layer < len(self._layer_ends)
                                    and n > self._layer_ends[self.current_layer]
                                ):
                                    self.current_layer += 1

                            cmds_iter = filter_gcode_for_options(
                                iter_gcode_commands(fpath), recalibrate_g29=recal
                            )
                            printer.stream_commands(
                                cmds_iter,
                                on_sent=_on_sent,
                                on_temp=self._record_temp,
                                on_pos=self._record_pos,
                                pause_event=self._pause_event,
                                stop_event=self._stop_event,
                            )
                            printer.send_command("M400")
                            prev_m84 = analysis.ends_with_m84

                            with self._lock:
                                do_push = self.options.auto_push
                                pause_after = self.options.pause_after_job
                                more_work = self._has_more_work(next_item, copy_i)

                            if do_push:
                                with self._lock:
                                    self.state = "cooldown"
                                    next_item.status = "cooldown"
                                self.cooldown_skip.clear()

                                for cmd in ("G91", "G1 E-2 F1800", "G1 Z10 F600", "G90"):
                                    printer.send_command(cmd)
                                printer.send_command("M104 S0")
                                printer.send_command("M140 S0")
                                printer.send_command("M106 S255")

                                while not self._stop_event.is_set() and not self.cooldown_skip.is_set():
                                    t = printer.get_temperatures()
                                    self._record_temp(t)
                                    if t.bed <= self.sweep.eject_temp:
                                        break
                                    time.sleep(self.sweep.poll_interval)

                                printer.send_command("M107")
                                if not self._stop_event.is_set():
                                    with self._lock:
                                        self.state = "ejecting"
                                        next_item.status = "ejecting"
                                    _execute_push_off_sweep(printer, self.sweep)
                            else:
                                # Auto-Push is OFF: cool down safely, present bed, alert user!
                                for cmd in ("G91", "G1 E-2 F1800", "G1 Z15 F600", "G90"):
                                    printer.send_command(cmd)
                                printer.send_command("M104 S0")
                                printer.send_command("M140 S0")
                                printer.send_command("M107")
                                printer.send_command("G1 Y215 F3000")
                                printer.send_command("M400")
                                printer.send_command("M300 S1500 P250")
                                printer.send_command("M300 S2000 P250")

                                if more_work and not pause_after and not self._stop_event.is_set():
                                    printer.send_command("M117 Remove part!")
                                    self._bed_clear_event.clear()
                                    with self._lock:
                                        self.state = "awaiting_clear"
                                        next_item.status = "awaiting_clear"
                                        self.clear_prompt = (
                                            f"Finished '{next_item.filename}' ({copy_i}/{next_item.repeat_count}). "
                                            "Auto-Push is OFF — remove the part from the bed, then click 'Bed Clear — Start Next Job'."
                                        )
                                    logger.warning(self.clear_prompt)
                                    while not self._bed_clear_event.is_set() and not self._stop_event.is_set():
                                        time.sleep(0.3)
                                    if not self._stop_event.is_set():
                                        printer.send_command("M117 Printing...")

                        with self._lock:
                            next_item.completed_copies = copy_i
                            if self.options.pause_after_job:
                                self.options.pause_after_job = False
                                logger.info("Paused queue after current job as requested.")
                                next_item.status = "done" if copy_i >= next_item.repeat_count else "queued"
                                if next_item.status == "done":
                                    self.queue.remove(next_item)
                                    self.history.insert(0, next_item)
                                self.active_job_id = None
                                self.state = "idle"
                                return

                    with self._lock:
                        next_item.status = "done"
                        self.queue.remove(next_item)
                        self.history.insert(0, next_item)
                        self.active_job_id = None

                except InterruptedError:
                    logger.warning("Queue stopped by user.")
                    break
                except (MarlinError, Exception) as exc:  # noqa: BLE001
                    logger.exception("Print job failed: %s", exc)
                    with self._lock:
                        next_item.status = "failed"
                        self.state = "error"
                        self.last_error = str(exc)
                        self.active_job_id = None
                    if self._printer is not None:
                        self._printer.emergency_stop()
                    return

        with self._lock:
            self.active_job_id = None
            self.clear_prompt = ""
            if self.state not in ("error", "disconnected"):
                self.state = "idle"
        logger.info("Queue worker finished.")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            elapsed = (
                round(time.monotonic() - self.job_started_at, 1)
                if self.job_started_at and self.state in ("printing", "paused")
                else 0.0
            )
            pct = (
                round((self.sent_cmds * 100.0) / self.total_cmds, 1)
                if self.total_cmds > 0 and self.state in ("printing", "paused")
                else 0.0
            )
            eta = (
                round((elapsed * (100.0 - pct)) / pct, 0)
                if pct > 1.0 and elapsed > 5.0
                else None
            )
            cmds_per_sec = (
                round(self.sent_cmds / elapsed, 1) if elapsed > 2.0 and self.sent_cmds > 0 else 0.0
            )
            active_item = next(
                (j for j in self.queue if j.id == self.active_job_id), None
            )
            return {
                "state": self.state,
                "port": self._connected_port,
                "firmware": self._firmware,
                "z_offset": self.z_offset,
                "last_error": self.last_error,
                "clear_prompt": self.clear_prompt,
                "paper_test_active": self.paper_test_active,
                "pos": self.pos,
                "tune": self.tune,
                "options": asdict(self.options),
                "bed_mesh": self.bed_mesh,
                "usb_stats": {
                    "in_flight": self._printer.in_flight_count if self._printer else 0,
                    "resends": self._printer.resend_count if self._printer else 0,
                    "cmds_per_sec": cmds_per_sec,
                },
                "connected_users": sorted(set(self._ws_users.values())),
                "connected_count": len(self._ws_users),
                "temps": self.temps,
                "temp_history": list(self.temp_history),
                "sweep": asdict(self.sweep),
                "active_job": asdict(active_item) if active_item else None,
                "active_copy": self.active_copy,
                "sent_cmds": self.sent_cmds,
                "total_cmds": self.total_cmds,
                "progress_pct": pct,
                "current_layer": self.current_layer,
                "total_layers": self.total_layers,
                "elapsed_s": elapsed,
                "eta_s": eta,
                "queue": [asdict(j) for j in self.queue],
                "history": [asdict(j) for j in self.history[:30]],
                "logs": list(self.logs)[-100:],
            }


class QueueFileRequest(BaseModel):
    filename: str
    repeat_count: int = 1
    submitted_by: str = "User"


class GcodeRequest(BaseModel):
    command: str


class JogRequest(BaseModel):
    axis: str
    delta: float
    feed: int = 1800


class SweepSettingsRequest(BaseModel):
    eject_temp: Optional[float] = None
    sweep_z: Optional[float] = None


class OptionsRequest(BaseModel):
    auto_push: Optional[bool] = None
    recalibrate_g29: Optional[bool] = None
    pause_after_job: Optional[bool] = None


class TuneRequest(BaseModel):
    speed_pct: Optional[int] = None
    flow_pct: Optional[int] = None
    fan_pct: Optional[int] = None
    hotend_target: Optional[float] = None
    bed_target: Optional[float] = None
    babystep_z: Optional[float] = None
    linear_advance_k: Optional[float] = None


class PaperStepRequest(BaseModel):
    delta: float


class QtyRequest(BaseModel):
    delta: int


class ReorderRequest(BaseModel):
    order: list[str]


def create_app(manager: PrinterManager) -> FastAPI:
    app = FastAPI(title="Kobra Neo Print Queue")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        return manager.snapshot()

    @app.get("/api/files")
    def list_available_files() -> dict[str, Any]:
        sliced = sorted(p.name for p in manager.sliced_dir.glob("*.gcode")) if manager.sliced_dir.exists() else []
        queued = sorted(p.name for p in manager.upload_dir.glob("*.gcode")) if manager.upload_dir.exists() else []
        meta: list[dict[str, Any]] = []
        seen: set[str] = set()
        for folder in (manager.upload_dir, manager.sliced_dir):
            if not folder.exists():
                continue
            for p in sorted(folder.glob("*.gcode")):
                if p.name in seen:
                    continue
                seen.add(p.name)
                meta.append(
                    {
                        "name": p.name,
                        "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                        "source": folder.name,
                    }
                )
        return {"sliced_gripper": sliced, "queue_dir": queued, "files": meta}

    @app.delete("/api/files/{filename}")
    def delete_library_file(filename: str) -> dict[str, bool]:
        safe_name = Path(filename).name
        for folder in (manager.upload_dir, manager.sliced_dir):
            cand = folder / safe_name
            if cand.is_file():
                cand.unlink()
                return {"ok": True}
        raise HTTPException(status_code=404, detail=f"File not found: {safe_name}")

    @app.get("/api/gcode/{filename}/preview")
    def gcode_preview(filename: str) -> dict:
        for folder in (manager.sliced_dir, manager.upload_dir):
            cand = folder / filename
            if cand.is_file():
                return manager.get_preview(cand)
        raise HTTPException(status_code=404, detail=f"G-code not found: {filename}")

    @app.post("/api/upload")
    async def upload_gcode(
        file: UploadFile = File(...),
        repeat_count: int = Form(1),
        submitted_by: str = Form("User"),
        auto_start: bool = Form(False),
    ) -> dict[str, Any]:
        if not file.filename or not file.filename.lower().endswith(".gcode"):
            raise HTTPException(status_code=400, detail="Only .gcode files are supported.")
        safe_name = Path(file.filename).name
        dest = manager.upload_dir / safe_name
        data = await file.read()
        dest.write_bytes(data)
        item = manager.add_job(dest, repeat_count=repeat_count, submitted_by=submitted_by)
        if auto_start:
            manager.start_queue()
        return {"job": asdict(item)}

    @app.post("/api/queue")
    def queue_existing(req: QueueFileRequest) -> dict[str, Any]:
        for folder in (manager.sliced_dir, manager.upload_dir):
            cand = folder / req.filename
            if cand.is_file():
                item = manager.add_job(cand, repeat_count=req.repeat_count, submitted_by=req.submitted_by)
                return {"job": asdict(item)}
        raise HTTPException(status_code=404, detail=f"File not found: {req.filename}")

    @app.delete("/api/queue/{job_id}")
    def delete_job(job_id: str) -> dict[str, bool]:
        manager.remove_job(job_id)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/qty")
    def update_qty(job_id: str, req: QtyRequest) -> dict[str, bool]:
        manager.update_job_qty(job_id, req.delta)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/move/{direction}")
    def move_job(job_id: str, direction: int) -> dict[str, bool]:
        manager.move_job(job_id, -1 if direction < 0 else 1)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/top")
    def move_top(job_id: str) -> dict[str, bool]:
        manager.move_job_to_top(job_id)
        return {"ok": True}

    @app.put("/api/queue/reorder")
    def reorder_queue_api(req: ReorderRequest) -> dict[str, bool]:
        manager.reorder_queue(req.order)
        return {"ok": True}

    @app.post("/api/history/{job_id}/requeue")
    def requeue_history(job_id: str, submitted_by: str = "User") -> dict[str, Any]:
        item = manager.requeue_history(job_id, submitted_by=submitted_by)
        return {"job": asdict(item)}

    @app.post("/api/queue/start")
    def start_queue() -> dict[str, bool]:
        manager.start_queue()
        return {"ok": True}

    @app.post("/api/queue/bed-clear")
    def bed_clear() -> dict[str, bool]:
        manager.confirm_bed_clear()
        return {"ok": True}

    @app.post("/api/printer/connect")
    def connect(port: Optional[str] = None) -> dict[str, Any]:
        try:
            manager.connect(port=port)
            return {"ok": True, "port": manager._connected_port}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/printer/disconnect")
    def disconnect() -> dict[str, bool]:
        manager.disconnect()
        return {"ok": True}

    @app.post("/api/printer/pause")
    def pause() -> dict[str, bool]:
        manager.pause()
        return {"ok": True}

    @app.post("/api/printer/resume")
    def resume() -> dict[str, bool]:
        manager.resume()
        return {"ok": True}

    @app.post("/api/printer/skip-cooldown")
    def skip_cooldown() -> dict[str, bool]:
        manager.skip_cooldown()
        return {"ok": True}

    @app.post("/api/printer/estop")
    def estop() -> dict[str, bool]:
        manager.emergency_stop()
        return {"ok": True}

    @app.post("/api/printer/tune")
    def live_tune(req: TuneRequest) -> dict[str, Any]:
        cmds = manager.apply_live_tune(
            speed_pct=req.speed_pct,
            flow_pct=req.flow_pct,
            fan_pct=req.fan_pct,
            hotend_target=req.hotend_target,
            bed_target=req.bed_target,
            babystep_z=req.babystep_z,
            linear_advance_k=req.linear_advance_k,
        )
        return {"sent": cmds, "tune": manager.tune, "z_offset": manager.z_offset}

    @app.post("/api/printer/jog")
    def jog(req: JogRequest) -> dict[str, Any]:
        return {"lines": manager.jog(req.axis, req.delta, req.feed)}

    @app.post("/api/printer/dry-sweep")
    def dry_sweep_api() -> dict[str, bool]:
        manager.run_dry_sweep()
        return {"ok": True}

    @app.post("/api/printer/mesh")
    def refresh_mesh_api() -> dict[str, Any]:
        return {"mesh": manager.refresh_mesh()}

    @app.post("/api/printer/autolevel")
    def autolevel_api() -> dict[str, bool]:
        manager.start_autolevel()
        return {"ok": True}

    @app.post("/api/calibrate/paper/start")
    def paper_start() -> dict[str, bool]:
        manager.start_paper_test()
        return {"ok": True}

    @app.post("/api/calibrate/paper/step")
    def paper_step(req: PaperStepRequest) -> dict[str, bool]:
        manager.step_paper_test(req.delta)
        return {"ok": True}

    @app.post("/api/calibrate/paper/finish")
    def paper_finish() -> dict[str, bool]:
        manager.finish_paper_test()
        return {"ok": True}

    @app.post("/api/printer/filament/{action}")
    def filament_api(action: str) -> dict[str, bool]:
        manager.run_filament_macro(action)
        return {"ok": True}

    @app.post("/api/printer/gcode")
    def gcode_api(req: GcodeRequest) -> dict[str, Any]:
        return {"lines": manager.send_manual_gcode(req.command)}

    @app.post("/api/settings/options")
    def update_options(req: OptionsRequest) -> dict[str, Any]:
        with manager._lock:
            if req.auto_push is not None:
                manager.options.auto_push = req.auto_push
            if req.recalibrate_g29 is not None:
                manager.options.recalibrate_g29 = req.recalibrate_g29
            if req.pause_after_job is not None:
                manager.options.pause_after_job = req.pause_after_job
        return {"options": asdict(manager.options)}

    @app.post("/api/settings/sweep")
    def update_sweep(req: SweepSettingsRequest) -> dict[str, Any]:
        manager.sweep = SweepConfig(
            eject_temp=req.eject_temp if req.eject_temp is not None else manager.sweep.eject_temp,
            sweep_z=req.sweep_z if req.sweep_z is not None else manager.sweep.sweep_z,
            sweep_x=manager.sweep.sweep_x,
            sweep_y_back=manager.sweep.sweep_y_back,
            poll_interval=manager.sweep.poll_interval,
        )
        return {"sweep": asdict(manager.sweep)}

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket, user: str = Query(default="Guest")) -> None:
        await websocket.accept()
        client_id = uuid.uuid4().hex[:8]
        manager.register_ws_user(client_id, user)
        try:
            while True:
                await websocket.send_json(manager.snapshot())
                await asyncio.sleep(0.5)
        except WebSocketDisconnect:
            return
        finally:
            manager.unregister_ws_user(client_id)

    return app
