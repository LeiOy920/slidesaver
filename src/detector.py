from __future__ import annotations

from dataclasses import dataclass

from PIL import Image, ImageChops, ImageStat


@dataclass(frozen=True)
class DetectionResult:
    changed: bool
    score: float
    changed_tiles: int = 0


class SlideChangeDetector:
    """Compares normalized grayscale frames without retaining original screenshots."""

    SIZE = (320, 180)

    def __init__(self, mode: str = "mixed", sensitivity: int = 55,
                 ignored_regions: list[tuple[float, float, float, float]] | None = None):
        self.mode = mode
        self.sensitivity = max(1, min(100, int(sensitivity)))
        self.ignored_regions = ignored_regions or []

    @staticmethod
    def normalize(image) -> Image.Image:
        return image.convert("L").resize(SlideChangeDetector.SIZE, Image.Resampling.BILINEAR)

    @staticmethod
    def distance(first: Image.Image, second: Image.Image) -> float:
        return float(ImageStat.Stat(ImageChops.difference(first, second)).mean[0])

    def stability_distance(self, first: Image.Image, second: Image.Image) -> float:
        return float(ImageStat.Stat(self._apply_ignored_regions(ImageChops.difference(first, second))).mean[0])

    def _apply_ignored_regions(self, diff: Image.Image) -> Image.Image:
        if not self.ignored_regions:
            return diff
        diff = diff.copy()
        for left, top, right, bottom in self.ignored_regions:
            box = (
                max(0, min(diff.width, round(left * diff.width))),
                max(0, min(diff.height, round(top * diff.height))),
                max(0, min(diff.width, round(right * diff.width))),
                max(0, min(diff.height, round(bottom * diff.height))),
            )
            if box[2] > box[0] and box[3] > box[1]:
                diff.paste(0, box)
        return diff

    def compare(self, baseline: Image.Image, current: Image.Image) -> DetectionResult:
        diff = self._apply_ignored_regions(ImageChops.difference(baseline, current))
        pixel_threshold = 20
        histogram = diff.histogram()
        total_pixels = diff.width * diff.height
        changed_ratio = sum(histogram[pixel_threshold + 1:]) / total_pixels
        mean_delta = float(ImageStat.Stat(diff).mean[0])

        if self.mode == "pure":
            # Text-only slide changes often affect just a few percent of pixels.
            ratio_threshold = 0.075 - (self.sensitivity / 100.0) * 0.055
            mean_threshold = 6.5 - (self.sensitivity / 100.0) * 3.5
            changed = changed_ratio >= ratio_threshold or mean_delta >= mean_threshold
            return DetectionResult(changed, max(changed_ratio * 100.0, mean_delta))

        # Mixed mode: ignore the bottom subtitle band and require changes to be
        # distributed over several tiles rather than concentrated in a webcam box.
        usable = diff.crop((0, 0, diff.width, int(diff.height * 0.84)))
        rows, cols = 4, 6
        tile_h, tile_w = usable.height // rows, usable.width // cols
        tile_ratio_threshold = 0.085 - (self.sensitivity / 100.0) * 0.055
        changed_positions: list[tuple[int, int]] = []
        for row in range(rows):
            for col in range(cols):
                tile = usable.crop((col * tile_w, row * tile_h,
                                    (col + 1) * tile_w, (row + 1) * tile_h))
                tile_histogram = tile.histogram()
                tile_pixels = tile.width * tile.height
                tile_ratio = sum(tile_histogram[13:]) / tile_pixels
                if tile_ratio >= tile_ratio_threshold:
                    changed_positions.append((row, col))

        minimum_tiles = max(3, round(6 - self.sensitivity / 33.0))
        row_span = len({p[0] for p in changed_positions})
        col_span = len({p[1] for p in changed_positions})
        # A webcam box is usually compact (2x2 tiles); slide changes spread wider.
        distributed = (row_span >= 2 and col_span >= 3) or (row_span >= 3 and col_span >= 2)
        changed = len(changed_positions) >= minimum_tiles and distributed
        score = max(mean_delta, len(changed_positions) / (rows * cols) * 100.0)
        return DetectionResult(changed, score, len(changed_positions))
