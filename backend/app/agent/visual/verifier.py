import asyncio
import base64
import struct
import zlib
from typing import Protocol
from google.genai import types
from pydantic import BaseModel, Field

from app.agent.visual.geometry import CanvasBounds, component_viewport_bbox
from app.agent.visual.models import (
    ComponentGeometrySpec,
    ComponentVerificationResult,
    VisualComponent,
)
from app.agent.visual.planner import _call_gemini_structured_sync
from app.config import Settings


class _VisionCheckSchema(BaseModel):
    detected: bool
    confidence: float = Field(..., ge=0.0, le=1.0)
    issues: list[str] = Field(default_factory=list)
    verified: bool


class VisionVerifierProtocol(Protocol):
    async def check_component(
        self,
        *,
        component: VisualComponent,
        screenshot_b64: str,
        pixel_delta_ratio: float,
    ) -> tuple[_VisionCheckSchema, int]: ...


def _decode_png_rgb(png_b64: str) -> tuple[int, int, bytes] | None:
    """Pure-Python PNG decoder for 8-bit RGB/RGBA images (zero external dependencies)."""
    try:
        raw = base64.b64decode(png_b64)
        if raw[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        pos = 8
        width = height = bit_depth = color_type = 0
        idat_chunks: list[bytes] = []
        while pos + 8 <= len(raw):
            length = struct.unpack(">I", raw[pos : pos + 4])[0]
            ctype = raw[pos + 4 : pos + 8]
            data = raw[pos + 8 : pos + 8 + length]
            pos += 12 + length
            if ctype == b"IHDR":
                width, height, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
            elif ctype == b"IDAT":
                idat_chunks.append(data)
            elif ctype == b"IEND":
                break
        if width <= 0 or height <= 0 or bit_depth != 8 or color_type not in (2, 6):
            return None
        bpp = 3 if color_type == 2 else 4
        stride = width * bpp
        decompressed = zlib.decompress(b"".join(idat_chunks))
        out = bytearray(width * height * bpp)
        in_pos = 0
        prev_row = bytearray(stride)
        for row in range(height):
            ftype = decompressed[in_pos]
            in_pos += 1
            cur = bytearray(decompressed[in_pos : in_pos + stride])
            in_pos += stride
            if ftype == 1:  # Sub
                for i in range(bpp, stride):
                    cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
            elif ftype == 2:  # Up
                for i in range(stride):
                    cur[i] = (cur[i] + prev_row[i]) & 0xFF
            elif ftype == 3:  # Average
                for i in range(stride):
                    a = cur[i - bpp] if i >= bpp else 0
                    cur[i] = (cur[i] + ((a + prev_row[i]) >> 1)) & 0xFF
            elif ftype == 4:  # Paeth
                for i in range(stride):
                    a = cur[i - bpp] if i >= bpp else 0
                    b = prev_row[i]
                    c = prev_row[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    cur[i] = (cur[i] + pr) & 0xFF
            out[row * stride : (row + 1) * stride] = cur
            prev_row = cur
        return width, height, bytes(out)
    except Exception:
        return None


def compute_region_pixel_delta(
    before_b64: str | None,
    after_b64: str | None,
    region_bbox: tuple[float, float, float, float],
    *,
    viewport_width: int,
    padding_px: int = 12,
) -> float:
    """Compute fraction of pixels changed inside the expected component bounding box."""
    if not before_b64 or not after_b64:
        return 0.0
    dec_a = _decode_png_rgb(before_b64)
    dec_b = _decode_png_rgb(after_b64)
    if dec_a is None or dec_b is None:
        return 0.0 if before_b64 == after_b64 else 0.05
    w1, h1, buf1 = dec_a
    w2, h2, buf2 = dec_b
    if (w1, h1) != (w2, h2) or len(buf1) != len(buf2):
        return 0.0
    bpp = len(buf1) // (w1 * h1)
    scale = w1 / max(1.0, float(viewport_width))

    x1 = max(0, int((region_bbox[0] - padding_px) * scale))
    y1 = max(0, int((region_bbox[1] - padding_px) * scale))
    x2 = min(w1 - 1, int((region_bbox[2] + padding_px) * scale))
    y2 = min(h1 - 1, int((region_bbox[3] + padding_px) * scale))
    if x2 <= x1 or y2 <= y1:
        return 0.0

    changed = 0
    total = 0
    step = max(1, min(w1, h1) // 400)
    for y in range(y1, y2 + 1, step):
        row_off = y * w1 * bpp
        for x in range(x1, x2 + 1, step):
            idx = row_off + x * bpp
            diff = abs(buf1[idx] - buf2[idx]) + abs(buf1[idx + 1] - buf2[idx + 1]) + abs(buf1[idx + 2] - buf2[idx + 2])
            if diff > 24:
                changed += 1
            total += 1
    return round(changed / max(1, total), 5)


class GeminiVisionVerifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _check_sync(
        self,
        component: VisualComponent,
        screenshot_b64: str,
        pixel_delta_ratio: float,
    ) -> tuple[_VisionCheckSchema, int]:
        prompt = (
            f"Verify ONLY this visual component on the canvas:\n"
            f"- Component ID: {component.component_id}\n"
            f"- Expected: {component.description} (shape={component.geometry.shape})\n"
            f"- Expected normalized region: center=({component.geometry.center_x:.2f}, {component.geometry.center_y:.2f}), "
            f"size=({component.geometry.width:.2f}x{component.geometry.height:.2f})\n"
            f"- Criteria: {component.verification_criteria or component.description}\n"
            f"- Measured pixel change in target region: {pixel_delta_ratio:.4f}\n"
            "Inspect the screenshot carefully. Set verified=true ONLY if the shape is actually visible, "
            "reasonably formed, and in the right position. Report specific issues if incomplete or misplaced."
        )
        contents: list[object] = [
            prompt,
            types.Part.from_bytes(data=base64.b64decode(screenshot_b64), mime_type="image/png"),
        ]
        return _call_gemini_structured_sync(
            self.settings,
            system_instruction="You are a strict visual QA inspector. Never mark a missing or broken shape as verified.",
            contents=contents,
            schema=_VisionCheckSchema,
        )

    async def check_component(
        self,
        *,
        component: VisualComponent,
        screenshot_b64: str,
        pixel_delta_ratio: float,
    ) -> tuple[_VisionCheckSchema, int]:
        if not self.settings.gemini_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured.")
        return await asyncio.wait_for(
            asyncio.to_thread(self._check_sync, component, screenshot_b64, pixel_delta_ratio),
            timeout=self.settings.gemini_timeout_seconds,
        )


class VisualTaskVerifier:
    """Combines deterministic pixel-region geometry checks with Vision semantic verification."""

    def __init__(
        self,
        vision_verifier: VisionVerifierProtocol | None = None,
        *,
        min_pixel_delta: float = 0.002,
        min_confidence: float = 0.55,
    ) -> None:
        self.vision_verifier = vision_verifier
        self.min_pixel_delta = min_pixel_delta
        self.min_confidence = min_confidence

    async def verify_component(
        self,
        *,
        component: VisualComponent,
        bounds: CanvasBounds,
        before_screenshot_b64: str | None,
        after_screenshot_b64: str | None,
    ) -> tuple[ComponentVerificationResult, int]:
        bbox = component_viewport_bbox(component.geometry, bounds)
        delta = compute_region_pixel_delta(
            before_screenshot_b64,
            after_screenshot_b64,
            bbox,
            viewport_width=bounds.viewport_width,
        )
        det_ok = delta >= self.min_pixel_delta

        if not det_ok:
            # Do not waste a Vision call or trust hallucinated confidence when nothing changed in region.
            return (
                ComponentVerificationResult(
                    component_id=component.component_id,
                    expected=component.description,
                    detected=False,
                    confidence=0.0,
                    issues=[f"No meaningful stroke pixels detected in expected region (delta={delta:.5f})."],
                    verified=False,
                    pixel_delta_ratio=delta,
                    deterministic_check_passed=False,
                    vision_check_passed=None,
                ),
                0,
            )

        if self.vision_verifier is None or not after_screenshot_b64:
            return (
                ComponentVerificationResult(
                    component_id=component.component_id,
                    expected=component.description,
                    detected=True,
                    confidence=0.75,
                    issues=[],
                    verified=True,
                    pixel_delta_ratio=delta,
                    deterministic_check_passed=True,
                    vision_check_passed=None,
                ),
                0,
            )

        v_res, tokens = await self.vision_verifier.check_component(
            component=component,
            screenshot_b64=after_screenshot_b64,
            pixel_delta_ratio=delta,
        )
        issues = list(v_res.issues)
        if v_res.confidence < self.min_confidence:
            issues.append(f"Confidence {v_res.confidence:.2f} below threshold {self.min_confidence:.2f}.")

        verified = det_ok and v_res.detected and v_res.verified and (v_res.confidence >= self.min_confidence)
        return (
            ComponentVerificationResult(
                component_id=component.component_id,
                expected=component.description,
                detected=v_res.detected,
                confidence=v_res.confidence,
                issues=issues,
                verified=verified,
                pixel_delta_ratio=delta,
                deterministic_check_passed=det_ok,
                vision_check_passed=v_res.verified,
            ),
            tokens,
        )

    @staticmethod
    def build_correction_geometry(
        spec: ComponentGeometrySpec,
        attempt: int,
    ) -> ComponentGeometrySpec:
        """Produce a bounded geometric refinement (e.g. slightly thicker/larger or shifted) for retry."""
        # Slightly expand size (within bounds) so incomplete strokes connect cleanly on retry.
        bump = 1.0 + 0.06 * attempt
        return spec.model_copy(
            update={
                "width": min(0.92, round(spec.width * bump, 4)),
                "height": min(0.92, round(spec.height * bump, 4)),
                "segments": min(36, spec.segments + 4 * attempt),
            }
        )
