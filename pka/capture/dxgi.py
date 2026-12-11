"""Backend DXGI Desktop Duplication (bettercam, fallback dxcam).

Đặc tính: nhanh nhất (~150-300 fps), bắt theo OUTPUT/màn hình, không theo HWND
-> cửa sổ tạo lại HWND không làm chết session. Nhưng:
  - DXGI_ERROR_ACCESS_LOST khi đổi resolution / fullscreen / DPI / driver reset
  - app bật WDA_EXCLUDEFROMCAPTURE -> vùng đó trả pixel của nền (không phải freeze)
Watchdog ở tầng trên chịu trách nhiệm phát hiện và rebuild.
"""

from __future__ import annotations

import time
from typing import Optional, Tuple

import numpy as np

from .base import Frame, FrameSource


class DxgiSource(FrameSource):
    name = "dxgi"
    coord = "screen"   # bettercam/dxcam trả cả output -> bắt buộc crop theo rect

    def __init__(self, output_idx: int = 0, region: Optional[Tuple[int, int, int, int]] = None,
                 target_fps: int = 0, origin: Tuple[int, int] = (0, 0)):
        self.output_idx = output_idx
        self.region = region
        self.target_fps = target_fps
        self.origin = origin
        self._cam = None
        self._impl = ""
        self._seq = 0

    def _create_for_idx(self, idx: int):
        err_bettercam = err_dxcam = None
        try:
            import bettercam
            cam = bettercam.create(output_idx=idx, output_color="BGR")
            if cam is not None:
                self._impl = f"bettercam {getattr(bettercam, '__version__', '?')}"
                return cam
        except Exception as e:  # noqa: BLE001
            err_bettercam = e
        try:
            import dxcam
            cam = dxcam.create(output_idx=idx, output_color="BGR")
            if cam is not None:
                self._impl = f"dxcam {getattr(dxcam, '__version__', '?')}"
                return cam
        except Exception as e:  # noqa: BLE001
            err_dxcam = e
        raise RuntimeError(
            "Không tạo được DXGI duplication. bettercam: %r | dxcam: %r" % (err_bettercam, err_dxcam)
        )

    def _create(self):
        try:
            return self._create_for_idx(self.output_idx)
        except Exception:
            if self.output_idx != 0:
                self.output_idx = 0
                self.origin = (0, 0)
                return self._create_for_idx(0)
            raise

    def start(self) -> None:
        self._cam = self._create()
        if self.target_fps > 0 and hasattr(self._cam, "start"):
            try:
                self._cam.start(target_fps=self.target_fps, video_mode=False)
            except TypeError:
                self._cam.start(target_fps=self.target_fps)

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        if self._cam is None:
            return None
        frame = None
        try:
            if self.target_fps > 0 and hasattr(self._cam, "get_latest_frame"):
                frame = self._cam.get_latest_frame()
            else:
                frame = self._cam.grab(region=self.region)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"dxgi grab failed: {e}") from e
        if frame is None:
            return None
        self._seq += 1
        return Frame(image=frame, ts=time.monotonic(), seq=self._seq)

    def stop(self) -> None:
        cam, self._cam = self._cam, None
        if cam is None:
            return
        for name in ("stop", "release"):
            fn = getattr(cam, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    @property
    def impl(self) -> str:
        return self._impl
