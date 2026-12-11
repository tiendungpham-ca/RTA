"""Backend Windows.Graphics.Capture (WGC) - bắt theo CỬA SỔ.

Ưu: cửa sổ bị che một phần vẫn bắt đủ, không cần biết toạ độ màn hình.
Nhược: session gắn với HWND -> app tạo lại HWND / chuyển exclusive fullscreen
       là session invalid (triệu chứng: frame cuối đứng hình).
Cài: pip install windows-capture
"""

from __future__ import annotations

import inspect
import queue
import time
from typing import Optional, Tuple

import numpy as np

from .base import Frame, FrameSource


class WgcSource(FrameSource):
    name = "wgc"
    coord = "window"   # windows-capture trả đúng ảnh cửa sổ -> KHÔNG crop

    def __init__(self, window_name: Optional[str] = None, monitor_index: Optional[int] = None,
                 max_queue: int = 2, hwnd: Optional[int] = None):
        if not window_name and monitor_index is None and hwnd is None:
            raise ValueError("WgcSource cần window_name, monitor_index hoặc hwnd")
        self.window_name = window_name
        self.monitor_index = monitor_index
        self.max_queue = max_queue
        self.hwnd = hwnd
        self._q: "queue.Queue[Tuple[float, np.ndarray]]" = queue.Queue(maxsize=max_queue)
        self._cap = None
        self._ctrl = None
        self._closed = False
        self._seq = 0
        self.dropped_frames = 0

    def start(self) -> None:
        from windows_capture import WindowsCapture  # pip install windows-capture

        self._q = queue.Queue(maxsize=self.max_queue)
        self._closed = False
        kwargs = dict(cursor_capture=False, draw_border=False)
        if self.monitor_index is not None:
            kwargs["monitor_index"] = self.monitor_index
        elif self.hwnd is not None and "window_hwnd" in inspect.signature(WindowsCapture).parameters:
            kwargs["window_hwnd"] = int(self.hwnd)
        else:
            kwargs["window_name"] = self.window_name

        cap = WindowsCapture(**kwargs)

        @cap.event
        def on_frame_arrived(frame, capture_control):  # noqa: ANN001
            buf = np.asarray(frame.frame_buffer)
            item = (time.monotonic(), buf)
            try:
                self._q.put_nowait(item)
            except queue.Full:
                try:
                    self._q.get_nowait()
                    self.dropped_frames += 1
                except queue.Empty:
                    pass
                try:
                    self._q.put_nowait(item)
                except queue.Full:
                    self.dropped_frames += 1

        @cap.event
        def on_closed():  # noqa: ANN001
            self._closed = True

        self._cap = cap
        starter = getattr(cap, "start_free_threaded", None)
        self._ctrl = starter() if callable(starter) else None
        if self._ctrl is None:
            cap.start()  # blocking; chỉ dùng khi không có bản free-threaded

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        if self._closed:
            raise RuntimeError("WGC session closed by CapturedWindow")
        try:
            ts, buf = self._q.get(timeout=timeout)
        except queue.Empty:
            return None
        if buf.ndim == 3 and buf.shape[2] == 4:
            img = np.ascontiguousarray(buf[:, :, :3])
        else:
            img = buf
        self._seq += 1
        return Frame(image=img, ts=ts, seq=self._seq)

    def stop(self) -> None:
        ctrl, self._ctrl = self._ctrl, None
        if ctrl is not None:
            for fn_name in ("stop", "release"):
                fn = getattr(ctrl, fn_name, None)
                if callable(fn):
                    try:
                        fn()
                        break
                    except Exception:
                        pass
        self._cap = None
