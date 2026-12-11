"""Đo "frame có nội dung mới không" + "frame có phẳng không".

Rẻ: chỉ numpy, không cần cv2. Dùng để:
  - bỏ qua vision khi frame không đổi (tiết kiệm CPU)
  - phát hiện frame phẳng = app bị loại khỏi capture
"""

from __future__ import annotations

from typing import Optional

import numpy as np

SIG_W, SIG_H = 32, 18


def to_gray(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return img
    if img.shape[2] >= 3:
        return img[:, :, :3].astype(np.float32).mean(axis=2)
    return img[:, :, 0].astype(np.float32)


def fast_gray(img: np.ndarray) -> np.ndarray:
    """Chuyển xám nhanh 1 pass (subsample 2x2 với ảnh lớn, tránh cấp phát float32 3 kênh)."""
    h, w = img.shape[:2]
    if img.ndim == 2:
        sub = img[::2, ::2] if (h >= 240 and w >= 320) else img
        return np.asarray(sub, dtype=np.float32)
    if img.shape[2] >= 3:
        sub = img[::2, ::2, :3] if (h >= 240 and w >= 320) else img[:, :, :3]
        s = sub[:, :, 0].astype(np.uint16)
        s += sub[:, :, 1]
        s += sub[:, :, 2]
        return s.astype(np.float32) * np.float32(1.0 / 3.0)
    sub = img[::2, ::2, 0] if (h >= 240 and w >= 320) else img[:, :, 0]
    return np.asarray(sub, dtype=np.float32)


def mean_pool(gray: np.ndarray, out_w: int = SIG_W, out_h: int = SIG_H) -> Optional[np.ndarray]:
    h, w = gray.shape[:2]
    bh, bw = h // out_h, w // out_w
    if bh < 1 or bw < 1:
        return None
    crop = gray[: bh * out_h, : bw * out_w].astype(np.float32)
    return crop.reshape(out_h, bh, out_w, bw).mean(axis=(1, 3))


def signature(img: np.ndarray) -> Optional[np.ndarray]:
    """Vector 32x18 mức xám trung bình — đủ để bắt thay đổi, đủ rẻ để chạy mỗi frame."""
    pooled = mean_pool(fast_gray(img))
    return pooled.reshape(-1) if pooled is not None else None


def diff(prev: Optional[np.ndarray], cur: Optional[np.ndarray]) -> float:
    """Trung bình |delta| theo mức xám (0-255). > ~2 là coi như có thay đổi thật."""
    if prev is None or cur is None or prev.shape != cur.shape:
        return 255.0
    return float(np.abs(prev - cur).mean())


def is_flat_from_sig(sig_2d: Optional[np.ndarray], std_thresh: float = 2.0) -> bool:
    if sig_2d is None:
        return True
    if sig_2d.shape == (SIG_H, SIG_W):
        pooled = sig_2d.reshape(9, 2, 16, 2).mean(axis=(1, 3))
        return float(pooled.std()) < std_thresh
    return float(sig_2d.std()) < std_thresh


def is_flat(img: np.ndarray, std_thresh: float = 2.0) -> bool:
    """Frame phẳng: gần như 1 màu (đen/xám/trắng). Đây là dấu hiệu bị WDA exclude."""
    pooled = mean_pool(fast_gray(img), 16, 9)
    if pooled is None:
        return True
    return float(pooled.std()) < std_thresh


def classify_zone(nx: float, ny: float) -> str:
    """Phân loại sơ bộ vùng action theo toạ độ chuẩn hoá [0, 1] trên bàn poker."""
    if ny >= 0.72 and nx >= 0.50:
        return "hero_action"
    if ny >= 0.65:
        return "hero_cards"
    if 0.28 <= ny < 0.65 and 0.25 <= nx <= 0.75:
        return "board_pot"
    if ny < 0.28:
        return "top_seats"
    if nx < 0.25:
        return "left_seats"
    return "right_seats"


GRID_W, GRID_H = 16, 12


class GridDelta:
    """Bản đồ ô nào đổi — để Mốc 2 chỉ chạy vision trên vùng đổi, không chạy cả bàn.

    Vì sao cần: log live 516s chỉ có 239 lần đổi nội dung, nhưng nếu mỗi lần đổi mà
    chạy CNN/OCR toàn khung 1062x766 thì phí. Đa số thay đổi chỉ nằm ở 1-2 ô (lá bài
    của mình, board, pot). GridDelta trả bbox pixel để crop đúng chỗ đó.
    """

    def __init__(self, cell_thresh: float = 2.5, gw: int = GRID_W, gh: int = GRID_H):
        self.cell_thresh = cell_thresh
        self.gw, self.gh = gw, gh
        self._prev = None
        self.last_bboxes: list[tuple[int, int, int, int]] = []

    def reset(self) -> None:
        self._prev = None
        self.last_bboxes = []

    def _grid(self, img: np.ndarray, gray: Optional[np.ndarray] = None):
        g = fast_gray(img) if gray is None else gray
        return mean_pool(g, self.gw, self.gh)

    def _components(self, mask: np.ndarray, w: int, h: int) -> list[tuple[int, int, int, int]]:
        gh, gw = mask.shape
        cw, ch = w / gw, h / gh
        visited = np.zeros_like(mask, dtype=bool)
        boxes: list[tuple[int, int, int, int]] = []
        for sy in range(gh):
            for sx in range(gw):
                if not mask[sy, sx] or visited[sy, sx]:
                    continue
                stack = [(sy, sx)]
                visited[sy, sx] = True
                min_x = max_x = sx
                min_y = max_y = sy
                while stack:
                    cy, cx = stack.pop()
                    if cx < min_x:
                        min_x = cx
                    if cx > max_x:
                        max_x = cx
                    if cy < min_y:
                        min_y = cy
                    if cy > max_y:
                        max_y = cy
                    for dy in (-1, 0, 1):
                        for dx in (-1, 0, 1):
                            if dy == 0 and dx == 0:
                                continue
                            ny, nx = cy + dy, cx + dx
                            if 0 <= ny < gh and 0 <= nx < gw and mask[ny, nx] and not visited[ny, nx]:
                                visited[ny, nx] = True
                                stack.append((ny, nx))
                x0 = int(max(0, min_x * cw))
                y0 = int(max(0, min_y * ch))
                x1 = int(min(w, (max_x + 1) * cw))
                y1 = int(min(h, (max_y + 1) * ch))
                boxes.append((x0, y0, max(1, x1 - x0), max(1, y1 - y0)))
        boxes.sort(key=lambda b: b[2] * b[3], reverse=True)
        return boxes

    def update(self, img: np.ndarray, gray: Optional[np.ndarray] = None):
        """Trả (n_cells_changed, bbox_px | None). bbox = (x, y, w, h) trong ảnh gốc."""
        cur = self._grid(img, gray=gray)
        if cur is None:
            self.last_bboxes = []
            return 0, None
        if self._prev is None or self._prev.shape != cur.shape:
            self._prev = cur.copy()
            full = (0, 0, img.shape[1], img.shape[0])
            self.last_bboxes = [full]
            return self.gw * self.gh, full

        mask = np.abs(cur - self._prev) > self.cell_thresh
        n = int(mask.sum())
        if n == 0:
            self.last_bboxes = []
            return 0, None

        # Chỉ cập nhật những ô đã đổi để không bị trượt mốc khi animation đổi chậm nhiều frame
        self._prev[mask] = cur[mask]

        ys, xs = np.where(mask)
        h, w = img.shape[:2]
        cw, ch = w / self.gw, h / self.gh
        x0 = int(max(0, xs.min() * cw))
        y0 = int(max(0, ys.min() * ch))
        x1 = int(min(w, (xs.max() + 1) * cw))
        y1 = int(min(h, (ys.max() + 1) * ch))
        self.last_bboxes = self._components(mask, w, h)
        return n, (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


class ChangeTracker:
    """Giữ signature trước đó, trả về (changed, black)."""

    def __init__(self, change_thresh: float = 2.0, track_regions: bool = True):
        self.change_thresh = change_thresh
        self._prev: Optional[np.ndarray] = None
        self.grid = GridDelta() if track_regions else None
        self.last_bbox = None
        self.last_bboxes: list[tuple[int, int, int, int]] = []
        self.last_cells = 0

    def update(self, img: np.ndarray) -> tuple[bool, bool]:
        gray = fast_gray(img)
        sig_2d = mean_pool(gray, SIG_W, SIG_H)
        cur = sig_2d.reshape(-1) if sig_2d is not None else None
        black = is_flat_from_sig(sig_2d)
        whole_changed = diff(self._prev, cur) > self.change_thresh
        if self.grid is not None:
            self.last_cells, self.last_bbox = self.grid.update(img, gray=gray)
            self.last_bboxes = list(self.grid.last_bboxes)
        changed = whole_changed or (self.last_cells > 0)
        if changed or self._prev is None:
            self._prev = cur
        return changed, black
