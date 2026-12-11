"""Local Ollama Qwen-VL inspection with a local OpenCV SSIM fallback."""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import requests

from config import (
    FRAME_HEIGHT,
    FRAME_WIDTH,
    FEW_SHOT_FAIL_COUNT,
    FEW_SHOT_PASS_COUNT,
    GOLDEN_REFERENCE_PATH,
    OLLAMA_FALLBACK_MODEL,
    OLLAMA_KEEP_ALIVE,
    OLLAMA_MODEL,
    OLLAMA_TIMEOUT_S,
    OLLAMA_URL,
    SSIM_FAIL_THRESHOLD,
    SSIM_REVIEW_THRESHOLD,
    TRAINING_FAIL_DIR,
    TRAINING_PASS_DIR,
)
from image_utils import bgr_to_png, normalize_bbox


@dataclass(frozen=True)
class Inspection:
    verdict: str
    confidence: float
    defect_type: str
    bbox: tuple[int, int, int, int]
    method: str
    model: str | None
    ssim_score: float | None = None
    detail: str | None = None

    @property
    def display_verdict(self) -> str:
        if 0.40 <= self.confidence <= 0.60:
            return "REVIEW"
        return self.verdict

    @property
    def counted_verdict(self) -> str:
        return "FAIL" if self.display_verdict in {"FAIL", "REVIEW"} else self.verdict

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "display_verdict": self.display_verdict,
            "counted_verdict": self.counted_verdict,
            "confidence": round(self.confidence, 4),
            "defect_type": self.defect_type,
            "bbox": list(self.bbox),
            "method": self.method,
            "model": self.model,
            "ssim_score": None if self.ssim_score is None else round(self.ssim_score, 4),
            "detail": self.detail,
        }


class VLMInspector:
    """Run one inspection against local Qwen-VL, then fall back to SSIM."""

    def __init__(
        self,
        ollama_url: str = OLLAMA_URL,
        primary_model: str = OLLAMA_MODEL,
        fallback_model: str = OLLAMA_FALLBACK_MODEL,
        timeout_s: float = OLLAMA_TIMEOUT_S,
        golden_reference: Path = GOLDEN_REFERENCE_PATH,
    ) -> None:
        self.ollama_url = ollama_url
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.timeout_s = timeout_s
        self.golden_reference = Path(golden_reference)

    def inspect(self, image_bgr: np.ndarray, time_budget_s: float | None = None) -> Inspection:
        image_png = bgr_to_png(image_bgr)
        reference_images = self._few_shot_examples()
        encoded_images = [base64.b64encode(image).decode("ascii") for image in reference_images]
        encoded_images.append(base64.b64encode(image_png).decode("ascii"))
        prompt = self._prompt(bool(reference_images))
        errors: list[str] = []
        models = tuple(dict.fromkeys((self.primary_model, self.fallback_model)))
        deadline = None if time_budget_s is None else time.monotonic() + max(0.05, time_budget_s)
        for index, model in enumerate(models):
            if deadline is None:
                request_timeout = self.timeout_s
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                models_left = len(models) - index
                request_timeout = min(self.timeout_s, max(0.05, remaining / models_left))
            try:
                payload = self._request_model(model, encoded_images, prompt, request_timeout)
                return self._parse_response(payload, model)
            except (requests.RequestException, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
                errors.append(f"{model}: {error}")
        return self._ssim_fallback(image_bgr, "; ".join(errors))

    def _request_model(
        self,
        model: str,
        encoded_images: list[str],
        prompt: str,
        timeout_s: float,
    ) -> dict[str, Any]:
        payload = {
            "model": model,
            "prompt": prompt,
            "images": encoded_images,
            "format": "json",
            "stream": False,
            "keep_alive": OLLAMA_KEEP_ALIVE,
            "options": {"temperature": 0.0},
        }
        response = requests.post(self.ollama_url, json=payload, timeout=timeout_s)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("response"), str):
            raise ValueError("Ollama returned no JSON response text")
        parsed = json.loads(body["response"])
        if not isinstance(parsed, dict):
            raise ValueError("The model response must be a JSON object")
        return parsed

    @staticmethod
    def _few_shot_examples() -> list[bytes]:
        pass_paths = sorted(
            path for path in TRAINING_PASS_DIR.iterdir()
            if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp"}
        ) if TRAINING_PASS_DIR.exists() else []
        fail_paths = sorted(
            path for path in TRAINING_FAIL_DIR.iterdir()
            if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp"}
        ) if TRAINING_FAIL_DIR.exists() else []
        if len(pass_paths) < FEW_SHOT_PASS_COUNT or len(fail_paths) < FEW_SHOT_FAIL_COUNT:
            return []

        reference_images: list[bytes] = []
        for path in pass_paths[:FEW_SHOT_PASS_COUNT] + fail_paths[:FEW_SHOT_FAIL_COUNT]:
            image = cv2.imread(str(path), cv2.IMREAD_COLOR)
            if image is None:
                return []
            image = cv2.resize(image, (FRAME_WIDTH, FRAME_HEIGHT), interpolation=cv2.INTER_AREA)
            reference_images.append(bgr_to_png(image))
        return reference_images

    @staticmethod
    def _prompt(use_labeled_examples: bool = False) -> str:
        example_instructions = (
            "The first four images are labeled PASS examples and the next two images are labeled FAIL examples. "
            "The final image is the current part to inspect. Compare the final image with those labeled examples, "
            "but make the verdict only for the final image. "
            if use_labeled_examples else ""
        )
        return (
            example_instructions
            + "Inspect the final RGB image of one industrial metal washer or nut on a fixed inspection stage. "
            "Return only one JSON object with exactly these keys: verdict, confidence, defect_type, bbox. "
            "verdict must be PASS, FAIL, or EMPTY. Use EMPTY if neither a washer nor a nut is visible. "
            "For a washer, use FAIL for visible bending, warping, an oval/deformed center hole, a crack, "
            "a chipped or crushed edge, or significant corrosion. For a nut, use FAIL for visible "
            "thread damage, cracks, chips, severe deformation, or significant corrosion. Otherwise use PASS. "
            "Do not treat ordinary perspective or harmless surface marks as defects. confidence is a number from 0 to 1. "
            "bbox is [x1,y1,x2,y2] in pixels of this 320x240 image, with 0<=x1<x2<=320 and "
            "0<=y1<y2<=240. Enclose the defect for FAIL, the part for PASS, and the inspected center "
            "region for EMPTY. defect_type is a short string such as none, empty, crack, thread_damage, "
            "deformation, bent_washer, oval_hole, chip, or corrosion. Do not invent detail that is not visible."
        )

    @staticmethod
    def _parse_response(value: dict[str, Any], model: str) -> Inspection:
        verdict = str(value.get("verdict", "")).strip().upper()
        if verdict not in {"PASS", "FAIL", "EMPTY"}:
            raise ValueError("verdict must be PASS, FAIL, or EMPTY")
        try:
            confidence = float(value["confidence"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("confidence must be a number") from error
        if not np.isfinite(confidence):
            raise ValueError("confidence must be finite")
        confidence = max(0.0, min(1.0, confidence))
        defect_type = str(value.get("defect_type", "unspecified")).strip()[:80] or "unspecified"
        bbox = normalize_bbox(value.get("bbox"))
        return Inspection(verdict, confidence, defect_type, bbox, "ollama", model)

    def _ssim_fallback(self, image_bgr: np.ndarray, detail: str) -> Inspection:
        reference = cv2.imread(str(self.golden_reference), cv2.IMREAD_COLOR)
        if reference is None:
            return Inspection(
                verdict="FAIL",
                confidence=0.50,
                defect_type="golden_reference_missing",
                bbox=(136, 96, 184, 144),
                method="ssim_unavailable",
                model=None,
                detail=(detail + "; " if detail else "") +
                       "Label a correctly inspected good part once to create dataset/golden_reference.png",
            )

        reference = cv2.resize(reference, (FRAME_WIDTH, FRAME_HEIGHT), interpolation=cv2.INTER_AREA)
        candidate = cv2.resize(image_bgr, (FRAME_WIDTH, FRAME_HEIGHT), interpolation=cv2.INTER_AREA)
        score, similarity_map = self._opencv_ssim(reference, candidate)
        if score < SSIM_FAIL_THRESHOLD:
            verdict = "FAIL"
            confidence = max(0.61, min(0.99, 1.0 - score))
            defect = "deviation_from_golden_reference"
            bbox = self._difference_bbox(similarity_map, SSIM_FAIL_THRESHOLD)
        elif score < SSIM_REVIEW_THRESHOLD:
            verdict = "FAIL"
            confidence = 0.50
            defect = "possible_deviation_review"
            bbox = self._difference_bbox(similarity_map, SSIM_REVIEW_THRESHOLD)
        else:
            verdict = "PASS"
            confidence = 0.95
            defect = "none"
            bbox = (0, 0, FRAME_WIDTH, FRAME_HEIGHT)
        return Inspection(verdict, confidence, defect, bbox, "opencv_ssim", None,
                          ssim_score=score, detail=detail or None)

    @staticmethod
    def _opencv_ssim(first_bgr: np.ndarray, second_bgr: np.ndarray) -> tuple[float, np.ndarray]:
        first = cv2.cvtColor(first_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
        second = cv2.cvtColor(second_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
        mu_first = cv2.GaussianBlur(first, (11, 11), 1.5)
        mu_second = cv2.GaussianBlur(second, (11, 11), 1.5)
        mu_first_sq = mu_first * mu_first
        mu_second_sq = mu_second * mu_second
        mu_product = mu_first * mu_second
        sigma_first_sq = cv2.GaussianBlur(first * first, (11, 11), 1.5) - mu_first_sq
        sigma_second_sq = cv2.GaussianBlur(second * second, (11, 11), 1.5) - mu_second_sq
        sigma_product = cv2.GaussianBlur(first * second, (11, 11), 1.5) - mu_product
        c1 = 0.01**2
        c2 = 0.03**2
        similarity = ((2 * mu_product + c1) * (2 * sigma_product + c2)) / (
            (mu_first_sq + mu_second_sq + c1) * (sigma_first_sq + sigma_second_sq + c2) + 1e-12
        )
        similarity = np.clip(similarity, -1.0, 1.0)
        return float(similarity.mean()), similarity

    @staticmethod
    def _difference_bbox(similarity: np.ndarray, threshold: float) -> tuple[int, int, int, int]:
        mask = (similarity < threshold).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        if count <= 1:
            return (0, 0, FRAME_WIDTH, FRAME_HEIGHT)
        component = max(range(1, count), key=lambda index: int(stats[index, cv2.CC_STAT_AREA]))
        x, y, width, height, _ = (int(value) for value in stats[component])
        return normalize_bbox((x, y, x + width, y + height))
