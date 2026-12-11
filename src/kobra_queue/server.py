"""HTTP and WebSocket entry points for the local print studio."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from fastapi import (
    FastAPI,
    File,
    Form,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.responses import Response

from .connections import list_connection_profiles
from .controller import MAX_COPIES, OperatorError, PrinterManager, QueueItem
from .marlin import MarlinError
from .printers import PrinterExtensionError, list_printer_profiles
from .runner import filter_gcode_for_options  # noqa: F401

STATIC_DIR = Path(__file__).parent / "static"


class QueueRequest(BaseModel):
    filename: str
    repeat_count: int = Field(1, ge=1, le=MAX_COPIES)
    submitted_by: str = Field("User", max_length=80)
    start_now: bool = False


class GcodeRequest(BaseModel):
    command: str = Field(min_length=1, max_length=240)


class JogRequest(BaseModel):
    axis: str
    delta: float = Field(ge=-100, le=100)
    feed: int = Field(1800, ge=1, le=3000)


class SweepRequest(BaseModel):
    eject_temp: float | None = Field(None, ge=0, le=60)
    sweep_z: float | None = Field(None, ge=0.1, le=30)


class OptionsRequest(BaseModel):
    auto_push: bool | None = None
    recalibrate_g29: bool | None = None
    pause_after_job: bool | None = None
    auto_start: bool | None = None
    cooldown_before_manual_clear: bool | None = None


class TuneRequest(BaseModel):
    speed_pct: int | None = Field(None, ge=10, le=300)
    flow_pct: int | None = Field(None, ge=50, le=150)
    fan_pct: int | None = Field(None, ge=0, le=100)
    hotend_target: float | None = Field(None, ge=0, le=260)
    bed_target: float | None = Field(None, ge=0, le=110)
    babystep_z: float | None = Field(None, ge=-0.1, le=0.1)
    linear_advance_k: float | None = Field(None, ge=0, le=0.5)


class BedClearRequest(BaseModel):
    clear_id: str = Field(min_length=1, max_length=80)


class PaperStepRequest(BaseModel):
    delta: float = Field(ge=-0.1, le=0.1)


class QuantityRequest(BaseModel):
    delta: int = Field(ge=-MAX_COPIES, le=MAX_COPIES)


class ReorderRequest(BaseModel):
    order: list[str] = Field(max_length=10000)


class PrinterSelectRequest(BaseModel):
    printer_id: str = Field(min_length=1, max_length=100)
    connection_id: str | None = Field(None, min_length=1, max_length=100)


def _local_origin(host: str, origin: str | None) -> bool:
    try:
        # Restrict browser entry points to loopback names and literal IPs.
        # This prevents arbitrary DNS names from rebinding to the printer.
        if not re.fullmatch(
            r"(?:localhost|[\d.]+|\[[a-f\d:]+\])(?::\d+)?", host, re.IGNORECASE
        ):
            return False
        authority = urlsplit(f"//{host.lower()}")
        if authority.hostname != "localhost":
            ip_address(authority.hostname or "")
        if origin is None:
            return True
        source = urlsplit(origin)
        return (
            source.scheme in {"http", "https"} and source.netloc.lower() == host.lower()
        )
    except ValueError:
        return False


def create_app(manager: PrinterManager, *, auto_connect: bool = False) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        recovering_sd_print = manager.start_monitor()
        try:
            if auto_connect and not recovering_sd_print:
                try:
                    await asyncio.to_thread(manager.connect)
                except OperatorError:
                    pass  # The controller exposes the startup failure in its snapshot.
            yield
        finally:
            await asyncio.to_thread(manager.shutdown)

    app = FastAPI(title="Kobra Neo Queue", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def local_requests(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if not _local_origin(
            request.headers.get("host", ""), request.headers.get("origin")
        ):
            return JSONResponse(
                {"detail": "Open the studio through localhost or its IP address."}, 403
            )
        if request.headers.get(
            "sec-fetch-site"
        ) == "cross-site" and request.method not in {"GET", "HEAD"}:
            return JSONResponse(
                {"detail": "Cross-site printer controls are blocked."}, 403
            )
        return await call_next(request)

    @app.exception_handler(OperatorError)
    async def operator_error(request: Request, exc: OperatorError):
        return JSONResponse({"detail": str(exc)}, exc.status)

    @app.exception_handler(PrinterExtensionError)
    async def printer_extension_error(request: Request, exc: PrinterExtensionError):
        return JSONResponse({"detail": str(exc)}, 400)

    @app.exception_handler(MarlinError)
    @app.exception_handler(OSError)
    async def printer_error(request: Request, exc: Exception):
        return JSONResponse({"detail": str(exc)}, 503)

    @app.exception_handler(ValueError)
    async def invalid_input(request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, 400)

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/state")
    def state():
        return manager.snapshot()

    @app.get("/api/files")
    def files():
        return manager.files()

    @app.delete("/api/files/{filename}")
    def delete_file(filename: str):
        manager.delete_file(filename)
        return {"ok": True}

    @app.get("/api/gcode/{filename}/preview")
    def preview(filename: str):
        return manager.preview(filename)

    def job_response(job: QueueItem) -> dict[str, object]:
        return {"job": job.public_data()}

    @app.get("/api/version")
    def octoprint_version():
        return {"api": "0.1", "text": "OctoPrint compatible (ForgeQueue)"}

    @app.post("/api/files/local", status_code=201)
    def octoprint_upload(
        file: UploadFile = File(...),  # noqa: B008
        print_now: bool = Form(False, alias="print"),
        path: str = Form(""),
    ):
        if path not in {"", "."}:
            raise OperatorError("Upload to the root of the file library.", 400)
        name = file.filename or ""
        if print_now:
            name = manager.upload(
                name, file.file, 1, "OrcaSlicer", start_now=True
            ).filename
        else:
            name = manager.save_upload(name, file.file)
        return {
            "files": {"local": {"name": name, "path": name, "origin": "local"}},
            "done": True,
            "printStarted": print_now,
        }

    @app.post("/api/upload")
    def upload(
        file: UploadFile = File(...),  # noqa: B008
        repeat_count: int = Form(1, ge=1, le=MAX_COPIES),
        submitted_by: str = Form("User", max_length=80),
        auto_start: bool = Form(False),
    ):
        result = job_response(
            manager.upload(file.filename or "", file.file, repeat_count, submitted_by)
        )
        if auto_start or manager.snapshot()["options"]["auto_start"]:
            try:
                manager.start_queue()
            except OperatorError as exc:
                result["start_error"] = str(exc)
        return result

    @app.post("/api/queue")
    def queue_file(req: QueueRequest):
        queue = manager.queue_and_start if req.start_now else manager.queue_file
        return job_response(queue(req.filename, req.repeat_count, req.submitted_by))

    @app.put("/api/queue/reorder")
    def reorder(req: ReorderRequest):
        manager.reorder_queue(req.order)
        return {"ok": True}

    @app.delete("/api/queue/{job_id}")
    def remove_job(job_id: str):
        manager.remove_job(job_id)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/start")
    def start_job(job_id: str):
        manager.start_job(job_id)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/cancel")
    def cancel_job(job_id: str):
        manager.cancel_job(job_id)
        return {"ok": True}

    @app.delete("/api/history")
    def clear_history(completed_only: bool = False):
        manager.clear_history(completed_only)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/qty")
    def quantity(job_id: str, req: QuantityRequest):
        manager.update_job_qty(job_id, req.delta)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/move/{direction}")
    def move(job_id: str, direction: int):
        manager.move_job(job_id, -1 if direction < 0 else 1)
        return {"ok": True}

    @app.post("/api/queue/{job_id}/top")
    def top(job_id: str):
        manager.move_job(job_id, None)
        return {"ok": True}

    @app.post("/api/history/{job_id}/requeue")
    def requeue(job_id: str, submitted_by: str = "User"):
        return job_response(manager.requeue_history(job_id, submitted_by))

    @app.get("/api/printer/ports")
    def printer_ports():
        return {
            "ports": manager.connection_profile.list_ports(),
            "printers": [
                profile.public_data() for profile in list_printer_profiles()
            ],
            "connections": [
                profile.public_data() for profile in list_connection_profiles()
            ],
            "selected_printer": manager.printer_profile.id,
            "selected_connection": manager.connection_profile.id,
            "selected": manager.snapshot()["port"] or manager.port,
        }

    @app.get("/api/printer/extensions")
    def printer_extensions():
        return {
            "printers": [
                profile.public_data() for profile in list_printer_profiles()
            ],
            "connections": [
                profile.public_data() for profile in list_connection_profiles()
            ],
            "selected": manager.printer_profile.id,
            "selected_connection": manager.connection_profile.id,
        }

    @app.post("/api/printer/select")
    def select_printer(req: PrinterSelectRequest):
        printer = manager.select_printer(req.printer_id)
        connection = (
            manager.select_connection(req.connection_id)
            if req.connection_id
            else manager.connection_profile.public_data()
        )
        return {
            "ok": True,
            "printer": printer,
            "connection": connection,
        }

    @app.post("/api/printer/connect")
    def connect(
        port: str | None = Query(None, max_length=200),
        baud: int | None = Query(None, ge=9600, le=1000000),
        printer_id: str | None = Query(None, max_length=100),
        connection_id: str | None = Query(None, max_length=100),
    ):
        return {
            "ok": True,
            "port": manager.connect(
                port,
                baud,
                printer_id,
                connection_id,
            ),
        }

    @app.post("/api/queue/bed-clear")
    def bed_clear(req: BedClearRequest | None = None):
        manager.confirm_bed_clear(req.clear_id if req else None)
        return {"ok": True}

    @app.post("/api/printer/tune")
    def tune(req: TuneRequest):
        return {
            "sent": manager.apply_live_tune(req.model_dump(exclude_none=True)),
            "tune": manager.snapshot()["tune"],
            "z_offset": manager.snapshot()["z_offset"],
        }

    @app.post("/api/printer/jog")
    def jog(req: JogRequest):
        return {"lines": manager.jog(req.axis, req.delta, req.feed)}

    @app.post("/api/printer/mesh")
    def mesh():
        return {"mesh": manager.refresh_mesh()}

    @app.post("/api/calibrate/paper/step")
    def paper_step(req: PaperStepRequest):
        manager.step_paper_test(req.delta)
        return {"ok": True}

    @app.post("/api/printer/filament/{action}")
    def filament(action: str):
        manager.run_filament_macro(action)
        return {"ok": True}

    @app.post("/api/printer/pid/{heater}")
    def autotune(heater: str):
        manager.run_pid(heater)
        return {"ok": True}

    @app.post("/api/printer/gcode")
    def gcode(req: GcodeRequest):
        return {"lines": manager.send_manual_gcode(req.command)}

    @app.post("/api/settings/print-mode")
    def set_print_mode(mode: Literal["usb", "sd"]):
        manager.set_print_mode(mode)
        return {"ok": True}

    @app.post("/api/settings/options")
    def options(req: OptionsRequest):
        return {"options": manager.update_options(req.model_dump(exclude_none=True))}

    @app.post("/api/settings/sweep")
    def sweep(req: SweepRequest):
        return {"sweep": manager.update_sweep(req.model_dump(exclude_none=True))}

    def register_action(path: str, action: Callable[[], object]) -> None:
        def run():
            action()
            return {"ok": True}

        app.add_api_route(
            f"/api/{path}", run, methods=["POST"], name=path.replace("/", "_")
        )

    for path, action in (
        ("queue/start", manager.start_queue),
        ("printer/disconnect", manager.disconnect),
        ("printer/pause", manager.pause),
        ("printer/resume", manager.resume),
        ("printer/estop", manager.emergency_stop),
        ("printer/cancel-operation", manager.cancel_operation),
        ("printer/skip-cooldown", manager.skip_cooldown),
        ("printer/dry-sweep", manager.run_dry_sweep),
        ("printer/autolevel", manager.start_autolevel),
        ("calibrate/paper/start", manager.start_paper_test),
        ("calibrate/paper/finish", manager.finish_paper_test),
    ):
        register_action(path, action)

    @app.websocket("/ws")
    async def websocket_state(
        websocket: WebSocket,
        user: str = Query("Guest", max_length=80),
        motion: bool = False,
    ):
        if not _local_origin(
            websocket.headers.get("host", ""), websocket.headers.get("origin")
        ):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        client = uuid.uuid4().hex
        manager.register_ws_user(client, user)
        clock = asyncio.get_running_loop()
        next_snapshot = 0.0
        last_position = {}
        try:
            while True:
                now = clock.time()
                if now >= next_snapshot:
                    snapshot = manager.snapshot()
                    last_position = cast(dict[str, float], snapshot["pos"])
                    next_snapshot = now + 0.6
                    await websocket.send_json(snapshot)
                elif motion and (update := manager.position_update(last_position)):
                    last_position = update["pos"]
                    await websocket.send_json(update)
                try:
                    timeout = max(0, next_snapshot - clock.time())
                    if motion:
                        timeout = min(0.1, timeout)
                    message = await asyncio.wait_for(
                        websocket.receive(), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    continue
                if message["type"] == "websocket.disconnect":
                    return
        except (WebSocketDisconnect, OSError):
            return
        finally:
            manager.unregister_ws_user(client)

    return app
