"""Kiểu dữ liệu và interface chung cho capture backend (WebShare)."""

from __future__ import annotations

import os
import struct
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

COORD_WINDOW = "window"


@dataclass
class Frame:
    """1 frame BGR (HxWx3) + thời điểm nhận."""

    image: np.ndarray
    ts: float
    seq: int = 0

    @property
    def shape(self) -> Tuple[int, int]:
        return (self.image.shape[0], self.image.shape[1])


def save_bmp(path: str, bgr: np.ndarray) -> None:
    """Ghi ảnh BGR ra file BMP 24-bit không cần thư viện ngoài."""
    h, w = bgr.shape[:2]
    rows = bgr[:, :, :3].astype(np.uint8)[::-1]
    row_size = (w * 3 + 3) & ~3
    pad = b"\x00" * (row_size - w * 3)
    data = b"".join(rows[y].tobytes() + pad for y in range(h))
    file_size = 54 + len(data)
    header = b"BM" + struct.pack("<IHHI", file_size, 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(data), 2835, 2835, 0, 0)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(header + info + data)


class FrameSource:
    """Interface tối thiểu cho nguồn frame: start() / grab() / stop() / restart()."""

    name = "base"
    coord = COORD_WINDOW

    def start(self) -> None:
        raise NotImplementedError

    def grab(self, timeout: float = 0.5) -> Optional[Frame]:
        raise NotImplementedError

    def stop(self) -> None:
        pass

    def restart(self) -> None:
        try:
            self.stop()
        except Exception:
            pass
        time.sleep(0.15)
        self.start()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False
