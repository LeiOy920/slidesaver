from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageChops, ImageGrab, ImageStat, ImageTk

from capture_backend import WindowFrameSource
from detector import SlideChangeDetector


APP_NAME = "留页 SlideSaver"
APP_DIR = Path(os.getenv("APPDATA", Path.home())) / "CourseCapture"
SETTINGS_PATH = APP_DIR / "settings.json"
DEFAULT_SAVE_DIR = Path.home() / "Pictures" / "留页截图"
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
ICON_PATH = BASE_DIR / "assets" / "slidesaver-logo.ico"
FO_DELETE = 0x0003
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMATION = 0x0010
FOF_NOERRORUI = 0x0400
FOF_SILENT = 0x0004


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def sanitize_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value.strip())
    return value.rstrip(". ")[:80] or "未命名演示"


def widget_exists(widget) -> bool:
    try:
        return bool(widget and widget.winfo_exists())
    except tk.TclError:
        return False


def saved_summary(path: Path, saved_at: datetime | None = None) -> str:
    saved_at = saved_at or datetime.now()
    return f"最后：{saved_at:%H:%M:%S} · {path.name} · {path.parent.name}"


def next_screenshot_index(folder: Path) -> int:
    highest = 0
    for path in folder.glob("*.png"):
        if path.stem.isdigit():
            highest = max(highest, int(path.stem))
    return highest + 1


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.wintypes.HWND),
        ("wFunc", ctypes.wintypes.UINT),
        ("pFrom", ctypes.wintypes.LPCWSTR),
        ("pTo", ctypes.wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", ctypes.wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.wintypes.LPCWSTR),
    ]


def move_paths_to_recycle_bin(paths: list[Path]) -> None:
    if not paths:
        return
    # SHFileOperation wants a double-null-terminated list of absolute paths.
    source = "\0".join(str(path.resolve()) for path in paths) + "\0\0"
    operation = SHFILEOPSTRUCTW(
        None,
        FO_DELETE,
        source,
        None,
        FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT,
        False,
        None,
        None,
    )
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    if result != 0 or operation.fAnyOperationsAborted:
        raise OSError(f"移入回收站失败，错误码 {result}")


def is_probably_course_folder(folder: Path) -> bool:
    pngs = [path for path in folder.glob("*.png") if path.stem.isdigit()]
    return bool(pngs)


def compact_recent_sessions(paths: list[str], limit: int = 6) -> list[str]:
    result = []
    seen = set()
    for raw in paths:
        if not raw:
            continue
        value = str(Path(raw))
        key = value.casefold()
        if key not in seen:
            seen.add(key)
            result.append(value)
        if len(result) >= limit:
            break
    return result


@dataclass
class CaptureConfig:
    course_name: str
    save_root: Path
    mode: str
    sensitivity: int
    stable_seconds: float
    cooldown_seconds: float
    region: tuple[int, int, int, int]
    capture_source: str = "screen"
    window_title: str | None = None
    window_crop: tuple[float, float, float, float] | None = None
    ignored_regions: list[tuple[float, float, float, float]] | None = None
    resume_session_dir: Path | None = None


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    pid: int
    process_name: str

    @property
    def display_name(self) -> str:
        return f"{self.title}    · {self.process_name} ({self.pid})"


@dataclass(frozen=True)
class DuplicateMatch:
    reference: Path
    mean_delta: float
    hash_distance: int

    @property
    def confidence(self) -> str:
        if self.mean_delta < 1.2 or self.hash_distance <= 2:
            return "高"
        if self.mean_delta < 3.0 or self.hash_distance <= 5:
            return "中"
        return "低"


def difference_hash(image: Image.Image, size: int = 8) -> int:
    small = image.convert("L").resize((size + 1, size), Image.Resampling.BILINEAR)
    bits = 0
    for y in range(size):
        for x in range(size):
            bits = (bits << 1) | int(small.getpixel((x, y)) > small.getpixel((x + 1, y)))
    return bits


def hamming_distance(first: int, second: int) -> int:
    return (first ^ second).bit_count()


def find_duplicate_matches(files: list[Path]) -> dict[Path, DuplicateMatch]:
    """Find likely adjacent duplicate screenshots.

    Course duplicates are normally adjacent: an animation jitter or repeated save
    of the same slide. We combine two signals:
    - mean pixel delta on a small grayscale preview, good for near-identical PNGs;
    - dHash distance, a light perceptual hash that tolerates tiny shifts/noise.
    """

    matches: dict[Path, DuplicateMatch] = {}
    previous_path = None
    previous_preview = None
    previous_hash = None
    for path in files:
        try:
            with Image.open(path) as opened:
                image = opened.convert("RGB")
                current_preview = image.convert("L").resize((128, 72), Image.Resampling.BILINEAR)
                current_hash = difference_hash(image)
        except Exception:
            continue
        if previous_path is not None and previous_preview is not None and previous_hash is not None:
            mean_delta = float(ImageStat.Stat(ImageChops.difference(previous_preview, current_preview)).mean[0])
            hash_distance = hamming_distance(previous_hash, current_hash)
            # The strict mean-delta branch catches exact repeated saves. The
            # hash+delta branch catches very small cursor/compression/noise changes
            # without flagging genuinely different slides too eagerly.
            if mean_delta < 2.2 or (hash_distance <= 4 and mean_delta < 7.0):
                matches[path] = DuplicateMatch(previous_path, mean_delta, hash_distance)
        previous_path = path
        previous_preview = current_preview
        previous_hash = current_hash
    return matches


def _process_name(pid: int) -> str:
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return "应用"
        try:
            size = ctypes.wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return Path(buffer.value).name
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass
    return "应用"


def enumerate_windows() -> list[WindowInfo]:
    windows: list[WindowInfo] = []
    seen_titles: set[tuple[str, int]] = set()
    own_pid = os.getpid()
    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        process_id = ctypes.wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        if process_id.value == own_pid:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        if title and (title, process_id.value) not in seen_titles:
            seen_titles.add((title, process_id.value))
            windows.append(WindowInfo(int(hwnd), title, process_id.value, _process_name(process_id.value)))
        return True

    user32.EnumWindows(callback, 0)
    return sorted(windows, key=lambda item: item.display_name.casefold())


class WindowPicker(tk.Toplevel):
    def __init__(self, parent, callback):
        super().__init__(parent)
        self.title("选择要捕获的窗口")
        self.geometry("860x500")
        self.attributes("-topmost", True)
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.callback = callback
        self.windows: list[WindowInfo] = []
        self.preview_photo = None
        self.preview_token = 0
        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="选择演示所在窗口", font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
        ttk.Label(frame, text="窗口可以移动或被其他窗口遮挡，但捕获期间请不要最小化。",
                  foreground="#475467").pack(anchor="w", pady=(3, 12))
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True)
        list_frame = ttk.Frame(body)
        list_frame.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(list_frame)
        scrollbar.pack(side="right", fill="y")
        self.listbox = tk.Listbox(list_frame, yscrollcommand=scrollbar.set,
                                  font=("Microsoft YaHei UI", 10), activestyle="none")
        self.listbox.pack(fill="both", expand=True)
        scrollbar.configure(command=self.listbox.yview)
        preview = ttk.Frame(body, padding=(14, 0, 0, 0), width=260)
        preview.pack(side="right", fill="y")
        ttk.Label(preview, text="窗口缩略图", font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        self.preview_canvas = tk.Canvas(preview, width=240, height=150, bg="#f2f4f7",
                                        highlightthickness=1, highlightbackground="#d0d5dd")
        self.preview_canvas.pack(pady=(8, 8))
        self.preview_text = tk.StringVar(value="点选左侧窗口后预览")
        ttk.Label(preview, textvariable=self.preview_text, foreground="#667085",
                  wraplength=240, justify="left").pack(anchor="w")
        self._refresh()
        self.listbox.bind("<Double-Button-1>", lambda _e: self._confirm())
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._update_preview())
        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(12, 0))
        ttk.Button(actions, text="刷新列表", command=self._refresh).pack(side="left")
        ttk.Button(actions, text="取消", command=self.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(actions, text="选择此窗口", command=self._confirm).pack(side="right")

    def _refresh(self):
        self.windows = enumerate_windows()
        self.listbox.delete(0, "end")
        for info in self.windows:
            self.listbox.insert("end", info.display_name)
        if self.listbox.size():
            self.listbox.selection_set(0)
            self._update_preview()

    def _update_preview(self):
        selection = self.listbox.curselection()
        if not selection:
            return
        info = self.windows[selection[0]]
        self.preview_token += 1
        token = self.preview_token
        self.preview_text.set(f"{info.process_name}\nPID {info.pid}\n{info.title}")
        self.preview_canvas.delete("all")
        self.preview_canvas.create_text(120, 75, text="正在读取…", fill="#667085")
        threading.Thread(target=self._load_preview_worker, args=(info, token),
                         daemon=True, name="window-preview-loader").start()

    def _load_preview_worker(self, info: WindowInfo, token: int):
        source = None
        try:
            source = WindowFrameSource(info.title)
            source.start()
            image = source.get_frame(timeout=2)
            image.thumbnail((240, 150))
            canvas_image = Image.new("RGB", (240, 150), "#f2f4f7")
            x = (240 - image.width) // 2
            y = (150 - image.height) // 2
            canvas_image.paste(image, (x, y))
            self.after(0, lambda image=canvas_image, current_token=token: self._show_preview_image(image, current_token))
        except Exception:
            self.after(0, lambda current_token=token: self._show_preview_error(current_token))
        finally:
            if source:
                source.stop()

    def _show_preview_image(self, image: Image.Image, token: int):
        if token != self.preview_token or not widget_exists(self):
            return
        self.preview_photo = ImageTk.PhotoImage(image)
        self.preview_canvas.delete("all")
        self.preview_canvas.create_image(0, 0, image=self.preview_photo, anchor="nw")

    def _show_preview_error(self, token: int):
        if token != self.preview_token or not widget_exists(self):
            return
        self.preview_canvas.delete("all")
        self.preview_canvas.create_text(120, 75, text="暂无预览", fill="#98a2b3")

    def _confirm(self):
        selection = self.listbox.curselection()
        if not selection:
            messagebox.showwarning(APP_NAME, "请先选择一个窗口。", parent=self)
            return
        title = self.windows[selection[0]].title
        self.destroy()
        self.callback(title)


class WindowPreviewSelector(tk.Toplevel):
    def __init__(self, parent, image, title, callback):
        super().__init__(parent)
        self.title("框选窗口内的演示区域")
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.callback = callback
        self.source_size = image.size
        max_width, max_height = 1000, 680
        scale = min(max_width / image.width, max_height / image.height, 1.0)
        self.display_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        preview = image.resize(self.display_size)
        self.photo = ImageTk.PhotoImage(preview)
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text=f"{title}\n拖动框选 PPT 区域；以后窗口移动或缩放时会自动跟随。",
                  wraplength=max_width, foreground="#344054").pack(anchor="w", pady=(0, 8))
        self.canvas = tk.Canvas(outer, width=self.display_size[0], height=self.display_size[1],
                                highlightthickness=1, highlightbackground="#98a2b3", cursor="crosshair")
        self.canvas.pack()
        self.canvas.create_image(0, 0, image=self.photo, anchor="nw")
        self.start = None
        self.rectangle = None
        self.canvas.bind("<ButtonPress-1>", self._start)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._finish)
        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Label(actions, text="拖动完成后自动确认；按 Esc 可取消", foreground="#667085").pack(side="left")
        ttk.Button(actions, text="取消", command=self.destroy).pack(side="right")
        self.transient(parent)
        self.grab_set()

    def _start(self, event):
        self.start = (event.x, event.y)
        if self.rectangle:
            self.canvas.delete(self.rectangle)
        self.rectangle = self.canvas.create_rectangle(event.x, event.y, event.x, event.y,
                                                       outline="#20c878", width=4)

    def _drag(self, event):
        if self.start:
            self.canvas.coords(self.rectangle, *self.start, event.x, event.y)

    def _finish(self, event):
        if not self.start:
            return
        left, right = sorted((max(0, self.start[0]), min(self.display_size[0], event.x)))
        top, bottom = sorted((max(0, self.start[1]), min(self.display_size[1], event.y)))
        if right - left < 80 or bottom - top < 60:
            messagebox.showwarning(APP_NAME, "框选区域太小，请重新选择。", parent=self)
            self.start = None
            return
        crop = (left / self.display_size[0], top / self.display_size[1],
                right / self.display_size[0], bottom / self.display_size[1])
        self.destroy()
        self.callback(crop)


class BusyDialog(tk.Toplevel):
    def __init__(self, parent, text="正在读取窗口画面…", on_cancel=None, timeout_ms=10000):
        super().__init__(parent)
        self.cancelled = False
        self.on_cancel = on_cancel
        self.title(APP_NAME)
        self.attributes("-topmost", True)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda _e: self.cancel())
        frame = ttk.Frame(self, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=text, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        ttk.Label(frame, text="如果目标窗口刚刚重开，可能需要几秒钟。", foreground="#667085").pack(anchor="w", pady=(4, 10))
        progress = ttk.Progressbar(frame, mode="indeterminate", length=280)
        progress.pack(fill="x")
        progress.start(12)
        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(12, 0))
        ttk.Label(actions, text="按 Esc 可取消", foreground="#667085").pack(side="left")
        ttk.Button(actions, text="取消", command=self.cancel).pack(side="right")
        self.transient(parent)
        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        self.geometry(f"{width}x{height}+{max(0, (self.winfo_screenwidth()-width)//2)}+{max(0, (self.winfo_screenheight()-height)//2)}")
        if timeout_ms:
            self.after(timeout_ms, self.timeout)

    def cancel(self):
        self.cancelled = True
        if self.on_cancel:
            self.on_cancel()
        if widget_exists(self):
            self.destroy()

    def timeout(self):
        if widget_exists(self):
            self.cancel()


class MultiRegionSelector(tk.Toplevel):
    def __init__(self, parent, image, title, callback, existing=None):
        super().__init__(parent)
        self.title(title)
        self.attributes("-topmost", True)
        self.callback = callback
        self.source_size = image.size
        self.regions = list(existing or [])
        self.items = []
        self.start = None
        max_width, max_height = 1000, 640
        scale = min(max_width / image.width, max_height / image.height, 1.0)
        self.display_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        preview = image.resize(self.display_size)
        self.photo = ImageTk.PhotoImage(preview)
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="拖动框选字幕、讲师小窗、聊天区等会动但不代表翻页的区域。可连续画多个框。",
                  foreground="#344054").pack(anchor="w", pady=(0, 8))
        self.canvas = tk.Canvas(outer, width=self.display_size[0], height=self.display_size[1],
                                highlightthickness=1, highlightbackground="#98a2b3", cursor="crosshair")
        self.canvas.pack()
        self.canvas.create_image(0, 0, image=self.photo, anchor="nw")
        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=(10, 0))
        self.count_text = tk.StringVar()
        ttk.Label(actions, textvariable=self.count_text, foreground="#667085").pack(side="left")
        ttk.Button(actions, text="清空", command=self._clear).pack(side="right", padx=(8, 0))
        ttk.Button(actions, text="完成", command=self._finish).pack(side="right")
        self.canvas.bind("<ButtonPress-1>", self._start)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._end)
        self.canvas.bind("<Button-3>", lambda _e: self._clear())
        self.bind("<Escape>", lambda _e: self.destroy())
        self._redraw()
        self.transient(parent)
        self.grab_set()

    def _start(self, event):
        self.start = (event.x, event.y)
        self.temp = self.canvas.create_rectangle(event.x, event.y, event.x, event.y,
                                                  outline="#f04438", width=3, dash=(6, 3))

    def _drag(self, event):
        if self.start:
            self.canvas.coords(self.temp, *self.start, event.x, event.y)

    def _end(self, event):
        if not self.start:
            return
        left, right = sorted((max(0, self.start[0]), min(self.display_size[0], event.x)))
        top, bottom = sorted((max(0, self.start[1]), min(self.display_size[1], event.y)))
        self.canvas.delete(self.temp)
        self.start = None
        if right - left < 20 or bottom - top < 20:
            return
        self.regions.append((left / self.display_size[0], top / self.display_size[1],
                             right / self.display_size[0], bottom / self.display_size[1]))
        self._redraw()

    def _clear(self):
        self.regions = []
        self._redraw()

    def _redraw(self):
        for item in self.items:
            self.canvas.delete(item)
        self.items = []
        for index, (left, top, right, bottom) in enumerate(self.regions, 1):
            box = (left * self.display_size[0], top * self.display_size[1],
                   right * self.display_size[0], bottom * self.display_size[1])
            rect = self.canvas.create_rectangle(*box, outline="#f04438", width=3, dash=(6, 3))
            label = self.canvas.create_text(box[0] + 8, box[1] + 8, text=str(index),
                                            anchor="nw", fill="#f04438",
                                            font=("Microsoft YaHei UI", 11, "bold"))
            self.items.extend([rect, label])
        self.count_text.set(f"已设置 {len(self.regions)} 个忽略区域；右键可清空")

    def _finish(self):
        self.destroy()
        self.callback(self.regions)


class CropPreviewWindow(tk.Toplevel):
    def __init__(self, parent, image, crop=None, ignored=None):
        super().__init__(parent)
        self.title("当前有效裁剪范围")
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _e: self.destroy())
        max_width, max_height = 1000, 680
        scale = min(max_width / image.width, max_height / image.height, 1.0)
        display_size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        preview = image.resize(display_size)
        self.photo = ImageTk.PhotoImage(preview)
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="绿色框是当前会保存/识别的 PPT 区域；红色虚线框是会被识别器忽略的干扰区域。",
                  foreground="#344054").pack(anchor="w", pady=(0, 8))
        canvas = tk.Canvas(outer, width=display_size[0], height=display_size[1],
                           highlightthickness=1, highlightbackground="#98a2b3")
        canvas.pack()
        canvas.create_image(0, 0, image=self.photo, anchor="nw")
        if crop:
            left, top, right, bottom = crop
            canvas.create_rectangle(left * display_size[0], top * display_size[1],
                                    right * display_size[0], bottom * display_size[1],
                                    outline="#20c878", width=4)
        else:
            canvas.create_rectangle(3, 3, display_size[0] - 3, display_size[1] - 3,
                                    outline="#20c878", width=4)
        for left, top, right, bottom in ignored or []:
            canvas.create_rectangle(left * display_size[0], top * display_size[1],
                                    right * display_size[0], bottom * display_size[1],
                                    outline="#f04438", width=3, dash=(6, 3))
        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=(10, 0))
        ttk.Label(actions, text="按 Esc 或点击右侧按钮关闭", foreground="#667085").pack(side="left")
        close_button = ttk.Button(actions, text="关闭", command=self.destroy)
        close_button.pack(side="right")
        self.update_idletasks()
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        width = min(self.winfo_reqwidth(), screen_width - 80)
        height = min(self.winfo_reqheight(), screen_height - 100)
        self.geometry(f"{width}x{height}+{max(20, (screen_width-width)//2)}+{max(20, (screen_height-height)//2)}")
        close_button.focus_set()


class RegionSelector(tk.Toplevel):
    def __init__(self, parent: tk.Tk, callback):
        super().__init__(parent)
        self.callback = callback
        user32 = ctypes.windll.user32
        self.vx = user32.GetSystemMetrics(76)
        self.vy = user32.GetSystemMetrics(77)
        self.vw = user32.GetSystemMetrics(78)
        self.vh = user32.GetSystemMetrics(79)
        self.geometry(f"{self.vw}x{self.vh}{self.vx:+d}{self.vy:+d}")
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.32)
        self.configure(bg="black", cursor="crosshair")
        self.canvas = tk.Canvas(self, bg="black", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_text(
            self.vw // 2, 40,
            text="拖动框选演示区域 · Esc 取消",
            fill="white", font=("Microsoft YaHei UI", 16, "bold"), tags="hint"
        )
        self.start = None
        self.rectangle = None
        self.bind("<ButtonPress-1>", self._start)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._finish)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.focus_force()

    def _start(self, event):
        self.start = (event.x_root, event.y_root)
        if self.rectangle:
            self.canvas.delete(self.rectangle)
        self.rectangle = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="#32d583", width=4
        )

    def _drag(self, event):
        if not self.start:
            return
        x0, y0 = self.start
        self.canvas.coords(self.rectangle, x0 - self.vx, y0 - self.vy,
                           event.x_root - self.vx, event.y_root - self.vy)

    def _finish(self, event):
        if not self.start:
            return
        x0, y0 = self.start
        left, right = sorted((x0, event.x_root))
        top, bottom = sorted((y0, event.y_root))
        if right - left < 80 or bottom - top < 60:
            messagebox.showwarning(APP_NAME, "框选区域太小，请重新选择。", parent=self)
            self.start = None
            return
        region = (left, top, right, bottom)
        self.destroy()
        self.callback(region)


class CaptureWorker:
    def __init__(self, config: CaptureConfig, events: queue.Queue):
        self.config = config
        self.config_lock = threading.RLock()
        self.events = events
        self.detector = SlideChangeDetector(config.mode, config.sensitivity, config.ignored_regions)
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.manual_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.session_dir: Path | None = None
        self.count = 0
        self.baseline = None
        self.last_saved_at = 0.0
        self.window_source: WindowFrameSource | None = None
        self.reset_baseline = False
        self.last_warning_at = 0.0

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True, name="capture-worker")
        self.thread.start()

    def toggle_pause(self):
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.events.put(("status", "监控中"))
        else:
            self.pause_event.set()
            self.events.put(("status", "已暂停"))

    def manual_capture(self):
        self.manual_event.set()

    def stop(self):
        self.stop_event.set()

    def update_selection(self, *, region=None, window_title=None, window_crop=None, ignored_regions=None):
        with self.config_lock:
            if region is not None:
                self.config.region = region
            if window_title is not None:
                if window_title != self.config.window_title and self.window_source:
                    self.window_source.stop()
                    self.window_source = None
                self.config.window_title = window_title
            if window_crop is not None:
                self.config.window_crop = window_crop
            if ignored_regions is not None:
                self.config.ignored_regions = list(ignored_regions)
                self.detector = SlideChangeDetector(self.config.mode, self.config.sensitivity,
                                                    self.config.ignored_regions)
            self.baseline = None
            self.reset_baseline = True
            self.pause_event.clear()
        self.events.put(("status", "区域已更新 · 重新建立基准"))

    def _capture(self):
        with self.config_lock:
            config = CaptureConfig(
                self.config.course_name, self.config.save_root, self.config.mode,
                self.config.sensitivity, self.config.stable_seconds, self.config.cooldown_seconds,
                self.config.region, self.config.capture_source, self.config.window_title,
                self.config.window_crop, list(self.config.ignored_regions or []),
                self.config.resume_session_dir,
            )
        if config.capture_source == "window":
            if self.window_source is None:
                if not config.window_title:
                    raise RuntimeError("尚未选择目标窗口")
                self.window_source = WindowFrameSource(config.window_title)
                self.window_source.start()
            image = self.window_source.get_frame()
            if config.window_crop:
                left, top, right, bottom = config.window_crop
                crop = (round(left * image.width), round(top * image.height),
                        round(right * image.width), round(bottom * image.height))
                image = image.crop(crop)
        else:
            image = ImageGrab.grab(bbox=config.region, all_screens=True)
        if image.width <= 0 or image.height <= 0:
            raise RuntimeError("无法读取框选区域")
        return image.convert("RGB")

    def _make_session_dir(self) -> Path:
        if self.config.resume_session_dir:
            path = self.config.resume_session_dir.expanduser().resolve()
            if not path.exists() or not path.is_dir():
                raise FileNotFoundError(f"续接文件夹不存在：{path}")
            probe = path / ".course_capture_write_test"
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            self.count = next_screenshot_index(path) - 1
            return path

        root = self.config.save_root.expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".course_capture_write_test"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        base = f"{sanitize_name(self.config.course_name)}_{datetime.now():%Y-%m-%d_%H%M}"
        path = root / base
        suffix = 2
        while path.exists():
            path = root / f"{base}_{suffix}"
            suffix += 1
        path.mkdir()
        return path

    def _save(self, image, manual=False):
        assert self.session_dir is not None
        free = shutil.disk_usage(self.session_dir).free
        if free < 50 * 1024 * 1024:
            raise OSError("磁盘剩余空间不足 50 MB，任务已暂停")
        self.count += 1
        destination = self.session_dir / f"{self.count:03d}.png"
        try:
            image.save(destination, "PNG", optimize=True)
        except Exception:
            self.count -= 1
            raise
        self.baseline = self.detector.normalize(image)
        self.last_saved_at = time.monotonic()
        self.events.put(("saved", self.count, str(destination), manual))

    def _run(self):
        candidate = None
        stable_since = None
        visible_status = None

        def status(text):
            nonlocal visible_status
            if text != visible_status:
                visible_status = text
                self.events.put(("status", text))

        try:
            self.session_dir = self._make_session_dir()
            first = self._capture()
            self._save(first)
            self.events.put(("started", str(self.session_dir)))

            while not self.stop_event.wait(0.5):
                if self.manual_event.is_set():
                    self.manual_event.clear()
                    self._save(self._capture(), manual=True)
                    candidate = stable_since = None
                    continue
                if self.pause_event.is_set():
                    continue

                try:
                    image = self._capture()
                except Exception as exc:
                    with self.config_lock:
                        source_is_window = self.config.capture_source == "window"
                    if source_is_window:
                        self.pause_event.set()
                        message = str(exc)
                        if "关闭" in message:
                            hint = "目标窗口已关闭 · 请重选窗口"
                        elif "最小化" in message or "超时" in message:
                            hint = "窗口无新画面 · 可能已最小化"
                        else:
                            hint = "窗口捕获异常 · 请重选窗口"
                        status(hint)
                        self.events.put(("recoverable_error", f"{hint}：{type(exc).__name__}: {exc}"))
                        continue
                    raise
                with self.config_lock:
                    source_is_window = self.config.capture_source == "window"
                if source_is_window:
                    stat = ImageStat.Stat(image.convert("L"))
                    mean = stat.mean[0]
                    stddev = stat.stddev[0]
                    now_warning = time.monotonic()
                    if mean < 3.0 and stddev < 2.0 and now_warning - self.last_warning_at > 10:
                        self.last_warning_at = now_warning
                        self.events.put(("capture_warning", "当前窗口画面接近黑屏，可能是 DRM/权限限制，也可能是黑底课件。"))
                current = self.detector.normalize(image)
                if self.baseline is None:
                    self.baseline = current
                    candidate = stable_since = None
                    if self.reset_baseline:
                        status("区域已更新 · 等待翻页")
                        self.reset_baseline = False
                    continue
                result = self.detector.compare(self.baseline, current)
                now = time.monotonic()
                if not result.changed:
                    candidate = stable_since = None
                    status("监控中 · 等待翻页")
                    continue

                if candidate is None:
                    candidate = current
                    stable_since = None
                    status("检测到变化 · 等待稳定")
                    continue

                # A low frame-to-frame distance means the transition/animation ended.
                stability_limit = 2.8 + (100 - self.config.sensitivity) * 0.018
                if self.detector.stability_distance(candidate, current) <= stability_limit:
                    stable_since = stable_since or now
                    if (now - stable_since >= self.config.stable_seconds and
                            now - self.last_saved_at >= self.config.cooldown_seconds):
                        self._save(image)
                        candidate = stable_since = None
                        # Let the UI show “saved” until the next sample confirms
                        # that monitoring has returned to its idle state.
                else:
                    candidate = current
                    stable_since = None
        except Exception as exc:
            self.pause_event.set()
            self.events.put(("error", f"{type(exc).__name__}: {exc}"))
        finally:
            if self.window_source:
                self.window_source.stop()
            self.events.put(("stopped", str(self.session_dir) if self.session_dir else ""))


class FloatingBar(tk.Toplevel):
    def __init__(self, parent, mode_name, on_pause, on_manual, on_reselect, on_preview, on_gallery, on_stop,
                 *, alpha=0.96, locked=False, compact=False, show_tools=True):
        super().__init__(parent)
        self.title(APP_NAME)
        self.attributes("-topmost", True)
        self.attributes("-alpha", max(0.55, min(1.0, float(alpha))))
        self.locked = locked
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", on_stop)
        frame = ttk.Frame(self, padding=(12, 8))
        frame.pack()
        self.status = tk.StringVar(value="正在启动…")
        self.count = tk.StringVar(value="0 张")
        self.last = tk.StringVar(value="尚未保存新截图")
        ttk.Label(frame, textvariable=self.status, width=18 if compact else 24).grid(row=0, column=0, padx=4)
        if not compact:
            ttk.Label(frame, text=mode_name, foreground="#475467").grid(row=0, column=1, padx=6)
        ttk.Label(frame, textvariable=self.count, width=7).grid(row=0, column=2, padx=4)
        self.pause_button = ttk.Button(frame, text="暂停", command=on_pause, width=7)
        self.pause_button.grid(row=0, column=3, padx=3)
        ttk.Button(frame, text="手动截图", command=on_manual, width=9).grid(row=0, column=4, padx=3)
        if show_tools and not compact:
            ttk.Button(frame, text="重选窗口/区域", command=on_reselect, width=12).grid(row=0, column=5, padx=3)
            ttk.Button(frame, text="查看范围", command=on_preview, width=8).grid(row=0, column=6, padx=3)
            ttk.Button(frame, text="整理", command=on_gallery, width=7).grid(row=0, column=7, padx=3)
        ttk.Button(frame, text="停止", command=on_stop, width=7).grid(row=0, column=8, padx=3)
        if not compact:
            ttk.Label(frame, textvariable=self.last, foreground="#667085", width=86, anchor="w").grid(
                row=1, column=0, columnspan=9, sticky="w", padx=4, pady=(5, 0)
            )
        self.update_idletasks()
        self.geometry(f"+{max(0, self.winfo_screenwidth()-self.winfo_reqwidth()-30)}+30")
        if self.locked:
            self.bind("<Configure>", self._keep_locked)

    def _keep_locked(self, _event):
        self.geometry(f"+{max(0, self.winfo_screenwidth()-self.winfo_reqwidth()-30)}+30")

    def set_status(self, text):
        self.status.set(text)
        self.pause_button.configure(text="继续" if text == "已暂停" else "暂停")

    def set_last(self, text):
        self.last.set(text)


class CaptureFlash(tk.Toplevel):
    """Short, click-through green flash over the selected capture region."""

    def __init__(self, parent, region, *, color="#20c878", alpha=0.28, duration_ms=180):
        super().__init__(parent)
        if region is None:
            user32 = ctypes.windll.user32
            left, top = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
            right = left + user32.GetSystemMetrics(78)
            bottom = top + user32.GetSystemMetrics(79)
        else:
            left, top, right, bottom = region
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", alpha)
        self.configure(bg=color)
        self.geometry(f"{right-left}x{bottom-top}{left:+d}{top:+d}")
        self.update_idletasks()
        try:
            hwnd = self.winfo_id()
            ex_style = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            ctypes.windll.user32.SetWindowLongW(hwnd, -20, ex_style | 0x20 | 0x08000000)
        except Exception:
            pass
        self.after(duration_ms, self.destroy)


class GalleryWindow(tk.Toplevel):
    def __init__(self, parent, folder):
        super().__init__(parent)
        self.title("截图整理")
        self.geometry("900x560")
        self.folder = Path(folder)
        self.files: list[Path] = []
        self.duplicates: dict[Path, DuplicateMatch] = {}
        self.preview_photo = None
        self.grid_photos = []
        self.drag_index = None
        self.undo_files: list[Path] | None = None
        outer = ttk.Frame(self, padding=14)
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x")
        ttk.Label(header, text="截图整理", font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
        ttk.Button(header, text="打开文件夹", command=lambda: os.startfile(self.folder)).pack(side="right")
        ttk.Button(header, text="缩略图网格", command=self._open_grid_view).pack(side="right", padx=(0, 8))
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True, pady=(12, 10))
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(left)
        scrollbar.pack(side="right", fill="y")
        self.listbox = tk.Listbox(left, yscrollcommand=scrollbar.set, activestyle="none",
                                  selectmode="extended",
                                  font=("Microsoft YaHei UI", 10))
        self.listbox.pack(fill="both", expand=True)
        scrollbar.configure(command=self.listbox.yview)
        self.listbox.bind("<<ListboxSelect>>", lambda _e: self._show_selected())
        self.listbox.bind("<ButtonPress-1>", self._drag_start)
        self.listbox.bind("<ButtonRelease-1>", self._drag_drop)
        right = ttk.Frame(body, width=360)
        right.pack(side="right", fill="y", padx=(14, 0))
        self.preview = tk.Canvas(right, width=340, height=260, bg="#f2f4f7",
                                 highlightthickness=1, highlightbackground="#d0d5dd")
        self.preview.pack()
        self.info = tk.StringVar(value="选择左侧图片查看缩略图")
        ttk.Label(right, textvariable=self.info, foreground="#667085", wraplength=340).pack(anchor="w", pady=(10, 0))
        ttk.Label(right, text="提示：可按住 Ctrl/Shift 多选；拖动已选图片可调整顺序。",
                  foreground="#667085", wraplength=340).pack(anchor="w", pady=(8, 0))
        actions = ttk.Frame(outer)
        actions.pack(fill="x")
        ttk.Button(actions, text="移入回收站", command=self._delete_selected).pack(side="left")
        ttk.Button(actions, text="删除疑似重复", command=self._delete_duplicates).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="上移", command=lambda: self._move(-1)).pack(side="left", padx=(18, 0))
        ttk.Button(actions, text="下移", command=lambda: self._move(1)).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="撤销排序", command=self._undo_reorder).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="旋转/裁边/压缩…", command=self._editing_notice).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="导出 PDF", command=self._export_pdf).pack(side="right")
        self._load()

    def _load(self):
        self.files = sorted(self.folder.glob("*.png"))
        self.duplicates = find_duplicate_matches(self.files)
        self._refresh_list()

    def _refresh_list(self, select_index=0, selected_indices=None):
        self.listbox.delete(0, "end")
        for index, path in enumerate(self.files, 1):
            match = self.duplicates.get(path)
            marker = f"  ⚠ 像 {match.reference.name}（{match.confidence}）" if match else ""
            self.listbox.insert("end", f"{index:03d}. {path.name}{marker}")
        if self.files:
            if selected_indices is None:
                selected_indices = [max(0, min(select_index, len(self.files) - 1))]
            for index in selected_indices:
                if 0 <= index < len(self.files):
                    self.listbox.selection_set(index)
            first = min(selected_indices) if selected_indices else 0
            self.listbox.see(max(0, min(first, len(self.files) - 1)))
            self._show_selected()

    def _selected_index(self):
        selection = self.listbox.curselection()
        return selection[0] if selection else None

    def _selected_indices(self):
        return sorted(set(self.listbox.curselection()))

    def _show_selected(self):
        index = self._selected_index()
        if index is None or index >= len(self.files):
            return
        path = self.files[index]
        try:
            image = Image.open(path).convert("RGB")
            original_size = image.size
            image.thumbnail((340, 260))
            canvas_image = Image.new("RGB", (340, 260), "#f2f4f7")
            canvas_image.paste(image, ((340 - image.width) // 2, (260 - image.height) // 2))
            self.preview_photo = ImageTk.PhotoImage(canvas_image)
            self.preview.delete("all")
            self.preview.create_image(0, 0, image=self.preview_photo, anchor="nw")
            match = self.duplicates.get(path)
            duplicate_text = ""
            if match:
                duplicate_text = (f"；疑似重复：像 {match.reference.name}"
                                  f"；差值 {match.mean_delta:.2f}，哈希距离 {match.hash_distance}")
            self.info.set(f"{path.name} · {original_size[0]}×{original_size[1]}{duplicate_text}")
        except Exception as exc:
            self.info.set(f"无法预览：{exc}")

    def _renumber(self):
        temp_paths = []
        for index, path in enumerate(self.files, 1):
            temp = path.with_name(f"__course_capture_tmp_{index:03d}.png")
            path.rename(temp)
            temp_paths.append(temp)
        self.files = []
        for index, temp in enumerate(temp_paths, 1):
            new_path = self.folder / f"{index:03d}.png"
            temp.rename(new_path)
            self.files.append(new_path)
        self.duplicates = find_duplicate_matches(self.files)

    def _remember_order(self):
        self.undo_files = list(self.files)
        self._write_order_backup()

    def _write_order_backup(self):
        try:
            backup = {
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "files": [path.name for path in self.files],
            }
            (self.folder / "_course_capture_order_backup.json").write_text(
                json.dumps(backup, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _undo_reorder(self):
        if not self.undo_files:
            messagebox.showinfo(APP_NAME, "暂无可撤销的排序操作。", parent=self)
            return
        existing = [path for path in self.undo_files if path.exists()]
        if len(existing) != len(self.files):
            messagebox.showwarning(APP_NAME, "图片数量已变化，无法安全撤销排序。", parent=self)
            return
        self.files = list(self.undo_files)
        self.undo_files = None
        self._renumber()
        self._refresh_list()

    def _editing_notice(self):
        messagebox.showinfo(
            APP_NAME,
            "旋转、裁边、批量压缩会修改图片内容。\n"
            "我建议下一版加入“另存副本/预览后应用”，避免误伤原图。",
            parent=self,
        )

    def _delete_selected(self):
        indices = self._selected_indices()
        if not indices:
            return
        names = [self.files[index].name for index in indices]
        prompt = f"将选中的 {len(indices)} 张图片移入回收站？"
        if len(indices) == 1:
            prompt = f"将 {names[0]} 移入回收站？"
        if not messagebox.askyesno(APP_NAME, prompt, parent=self):
            return
        self._remember_order()
        paths = [self.files[index] for index in indices]
        try:
            move_paths_to_recycle_bin(paths)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"移入回收站失败：\n{exc}", parent=self)
            return
        for index in reversed(indices):
            self.files.pop(index)
        self._renumber()
        self._refresh_list(min(indices) if self.files else 0)

    def _delete_duplicates(self):
        if not self.duplicates:
            messagebox.showinfo(APP_NAME, "没有发现相邻的疑似重复图片。", parent=self)
            return
        if not messagebox.askyesno(APP_NAME, f"将 {len(self.duplicates)} 张疑似重复图片移入回收站？\n会保留它们各自前一张参考图片。", parent=self):
            return
        self._remember_order()
        duplicate_paths = set(self.duplicates)
        try:
            move_paths_to_recycle_bin(list(duplicate_paths))
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"移入回收站失败：\n{exc}", parent=self)
            return
        kept = []
        for path in self.files:
            if path in duplicate_paths:
                pass
            else:
                kept.append(path)
        self.files = kept
        self._renumber()
        self._refresh_list()

    def _move(self, offset):
        index = self._selected_index()
        if index is None:
            return
        target = index + offset
        if target < 0 or target >= len(self.files):
            return
        self._remember_order()
        self.files[index], self.files[target] = self.files[target], self.files[index]
        self._renumber()
        self._refresh_list(target)

    def _drag_start(self, event):
        self.drag_index = self.listbox.nearest(event.y)

    def _drag_drop(self, event):
        if self.drag_index is None:
            return
        target = self.listbox.nearest(event.y)
        selected = self._selected_indices()
        if self.drag_index not in selected:
            selected = [self.drag_index]
        if target not in selected and 0 <= target < len(self.files):
            self._remember_order()
            moving = [self.files[index] for index in selected]
            remaining = [path for index, path in enumerate(self.files) if index not in selected]
            before_target = sum(1 for index in selected if index < target)
            insert_at = max(0, min(len(remaining), target - before_target))
            self.files = remaining[:insert_at] + moving + remaining[insert_at:]
            self._renumber()
            self._refresh_list(selected_indices=list(range(insert_at, insert_at + len(moving))))
        self.drag_index = None

    def _export_pdf(self):
        if not self.files:
            return
        preview = "\n".join(f"{index:03d}. {path.name}" for index, path in enumerate(self.files[:20], 1))
        more = "" if len(self.files) <= 20 else f"\n……共 {len(self.files)} 张"
        if not messagebox.askyesno(APP_NAME, f"将按当前顺序导出 PDF：\n\n{preview}{more}\n\n继续？", parent=self):
            return
        destination = filedialog.asksaveasfilename(parent=self, defaultextension=".pdf",
                                                   filetypes=[("PDF 文件", "*.pdf")],
                                                   initialfile=f"{self.folder.name}.pdf")
        if not destination:
            return
        images = []
        try:
            for path in self.files:
                images.append(Image.open(path).convert("RGB"))
            first, rest = images[0], images[1:]
            first.save(destination, "PDF", save_all=True, append_images=rest, resolution=150.0)
            messagebox.showinfo(APP_NAME, f"已导出 PDF：\n{destination}", parent=self)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"导出 PDF 失败：\n{exc}", parent=self)
        finally:
            for image in images:
                try:
                    image.close()
                except Exception:
                    pass

    def _open_grid_view(self):
        GridPreviewWindow(self, self.files, self.duplicates)


class GridPreviewWindow(tk.Toplevel):
    def __init__(self, parent, files: list[Path], duplicates: dict[Path, DuplicateMatch]):
        super().__init__(parent)
        self.title("缩略图网格")
        self.geometry("900x620")
        self.files = list(files)
        self.duplicates = duplicates
        self.photos = []
        self.cells = []
        self.columns = 0
        self.render_after = None
        self.thumb_width = tk.IntVar(value=190)
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        header = ttk.Frame(outer)
        header.pack(fill="x")
        ttk.Label(header, text="缩略图网格",
                  font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        size_controls = ttk.Frame(header)
        size_controls.pack(side="right")
        ttk.Label(size_controls, text="视图大小").pack(side="left", padx=(0, 8))
        ttk.Label(size_controls, text="小", foreground="#667085").pack(side="left")
        ttk.Scale(size_controls, from_=110, to=420, variable=self.thumb_width,
                  command=lambda _v: self._schedule_render()).pack(side="left", padx=6)
        ttk.Label(size_controls, text="大", foreground="#667085").pack(side="left")
        holder = ttk.Frame(outer)
        holder.pack(fill="both", expand=True, pady=(10, 0))
        self.canvas = tk.Canvas(holder, bg="#f8fafc", highlightthickness=0)
        scrollbar = ttk.Scrollbar(holder, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid = ttk.Frame(self.canvas)
        self.canvas_window = self.canvas.create_window((0, 0), window=self.grid, anchor="nw")
        self.grid.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._canvas_resized)
        self.canvas.bind("<Enter>", lambda _e: self.canvas.bind_all("<MouseWheel>", self._mousewheel))
        self.canvas.bind("<Leave>", lambda _e: self.canvas.unbind_all("<MouseWheel>"))
        self._render()

    def _mousewheel(self, event):
        self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _canvas_resized(self, event):
        self._schedule_render()

    def _schedule_render(self):
        if self.render_after:
            self.after_cancel(self.render_after)
        self.render_after = self.after(120, self._render)

    def _render(self):
        self.render_after = None
        thumb_w = int(self.thumb_width.get())
        thumb_h = max(70, round(thumb_w * 0.62))
        usable_width = max(1, self.canvas.winfo_width() - 12)
        cell_width = thumb_w + 22
        columns = max(1, usable_width // cell_width)
        total_width = columns * cell_width
        left_pad = max(0, (usable_width - total_width) // 2)
        self.canvas.itemconfigure(self.canvas_window, width=total_width)
        self.canvas.coords(self.canvas_window, left_pad, 0)

        # Re-render when size changes; only re-grid when width changes. This keeps
        # resizing smooth without accumulating duplicate widgets.
        for child in self.grid.winfo_children():
            child.destroy()
        self.photos = []
        self.cells = []
        self.columns = columns

        for index, path in enumerate(self.files):
            cell = ttk.Frame(self.grid, padding=8)
            cell.grid(row=index // columns, column=index % columns, sticky="n", padx=3, pady=3)
            thumb = self._thumbnail(path, thumb_w, thumb_h)
            self.photos.append(thumb)
            label = tk.Label(cell, image=thumb, bg="#ffffff", bd=1, relief="solid")
            label.pack()
            match = self.duplicates.get(path)
            expected_stem = f"{index + 1:03d}"
            text = path.name if path.stem == expected_stem else f"{index + 1:03d}. {path.name}"
            if match:
                text += f"\n⚠ 像 {match.reference.name}"
            ttk.Label(cell, text=text, justify="center", wraplength=thumb_w + 20).pack(pady=(5, 0))
            self.cells.append(cell)
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _thumbnail(self, path: Path, width: int, height: int):
        try:
            with Image.open(path) as opened:
                image = opened.convert("RGB")
                image.thumbnail((width, height))
                canvas = Image.new("RGB", (width, height), "#ffffff")
                canvas.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
        except Exception:
            canvas = Image.new("RGB", (width, height), "#eeeeee")
        return ImageTk.PhotoImage(canvas)

class CourseCaptureApp:
    HOTKEYS = {1: (0x0001 | 0x0002, 0x77), 2: (0x0001 | 0x0002, 0x78), 3: (0x0001 | 0x0002, 0x79)}

    def __init__(self):
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self._apply_window_icon(self.root)
        self.root.geometry("760x780")
        self.root.minsize(700, 500)
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        self.events = queue.Queue()
        self.worker: CaptureWorker | None = None
        self.floating: FloatingBar | None = None
        self.region = None
        self.window_title = None
        self.window_crop = None
        self.ignored_regions = []
        self.window_preview_image = None
        self.crop_preview_window = None
        self.last_session = None
        self.resume_session_dir: Path | None = None
        self.had_error = False
        self.settings = self._load_settings()
        self._build_ui()
        self.root.update_idletasks()
        required_width = max(760, self.root.winfo_reqwidth() + 30)
        required_height = max(780, self.root.winfo_reqheight() + 30)
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        width = min(required_width, screen_width - 40)
        height = min(required_height, screen_height - 80)
        self.root.geometry(f"{width}x{height}+{max(0, (screen_width-width)//2)}+{max(0, (screen_height-height)//2)}")
        self.root.after(100, self._poll_events)
        self.root.after(100, self._poll_hotkeys)

    def _apply_window_icon(self, window):
        try:
            if ICON_PATH.exists():
                window.iconbitmap(str(ICON_PATH))
        except Exception:
            pass

    def _load_settings(self):
        defaults = {"save_root": str(DEFAULT_SAVE_DIR), "mode": "mixed", "sensitivity": 55,
                    "stable_seconds": 1.5, "cooldown_seconds": 3.0,
                    "flash_enabled": True, "flash_alpha": 28, "flash_duration": 180,
                    "recent_sessions": [],
                    "floating_alpha": 96, "floating_locked": False,
                    "floating_compact": False, "floating_show_tools": True}
        try:
            defaults.update(json.loads(SETTINGS_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
        return defaults

    def _save_settings(self):
        APP_DIR.mkdir(parents=True, exist_ok=True)
        data = {"save_root": self.save_root.get(), "mode": self.mode.get(),
                "capture_source": self.capture_source.get(),
                "sensitivity": int(self.sensitivity.get()),
                "stable_seconds": round(float(self.stable.get()), 1),
                "cooldown_seconds": round(float(self.cooldown.get()), 1),
                "flash_enabled": bool(self.flash_enabled.get()),
                "flash_alpha": int(self.flash_alpha.get()),
                "flash_duration": int(self.flash_duration.get()),
                "recent_sessions": compact_recent_sessions(self.settings.get("recent_sessions", [])),
                "floating_alpha": int(self.floating_alpha.get()),
                "floating_locked": bool(self.floating_locked.get()),
                "floating_compact": bool(self.floating_compact.get()),
                "floating_show_tools": bool(self.floating_show_tools.get())}
        SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _build_ui(self):
        container = ttk.Frame(self.root)
        container.pack(fill="both", expand=True)

        scroll_area = ttk.Frame(container)
        scroll_area.pack(fill="both", expand=True)
        canvas = tk.Canvas(scroll_area, highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_area, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        outer = ttk.Frame(canvas, padding=24)
        outer_window = canvas.create_window((0, 0), window=outer, anchor="nw")

        def refresh_scroll_region(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def fit_width(event):
            canvas.itemconfigure(outer_window, width=event.width)

        def on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        outer.bind("<Configure>", refresh_scroll_region)
        canvas.bind("<Configure>", fit_width)
        canvas.bind("<Enter>", lambda _e: canvas.bind_all("<MouseWheel>", on_mousewheel))
        canvas.bind("<Leave>", lambda _e: canvas.unbind_all("<MouseWheel>"))

        ttk.Label(outer, text="留页 SlideSaver", font=("Microsoft YaHei UI", 20, "bold")).pack(anchor="w")
        ttk.Label(outer, text="自动识别翻页，帮你保存课程、会议和演示画面。所有处理均在本机完成。",
                  foreground="#475467").pack(anchor="w", pady=(4, 22))

        form = ttk.Frame(outer)
        form.pack(fill="x")
        ttk.Label(form, text="任务名称").grid(row=0, column=0, sticky="w", pady=7)
        self.course_name = tk.StringVar(value="我的演示")
        ttk.Entry(form, textvariable=self.course_name).grid(row=0, column=1, columnspan=2, sticky="ew", padx=(14, 0))

        ttk.Label(form, text="保存位置").grid(row=1, column=0, sticky="w", pady=7)
        self.save_root = tk.StringVar(value=self.settings["save_root"])
        ttk.Entry(form, textvariable=self.save_root).grid(row=1, column=1, sticky="ew", padx=(14, 6))
        ttk.Button(form, text="浏览…", command=self._choose_folder).grid(row=1, column=2)

        ttk.Label(form, text="续接任务").grid(row=2, column=0, sticky="w", pady=7)
        self.resume_text = tk.StringVar(value="新建截图文件夹")
        ttk.Label(form, textvariable=self.resume_text, foreground="#475467").grid(row=2, column=1, sticky="w", padx=(14, 6))
        resume_actions = ttk.Frame(form)
        resume_actions.grid(row=2, column=2, sticky="e")
        ttk.Button(resume_actions, text="续接已有…", command=self._choose_resume_folder).pack(side="left")
        ttk.Button(resume_actions, text="清除", command=self._clear_resume_folder).pack(side="left", padx=(6, 0))

        ttk.Label(form, text="最近任务").grid(row=3, column=0, sticky="w", pady=7)
        self.recent_session = tk.StringVar()
        self.recent_combo = ttk.Combobox(form, textvariable=self.recent_session, state="readonly",
                                         values=self._recent_display_values())
        self.recent_combo.grid(row=3, column=1, sticky="ew", padx=(14, 6))
        ttk.Button(form, text="一键续接", command=self._resume_selected_recent).grid(row=3, column=2)

        ttk.Label(form, text="捕获来源").grid(row=4, column=0, sticky="w", pady=7)
        self.capture_source = tk.StringVar(value=self.settings.get("capture_source", "screen"))
        source_options = ttk.Frame(form)
        source_options.grid(row=4, column=1, columnspan=2, sticky="w", padx=(10, 0))
        ttk.Radiobutton(source_options, text="屏幕固定区域", variable=self.capture_source,
                        value="screen", command=self._source_changed).pack(side="left", padx=4)
        ttk.Radiobutton(source_options, text="应用窗口（可遮挡/移动）", variable=self.capture_source,
                        value="window", command=self._source_changed).pack(side="left", padx=12)

        ttk.Label(form, text="识别模式").grid(row=5, column=0, sticky="w", pady=7)
        self.mode = tk.StringVar(value=self.settings["mode"])
        modes = ttk.Frame(form)
        modes.grid(row=5, column=1, columnspan=2, sticky="w", padx=(10, 0))
        ttk.Radiobutton(modes, text="PPT + 字幕/讲师", variable=self.mode, value="mixed",
                        command=self._reset_defaults).pack(side="left", padx=4)
        ttk.Radiobutton(modes, text="纯 PPT", variable=self.mode, value="pure",
                        command=self._reset_defaults).pack(side="left", padx=12)

        self.capture_label = ttk.Label(form, text="捕获区域")
        self.capture_label.grid(row=6, column=0, sticky="w", pady=7)
        self.region_text = tk.StringVar(value="尚未选择")
        ttk.Label(form, textvariable=self.region_text, foreground="#475467").grid(row=6, column=1, sticky="w", padx=(14, 6))
        self.select_button = ttk.Button(form, text="框选区域", command=self._select_region)
        self.select_button.grid(row=6, column=2)
        ttk.Label(form, text="忽略干扰").grid(row=7, column=0, sticky="w", pady=7)
        self.ignore_text = tk.StringVar(value="未设置")
        ttk.Label(form, textvariable=self.ignore_text, foreground="#475467").grid(row=7, column=1, sticky="w", padx=(14, 6))
        self.ignore_button = ttk.Button(form, text="设置忽略区", command=self._select_ignored_regions)
        self.ignore_button.grid(row=7, column=2)
        form.columnconfigure(1, weight=1)
        self._source_changed(clear=False)

        advanced = ttk.LabelFrame(outer, text="高级设置", padding=12)
        advanced.pack(fill="x", pady=20)
        self.sensitivity = tk.DoubleVar(value=self.settings["sensitivity"])
        self.stable = tk.DoubleVar(value=self.settings["stable_seconds"])
        self.cooldown = tk.DoubleVar(value=self.settings["cooldown_seconds"])
        self._slider(advanced, 0, "灵敏度", self.sensitivity, 1, 100, "越高越容易触发")
        self._slider(advanced, 1, "稳定等待", self.stable, 0.5, 4.0, "秒")
        self._slider(advanced, 2, "最短间隔", self.cooldown, 1.0, 15.0, "秒")
        self.flash_enabled = tk.BooleanVar(value=self.settings.get("flash_enabled", True))
        self.flash_alpha = tk.DoubleVar(value=self.settings.get("flash_alpha", 28))
        self.flash_duration = tk.DoubleVar(value=self.settings.get("flash_duration", 180))
        ttk.Checkbutton(advanced, text="保存时闪光提示", variable=self.flash_enabled).grid(row=3, column=0, sticky="w", pady=4)
        self._slider(advanced, 4, "闪光强度", self.flash_alpha, 8, 60, "%")
        self._slider(advanced, 5, "闪光时长", self.flash_duration, 80, 600, "毫秒")
        self.floating_alpha = tk.DoubleVar(value=self.settings.get("floating_alpha", 96))
        self.floating_locked = tk.BooleanVar(value=self.settings.get("floating_locked", False))
        self.floating_compact = tk.BooleanVar(value=self.settings.get("floating_compact", False))
        self.floating_show_tools = tk.BooleanVar(value=self.settings.get("floating_show_tools", True))
        self._slider(advanced, 6, "悬浮透明", self.floating_alpha, 55, 100, "%")
        ttk.Checkbutton(advanced, text="锁定悬浮条位置", variable=self.floating_locked).grid(row=7, column=0, sticky="w", pady=4)
        ttk.Checkbutton(advanced, text="精简悬浮条", variable=self.floating_compact).grid(row=7, column=1, sticky="w", pady=4)
        ttk.Checkbutton(advanced, text="显示整理/查看按钮", variable=self.floating_show_tools).grid(row=7, column=2, sticky="w", pady=4)
        ttk.Button(advanced, text="恢复模式默认值", command=self._reset_defaults).grid(row=8, column=1, sticky="e", pady=(8, 0))

        tips = "快捷键：Ctrl+Alt+F8 开始/暂停 · Ctrl+Alt+F9 手动截图 · Ctrl+Alt+F10 停止"
        ttk.Label(outer, text=tips, foreground="#667085", wraplength=540).pack(anchor="w")
        actions = ttk.Frame(container, padding=(24, 10, 24, 18))
        actions.pack(fill="x", side="bottom")
        self.open_button = ttk.Button(actions, text="打开截图文件夹", command=self._open_last, state="disabled")
        self.open_button.pack(side="left")
        self.gallery_button = ttk.Button(actions, text="整理截图", command=self._open_gallery, state="disabled")
        self.gallery_button.pack(side="left", padx=(8, 0))
        self.start_button = tk.Button(actions, text="开始自动截图", command=self._start,
                                      bg="#0878d1", fg="white", activebackground="#0567b5",
                                      activeforeground="white", relief="flat", cursor="hand2",
                                      font=("Microsoft YaHei UI", 11, "bold"), padx=22, pady=8)
        self.start_button.pack(side="right")

    def _slider(self, parent, row, label, variable, start, end, suffix):
        ttk.Label(parent, text=label, width=10).grid(row=row, column=0, sticky="w", pady=4)
        scale = ttk.Scale(parent, variable=variable, from_=start, to=end)
        scale.grid(row=row, column=1, sticky="ew", padx=8)
        value = ttk.Label(parent, width=14)
        value.grid(row=row, column=2, sticky="w")
        def refresh(*_):
            number = variable.get()
            value.configure(text=f"{number:.0f} {suffix}" if suffix != "秒" else f"{number:.1f} 秒")
        variable.trace_add("write", refresh)
        refresh()
        parent.columnconfigure(1, weight=1)

    def _choose_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.save_root.get() or str(DEFAULT_SAVE_DIR))
        if chosen:
            self.save_root.set(chosen)
            self._clear_resume_folder()

    def _recent_display_values(self):
        values = []
        for raw in compact_recent_sessions(self.settings.get("recent_sessions", [])):
            path = Path(raw)
            values.append(f"{path.name} — {path}")
        return values

    def _recent_path_by_display(self, display: str) -> Path | None:
        for raw in compact_recent_sessions(self.settings.get("recent_sessions", [])):
            path = Path(raw)
            if display == f"{path.name} — {path}":
                return path
        return None

    def _remember_recent_session(self, folder: Path):
        current = [str(folder)] + list(self.settings.get("recent_sessions", []))
        self.settings["recent_sessions"] = compact_recent_sessions(current)
        if hasattr(self, "recent_combo"):
            self.recent_combo.configure(values=self._recent_display_values())
        try:
            self._save_settings()
        except Exception:
            pass

    def _resume_selected_recent(self):
        path = self._recent_path_by_display(self.recent_session.get())
        if not path:
            messagebox.showinfo(APP_NAME, "请先在最近任务中选择一个文件夹。", parent=self.root)
            return
        self._set_resume_folder(path)

    def _choose_resume_folder(self):
        chosen = filedialog.askdirectory(
            title="选择要续接的截图文件夹",
            initialdir=self.save_root.get() or str(DEFAULT_SAVE_DIR),
        )
        if not chosen:
            return
        self._set_resume_folder(Path(chosen))

    def _set_resume_folder(self, folder: Path):
        try:
            if not folder.exists() or not folder.is_dir():
                raise FileNotFoundError(folder)
            if not is_probably_course_folder(folder):
                if not messagebox.askyesno(
                    APP_NAME,
                    "这个文件夹里没有发现 001.png 这类编号截图。\n"
                    "它可能是保存根目录，而不是某次任务的截图文件夹。\n\n"
                    "仍然要续接到这里吗？",
                    parent=self.root,
                ):
                    return
            next_index = next_screenshot_index(folder)
        except Exception as exc:
            messagebox.showwarning(APP_NAME, f"无法读取该文件夹：\n{exc}", parent=self.root)
            return
        self.resume_session_dir = folder
        self.last_session = str(folder)
        self._remember_recent_session(folder)
        self.open_button.configure(state="normal")
        self.gallery_button.configure(state="normal")
        self.resume_text.set(f"{folder.name} · 下一张 {next_index:03d}.png")
        if not self.course_name.get().strip() or self.course_name.get() in {"我的课程", "我的演示"}:
            self.course_name.set(folder.name)

    def _clear_resume_folder(self):
        self.resume_session_dir = None
        if hasattr(self, "resume_text"):
            self.resume_text.set("新建截图文件夹")

    def _select_region(self):
        if self.capture_source.get() == "window":
            WindowPicker(self.floating or self.root, self._window_selected)
            return
        self.root.withdraw()
        def selected(region):
            self.region = region
            self.ignored_regions = []
            self.region_text.set(f"{region[2]-region[0]} × {region[3]-region[1]}，位置 ({region[0]}, {region[1]})")
            self._update_ignore_text()
            if self.worker:
                self.worker.update_selection(region=self.region, ignored_regions=self.ignored_regions)
            if not self.worker:
                self.root.deiconify()
                self.root.lift()
        selector = RegionSelector(self.root, selected)
        selector.bind("<Destroy>", lambda _e: self.root.after(50, self._restore_if_hidden), add="+")

    def _capture_preview_image(self):
        if self.capture_source.get() == "window":
            if not self.window_title:
                raise RuntimeError("请先选择目标窗口")
            source = WindowFrameSource(self.window_title)
            try:
                source.start()
                image = source.get_frame(timeout=5)
            finally:
                source.stop()
            if self.window_crop:
                left, top, right, bottom = self.window_crop
                crop = (round(left * image.width), round(top * image.height),
                        round(right * image.width), round(bottom * image.height))
                return image.crop(crop).convert("RGB"), image.convert("RGB")
            return image.convert("RGB"), image.convert("RGB")
        if not self.region:
            raise RuntimeError("请先框选演示区域")
        return ImageGrab.grab(bbox=self.region, all_screens=True).convert("RGB"), None

    def _select_ignored_regions(self):
        busy = BusyDialog(self.floating or self.root, "正在读取当前画面…")

        def load_preview():
            try:
                preview, _full = self._capture_preview_image()
                self.root.after(0, lambda image=preview: self._open_ignored_selector(image, busy))
            except Exception as exc:
                self.root.after(0, lambda error=exc: self._preview_load_failed(error, busy))

        threading.Thread(target=load_preview, daemon=True, name="ignore-preview-loader").start()

    def _preview_load_failed(self, exc, busy):
        if busy and getattr(busy, "cancelled", False):
            return
        if widget_exists(busy):
            busy.destroy()
        messagebox.showwarning(APP_NAME, f"暂时无法读取当前画面：\n{exc}", parent=self.floating or self.root)

    def _open_ignored_selector(self, preview, busy):
        if busy and getattr(busy, "cancelled", False):
            return
        if widget_exists(busy):
            busy.destroy()

        def selected(regions):
            self.ignored_regions = list(regions)
            self._update_ignore_text()
            if self.worker:
                self.worker.update_selection(ignored_regions=self.ignored_regions)

        MultiRegionSelector(self.floating or self.root, preview, "设置忽略干扰区域", selected, self.ignored_regions)

    def _update_ignore_text(self):
        count = len(self.ignored_regions)
        self.ignore_text.set("未设置" if count == 0 else f"已忽略 {count} 个区域")

    def _source_changed(self, clear=True):
        is_window = self.capture_source.get() == "window"
        self.capture_label.configure(text="目标窗口" if is_window else "捕获区域")
        self.select_button.configure(text="选择窗口并框选" if is_window else "框选区域")
        if clear:
            self.region = None
            self.window_title = None
            self.window_crop = None
            self.ignored_regions = []
            self.region_text.set("尚未选择")
            self._update_ignore_text()

    def _window_selected(self, title):
        parent = self.floating or self.root
        busy = BusyDialog(parent, "正在读取所选窗口画面…")

        def load_preview():
            source = None
            try:
                source = WindowFrameSource(title)
                source.start()
                preview = source.get_frame(timeout=6)
                self.root.after(0, lambda image=preview: self._open_window_crop_selector(title, image, busy))
            except Exception as exc:
                self.root.after(0, lambda error=exc: self._window_preview_failed(error, busy))
            finally:
                if source:
                    source.stop()

        threading.Thread(target=load_preview, daemon=True, name="selected-window-loader").start()

    def _window_preview_failed(self, exc, busy):
        if busy and getattr(busy, "cancelled", False):
            return
        if widget_exists(busy):
            busy.destroy()
        messagebox.showerror(APP_NAME, f"无法读取所选窗口：\n{exc}", parent=self.floating or self.root)

    def _open_window_crop_selector(self, title, preview, busy):
        if busy and getattr(busy, "cancelled", False):
            return
        if widget_exists(busy):
            busy.destroy()

        def cropped(crop):
            self.window_title = title
            self.window_crop = crop
            self.region = (0, 0, preview.width, preview.height)
            self.ignored_regions = []
            crop_width = round((crop[2] - crop[0]) * preview.width)
            crop_height = round((crop[3] - crop[1]) * preview.height)
            self.region_text.set(f"{title[:28]} · 区域 {crop_width} × {crop_height}")
            self._update_ignore_text()
            if self.worker:
                self.worker.update_selection(region=self.region, window_title=self.window_title,
                                             window_crop=self.window_crop, ignored_regions=self.ignored_regions)

        WindowPreviewSelector(self.floating or self.root, preview, title, cropped)

    def _restore_if_hidden(self):
        if not self.region and self.root.state() == "withdrawn":
            self.root.deiconify()

    def _reset_defaults(self):
        mixed = self.mode.get() == "mixed"
        self.sensitivity.set(55 if mixed else 60)
        self.stable.set(1.5)
        self.cooldown.set(3.0)

    def _start(self):
        if not self.region:
            messagebox.showwarning(APP_NAME, "请先选择并框选演示画面。")
            return
        if self.capture_source.get() == "window" and (not self.window_title or not self.window_crop):
            messagebox.showwarning(APP_NAME, "请先选择目标窗口，并在预览中框选演示区域。")
            return
        if not self.course_name.get().strip():
            messagebox.showwarning(APP_NAME, "请输入任务名称。")
            return
        config = CaptureConfig(self.course_name.get(), Path(self.save_root.get()), self.mode.get(),
                               int(self.sensitivity.get()), float(self.stable.get()),
                               float(self.cooldown.get()), self.region,
                               self.capture_source.get(), self.window_title, self.window_crop,
                               list(self.ignored_regions), self.resume_session_dir)
        try:
            self._save_settings()
        except Exception as exc:
            messagebox.showwarning(APP_NAME, f"设置无法保存，但仍可继续：{exc}")
        self.worker = CaptureWorker(config, self.events)
        self.had_error = False
        mode_name = "字幕/讲师模式" if config.mode == "mixed" else "纯 PPT 模式"
        self.floating = FloatingBar(self.root, mode_name, self._toggle_pause, self._manual,
                                    self._select_region, self._show_crop_preview,
                                    self._open_gallery, self._stop,
                                    alpha=self.floating_alpha.get() / 100.0,
                                    locked=self.floating_locked.get(),
                                    compact=self.floating_compact.get(),
                                    show_tools=self.floating_show_tools.get())
        self.root.withdraw()
        self._register_hotkeys()
        self.worker.start()

    def _toggle_pause(self):
        if self.worker:
            self.worker.toggle_pause()

    def _manual(self):
        if self.worker:
            self.worker.manual_capture()

    def _stop(self):
        if self.worker:
            self.worker.stop()

    def _open_last(self):
        if self.last_session and Path(self.last_session).exists():
            os.startfile(self.last_session)

    def _open_gallery(self):
        if self.last_session and Path(self.last_session).exists():
            GalleryWindow(self.root if widget_exists(self.root) else None, self.last_session)
        else:
            messagebox.showinfo(APP_NAME, "当前还没有可整理的截图文件夹。")

    def _show_crop_preview(self):
        busy = BusyDialog(self.floating or self.root, "正在读取当前有效范围…")

        def load_preview():
            try:
                preview, full = self._capture_preview_image()
                self.root.after(0, lambda image=preview, full_image=full: self._open_crop_preview(image, full_image, busy))
            except Exception as exc:
                self.root.after(0, lambda error=exc: self._preview_load_failed(error, busy))

        threading.Thread(target=load_preview, daemon=True, name="crop-preview-loader").start()

    def _open_crop_preview(self, preview, full, busy):
        if busy and getattr(busy, "cancelled", False):
            return
        if widget_exists(busy):
            busy.destroy()
        if widget_exists(self.crop_preview_window):
            self.crop_preview_window.destroy()
        if self.capture_source.get() == "window" and full is not None:
            self.crop_preview_window = CropPreviewWindow(self.floating or self.root, full, self.window_crop, [])
        else:
            self.crop_preview_window = CropPreviewWindow(self.floating or self.root, preview, None, self.ignored_regions)

    def _register_hotkeys(self):
        failures = []
        hwnd = self.root.winfo_id()
        for hotkey_id, (mods, key) in self.HOTKEYS.items():
            if not ctypes.windll.user32.RegisterHotKey(hwnd, hotkey_id, mods, key):
                failures.append(hotkey_id)
        if failures and self.floating:
            self.floating.set_status("快捷键冲突")

    def _unregister_hotkeys(self):
        hwnd = self.root.winfo_id()
        for hotkey_id in self.HOTKEYS:
            ctypes.windll.user32.UnregisterHotKey(hwnd, hotkey_id)

    def _poll_hotkeys(self):
        if os.name == "nt":
            msg = ctypes.wintypes.MSG()
            while ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), self.root.winfo_id(), 0x0312, 0x0312, 1):
                if msg.wParam == 1:
                    self._toggle_pause()
                elif msg.wParam == 2:
                    self._manual()
                elif msg.wParam == 3:
                    self._stop()
        self.root.after(100, self._poll_hotkeys)

    def _poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "status" and self.floating:
                    self.floating.set_status(event[1])
                elif event[0] == "saved" and self.floating:
                    self.floating.count.set(f"{event[1]} 张")
                    manual = bool(event[3])
                    self.floating.set_status(f"{'手动补拍' if manual else '自动保存'}第 {event[1]} 张")
                    saved_path = Path(event[2])
                    self.floating.set_last(saved_summary(saved_path))
                    flash_region = self.region if self.capture_source.get() == "screen" else None
                    if self.flash_enabled.get():
                        CaptureFlash(self.root, flash_region,
                                     color="#2e90fa" if manual else "#20c878",
                                     alpha=max(0.08, min(0.6, self.flash_alpha.get() / 100.0)),
                                     duration_ms=int(self.flash_duration.get()))
                elif event[0] == "started":
                    self.last_session = event[1]
                    self._remember_recent_session(Path(event[1]))
                    if self.floating:
                        self.floating.set_status("监控中 · 等待翻页")
                elif event[0] == "error":
                    self.had_error = True
                    if self.floating:
                        self.floating.set_status("发生错误")
                    messagebox.showerror(APP_NAME, f"任务已停止：\n{event[1]}", parent=self.floating)
                elif event[0] == "recoverable_error":
                    if self.floating:
                        self.floating.set_status(str(event[1]).split("：", 1)[0])
                        self.floating.set_last(f"提示：{event[1]}")
                elif event[0] == "capture_warning":
                    if self.floating:
                        self.floating.set_status("窗口画面异常提示")
                        self.floating.set_last(f"提示：{event[1]}")
                elif event[0] == "stopped":
                    if event[1]:
                        self.last_session = event[1]
                    self._finish_task()
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _finish_task(self):
        self._unregister_hotkeys()
        if self.floating:
            self.floating.destroy()
            self.floating = None
        self.worker = None
        self.root.deiconify()
        self.root.lift()
        if self.last_session:
            self.open_button.configure(state="normal")
            self.gallery_button.configure(state="normal")
            if not self.had_error:
                GalleryWindow(self.root, self.last_session)

    def _quit(self):
        if self.worker:
            self.worker.stop()
            if self.worker.thread:
                self.worker.thread.join(timeout=2)
        self._unregister_hotkeys()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    enable_dpi_awareness()
    CourseCaptureApp().run()
