"""RGB565 decoding, frame scoring, annotation, and defect-region zoom helpers."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Iterable, Sequence

import cv2
import numpy as np
from PIL import Image

from config import BIG_ENDIAN, FRAME_BYTES, FRAME_HEIGHT, FRAME_WIDTH


@dataclass(frozen=True)
class ScoredFrame:
    index: int
    image: np.ndarray
    sharpness: float


def rgb565_to_bgr(raw_bytes: bytes, big_endian: bool = BIG_ENDIAN) -> np.ndarray:
    """Decode one exact 320x240 RGB565 frame into OpenCV BGR pixels."""
    if len(raw_bytes) != FRAME_BYTES:
        raise ValueError(f"RGB565 frame must be {FRAME_BYTES} bytes, got {len(raw_bytes)}")
    dtype = np.dtype(">u2" if big_endian else "<u2")
    words = np.frombuffer(raw_bytes, dtype=dtype).reshape((FRAME_HEIGHT, FRAME_WIDTH))
    red5 = (words >> 11) & 0x1F
    green6 = (words >> 5) & 0x3F
    blue5 = words & 0x1F
    red = ((red5.astype(np.uint16) * 255 + 15) // 31).astype(np.uint8)
    green = ((green6.astype(np.uint16) * 255 + 31) // 63).astype(np.uint8)
    blue = ((blue5.astype(np.uint16) * 255 + 15) // 31).astype(np.uint8)
    return np.dstack((blue, green, red))


def bgr_to_png(image: np.ndarray) -> bytes:
    """Encode a BGR/RGB grayscale OpenCV image as PNG bytes."""
    if image.ndim not in (2, 3):
        raise ValueError("Expected a 2D or 3D image array")
    ok, encoded = cv2.imencode(".png", image)
    if not ok:
        raise RuntimeError("OpenCV could not encode the frame as PNG")
    return encoded.tobytes()


def png_to_data_url(image_or_bytes: np.ndarray | bytes) -> str:
    """Return a PNG data URL suitable for a local dashboard WebSocket."""
    import base64

    png = image_or_bytes if isinstance(image_or_bytes, bytes) else bgr_to_png(image_or_bytes)
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def sharpness_score(image: np.ndarray) -> float:
    """Laplacian variance: larger values indicate more high-frequency detail."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def score_frames(frames: Iterable[tuple[int, bytes]]) -> list[ScoredFrame]:
    scored = [ScoredFrame(index, rgb565_to_bgr(raw), 0.0) for index, raw in frames]
    scored = [ScoredFrame(item.index, item.image, sharpness_score(item.image)) for item in scored]
    return sorted(scored, key=lambda frame: frame.sharpness, reverse=True)


def choose_sharpest(frames: Sequence[ScoredFrame]) -> ScoredFrame:
    if not frames:
        raise ValueError("The frame burst is empty")
    return max(frames, key=lambda item: item.sharpness)


def normalize_bbox(bbox: object) -> tuple[int, int, int, int]:
    """Clamp model coordinates and guarantee a visible 48x48 inspection region."""
    try:
        values = list(bbox)  # type: ignore[arg-type]
        if len(values) != 4:
            raise ValueError
        numbers = [int(round(float(value))) for value in values]
        x1, y1, x2, y2 = numbers
    except (TypeError, ValueError, OverflowError):
        return (136, 96, 184, 144)

    x1 = max(0, min(FRAME_WIDTH, x1))
    x2 = max(0, min(FRAME_WIDTH, x2))
    y1 = max(0, min(FRAME_HEIGHT, y1))
    y2 = max(0, min(FRAME_HEIGHT, y2))
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1

    width = max(1, x2 - x1)
    height = max(1, y2 - y1)
    if width < 48:
        center = (x1 + x2) // 2
        x1 = max(0, min(FRAME_WIDTH - 48, center - 24))
        x2 = x1 + 48
    if height < 48:
        center = (y1 + y2) // 2
        y1 = max(0, min(FRAME_HEIGHT - 48, center - 24))
        y2 = y1 + 48
    return (x1, y1, x2, y2)


def padded_bbox(
    bbox: object,
    padding_ratio: float = 0.15,
    minimum_size: int = 48,
) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = normalize_bbox(bbox)
    width = x2 - x1
    height = y2 - y1
    pad_x = max(0, int(round(width * padding_ratio)))
    pad_y = max(0, int(round(height * padding_ratio)))
    center_x = (x1 + x2) / 2
    center_y = (y1 + y2) / 2
    final_width = min(FRAME_WIDTH, max(minimum_size, width + 2 * pad_x))
    final_height = min(FRAME_HEIGHT, max(minimum_size, height + 2 * pad_y))
    left = int(round(center_x - final_width / 2))
    top = int(round(center_y - final_height / 2))
    left = max(0, min(FRAME_WIDTH - final_width, left))
    top = max(0, min(FRAME_HEIGHT - final_height, top))
    right = min(FRAME_WIDTH, left + final_width)
    bottom = min(FRAME_HEIGHT, top + final_height)
    return (left, top, right, bottom)


def annotate_frame(image: np.ndarray, bbox: object, label: str) -> np.ndarray:
    annotated = image.copy()
    x1, y1, x2, y2 = normalize_bbox(bbox)
    cv2.rectangle(annotated, (x1, y1), (x2 - 1, y2 - 1), (32, 205, 255), 2, cv2.LINE_AA)
    text = label.upper()[:48]
    baseline_y = max(18, y1 - 7)
    cv2.putText(annotated, text, (x1, baseline_y), cv2.FONT_HERSHEY_SIMPLEX,
                0.48, (20, 25, 29), 3, cv2.LINE_AA)
    cv2.putText(annotated, text, (x1, baseline_y), cv2.FONT_HERSHEY_SIMPLEX,
                0.48, (32, 205, 255), 1, cv2.LINE_AA)
    return annotated


def zoom_crop(
    image: np.ndarray,
    bbox: object,
    scale: int = 3,
    padding_ratio: float = 0.15,
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    x1, y1, x2, y2 = padded_bbox(bbox, padding_ratio=padding_ratio, minimum_size=48)
    crop = image[y1:y2, x1:x2]
    zoomed = cv2.resize(crop, (crop.shape[1] * scale, crop.shape[0] * scale),
                        interpolation=cv2.INTER_LANCZOS4)
    return zoomed, (x1, y1, x2, y2)


def image_from_png(data: bytes) -> np.ndarray:
    with Image.open(BytesIO(data)) as image:
        rgb = image.convert("RGB")
        return cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
