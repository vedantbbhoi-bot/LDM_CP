"""Threaded 921600-baud USB bridge parser for the IVI wire protocol."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Any

import serial
from serial.tools import list_ports

from config import (
    BAUD_RATE,
    FRAME_BYTES,
    SERIAL_PORT,
    SERIAL_READ_TIMEOUT_S,
    SERIAL_WRITE_TIMEOUT_S,
)

EventHandler = Callable[[dict[str, Any]], None]


class ProtocolParser:
    """Incremental state machine that never treats frame bytes as text."""

    _markers = (
        b"<<IMG_START:",
        b"<<ENV:",
        b"<<EVENT:",
        b"<<BURST_DONE>>",
        b"<<CAM_ERROR:",
    )
    _env_pattern = re.compile(rb"<<ENV:temp=(-?\d+(?:\.\d+)?),hum=(-?\d+(?:\.\d+)?)>>")
    _event_pattern = re.compile(rb"<<EVENT:([A-Z_]+)>>")
    _header_pattern = re.compile(rb"<<IMG_START:(\d+):(\d+)>>")
    _error_pattern = re.compile(rb"<<CAM_ERROR:([A-Z0-9_:.-]+)>>")

    def __init__(self, handler: EventHandler) -> None:
        self._handler = handler
        self._buffer = bytearray()
        self._state = "seek"
        self._payload = bytearray()
        self._payload_remaining = 0
        self._frame_index = -1
        self._expected_trailer = b""
        self._trailer = bytearray()
        self._lock = threading.RLock()

    def feed(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._buffer.extend(data)
            self._consume()

    def reset(self) -> None:
        with self._lock:
            self._buffer.clear()
            self._state = "seek"
            self._payload.clear()
            self._payload_remaining = 0
            self._frame_index = -1
            self._expected_trailer = b""
            self._trailer.clear()

    def _emit(self, kind: str, **values: Any) -> None:
        self._handler({"type": kind, **values})

    def _consume(self) -> None:
        while True:
            if self._state == "payload":
                if not self._buffer:
                    return
                count = min(self._payload_remaining, len(self._buffer))
                self._payload.extend(self._buffer[:count])
                del self._buffer[:count]
                self._payload_remaining -= count
                if self._payload_remaining:
                    return
                self._state = "trailer"
                self._trailer.clear()
                continue

            if self._state == "trailer":
                needed = len(self._expected_trailer) - len(self._trailer)
                if len(self._buffer) < needed:
                    self._trailer.extend(self._buffer)
                    self._buffer.clear()
                    return
                self._trailer.extend(self._buffer[:needed])
                del self._buffer[:needed]
                if bytes(self._trailer) != self._expected_trailer:
                    recovery = bytes(self._trailer) + bytes(self._buffer)
                    self._buffer = bytearray(recovery)
                    self._emit("protocol_error", message=f"Invalid trailer for frame {self._frame_index}")
                    self._reset_frame_state()
                    continue
                self._emit("frame", index=self._frame_index, payload=bytes(self._payload))
                self._reset_frame_state()
                continue

            self._consume_text_or_header()
            if self._state == "seek" and not self._buffer:
                return

    def _consume_text_or_header(self) -> None:
        candidates = [(self._buffer.find(marker), marker) for marker in self._markers]
        candidates = [(position, marker) for position, marker in candidates if position >= 0]
        if not candidates:
            keep = max(len(marker) for marker in self._markers) - 1
            if len(self._buffer) > keep:
                del self._buffer[: len(self._buffer) - keep]
            return

        position, marker = min(candidates, key=lambda item: item[0])
        if position:
            del self._buffer[:position]

        if marker == b"<<BURST_DONE>>":
            if len(self._buffer) < len(marker):
                return
            del self._buffer[: len(marker)]
            if self._buffer[:1] == b"\n":
                del self._buffer[:1]
            self._emit("burst_done")
            return

        newline = self._buffer.find(b"\n")
        if newline < 0:
            if len(self._buffer) > 512:
                del self._buffer[0]
                self._emit("protocol_error", message="Discarded an oversized protocol line")
            return
        raw_line = bytes(self._buffer[:newline]).rstrip(b"\r")
        del self._buffer[: newline + 1]

        if marker == b"<<IMG_START:":
            header = self._header_pattern.fullmatch(raw_line)
            if not header:
                self._emit("protocol_error", message="Malformed image header")
                return
            index, length = (int(value) for value in header.groups())
            if index not in range(3) or length != FRAME_BYTES:
                self._emit("protocol_error", message="Unexpected image index or payload length")
                return
            self._frame_index = index
            self._payload = bytearray()
            self._payload_remaining = FRAME_BYTES
            self._expected_trailer = f"\n<<IMG_END:{index}>>\n".encode("ascii")
            self._state = "payload"
            return

        if marker == b"<<ENV:":
            match = self._env_pattern.fullmatch(raw_line)
            if match:
                self._emit("environment", temperature_c=float(match.group(1)), humidity_pct=float(match.group(2)))
            else:
                self._emit("protocol_error", message="Malformed environmental telemetry")
            return

        if marker == b"<<EVENT:":
            match = self._event_pattern.fullmatch(raw_line)
            if match:
                self._emit("event", name=match.group(1).decode("ascii"))
            else:
                self._emit("protocol_error", message="Malformed event packet")
            return

        if marker == b"<<CAM_ERROR:":
            match = self._error_pattern.fullmatch(raw_line)
            detail = match.group(1).decode("ascii") if match else raw_line.decode("ascii", errors="replace")
            self._emit("camera_error", detail=detail)

    def _reset_frame_state(self) -> None:
        self._state = "seek"
        self._payload.clear()
        self._payload_remaining = 0
        self._frame_index = -1
        self._expected_trailer = b""
        self._trailer.clear()


def find_serial_port() -> str | None:
    """Return the most likely ESP32 USB-UART port without assuming a COM number."""
    ports = list(list_ports.comports())
    if not ports:
        return None
    candidates: list[str] = []
    keywords = ("usb serial", "usb uart", "cp210", "ch340", "ch341", "ft232", "esp32")
    known_ids = {(0x10C4, 0xEA60), (0x1A86, 0x7523), (0x0403, 0x6001)}
    for port in ports:
        description = " ".join((port.description or "", port.manufacturer or "", port.product or "")).lower()
        usb_id = (port.vid, port.pid) in known_ids
        if usb_id or any(keyword in description for keyword in keywords):
            candidates.append(port.device)
    if len(candidates) == 1:
        return candidates[0]
    if len(ports) == 1:
        return ports[0].device
    return None


class SerialBridge:
    """Reconnectable USB serial reader and command writer."""

    def __init__(self, handler: EventHandler) -> None:
        self.handler = handler
        self.parser = ProtocolParser(handler)
        self._stop = threading.Event()
        self._port_lock = threading.RLock()
        self._serial: serial.Serial | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ivi-serial-reader", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        with self._port_lock:
            if self._serial and self._serial.is_open:
                self._serial.close()
        if self._thread:
            self._thread.join(timeout=2.0)

    def send_manual_trigger(self) -> None:
        self._write(b"MANUAL_TRIG\n")

    def send_result(self, verdict: str) -> None:
        if verdict not in {"PASS", "FAIL"}:
            raise ValueError("The DevKit accepts only PASS or FAIL feedback")
        self._write(f"<<RES:{verdict}>>\n".encode("ascii"))

    def _write(self, data: bytes) -> None:
        with self._port_lock:
            if not self._serial or not self._serial.is_open:
                raise RuntimeError("The ESP32 USB serial port is not connected")
            self._serial.write(data)
            self._serial.flush()

    def _resolve_port(self) -> str | None:
        if SERIAL_PORT.lower() != "auto":
            return SERIAL_PORT
        return find_serial_port()

    def _run(self) -> None:
        retry_delay = 1.0
        while not self._stop.is_set():
            port = self._resolve_port()
            if not port:
                self.handler({"type": "connection", "connected": False, "port": None,
                              "message": "No unambiguous ESP32 USB-UART port found"})
                self._stop.wait(retry_delay)
                retry_delay = min(5.0, retry_delay * 1.5)
                continue
            try:
                # Set the CP210x control lines before opening the port. On this
                # ESP32 DevKit, the default low DTR/RTS state can leave the MCU
                # in reset/download mode. Arduino Serial Monitor asserts both;
                # match that state so the sketch can stream telemetry and accept
                # commands while the Python bridge owns COM3.
                connection = serial.Serial(port=None, baudrate=BAUD_RATE,
                                           timeout=SERIAL_READ_TIMEOUT_S,
                                           write_timeout=SERIAL_WRITE_TIMEOUT_S)
                connection.port = port
                connection.dtr = True
                connection.rts = True
                connection.open()
                with connection:
                    with self._port_lock:
                        self._serial = connection
                    self.parser.reset()
                    self.handler({"type": "connection", "connected": True, "port": port,
                                  "baud": BAUD_RATE, "message": "ESP32 USB-UART connected"})
                    retry_delay = 1.0
                    while not self._stop.is_set():
                        data = connection.read(4096)
                        if data:
                            self.parser.feed(data)
            except (serial.SerialException, OSError, ValueError) as error:
                self.handler({"type": "connection", "connected": False, "port": port,
                              "message": str(error)})
                self.parser.reset()
                self._stop.wait(retry_delay)
                retry_delay = min(5.0, retry_delay * 1.5)
            finally:
                with self._port_lock:
                    self._serial = None
            time.sleep(0.01)
