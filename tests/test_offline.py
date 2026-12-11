"""Test offline (chạy được trên Linux/CI): chứng minh bug crop 2026-12-10 không tái phát.

Không cần Windows: giả lập 2 loại backend bằng frame tổng hợp rồi chạy đúng hàm
measure() mà probe dùng trên máy thật, sau đó đọc lại header BMP để kiểm kích thước.

    python tests/test_offline.py
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pka.capture import winapi                      # noqa: E402
from pka.capture.base import Frame, FrameSource      # noqa: E402
from pka.diag.probe import measure, view_sanity      # noqa: E402

RECT = (784, 141, 1845, 909)          # rect thật đo được trên bàn GGPoker
WIN = (1061, 768)                     # kích thước cửa sổ (DIP, lúc probe còn DPI-unaware)
MONITOR = (1536, 864)


def bmp_size(path: str):
    with open(path, "rb") as fh:
        head = fh.read(26)
    w, h = struct.unpack("<ii", head[18:26])
    return abs(w), abs(h)


class FakeWindowSource(FrameSource):
    """Như wgc/printwindow: ảnh đã là ảnh cửa sổ, KHÔNG cần crop."""
    name = "fakewin"
    coord = "window"

    def __init__(self):
        self.n = 0

    def start(self):
        self.n = 0

    def grab(self, timeout: float = 0.5):
        if self.n >= 3:
            return None
        self.n += 1
        img = np.zeros((WIN[1], WIN[0], 3), np.uint8)
        img[:, :WIN[0] // 2] = 40                            # nửa trái tối
        img[:120, :] = 200                                   # dải sáng trên (title/stack)
        if self.n >= 2:
            img[300:420, 200:420] = 255                      # "lá bài" xuất hiện -> changed
        return Frame(image=img, ts=0.0, seq=self.n)


class FakeScreenSource(FrameSource):
    """Như dxgi: ảnh cả màn hình, phải crop theo rect."""
    name = "fakescreen"
    coord = "screen"

    def __init__(self):
        self.n = 0

    def start(self):
        self.n = 0

    def grab(self, timeout: float = 0.5):
        if self.n >= 3:
            return None
        self.n += 1
        img = np.zeros((MONITOR[1], MONITOR[0], 3), np.uint8)
        l, t, r, b = RECT
        r, b = min(r, MONITOR[0]), min(b, MONITOR[1])
        img[t:b, l:r] = 90                                   # "bàn poker" trên nền đen
        if self.n >= 2:
            img[t + 200:t + 300, l + 100:l + 300] = 255      # thay đổi bên trong bàn
        return Frame(image=img, ts=0.0, seq=self.n)


def make_win() -> winapi.WindowInfo:
    return winapi.WindowInfo(
        hwnd=1, title="NLHP Green 01 - 100 / 200", cls="ApolloRuntimeContentWindow",
        pid=1, exe="GGnet.exe", rect=RECT,
        client=(RECT[0], RECT[1], RECT[2], RECT[3]),
        dpi=120, affinity=winapi.WDA_NONE, visible=True, minimized=False,
    )


def run() -> int:
    ok = True
    win = make_win()

    for cls, expect in ((FakeWindowSource, WIN),
                        (FakeScreenSource, (752, 723))):
        with tempfile.TemporaryDirectory() as tmp:
            src = cls()
            snap, err = measure(src, win, seconds=2.0, save_dir=tmp)
            first = os.path.join(tmp, f"{src.name}_00_view.bmp")
            if not os.path.exists(first):
                print(f"FAIL [{src.name}]: không lưu được frame đầu tiên"); ok = False
                continue
            got = bmp_size(first)
            if got != expect:
                print(f"FAIL [{src.name}]: view {got} != {expect}"); ok = False
            else:
                print(f"OK   [{src.name}] coord={src.coord}  view={got[0]}x{got[1]}  "
                      f"frames={snap['frames']} changed={snap['changed_frames']}  "
                      f"check={snap['view_check']}")
            if snap["frames"] != 3:
                print(f"FAIL [{src.name}]: frames={snap['frames']} (phải 3)"); ok = False
            if snap["changed_frames"] < 2:
                print(f"FAIL [{src.name}]: không phát hiện thay đổi"); ok = False
            if snap["view_check"] == "cropped":
                print(f"FAIL [{src.name}]: bị báo xén nhầm"); ok = False

    # bug cũ: ảnh cửa sổ 1061x768 bị crop theo rect màn hình -> 277x627
    if view_sanity("window", (277, 627), WIN)[0] != "cropped":
        print("FAIL: view_sanity không bắt được ảnh xén"); ok = False
    else:
        print("OK   [view_sanity] bắt đúng ca xén 277x627")

    print("OFFLINE TEST OK" if ok else "OFFLINE TEST FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
