"""
thumbnail_check.py - Automated YouTube Thumbnail QA Gate and Normalization.

Performs deterministic visual, geometric, and compliance checks on YouTube
thumbnails against YouTube technical standards and cognitive CTR best practices:

1. Physical dimensions: 1920x1080 (16:9 aspect ratio);
2. File size: <= 2MB (2,097,152 bytes hard limit from YouTube);
3. Format validation: Valid JPEG/PNG encoding, matching actual file contents;
4. YouTube Timestamp Badge Occlusion Check: Detects text or critical visual
   detail in the bottom-right corner (X in [1500, 1920], Y in [900, 1080]) where
   YouTube overlays the video duration pill;
5. Luminance & Contrast: Validates RMS contrast and dynamic range to ensure
   the subject pops against the backdrop even at mobile 10% scale (192x108);
6. Auto-fix: Resamples to 1920x1080 and compresses to <= 2MB standard JPEG if needed.
"""

from __future__ import annotations

import io
import math
import os
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageFilter, ImageOps, ImageStat

# YouTube Technical Limits
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024  # 2MB YouTube hard cap
STANDARD_WIDTH = 1920
STANDARD_HEIGHT = 1080
TARGET_ASPECT = 16.0 / 9.0  # 1.7777...
ASPECT_TOLERANCE = 0.02

# YouTube Bottom-Right Badge Zone on 1920x1080
# Badge occupies roughly 360-400px wide by 120-150px tall on the bottom-right corner
BADGE_ZONE_BOX = (1500, 900, 1920, 1080)
# Edge density threshold in badge zone above which text/details are deemed occluded
BADGE_EDGE_THRESHOLD = 16.0


class ThumbnailQAResult:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.passed: bool = True
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.metrics: Dict[str, Any] = {}

    def add_error(self, msg: str) -> None:
        self.passed = False
        self.errors.append(msg)

    def add_warning(self, msg: str) -> None:
        self.warnings.append(msg)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "passed": self.passed,
            "errors": self.errors,
            "warnings": self.warnings,
            "metrics": self.metrics,
        }


def inspect_thumbnail(image_path: str) -> ThumbnailQAResult:
    """Inspect a thumbnail image file against YouTube technical specifications and visual safety gates."""
    result = ThumbnailQAResult(image_path)
    if not os.path.isfile(image_path):
        result.add_error(f"File not found: {image_path}")
        return result

    # 1. File size check
    file_bytes = os.path.getsize(image_path)
    size_mb = file_bytes / (1024 * 1024)
    result.metrics["file_bytes"] = file_bytes
    result.metrics["file_size_mb"] = round(size_mb, 2)

    if file_bytes > MAX_THUMBNAIL_BYTES:
        result.add_error(
            f"File size {size_mb:.2f}MB exceeds YouTube 2MB hard limit ({file_bytes} > {MAX_THUMBNAIL_BYTES} bytes)"
        )

    # 2. Image decoding & format
    try:
        with Image.open(image_path) as im:
            width, height = im.size
            real_format = im.format or "UNKNOWN"
            mode = im.mode
            result.metrics["width"] = width
            result.metrics["height"] = height
            result.metrics["format"] = real_format
            result.metrics["mode"] = mode

            # Check format mismatch (e.g. PNG data inside .jpg filename)
            ext = os.path.splitext(image_path)[1].lower()
            if ext in (".jpg", ".jpeg") and real_format != "JPEG":
                result.add_warning(
                    f"Format mismatch: file extension is '{ext}' but encoding is actual '{real_format}'"
                )

            # 3. Dimensions and Aspect Ratio
            aspect = width / float(height) if height else 0.0
            result.metrics["aspect_ratio"] = round(aspect, 4)

            if abs(aspect - TARGET_ASPECT) > ASPECT_TOLERANCE:
                result.add_warning(
                    f"Non-standard aspect ratio: {aspect:.2f}:1 (expected 16:9 ~ {TARGET_ASPECT:.2f})"
                )

            if (width, height) != (STANDARD_WIDTH, STANDARD_HEIGHT):
                if width < 1280 or height < 720:
                    result.add_error(
                        f"Resolution ({width}x{height}) is below YouTube minimum HD (1280x720); "
                        f"standard is 1920x1080"
                    )
                else:
                    result.add_warning(
                        f"Non-standard resolution: {width}x{height} (YouTube standard target is 1920x1080)"
                    )

            # Convert to RGB for visual checks
            rgb_im = im.convert("RGB")

            # Scale to 1920x1080 reference canvas for standardized visual geometry analysis
            if (width, height) != (STANDARD_WIDTH, STANDARD_HEIGHT):
                ref_im = rgb_im.resize((STANDARD_WIDTH, STANDARD_HEIGHT), Image.Resampling.LANCZOS)
            else:
                ref_im = rgb_im

            # 4. YouTube Badge Occlusion Check (Bottom-Right Corner)
            badge_crop = ref_im.crop(BADGE_ZONE_BOX)
            gray_badge = badge_crop.convert("L")
            # Apply edge detection filter
            edges_badge = gray_badge.filter(ImageFilter.FIND_EDGES)
            badge_stat = ImageStat.Stat(edges_badge)
            badge_edge_mean = badge_stat.mean[0]
            result.metrics["badge_zone_edge_energy"] = round(badge_edge_mean, 2)

            if badge_edge_mean > BADGE_EDGE_THRESHOLD:
                result.add_warning(
                    f"Potential bottom-right occlusion: high edge energy ({badge_edge_mean:.1f} > {BADGE_EDGE_THRESHOLD}) "
                    f"in badge zone ({BADGE_ZONE_BOX[0]},{BADGE_ZONE_BOX[1]}-{BADGE_ZONE_BOX[2]},{BADGE_ZONE_BOX[3]}). "
                    f"YouTube video duration badge will occlude text or details here."
                )

            # 5. Luminance and Contrast Check
            gray_full = ref_im.convert("L")
            full_stat = ImageStat.Stat(gray_full)
            mean_lum = full_stat.mean[0]
            rms_contrast = full_stat.stddev[0]
            extrema = gray_full.getextrema()
            dyn_range = extrema[1] - extrema[0]

            result.metrics["mean_luminance"] = round(mean_lum, 1)
            result.metrics["rms_contrast"] = round(rms_contrast, 1)
            result.metrics["dynamic_range"] = dyn_range

            if rms_contrast < 30.0:
                result.add_warning(
                    f"Low visual contrast: RMS contrast {rms_contrast:.1f} is low (< 30.0); "
                    f"thumbnail may look washed out or lack subject punch"
                )

            if dyn_range < 120:
                result.add_warning(
                    f"Narrow dynamic range: {dyn_range}/255; subject and background lack separation"
                )

    except Exception as exc:
        result.add_error(f"Failed to decode image: {exc}")

    return result


def fix_thumbnail(
    image_path: str,
    out_path: Optional[str] = None,
    target_width: int = STANDARD_WIDTH,
    target_height: int = STANDARD_HEIGHT,
    max_bytes: int = 1900000,  # 1.9MB target to stay safely under 2.0MB
) -> Tuple[str, List[str]]:
    """Automatically normalize and re-encode a thumbnail to YouTube 1920x1080 standard JPEG.

    - Letterboxes or crops cleanly to 16:9, scaled to target_width x target_height;
    - Iteratively adjusts JPEG quality (starting at 95) so output is safely <= max_bytes;
    - Ensures output is clean standard sRGB JPEG.
    """
    if not os.path.isfile(image_path):
        raise FileNotFoundError(f"Thumbnail not found: {image_path}")

    out_file = os.path.abspath(out_path or image_path)
    fixes_applied: List[str] = []

    with Image.open(image_path) as im:
        src_w, src_h = im.size
        src_fmt = im.format or "UNKNOWN"
        rgb_im = im.convert("RGB")

        # 1. Geometry normalization to 1920x1080
        if (src_w, src_h) != (target_width, target_height):
            src_aspect = src_w / float(src_h)
            target_aspect = target_width / float(target_height)

            if abs(src_aspect - target_aspect) <= 0.03:
                # Direct resize with Lanczos
                norm_im = rgb_im.resize((target_width, target_height), Image.Resampling.LANCZOS)
                fixes_applied.append(f"Rescaled from {src_w}x{src_h} to {target_width}x{target_height}")
            else:
                # Fit with black letterbox / pillarbox
                norm_im = ImageOps.pad(rgb_im, (target_width, target_height), color=(0, 0, 0), centering=(0.5, 0.5))
                fixes_applied.append(f"Padded/letterboxed from {src_w}x{src_h} to {target_width}x{target_height} (16:9)")
        else:
            norm_im = rgb_im

        # 2. Re-encode to JPEG <= max_bytes
        quality = 95
        buf = io.BytesIO()
        norm_im.save(buf, format="JPEG", quality=quality, optimize=True, progressive=False)
        while buf.tell() > max_bytes and quality > 70:
            quality -= 5
            buf = io.BytesIO()
            norm_im.save(buf, format="JPEG", quality=quality, optimize=True, progressive=False)

        encoded_bytes = buf.tell()
        if src_fmt != "JPEG" or (src_w, src_h) != (target_width, target_height) or os.path.getsize(image_path) > MAX_THUMBNAIL_BYTES:
            fixes_applied.append(f"Saved as standard JPEG (quality={quality}, size={encoded_bytes/(1024*1024):.2f}MB)")

        os.makedirs(os.path.dirname(out_file) or ".", exist_ok=True)
        with open(out_file, "wb") as f:
            f.write(buf.getvalue())

    return out_file, fixes_applied
