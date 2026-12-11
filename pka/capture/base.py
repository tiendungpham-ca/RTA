"""Kiểu dữ liệu chung cho mọi capture backend + quy ước KHÔNG GIAN TOẠ ĐỘ.

Bài học 2026-12-10 (bug thật, đo được trên GGPoker):
  wgc / printwindow trả ảnh ĐÃ LÀ ảnh cửa sổ (1061x768).
  dxgi trả ảnh CẢ MÀN HÌNH (1536x864).
  Nếu crop mọi backend theo rect màn hình thì wgc bị xén còn 277x627 -> mất 75% khung bàn.
  => Mỗi backend phải khai báo mình ở không gian toạ độ nào, tầng trên KHÔNG tự đoán.

  coord = "window"  -> ảnh = đúng cửa sổ, dùng nguyên, không crop
  coord = "screen"  -> ảnh = cả output/màn hình, crop theo rect cửa sổ
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

import numpy as np

Rect = Tuple[int, int, int, int]

COORD_WINDOW = "window"
COORD_SCREEN = "screen"


@dataclass
class Frame:
    """1 frame BGR (HxWx3) + thời điểm grab."""
    image: np.ndarray
    ts: float
    seq: int = 0

    @property
    def shape(self) -> Tuple[int, int]:
        return (self.image.shape[0], self.image.shape[1])


def crop_rect(img: np.ndarray, rect: Rect, origin: Tuple[int, int] = (0, 0)) -> np.ndarray:
    """Cắt vùng rect (toạ độ màn hình) ra khỏi frame lớn hơn (toạ độ output)."""
    ox, oy = origin
    l, t, r, b = rect
    h, w = img.shape[:2]
    x0 = max(0, min(w - 1, l - ox))
    y0 = max(0, min(h - 1, t - oy))
    x1 = max(x0 + 1, min(w, r - ox))
    y1 = max(y0 + 1, min(h, b - oy))
    if x1 - x0 < 8 or y1 - y0 < 8:
        return img
    return img[y0:y1, x0:x1]


def to_window_view(src, img: np.ndarray, rect: Rect) -> np.ndarray:
    """Chuẩn hoá frame về ĐÚNG vùng cửa sổ, theo coord của source. Không đoán."""
    if getattr(src, "coord", COORD_SCREEN) == COORD_WINDOW:
        return img
    return crop_rect(img, rect, origin=getattr(src, "origin", (0, 0)))


class FrameSource:
    """Interface tối thiểu. Mọi backend phải: start() / grab() / stop() / restart()."""

    name = "base"
    coord = COORD_SCREEN  # backend tự khai báo: "window" hoặc "screen"
    origin: Tuple[int, int] = (0, 0)

    def start(self) -> None:
        raise NotImplementedError

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        raise NotImplementedError

    def stop(self) -> None:
        pass

    def restart(self) -> None:
        """Teardown rồi init lại từ đầu (không phải retry mù)."""
        try:
            self.stop()
        except Exception:
            pass
        time.sleep(0.15)
        self.start()

    def to_window_view(self, img: np.ndarray, rect: Rect) -> np.ndarray:
        return to_window_view(self, img, rect)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False


class FallbackSource(FrameSource):
    """Chạy backend đầu khả dụng, chết hẳn thì nhảy sang backend kế.

    Dùng cho `live --backend auto`: WGC là backend chính (nhanh, không cần toạ độ),
    PrintWindow là lưới an toàn khi WGC session invalid vì app tạo lại HWND.
    """

    name = "auto"

    def __init__(self, factories: Sequence[Tuple[str, object]]):
        self.factories = list(factories)
        self._idx = 0
        self._src: Optional[FrameSource] = None
        self._fails = 0
        self.switches = 0
        self.last_switch = ""

    @property
    def coord(self) -> str:
        return self._src.coord if self._src is not None else COORD_WINDOW

    @property
    def origin(self) -> Tuple[int, int]:
        return getattr(self._src, "origin", (0, 0)) if self._src is not None else (0, 0)

    @property
    def dropped_frames(self) -> int:
        return getattr(self._src, "dropped_frames", 0) if self._src is not None else 0

    @property
    def active(self) -> str:
        if self._src is not None:
            return self._src.name
        return self.factories[self._idx][0] if self.factories else "none"

    def start(self) -> None:
        errors = []
        while self._idx < len(self.factories):
            label, factory = self.factories[self._idx]
            try:
                src = factory()
                src.start()
                self._src = src
                self._fails = 0
                return
            except Exception as e:  # noqa: BLE001
                errors.append(f"{label}: {e}")
                self._idx += 1
        raise RuntimeError("Không backend nào khởi động được -> " + " | ".join(errors))

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        if self._src is None:
            return None
        return self._src.grab(timeout=timeout)

    def stop(self) -> None:
        src, self._src = self._src, None
        if src is not None:
            try:
                src.stop()
            except Exception:
                pass

    def restart(self) -> None:
        self._fails += 1
        if self._fails >= 2 and len(self.factories) > 1:
            self._idx = (self._idx + 1) % len(self.factories)
            self.switches += 1
            self.last_switch = self.factories[self._idx][0]
            self._fails = 0
            try:
                self.stop()
            except Exception:
                pass
            time.sleep(0.3)
            try:
                self.start()
            except Exception:
                self._idx = 0
                raise
            return
        if self._src is not None:
            self._src.restart()

    def reset_to_primary(self) -> None:
        """Quay về backend ưu tiên đầu tiên (vd: wgc sau khi affinity mở lại)."""
        self.stop()
        self._idx = 0
        self._fails = 0
        self.start()
