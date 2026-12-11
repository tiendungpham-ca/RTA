"""Heartbeat: phán quyết độc lập khi backend im lặng.

Vì sao cần: log thật 2026-12-10 cho thấy WGC ngừng đẩy frame >1.5s trong khi bàn chỉ
đang tĩnh, và watchdog cũ teardown session tốt. Không có frame KHÔNG chứng minh được
session chết. Cần một nguồn thứ hai, rẻ, trả lời 2 câu:

  1. Cửa sổ còn sống không?          -> PrintWindow trả ảnh được hay không
  2. Nội dung có đang đổi không?     -> so ảnh PrintWindow với chính nó trước đó

Quan trọng: heartbeat so PrintWindow VỚI CHÍNH NÓ (theo thời gian), không so với frame
của backend kia. Hai backend có thể lệch khung (title bar / client area), so chéo sẽ ra
"khác nhau" giả. So theo thời gian thì luôn đúng.

Chi phí: chỉ chạy khi backend im lặng, tối đa 1 lần / interval (mặc định 200ms),
PrintWindow ~10fps nên không ảnh hưởng fps chính.
"""

from __future__ import annotations

import time
from typing import Callable, Optional, Tuple

import numpy as np

from ..vision.hashcheck import GRID_H, GRID_W, SIG_H, SIG_W, diff, fast_gray, is_flat_from_sig, mean_pool


class Heartbeat:
    def __init__(self, hwnd: int, interval: float = 0.20,
                 grabber: Optional[Callable[[int], Optional[np.ndarray]]] = None,
                 resync_after: float = 1.0, slow_after: int = 8, max_interval: float = 1.0,
                 cell_thresh: float = 3.0):
        self.hwnd = hwnd
        self.interval = interval
        self.max_interval = max_interval
        self._grabber = grabber
        self.resync_after = resync_after
        self.slow_after = slow_after
        self.cell_thresh = cell_thresh
        self._prev = None
        self._prev_grid = None
        self._last_poll = 0.0
        self.polls = 0
        self.primed = 0
        self.last_status = "unknown"
        self.last_diff = 0.0
        self.last_ms = 0.0

    def _grab(self) -> Optional[np.ndarray]:
        if self._grabber is not None:
            return self._grabber(self.hwnd)
        from .printwin import grab_hwnd  # import muộn: module này chỉ có trên Windows
        return grab_hwnd(self.hwnd)

    def due(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        return (now - self._last_poll) >= self._current_interval()

    def _current_interval(self) -> float:
        """Poll nhanh lúc đầu (bắt tắc trong ~400ms), giãn ra khi bàn tĩnh lâu.

        Vì PrintWindow ~10fps: poll 200ms suốt 10 phút là phí CPU vô ích.
        """
        return min(self.max_interval, self.interval * (2 ** max(0, (self.polls - self.slow_after) // 4)))

    def poll(self, now: Optional[float] = None, force: bool = False) -> Tuple[bool, bool]:
        """Trả (alive, content_changed). Chưa tới interval thì trả trạng thái lần trước."""
        now = time.monotonic() if now is None else now
        if not force and (now - self._last_poll) < self._current_interval():
            return (self.last_status != "dead", self.last_status == "changed")

        # Lần poll đầu sau một quãng dài không poll: ảnh trước đã cũ, so vào sẽ báo
        # "đổi" giả -> rebuild sai (đúng loại false positive đang muốn diệt).
        # => chỉ lấy mốc, KHÔNG kết luận.
        resync = (now - self._last_poll) > self.resync_after
        self._last_poll = now
        t0 = time.monotonic()
        try:
            img = self._grab()
        except Exception:  # noqa: BLE001
            img = None
        self.last_ms = (time.monotonic() - t0) * 1000.0

        if img is None or getattr(img, "size", 0) == 0:
            self.last_status = "dead"
            return False, False

        gray = fast_gray(img)
        sig_2d = mean_pool(gray, SIG_W, SIG_H)
        sig = sig_2d.reshape(-1) if sig_2d is not None else None
        if sig is None:
            self.last_status = "dead"
            return False, False

        flat = is_flat_from_sig(sig_2d)
        if flat:
            # PrintWindow "thành công" nhưng ảnh rỗng -> không được tin
            self._prev = sig
            self.last_status = "dead"
            return False, False

        cur_grid = mean_pool(gray, GRID_W, GRID_H)

        if self._prev is None or resync or self._prev.shape != sig.shape:
            self._prev = sig
            self._prev_grid = cur_grid
            self.last_status = "same"
            self.primed += 1
            self.polls += 1
            return True, False

        d = diff(self._prev, sig)
        max_cell = 0.0
        if (cur_grid is not None and self._prev_grid is not None
                and cur_grid.shape == self._prev_grid.shape):
            max_cell = float(np.abs(cur_grid - self._prev_grid).max())
        self.last_diff = max(d, max_cell)
        changed = (d > 2.0) or (max_cell > self.cell_thresh)
        if changed:
            self._prev = sig
            self._prev_grid = cur_grid
            self.last_status = "changed"
        else:
            self.last_status = "same"
        self.polls += 1
        return True, changed

    def reset(self) -> None:
        self._prev = None
        self._prev_grid = None
        self.last_status = "unknown"
        self.polls = 0
        self._last_poll = 0.0
