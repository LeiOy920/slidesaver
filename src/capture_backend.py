from __future__ import annotations

import ctypes
import threading
import time

from PIL import Image

try:
    import windows_capture
except ImportError as exc:  # pragma: no cover - surfaced to the UI in packaged builds
    windows_capture = None
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None


class WindowCaptureError(RuntimeError):
    pass


class WindowFrameSource:
    """Latest-frame source backed by Windows.Graphics.Capture.

    The native callback can run at display refresh rate. Copies are throttled to
    five frames per second because slide detection only samples twice per second.
    """

    def __init__(self, window_title: str):
        if windows_capture is None:
            raise WindowCaptureError(f"窗口捕获组件不可用：{_IMPORT_ERROR}")
        self.window_title = window_title
        self._lock = threading.Lock()
        self._frame_ready = threading.Event()
        self._closed = threading.Event()
        self._latest: Image.Image | None = None
        self._error: str | None = None
        self._last_copy = 0.0
        self._control = None
        self._native = None

    def start(self) -> None:
        if self._native is not None:
            return

        def on_frame(buffer, buffer_length, width, height, _stop_list):
            now = time.monotonic()
            if now - self._last_copy < 0.19:
                return
            self._last_copy = now
            try:
                raw = ctypes.string_at(buffer, buffer_length)
                row_pitch = buffer_length // height
                if row_pitch == width * 4:
                    image = Image.frombytes("RGBA", (width, height), raw, "raw", "BGRA")
                else:
                    packed = b"".join(
                        raw[row * row_pitch : row * row_pitch + width * 4]
                        for row in range(height)
                    )
                    image = Image.frombytes("RGBA", (width, height), packed, "raw", "BGRA")
                with self._lock:
                    self._latest = image.convert("RGB")
                self._frame_ready.set()
            except Exception as exc:  # callback errors must be made visible to the worker
                self._error = str(exc)
                self._frame_ready.set()

        def on_closed():
            self._closed.set()
            self._frame_ready.set()

        self._native = windows_capture.NativeWindowsCapture(
            on_frame,
            on_closed,
            False,  # do not include the mouse cursor in course screenshots
            True,   # Windows draws its standard active-capture border
            None,
            self.window_title,
        )
        try:
            self._control = self._native.start_free_threaded()
        except Exception as exc:
            self._native = None
            raise WindowCaptureError(f"无法开始捕获窗口“{self.window_title}”：{exc}") from exc

    def get_frame(self, timeout: float = 5.0) -> Image.Image:
        if self._native is None:
            self.start()
        if not self._frame_ready.wait(timeout):
            raise WindowCaptureError("等待窗口画面超时；请确认窗口没有最小化")
        if self._error:
            raise WindowCaptureError(f"读取窗口画面失败：{self._error}")
        if self._closed.is_set():
            raise WindowCaptureError("目标窗口已经关闭")
        with self._lock:
            if self._latest is None:
                raise WindowCaptureError("目标窗口暂时没有可用画面")
            return self._latest.copy()

    def stop(self) -> None:
        if self._control is not None:
            try:
                self._control.stop()
            except Exception:
                pass
        self._control = None
        self._native = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_args):
        self.stop()

