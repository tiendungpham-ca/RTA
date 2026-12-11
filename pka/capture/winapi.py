"""Win32 helpers: liệt kê cửa sổ, lấy rect, DPI, và quan trọng nhất:
GetWindowDisplayAffinity — đây là thứ trả lời dứt điểm "app có chặn capture không".

WDA_NONE              = 0x00  -> capture được
WDA_MONITOR           = 0x01  -> chỉ monitor được, window capture trả đen
WDA_EXCLUDEFROMCAPTURE= 0x11  -> BỊ LOẠI HOÀN TOÀN khỏi mọi capture (Win10 2004+)
                                 DXGI dup / WGC / PrintWindow / BitBlt đều mù.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import ctypes.wintypes  # noqa: F401  (cần để ctypes.wintypes có sẵn)
import sys
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

IS_WINDOWS = sys.platform == "win32"

WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011

DWMWA_EXTENDED_FRAME_BOUNDS = 9
PW_RENDERFULLCONTENT = 0x00000002

WDA_TEXT = {
    WDA_NONE: "WDA_NONE (capture được)",
    WDA_MONITOR: "WDA_MONITOR (window capture sẽ đen, monitor capture được)",
    WDA_EXCLUDEFROMCAPTURE: "WDA_EXCLUDEFROMCAPTURE (BỊ LOẠI khỏi mọi capture)",
}

# tên exe của các client hay gặp, dùng để auto-detect khi không truyền --window
POKER_EXES = (
    "ggpoker", "ggnetwork", "ggnet", "wsop", "pokerstars", "pokerstarsbr",
    "888poker", "poker888", "partypoker", "winamax", "ipoker",
    "betonline", "acr", "americascardroom", "ignition", "bovada",
)

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
else:  # pragma: no cover - chỉ để import được trên Linux/CI
    _user32 = _dwmapi = _gdi32 = None


def dpi_awareness_actual() -> str:
    """Đọc context THẬT đang có hiệu lực — không tin giá trị hàm set trả về.

    Vì sao: probe_20261210_045235.json ghi dpi_awareness="system" nhưng monitor báo
    1920x1080 và rect cửa sổ 1062x766 khớp đúng pixel WGC trả về. Nếu THẬT là system-aware
    trên màn 125% thì monitor phải là 1536 và rect 849 — không phải. Tức là nhãn sai,
    còn context thật là per-monitor. Nhãn sai kiểu này làm mọi kết luận phía sau lệch.
    """
    if not IS_WINDOWS:
        return "n/a"
    try:
        _user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        _user32.GetThreadDpiAwarenessContext.argtypes = []
        _user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        _user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        ctx = _user32.GetThreadDpiAwarenessContext()
        aw = int(_user32.GetAwarenessFromDpiAwarenessContext(ctypes.c_void_p(ctx)))
        return {0: "unaware", 1: "system", 2: "per-monitor"}.get(aw, f"unknown({aw})")
    except Exception:
        return "unknown"


def set_dpi_awareness() -> str:
    """BẮT BUỘC gọi trước mọi API Win32.

    Nếu process là DPI-unaware, GetWindowRect/GetClientRect trả toạ độ ĐÃ ẢO HOÁ
    (125% -> chia 1.25), trong khi WGC/DXGI trả pixel THẬT. Kết quả: rect báo
    1061x768 trong khi DXGI trả 1920x1080 -> crop lệch, ảnh xén (bug 2026-12-10).

    Trả về "requested/actual": cái mình XIN và cái THẬT SỰ có hiệu lực. Không được
    tin cái thứ nhất — xem dpi_awareness_actual().
    """
    requested = "unknown"
    if not IS_WINDOWS:
        return "n/a"
    try:  # PER_MONITOR_AWARE_V2 = -4
        ctx = ctypes.c_void_p(0xFFFFFFFC)
        if _user32.SetProcessDpiAwarenessContext(ctx):
            requested = "per-monitor-v2"
    except Exception:
        pass
    if requested == "unknown":
        try:
            shcore = ctypes.WinDLL("shcore")
            if shcore.SetProcessDpiAwareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
                requested = "per-monitor"
        except Exception:
            pass
    if requested == "unknown":
        try:
            if _user32.SetProcessDPIAware():
                requested = "system"
        except Exception:
            pass
    actual = dpi_awareness_actual()
    return f"{requested}/{actual}"


DPI_MODE = set_dpi_awareness()


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    cls: str
    pid: int
    exe: str
    rect: Tuple[int, int, int, int]  # left, top, right, bottom
    client: Tuple[int, int, int, int]
    dpi: int
    affinity: int
    visible: bool
    minimized: bool
    extra: dict = field(default_factory=dict)

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    @property
    def affinity_text(self) -> str:
        return WDA_TEXT.get(self.affinity, f"0x{self.affinity:02X} (không rõ)")

    def as_dict(self) -> dict:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "class": self.cls,
            "pid": self.pid,
            "exe": self.exe,
            "rect": list(self.rect),
            "size": [self.width, self.height],
            "dpi": self.dpi,
            "affinity": self.affinity,
            "affinity_text": self.affinity_text,
            "visible": self.visible,
            "minimized": self.minimized,
            "extra": self.extra,
        }


def _require_windows() -> None:
    if not IS_WINDOWS:
        raise RuntimeError("Win32 API chỉ có trên Windows. Chạy lệnh này trên máy Windows của bạn.")


def process_name(pid: int) -> str:
    try:
        import psutil
        return psutil.Process(pid).name()
    except Exception:
        return ""


def display_affinity(hwnd: int) -> int:
    _require_windows()
    val = ctypes.c_ulong(0)
    if _user32.GetWindowDisplayAffinity(ctypes.c_void_p(hwnd), ctypes.byref(val)) == 0:
        return -1  # API fail (có thể window đã đóng)
    return int(val.value)


def set_display_affinity(hwnd: int, flag: int) -> bool:
    """Dùng cho OVERLAY của mình (để nó không tự bắt chính nó). Không dùng lên app khác."""
    _require_windows()
    return bool(_user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), ctypes.c_ulong(flag)))


def window_rect(hwnd: int) -> Tuple[int, int, int, int]:
    _require_windows()
    rect = ctypes.wintypes.RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS: loại bỏ phần shadow của DWM, khớp pixel thật
    try:
        hr = _dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), ctypes.c_uint(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect), ctypes.sizeof(rect),
        )
        if hr == 0:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    if _user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
        return (rect.left, rect.top, rect.right, rect.bottom)
    return (0, 0, 0, 0)


def client_rect(hwnd: int) -> Tuple[int, int, int, int]:
    _require_windows()
    r = ctypes.wintypes.RECT()
    _user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(r))
    pt = ctypes.wintypes.POINT(0, 0)
    _user32.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(pt))
    return (pt.x, pt.y, pt.x + r.right, pt.y + r.bottom)


MONITOR_DEFAULTTONEAREST = 2


def monitor_bounds(hwnd: int) -> Tuple[int, int, int, int]:
    """Vùng màn hình chứa cửa sổ. Dùng để sanity-check: cửa sổ có nằm ngoài màn hình không,
    và frame DXGI trả về có đúng kích thước output không."""
    if not IS_WINDOWS:
        raise RuntimeError("monitor_bounds chỉ có trên Windows")
    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint32),
            ("rcMonitor", ctypes.wintypes.RECT),
            ("rcWork", ctypes.wintypes.RECT),
            ("dwFlags", ctypes.c_uint32),
        ]
    hmon = _user32.MonitorFromWindow(ctypes.c_void_p(hwnd), MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not _user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
        return (0, 0, 0, 0)
    r = mi.rcMonitor
    return (r.left, r.top, r.right, r.bottom)


def monitor_origin_and_index(hwnd: int) -> Tuple[Tuple[int, int], int]:
    """Trả về ((left, top), output_idx) của màn hình chứa hwnd."""
    if not IS_WINDOWS:
        return (0, 0), 0
    try:
        target = _user32.MonitorFromWindow(ctypes.c_void_p(hwnd), MONITOR_DEFAULTTONEAREST)
        if not target:
            return (0, 0), 0
        monitors: List[Tuple[int, Tuple[int, int]]] = []
        EnumMonProc = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.wintypes.RECT), ctypes.c_void_p,
        )

        def _cb(hmon, _hdc, lprect, _lparam):
            r = lprect.contents
            monitors.append((int(hmon), (int(r.left), int(r.top))))
            return True

        _user32.EnumDisplayMonitors(None, None, EnumMonProc(_cb), None)
        target_int = int(target)
        for idx, (hmon, origin) in enumerate(monitors):
            if hmon == target_int:
                return origin, idx
    except Exception:
        pass
    return (0, 0), 0


def window_dpi(hwnd: int) -> int:
    if not IS_WINDOWS:
        return 96
    try:
        return int(_user32.GetDpiForWindow(ctypes.c_void_p(hwnd)))
    except Exception:
        try:
            hdc = _user32.GetDC(ctypes.c_void_p(hwnd))
            dpi = int(_gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
            _user32.ReleaseDC(ctypes.c_void_p(hwnd), hdc)
            return dpi
        except Exception:
            return 96


def list_windows(min_size: int = 200) -> List[WindowInfo]:
    _require_windows()
    out: List[WindowInfo] = []

    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                return True
            length = _user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd))
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                _user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, length + 1)
                title = buf.value
            cls_buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(ctypes.c_void_p(hwnd), cls_buf, 256)
            pid = ctypes.c_ulong(0)
            _user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
            rect = window_rect(int(hwnd))
            w, h = rect[2] - rect[0], rect[3] - rect[1]
            if w < min_size or h < min_size:
                return True
            out.append(WindowInfo(
                hwnd=int(hwnd),
                title=title,
                cls=cls_buf.value,
                pid=int(pid.value),
                exe=process_name(int(pid.value)),
                rect=rect,
                client=client_rect(int(hwnd)),
                dpi=window_dpi(int(hwnd)),
                affinity=display_affinity(int(hwnd)),
                visible=True,
                minimized=bool(_user32.IsIconic(ctypes.c_void_p(hwnd))),
            ))
        except Exception:
            pass
        return True

    _user32.EnumWindows(EnumProc(_cb), None)
    out.sort(key=lambda w: (w.width * w.height), reverse=True)
    return out


def find_windows(keyword: str = "", min_size: int = 200) -> List[WindowInfo]:
    """Tìm theo title HOẶC tên exe (không phân biệt hoa thường)."""
    kw = (keyword or "").strip().lower()
    wins = list_windows(min_size=min_size)
    if not kw:
        return [w for w in wins if any(p in w.exe.lower() for p in POKER_EXES)]
    return [w for w in wins if kw in w.title.lower() or kw in w.exe.lower()]


def window_status(hwnd: int) -> dict:
    """Kiểm tra nhanh trạng thái sống, minimize, affinity và rect của HWND."""
    if not IS_WINDOWS:
        return {"exists": True, "minimized": False, "affinity": WDA_NONE, "rect": (0, 0, 0, 0)}
    try:
        if not _user32.IsWindow(ctypes.c_void_p(hwnd)):
            return {"exists": False, "minimized": False, "affinity": -1, "rect": (0, 0, 0, 0)}
        return {
            "exists": True,
            "minimized": bool(_user32.IsIconic(ctypes.c_void_p(hwnd))),
            "affinity": display_affinity(hwnd),
            "rect": window_rect(hwnd),
        }
    except Exception:
        return {"exists": False, "minimized": False, "affinity": -1, "rect": (0, 0, 0, 0)}
