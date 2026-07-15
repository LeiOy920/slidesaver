import queue
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from app import CaptureConfig, CaptureWorker, compact_recent_sessions, find_duplicate_matches, next_screenshot_index, saved_summary


class WorkerIntegrationTests(unittest.TestCase):
    def test_stable_slide_change_is_saved_automatically(self):
        with tempfile.TemporaryDirectory() as directory:
            before = Image.new("RGB", (320, 180), "white")
            after = before.copy()
            draw = ImageDraw.Draw(after)
            for y in (40, 58, 76, 94):
                draw.rectangle((45, y, 275, y + 7), fill="black")

            config = CaptureConfig("测试课程", Path(directory), "pure", 60,
                                   0.5, 0.1, (0, 0, 320, 180))
            events = queue.Queue()
            worker = CaptureWorker(config, events)
            captures = iter([before, after, after, after, after, after])
            worker._capture = lambda: next(captures, after).copy()
            worker.start()

            deadline = time.monotonic() + 4
            while worker.count < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            worker.stop()
            worker.thread.join(timeout=2)

            self.assertEqual(worker.count, 2)
            self.assertTrue((worker.session_dir / "001.png").exists())
            self.assertTrue((worker.session_dir / "002.png").exists())

    def test_saved_summary_shows_filename_first(self):
        summary = saved_summary(Path(r"D:\very\long\folder\001.png"))
        self.assertIn("001.png", summary)
        self.assertLess(summary.index("001.png"), summary.index("folder"))

    def test_duplicate_matches_include_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            first = folder / "001.png"
            second = folder / "002.png"
            third = folder / "003.png"
            Image.new("RGB", (160, 90), "white").save(first)
            Image.new("RGB", (160, 90), "white").save(second)
            different = Image.new("RGB", (160, 90), "white")
            draw = ImageDraw.Draw(different)
            draw.rectangle((20, 20, 140, 70), fill="black")
            different.save(third)

            matches = find_duplicate_matches([first, second, third])

            self.assertIn(second, matches)
            self.assertEqual(matches[second].reference, first)
            self.assertNotIn(third, matches)

    def test_resume_existing_session_continues_numbering(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            Image.new("RGB", (80, 45), "white").save(folder / "001.png")
            Image.new("RGB", (80, 45), "white").save(folder / "003.png")
            (folder / "notes.txt").write_text("ignore me", encoding="utf-8")

            self.assertEqual(next_screenshot_index(folder), 4)

            config = CaptureConfig("测试课程", folder.parent, "pure", 60,
                                   0.5, 0.1, (0, 0, 80, 45),
                                   resume_session_dir=folder)
            worker = CaptureWorker(config, queue.Queue())
            worker.session_dir = worker._make_session_dir()
            worker._save(Image.new("RGB", (80, 45), "black"))

            self.assertEqual(worker.session_dir, folder)
            self.assertEqual(worker.count, 4)
            self.assertTrue((folder / "004.png").exists())

    def test_recent_sessions_are_deduplicated_and_limited(self):
        items = [r"D:\A", r"D:\B", r"D:\A", r"D:\C", r"D:\D", r"D:\E", r"D:\F", r"D:\G"]
        compacted = compact_recent_sessions(items, limit=3)
        self.assertEqual(compacted, [r"D:\A", r"D:\B", r"D:\C"])


if __name__ == "__main__":
    unittest.main()
