"""FastAPI application, serial event coordinator, dataset collector, and CSV audit log."""

from __future__ import annotations

import asyncio
import csv
import json
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import cv2
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from config import (
    CAPTURES_DIR,
    CSV_LOG_PATH,
    DATASET_DIR,
    FRAME_BURST_TIMEOUT_S,
    FRAME_COUNT,
    HUMIDITY_ALERT_HIGH_PCT,
    HUMIDITY_ALERT_LOW_PCT,
    INSPECTION_TIMEOUT_S,
    LOGS_DIR,
    STATIC_DIR,
    TEMP_ALERT_HIGH_C,
    TEMP_ALERT_LOW_C,
    FEW_SHOT_FAIL_COUNT,
    FEW_SHOT_PASS_COUNT,
    TRAINING_FAIL_DIR,
    TRAINING_PASS_DIR,
)
from image_utils import (
    ScoredFrame,
    annotate_frame,
    bgr_to_png,
    choose_sharpest,
    png_to_data_url,
    rgb565_to_bgr,
    score_frames,
    sharpness_score,
    zoom_crop,
)
from serial_bridge import SerialBridge
from vlm_inspector import Inspection, VLMInspector

CSV_FIELDS = (
    "timestamp",
    "verdict",
    "confidence",
    "defect_type",
    "bbox",
    "latency_ms",
    "temp_c",
    "humidity_pct",
    "method",
    "model",
    "cycle_id",
)


class DatasetLabel(BaseModel):
    label: Literal["good", "defective", "empty"]
    frame_id: str | None = None


class UndoDatasetLabel(BaseModel):
    label: Literal["good", "defective", "empty"] | None = None


class BroadcastManager:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.clients.add(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        self.clients.discard(websocket)

    async def send(self, payload: dict[str, Any]) -> None:
        stale: list[WebSocket] = []
        encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False)
        for client in tuple(self.clients):
            try:
                await client.send_text(encoded)
            except (RuntimeError, WebSocketDisconnect):
                stale.append(client)
        for client in stale:
            self.disconnect(client)


manager = BroadcastManager()
inspector = VLMInspector()
bridge: SerialBridge | None = None
event_loop: asyncio.AbstractEventLoop | None = None
serial_events: asyncio.Queue[dict[str, Any]] | None = None
timeout_task: asyncio.Task[None] | None = None
state_lock = asyncio.Lock()
csv_lock = threading.Lock()
cycle_frames: dict[int, bytes] = {}
frame_registry: dict[str, dict[str, Any]] = {}
dataset_history: list[dict[str, Any]] = []
active_cycle_id: str | None = None
cycle_started_at: float | None = None
cycle_logged = False
frame_counter: dict[str, int] = {"PASS": 0, "FAIL": 0, "EMPTY": 0, "total": 0}

state: dict[str, Any] = {
    "status": "DISCONNECTED",
    "connected": False,
    "port": None,
    "baud": 921600,
    "message": "Waiting for ESP32 USB-UART",
    "verdict": None,
    "display_verdict": None,
    "confidence": None,
    "defect_type": None,
    "bbox": None,
    "method": None,
    "model": None,
    "latency_ms": None,
    "temperature_c": None,
    "humidity_pct": None,
    "environment_alert": None,
    "frames": [],
    "selected_image": None,
    "annotated_image": None,
    "zoom_image": None,
    "zoom_bbox": None,
    "sharpness": [],
    "counters": frame_counter,
    "dataset": {"good": 0, "defective": 0, "empty": 0},
    "training_examples": {"pass": 0, "fail": 0, "ready": False},
}


def ensure_directories() -> None:
    for path in (CAPTURES_DIR, LOGS_DIR, DATASET_DIR / "good",
                 DATASET_DIR / "defective", DATASET_DIR / "empty",
                 TRAINING_PASS_DIR, TRAINING_FAIL_DIR):
        path.mkdir(parents=True, exist_ok=True)
    with csv_lock:
        if not CSV_LOG_PATH.exists() or CSV_LOG_PATH.stat().st_size == 0:
            with CSV_LOG_PATH.open("w", newline="", encoding="utf-8") as stream:
                csv.DictWriter(stream, fieldnames=CSV_FIELDS).writeheader()


def refresh_dataset_counts() -> None:
    for label in ("good", "defective", "empty"):
        folder = DATASET_DIR / label
        state["dataset"][label] = sum(1 for path in folder.glob("*.png") if path.is_file())
    pass_count = sum(1 for path in TRAINING_PASS_DIR.glob("*.png") if path.is_file())
    fail_count = sum(1 for path in TRAINING_FAIL_DIR.glob("*.png") if path.is_file())
    state["training_examples"] = {
        "pass": pass_count,
        "fail": fail_count,
        "ready": pass_count >= FEW_SHOT_PASS_COUNT and fail_count >= FEW_SHOT_FAIL_COUNT,
        "required_pass": FEW_SHOT_PASS_COUNT,
        "required_fail": FEW_SHOT_FAIL_COUNT,
    }


def write_csv_row(values: dict[str, Any]) -> None:
    row = {field: values.get(field, "") for field in CSV_FIELDS}
    with csv_lock:
        with CSV_LOG_PATH.open("a", newline="", encoding="utf-8") as stream:
            csv.DictWriter(stream, fieldnames=CSV_FIELDS).writerow(row)


def on_serial_event(event: dict[str, Any]) -> None:
    loop = event_loop
    queue = serial_events
    if loop and queue:
        loop.call_soon_threadsafe(queue.put_nowait, event)


def evaluate_environment_alert(temperature: float, humidity: float) -> str | None:
    alerts: list[str] = []
    if temperature < TEMP_ALERT_LOW_C:
        alerts.append(f"Low temperature: {temperature:.1f} °C")
    elif temperature > TEMP_ALERT_HIGH_C:
        alerts.append(f"High temperature: {temperature:.1f} °C")
    if humidity < HUMIDITY_ALERT_LOW_PCT:
        alerts.append(f"Low humidity: {humidity:.1f}%")
    elif humidity > HUMIDITY_ALERT_HIGH_PCT:
        alerts.append(f"High humidity: {humidity:.1f}%")
    return " · ".join(alerts) if alerts else None


def archive_png(path: Path, image: np.ndarray) -> None:
    encoded = bgr_to_png(image)
    path.write_bytes(encoded)


async def publish() -> None:
    await manager.send({"type": "state", "state": state})


def create_cycle_timeout(cycle_id: str) -> None:
    global timeout_task
    if timeout_task and not timeout_task.done():
        timeout_task.cancel()
    timeout_task = asyncio.create_task(expire_cycle(cycle_id))


async def expire_cycle(cycle_id: str) -> None:
    await asyncio.sleep(INSPECTION_TIMEOUT_S)
    global cycle_logged
    if active_cycle_id != cycle_id or state["status"] not in {"CAPTURING", "ANALYZING"}:
        return
    state.update({"status": "TIMEOUT", "display_verdict": "TIMEOUT",
                  "message": "No completed verdict within 8 seconds of the camera trigger"})
    state["latency_ms"] = int((time.monotonic() - (cycle_started_at or time.monotonic())) * 1000)
    if bridge:
        try:
            bridge.send_result("FAIL")
        except (RuntimeError, OSError):
            pass
    if not cycle_logged:
        write_csv_row({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "verdict": "TIMEOUT",
            "latency_ms": state["latency_ms"],
            "temp_c": state["temperature_c"],
            "humidity_pct": state["humidity_pct"],
            "cycle_id": cycle_id,
        })
        cycle_logged = True
    await publish()


async def process_serial_event(event: dict[str, Any]) -> None:
    global active_cycle_id, cycle_started_at, cycle_logged, cycle_frames
    kind = event.get("type")
    if kind == "connection":
        state.update({
            "connected": bool(event.get("connected")),
            "port": event.get("port"),
            "baud": event.get("baud", 921600),
        })
        if event.get("connected"):
            state["status"] = "IDLE"
            state["message"] = "Serial link ready"
        elif state["status"] == "IDLE":
            state["status"] = "DISCONNECTED"
            state["message"] = event.get("message", "Serial link disconnected")
        await publish()
        return

    if kind == "environment":
        temperature = float(event["temperature_c"])
        humidity = float(event["humidity_pct"])
        state.update({
            "temperature_c": temperature,
            "humidity_pct": humidity,
            "environment_alert": evaluate_environment_alert(temperature, humidity),
        })
        await publish()
        return

    if kind == "event" and event.get("name") == "TRIG":
        active_cycle_id = uuid.uuid4().hex
        cycle_started_at = time.monotonic()
        cycle_logged = False
        cycle_frames = {}
        frame_registry.clear()
        state.update({
            "status": "CAPTURING",
            "message": "Part detected; receiving three camera frames",
            "verdict": None,
            "display_verdict": None,
            "confidence": None,
            "defect_type": None,
            "bbox": None,
            "method": None,
            "model": None,
            "frames": [],
            "latest_frame_id": None,
            "selected_image": None,
            "annotated_image": None,
            "zoom_image": None,
            "zoom_bbox": None,
            "sharpness": [],
        })
        create_cycle_timeout(active_cycle_id)
        await publish()
        return

    if kind == "frame":
        index = int(event["index"])
        payload = bytes(event["payload"])
        if len(payload) == 153600:
            await handle_frame(index, payload)
        return

    if kind == "burst_done":
        await handle_burst_done()
        return

    if kind == "camera_error":
        state.update({"status": "ERROR", "display_verdict": "TIMEOUT",
                      "message": f"Camera link error: {event.get('detail', 'unknown')}"})
        if active_cycle_id is not None and not cycle_logged:
            state["latency_ms"] = int((time.monotonic() - (cycle_started_at or time.monotonic())) * 1000)
            write_csv_row({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "verdict": "TIMEOUT",
                "defect_type": event.get("detail", "camera_error"),
                "latency_ms": state["latency_ms"],
                "temp_c": state["temperature_c"],
                "humidity_pct": state["humidity_pct"],
                "cycle_id": active_cycle_id,
            })
            cycle_logged = True
            if bridge:
                try:
                    bridge.send_result("FAIL")
                except (RuntimeError, OSError):
                    pass
        await publish()
        return

    if kind == "protocol_error":
        state["message"] = f"Serial protocol: {event.get('message', 'invalid packet')}"
        await publish()


async def handle_frame(index: int, payload: bytes) -> None:
    global cycle_frames
    if active_cycle_id is None or state["status"] not in {"CAPTURING", "ANALYZING"}:
        return
    frame_id = f"{active_cycle_id}_{index}_{uuid.uuid4().hex[:8]}"
    image = rgb565_to_bgr(payload)
    scored = ScoredFrame(index=index, image=image, sharpness=sharpness_score(image))
    raw_png = bgr_to_png(image)
    capture_prefix = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    raw_path = CAPTURES_DIR / f"{capture_prefix}_frame{index}_raw.png"
    raw_path.write_bytes(raw_png)
    record = {"frame_id": frame_id, "index": index, "payload": payload,
              "image": image, "raw_path": str(raw_path), "sharpness": scored.sharpness}
    frame_registry[frame_id] = record
    cycle_frames[index] = payload
    existing = [item for item in state["frames"] if int(item["index"]) != index]
    existing.append({"index": index, "frame_id": frame_id, "image": png_to_data_url(raw_png),
                     "sharpness": round(scored.sharpness, 2)})
    state["frames"] = sorted(existing, key=lambda item: item["index"])
    state["message"] = f"Received frame {index + 1} of {FRAME_COUNT}"
    await publish()


async def handle_burst_done() -> None:
    if active_cycle_id is None:
        state.update({"status": "IDLE", "message": "Camera burst completed"})
        await publish()
        return
    if len(cycle_frames) != FRAME_COUNT:
        state.update({"status": "ERROR", "display_verdict": "TIMEOUT",
                      "message": f"Expected {FRAME_COUNT} frames; received {len(cycle_frames)}"})
        latency_ms = int((time.monotonic() - (cycle_started_at or time.monotonic())) * 1000)
        state["latency_ms"] = latency_ms
        write_csv_row({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "verdict": "TIMEOUT",
            "defect_type": "incomplete_frame_burst",
            "latency_ms": latency_ms,
            "temp_c": state["temperature_c"],
            "humidity_pct": state["humidity_pct"],
            "cycle_id": active_cycle_id,
        })
        if bridge:
            try:
                bridge.send_result("FAIL")
            except (RuntimeError, OSError):
                pass
        await publish()
        return
    scored_frames = score_frames(sorted(cycle_frames.items()))
    chosen = choose_sharpest(scored_frames)
    record = next((item for item in frame_registry.values()
                   if item["index"] == chosen.index and item["payload"] == cycle_frames[chosen.index]), None)
    if record:
        state["selected_image"] = png_to_data_url(record["image"])
        state["latest_frame_id"] = record["frame_id"]
        state["sharpness"] = [{"index": item.index, "score": round(item.sharpness, 2)}
                               for item in scored_frames]
    state.update({"status": "ANALYZING", "message": "Scoring the clearest frame for part defects"})
    await publish()
    await inspect_current_cycle(chosen)


async def inspect_current_cycle(chosen: ScoredFrame) -> None:
    global cycle_logged
    cycle_id = active_cycle_id
    started = cycle_started_at
    if not cycle_id or started is None:
        return
    remaining = max(0.05, INSPECTION_TIMEOUT_S - (time.monotonic() - started))
    try:
        inspection = await asyncio.wait_for(
            asyncio.to_thread(inspector.inspect, chosen.image, remaining), timeout=remaining
        )
    except asyncio.TimeoutError:
        return
    except Exception as error:
        inspection = Inspection("FAIL", 0.50, "inspection_error", (136, 96, 184, 144),
                                "inspection_error", None, detail=str(error))
    if active_cycle_id != cycle_id or state["status"] == "TIMEOUT":
        return

    result = inspection.to_dict()
    display_verdict = inspection.display_verdict
    counted_verdict = inspection.counted_verdict
    annotated = annotate_frame(chosen.image, inspection.bbox, display_verdict)
    zoomed, zoom_bbox = zoom_crop(chosen.image, inspection.bbox, scale=3, padding_ratio=0.15)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    annotated_path = CAPTURES_DIR / f"{stamp}_annotated.png"
    zoom_path = CAPTURES_DIR / f"{stamp}_zoom.png"
    archive_png(annotated_path, annotated)
    archive_png(zoom_path, zoomed)
    selected_record = next((item for item in frame_registry.values()
                            if item["index"] == chosen.index and item["payload"] == cycle_frames[chosen.index]), None)
    if selected_record:
        state["latest_frame_id"] = selected_record["frame_id"]
    latency_ms = int((time.monotonic() - started) * 1000)
    state.update({
        "status": "COMPLETE",
        "message": "Inspection complete",
        "verdict": inspection.verdict,
        "display_verdict": display_verdict,
        "confidence": inspection.confidence,
        "defect_type": inspection.defect_type,
        "bbox": list(inspection.bbox),
        "method": inspection.method,
        "model": inspection.model,
        "ssim_score": inspection.ssim_score,
        "detail": inspection.detail,
        "latency_ms": latency_ms,
        "annotated_image": png_to_data_url(annotated),
        "zoom_image": png_to_data_url(zoomed),
        "zoom_bbox": list(zoom_bbox),
        "selected_frame_index": chosen.index,
    })
    frame_counter["total"] += 1
    if counted_verdict == "PASS":
        frame_counter["PASS"] += 1
    elif counted_verdict == "EMPTY":
        frame_counter["EMPTY"] += 1
    else:
        frame_counter["FAIL"] += 1
    write_csv_row({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "verdict": display_verdict,
        "confidence": inspection.confidence,
        "defect_type": inspection.defect_type,
        "bbox": json.dumps(list(inspection.bbox)),
        "latency_ms": latency_ms,
        "temp_c": state["temperature_c"],
        "humidity_pct": state["humidity_pct"],
        "method": inspection.method,
        "model": inspection.model or "",
        "cycle_id": cycle_id,
    })
    cycle_logged = True
    if bridge:
        try:
            bridge.send_result("PASS" if display_verdict == "PASS" else "FAIL")
        except (RuntimeError, OSError):
            state["message"] = "Inspection saved; serial result feedback could not be sent"
    await publish()


async def event_consumer() -> None:
    assert serial_events is not None
    while True:
        event = await serial_events.get()
        try:
            await process_serial_event(event)
        except Exception as error:
            state.update({"status": "ERROR", "message": f"Event handling failed: {error}"})
            await publish()
        finally:
            serial_events.task_done()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global bridge, event_loop, serial_events
    ensure_directories()
    refresh_dataset_counts()
    event_loop = asyncio.get_running_loop()
    serial_events = asyncio.Queue()
    consumer = asyncio.create_task(event_consumer(), name="ivi-event-consumer")
    bridge = SerialBridge(on_serial_event)
    bridge.start()
    yield
    if bridge:
        bridge.close()
    consumer.cancel()
    try:
        await consumer
    except asyncio.CancelledError:
        pass
    event_loop = None
    serial_events = None


app = FastAPI(title="Industrial Visual Inspector", version="2.0.0", lifespan=lifespan)


@app.get("/")
async def dashboard() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return state


@app.post("/api/trigger")
async def manual_trigger() -> dict[str, str]:
    if not bridge:
        raise HTTPException(status_code=503, detail="Server has not finished starting")
    try:
        bridge.send_manual_trigger()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    state.update({"message": "Manual trigger sent to the DevKit"})
    await publish()
    return {"status": "sent"}


@app.post("/api/dataset/label")
async def label_frame(request: DatasetLabel) -> dict[str, Any]:
    frame_id = request.frame_id or state.get("latest_frame_id")
    record = frame_registry.get(frame_id or "")
    if not record:
        raise HTTPException(status_code=409, detail="No captured frame is available to label")
    folder = DATASET_DIR / request.label
    folder.mkdir(parents=True, exist_ok=True)
    existing = sum(1 for path in folder.glob("*.png") if path.is_file())
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    destination = folder / f"{request.label}_{timestamp}_{existing + 1:04d}.png"
    destination.write_bytes(bgr_to_png(record["image"]))
    training_destination: Path | None = None
    if request.label in {"good", "defective"}:
        training_folder = TRAINING_PASS_DIR if request.label == "good" else TRAINING_FAIL_DIR
        training_folder.mkdir(parents=True, exist_ok=True)
        training_label = "pass" if request.label == "good" else "fail"
        training_count = sum(1 for path in training_folder.glob("*.png") if path.is_file())
        training_destination = training_folder / (
            f"{training_label}_{timestamp}_{training_count + 1:04d}.png"
        )
        shutil.copyfile(destination, training_destination)
    created_golden = False
    if request.label == "good" and not (DATASET_DIR / "golden_reference.png").exists():
        shutil.copyfile(destination, DATASET_DIR / "golden_reference.png")
        created_golden = True
    dataset_history.append({"label": request.label, "path": destination,
                            "training_path": training_destination,
                            "created_golden_reference": created_golden})
    refresh_dataset_counts()
    await publish()
    return {"saved": str(destination.relative_to(DATASET_DIR.parent)),
            "training_example_saved": (None if training_destination is None else
                                       str(training_destination.relative_to(DATASET_DIR.parent))),
            "golden_reference_created": created_golden}


@app.post("/api/dataset/undo")
async def undo_dataset_label(request: UndoDatasetLabel) -> dict[str, Any]:
    for index in range(len(dataset_history) - 1, -1, -1):
        entry = dataset_history[index]
        if request.label is None or entry["label"] == request.label:
            path: Path = entry["path"]
            if path.exists():
                path.unlink()
            training_path: Path | None = entry.get("training_path")
            if training_path and training_path.exists():
                training_path.unlink()
            if entry.get("created_golden_reference"):
                golden = DATASET_DIR / "golden_reference.png"
                if golden.exists():
                    golden.unlink()
            dataset_history.pop(index)
            refresh_dataset_counts()
            await publish()
            return {"removed": str(path.relative_to(DATASET_DIR.parent))}
    raise HTTPException(status_code=404, detail="No recent dataset label can be undone")


@app.websocket("/ws")
async def websocket_updates(websocket: WebSocket) -> None:
    await manager.connect(websocket)
    try:
        await websocket.send_text(json.dumps({"type": "state", "state": state}, allow_nan=False))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "serial_connected": state["connected"],
            "ollama_url": inspector.ollama_url, "timestamp": datetime.now(timezone.utc).isoformat()}
