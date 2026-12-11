"""Backend PrintWindow (GDI) - chậm nhất nhưng đôi khi là đường duy nhất.

Cảnh báo thực tế: PrintWindow trả về True KHÔNG có nghĩa là có nội dung.
Với app render bằng D3D/DirectComposition, PrintWindow rất hay trả ảnh đen
hoặc ảnh trắng dù hàm "thành công". Vì vậy tầng trên bắt buộc phải đo
content-change (hashcheck) chứ không chỉ đếm frame.

Cũng đừng dùng backend này để lấy 60fps: 5-20 fps là bình thường.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes  # noqa: F401
import sys
import time
from typing import Optional

import numpy as np

from .base import Frame, FrameSource
from . import winapi

IS_WINDOWS = sys.platform == "win32"

PW_RENDERFULLCONTENT = 0x00000002
DIB_RGB_COLORS = 0
BI_RGB = 0

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
else:  # pragma: no cover
    _user32 = _gdi32 = None


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


def grab_hwnd(hwnd: int) -> Optional[np.ndarray]:
    if not IS_WINDOWS:
        raise RuntimeError("PrintWindow chỉ có trên Windows")
    left, top, right, bottom = winapi.window_rect(hwnd)
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        return None

    hdc = _user32.GetWindowDC(ctypes.c_void_p(hwnd))
    if not hdc:
        return None
    mfc = _gdi32.CreateCompatibleDC(hdc)
    bmp = _gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = _gdi32.SelectObject(mfc, bmp)
    try:
        _user32.PrintWindow(ctypes.c_void_p(hwnd), mfc, PW_RENDERFULLCONTENT)

        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = w
        bi.biHeight = -h  # top-down
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        n = _gdi32.GetDIBits(mfc, bmp, 0, h, buf, ctypes.byref(bi), DIB_RGB_COLORS)
        if not n:
            return None
        arr = np.frombuffer(buf.raw, dtype=np.uint8).reshape(h, w, 4)
        return arr[:, :, :3].copy()  # BGRA -> BGR
    finally:
        try:
            _gdi32.SelectObject(mfc, old)
            _gdi32.DeleteObject(bmp)
            _gdi32.DeleteDC(mfc)
        finally:
            _user32.ReleaseDC(ctypes.c_void_p(hwnd), hdc)


class PrintWindowSource(FrameSource):
    name = "printwindow"
    coord = "window"   # GDI trả đúng ảnh cửa sổ -> KHÔNG crop

    def __init__(self, hwnd: int, min_interval: float = 1.0 / 15.0):
        self.hwnd = hwnd
        self.min_interval = min_interval
        self._last = 0.0
        self._seq = 0

    def start(self) -> None:
        if not IS_WINDOWS:
            raise RuntimeError("PrintWindow chỉ có trên Windows")

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        img = grab_hwnd(self.hwnd)
        self._last = time.monotonic()
        if img is None:
            return None
        self._seq += 1
        return Frame(image=img, ts=self._last, seq=self._seq)
