"""Runtime configuration for the local IVI server."""

from __future__ import annotations

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SERVER_DIR = Path(__file__).resolve().parent
STATIC_DIR = SERVER_DIR / "static"
DATASET_DIR = ROOT_DIR / "dataset"
TRAINING_IMAGES_DIR = ROOT_DIR / "training_images"
TRAINING_PASS_DIR = TRAINING_IMAGES_DIR / "pass"
TRAINING_FAIL_DIR = TRAINING_IMAGES_DIR / "fail"
CAPTURES_DIR = ROOT_DIR / "captures"
LOGS_DIR = ROOT_DIR / "logs"
CSV_LOG_PATH = LOGS_DIR / "inspections.csv"
GOLDEN_REFERENCE_PATH = DATASET_DIR / "golden_reference.png"

SERIAL_PORT = os.getenv("IVI_SERIAL_PORT", "auto").strip() or "auto"
BAUD_RATE = 921600
SERIAL_READ_TIMEOUT_S = 0.05
SERIAL_WRITE_TIMEOUT_S = 2.0

OLLAMA_URL = os.getenv("IVI_OLLAMA_URL", "http://localhost:11434/api/generate")
OLLAMA_MODEL = os.getenv("IVI_OLLAMA_MODEL", "qwen2.5vl:7b")
OLLAMA_FALLBACK_MODEL = os.getenv("IVI_OLLAMA_FALLBACK_MODEL", "qwen2.5vl:3b")
OLLAMA_TIMEOUT_S = float(os.getenv("IVI_OLLAMA_TIMEOUT_S", "2.5"))
OLLAMA_KEEP_ALIVE = os.getenv("IVI_OLLAMA_KEEP_ALIVE", "5m")

BIG_ENDIAN = os.getenv("IVI_RGB565_BIG_ENDIAN", "true").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
FRAME_WIDTH = 320
FRAME_HEIGHT = 240
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT * 2
FRAME_COUNT = 3
FEW_SHOT_PASS_COUNT = 4
FEW_SHOT_FAIL_COUNT = 2
FRAME_BURST_TIMEOUT_S = 8.0
INSPECTION_TIMEOUT_S = 8.0

TEMP_ALERT_LOW_C = float(os.getenv("IVI_TEMP_ALERT_LOW_C", "10.0"))
TEMP_ALERT_HIGH_C = float(os.getenv("IVI_TEMP_ALERT_HIGH_C", "40.0"))
HUMIDITY_ALERT_LOW_PCT = float(os.getenv("IVI_HUMIDITY_ALERT_LOW_PCT", "20.0"))
HUMIDITY_ALERT_HIGH_PCT = float(os.getenv("IVI_HUMIDITY_ALERT_HIGH_PCT", "80.0"))

SSIM_FAIL_THRESHOLD = float(os.getenv("IVI_SSIM_FAIL_THRESHOLD", "0.86"))
SSIM_REVIEW_THRESHOLD = float(os.getenv("IVI_SSIM_REVIEW_THRESHOLD", "0.93"))
