import unittest

from PIL import Image, ImageDraw

from detector import SlideChangeDetector


class DetectorTests(unittest.TestCase):
    def test_identical_frame_is_not_change(self):
        detector = SlideChangeDetector("pure", 55)
        frame = Image.new("L", (320, 180), 240)
        self.assertFalse(detector.compare(frame, frame.copy()).changed)

    def test_pure_mode_detects_large_slide_change(self):
        detector = SlideChangeDetector("pure", 55)
        before = Image.new("L", (320, 180), 240)
        after = before.copy()
        ImageDraw.Draw(after).rectangle((30, 25, 290, 150), fill=40)
        self.assertTrue(detector.compare(before, after).changed)

    def test_pure_mode_detects_text_only_change(self):
        detector = SlideChangeDetector("pure", 60)
        before = Image.new("L", (320, 180), 245)
        after = before.copy()
        draw = ImageDraw.Draw(after)
        for y in (45, 62, 79, 96):
            draw.rectangle((55, y, 260, y + 5), fill=35)
        self.assertTrue(detector.compare(before, after).changed)

    def test_mixed_mode_ignores_subtitle_band(self):
        detector = SlideChangeDetector("mixed", 55)
        before = Image.new("L", (320, 180), 220)
        after = before.copy()
        ImageDraw.Draw(after).rectangle((0, 155, 319, 179), fill=20)
        self.assertFalse(detector.compare(before, after).changed)

    def test_mixed_mode_ignores_small_webcam_box(self):
        detector = SlideChangeDetector("mixed", 55)
        before = Image.new("L", (320, 180), 220)
        after = before.copy()
        ImageDraw.Draw(after).rectangle((250, 5, 315, 65), fill=20)
        self.assertFalse(detector.compare(before, after).changed)

    def test_mixed_mode_detects_distributed_slide_change(self):
        detector = SlideChangeDetector("mixed", 55)
        before = Image.new("L", (320, 180), 220)
        after = before.copy()
        ImageDraw.Draw(after).rectangle((25, 20, 285, 130), fill=50)
        self.assertTrue(detector.compare(before, after).changed)


if __name__ == "__main__":
    unittest.main()
