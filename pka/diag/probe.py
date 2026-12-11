"""Chẩn đoán capture: đo thật, không đoán.

Trả lời 5 câu hỏi dứt điểm:
  1. Cửa sổ bàn chơi có bật WDA_EXCLUDEFROMCAPTURE không?  -> GetWindowDisplayAffinity
  2. Backend nào còn đọc được?                              -> test từng backend N giây
  3. Frame có NỘI DUNG không, hay chỉ là frame đen?         -> black% + changed/s
  4. Ảnh trả về có ĐÚNG khung bàn không, hay bị xén?        -> view_shape vs window size
  5. Nếu chết thì chết kiểu gì?                             -> NO_FRAMES / BLACK / FROZEN

v1.1 (2026-12-10) — sửa 2 lỗi đo được trên máy user:
  * crop theo rect màn hình áp cho cả wgc/printwindow (2 backend vốn đã trả ảnh cửa sổ)
    -> ảnh bị xén còn 277x627. Giờ mỗi backend tự khai báo coord, tầng trên không đoán.
  * process DPI-unaware -> rect bị ảo hoá 125%, lệch với pixel thật của DXGI/WGC.
    Giờ bật per-monitor-v2 trước mọi API Win32.
  * luôn lưu frame ĐẦU TIÊN (trước đây chỉ lưu khi changed -> bàn tĩnh chỉ ra 1 ảnh).
"""

from __future__ import annotations

import json
import os
import struct
import time
from typing import List, Optional, Sequence, Tuple

import numpy as np

from ..capture import winapi
from ..capture.base import FrameSource, crop_rect, to_window_view
from ..capture.watchdog import Watchdog, WatchdogConfig
from ..vision.hashcheck import ChangeTracker

Rect = Tuple[int, int, int, int]
MAX_SAVED = 5


# ---------------------------------------------------------------- helpers
def crop(img: np.ndarray, rect: Rect, origin: Tuple[int, int] = (0, 0)) -> np.ndarray:
    """Giữ tên cũ cho tương thích; logic nằm ở base.crop_rect."""
    return crop_rect(img, rect, origin)


def save_bmp(path: str, bgr: np.ndarray) -> None:
    """Ghi BMP 24-bit không cần thư viện ngoài (mở được bằng Paint/Photoshop)."""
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


def build_source(backend: str, win: winapi.WindowInfo) -> FrameSource:
    if backend == "dxgi":
        from ..capture.dxgi import DxgiSource
        origin, out_idx = winapi.monitor_origin_and_index(win.hwnd)
        return DxgiSource(output_idx=out_idx, origin=origin)
    if backend == "wgc":
        from ..capture.wgc import WgcSource
        return WgcSource(window_name=win.title, hwnd=win.hwnd)
    if backend == "printwindow":
        from ..capture.printwin import PrintWindowSource
        return PrintWindowSource(win.hwnd)
    raise ValueError(f"backend lạ: {backend}")


def view_sanity(coord: str, view_shape: Tuple[int, int], win_size: Tuple[int, int],
                frame_shape: Optional[Tuple[int, int]] = None,
                rect: Optional[Rect] = None) -> Tuple[str, str]:
    """So ảnh trả về với kích thước MONG ĐỢI. Bắt được xén, lệch DPI, và ca bàn tràn màn hình.

    - coord="window": mong đợi = kích thước cửa sổ
    - coord="screen": mong đợi = phần giao giữa rect cửa sổ và frame màn hình
    """
    vw, vh = int(view_shape[0]), int(view_shape[1])
    ww, wh = int(win_size[0]), int(win_size[1])
    if ww <= 0 or wh <= 0:
        return "unknown", "không rõ kích thước cửa sổ"

    exp_w, exp_h = ww, wh
    off_screen = ""
    if coord == "screen" and frame_shape and rect:
        fw, fh = int(frame_shape[0]), int(frame_shape[1])
        l, t, r, b = rect
        exp_w = max(1, min(r, fw) - max(0, l))
        exp_h = max(1, min(b, fh) - max(0, t))
        if exp_w < ww - 4 or exp_h < wh - 4:
            off_screen = f" (cửa sổ tràn ra ngoài màn hình: chỉ bắt được {exp_w}x{exp_h}/{ww}x{wh})"

    if vw < exp_w * 0.75 or vh < exp_h * 0.75:
        return "cropped", (f"XÉN: ảnh {vw}x{vh} < mong đợi {exp_w}x{exp_h} "
                           f"(mất {100 - int(100 * vw * vh / (exp_w * exp_h))}% diện tích)")
    if coord == "window" and abs(vw - exp_w) > 4:
        return "dpi", f"LỆCH DPI: ảnh {vw}x{vh} vs cửa sổ {exp_w}x{exp_h}{off_screen}"
    return "ok", f"khớp {vw}x{vh}{off_screen}"


def measure(src: FrameSource, win: winapi.WindowInfo, seconds: float,
            save_dir: Optional[str] = None) -> Tuple[dict, Optional[str]]:
    """Chạy 1 backend N giây, trả về (snapshot watchdog, lỗi đầu tiên)."""
    wd = Watchdog(WatchdogConfig(stale_ms=1500, frozen_ms=max(2500, seconds * 800)))
    tracker = ChangeTracker()
    first_error: Optional[str] = None
    saved_changed = 0
    saved_first = False
    frame_shape: Optional[Tuple[int, int]] = None
    view_shape: Optional[Tuple[int, int]] = None

    t_end = time.monotonic() + seconds
    started = False
    try:
        src.start()
        started = True
    except Exception as e:  # noqa: BLE001
        wd.on_error(e)
        snap = wd.snapshot()
        snap["coord"] = getattr(src, "coord", "?")
        snap["window_size"] = [win.width, win.height]
        return snap, str(e)

    try:
        while time.monotonic() < t_end:
            try:
                frame = src.grab(timeout=0.3)
            except Exception as e:  # noqa: BLE001
                wd.on_error(e)
                if first_error is None:
                    first_error = str(e)
                time.sleep(0.2)
                continue
            if frame is None:
                time.sleep(0.005)
                continue

            if frame_shape is None:
                frame_shape = (int(frame.image.shape[1]), int(frame.image.shape[0]))

            # >>> điểm sửa chính: KHÔNG crop mù. Backend tự khai báo coord. <<<
            view = to_window_view(src, frame.image, win.rect)
            if view_shape is None:
                view_shape = (int(view.shape[1]), int(view.shape[0]))

            changed, black = tracker.update(view)
            wd.on_frame(changed, black)

            if save_dir and not saved_first:
                saved_first = True
                if getattr(src, "coord", "") == "screen":
                    save_bmp(os.path.join(save_dir, f"{src.name}_00_raw.bmp"), frame.image)
                save_bmp(os.path.join(save_dir, f"{src.name}_00_view.bmp"), view)
            if save_dir and changed and saved_changed < MAX_SAVED:
                saved_changed += 1
                save_bmp(os.path.join(save_dir, f"{src.name}_{saved_changed:02d}.bmp"), view)

        snap = wd.snapshot()
    finally:
        if started:
            try:
                src.stop()
            except Exception:
                pass

    snap["error_first"] = first_error or ""
    snap["coord"] = getattr(src, "coord", "?")
    snap["window_size"] = [win.width, win.height]
    snap["frame_shape"] = list(frame_shape) if frame_shape else None
    snap["view_shape"] = list(view_shape) if view_shape else None
    if view_shape:
        tag, note = view_sanity(snap["coord"], view_shape, (win.width, win.height),
                                frame_shape=frame_shape, rect=win.rect)
        snap["view_check"] = tag
        snap["view_note"] = note
    else:
        snap["view_check"] = "no_frame"
        snap["view_note"] = "không có frame để kiểm"
    return snap, first_error


def verdict(snap: dict, backend: str, affinity: int) -> str:
    frames = snap.get("frames", 0)
    black_pct = snap.get("black_pct", 0.0)
    changed = snap.get("changed_frames", 0)
    fps = snap.get("fps", 0.0)
    err = snap.get("error_first") or snap.get("last_error") or ""
    check = snap.get("view_check")
    note = snap.get("view_note", "")

    if frames == 0:
        if err:
            return f"FAIL — không nhận được frame nào ({err[:120]})"
        return "FAIL — không nhận được frame nào"
    if check == "cropped":
        return f"FAIL — {note}"
    if black_pct > 80:
        if affinity == winapi.WDA_EXCLUDEFROMCAPTURE:
            return "FAIL — frame phẳng + WDA 0x11: bị loại khỏi capture"
        if backend == "dxgi":
            return (f"FAIL — {black_pct:.0f}% frame phẳng: cửa sổ render bằng overlay/"
                    "hardware plane, Desktop Duplication không thấy (dùng wgc)")
        return f"FAIL — {black_pct:.0f}% frame phẳng (surface D3D không đọc được / app bị loại)"
    tail = ""
    if check == "dpi":
        tail = f" | {note}"
    elif check == "ok" and note:
        tail = f" | {note}"
    if changed == 0:
        return f"WARN — có frame nhưng nội dung KHÔNG đổi (bàn tĩnh / frame cũ){tail}"
    if fps < 2:
        return f"WARN — chỉ {fps:.1f} fps (quá chậm cho realtime){tail}"
    gap = snap.get("max_gap_ms", 0) or 0
    if gap >= 800:
        tail += f" | ! khe hụt frame max {gap:.0f}ms (xem watchdog: heartbeat sẽ xử lý)"
    return f"OK — {fps:.1f} fps, {changed} frame có thay đổi{tail}"


def candidate_windows(keyword: str) -> List[winapi.WindowInfo]:
    wins = winapi.find_windows(keyword)
    if not wins and keyword:
        wins = winapi.find_windows("")
    return wins


def run_probe(keyword: str, seconds: float = 8.0, backend_list: Sequence[str] = ("wgc", "dxgi", "printwindow"),
              out_dir: str = "logs", hwnd: Optional[int] = None) -> dict:
    if not winapi.IS_WINDOWS:
        raise RuntimeError("Probe cần chạy trên Windows (DXGI/WGC/PrintWindow là API của Windows).")

    wins = candidate_windows(keyword)
    if hwnd:
        wins = [w for w in wins if w.hwnd == hwnd] or wins
    if not wins:
        return {"error": "Không tìm thấy cửa sổ nào khớp. Mở bàn poker rồi chạy lại, hoặc --window <một phần tiêu đề>."}

    win = wins[0]
    try:
        mon = winapi.monitor_bounds(win.hwnd)
    except Exception:  # noqa: BLE001
        mon = (0, 0, 0, 0)

    os.makedirs(out_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    shots = os.path.join(out_dir, f"frames_{stamp}")
    os.makedirs(shots, exist_ok=True)

    report = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dpi_awareness": getattr(winapi, "DPI_MODE", "?"),
        "dpi_actual": winapi.dpi_awareness_actual(),
        "monitor": list(mon),
        "window": win.as_dict(),
        "candidates": [w.as_dict() for w in wins[:10]],
        "tests": [],
    }

    print(f"\n=== CỬA SỔ: {win.title[:60]!r} ===")
    print(f"  exe={win.exe}  pid={win.pid}  size={win.width}x{win.height}  dpi={win.dpi}")
    print(f"  DPI awareness: xin={report['dpi_awareness']}  thực tế={report['dpi_actual']}"
          f"   monitor={mon[2]-mon[0]}x{mon[3]-mon[1]}  scale={win.dpi / 96.0:.2f}x")
    if report["dpi_actual"] == "unaware":
        print("  !! process DPI-UNAWARE -> rect là toạ độ ảo hoá, crop sẽ lệch. Không dùng kết quả này.")
    elif "per-monitor" not in report["dpi_actual"]:
        print("  !! chưa đạt per-monitor -> coi chừng rect lệch pixel thật (xem dòng monitor vs rect).")
    print(f"  display affinity = 0x{win.affinity:02X}  ->  {win.affinity_text}")
    if mon[2] > mon[0] and (win.rect[2] > mon[2] or win.rect[3] > mon[3] or win.rect[0] < mon[0]):
        print("  !! rect cửa sổ nằm ngoài monitor — kiểm tra DPI / bàn tràn màn hình.")
    if win.affinity == winapi.WDA_EXCLUDEFROMCAPTURE:
        print("  !! App chủ động loại cửa sổ này khỏi MỌI capture. Xem phần KẾT LUẬN bên dưới.")

    for backend in backend_list:
        print(f"\n--- test {backend} trong {seconds:.0f}s ---")
        try:
            src = build_source(backend, win)
        except Exception as e:  # noqa: BLE001
            print(f"  bỏ qua: {e}")
            report["tests"].append({"backend": backend, "verdict": f"SKIP — {e}"})
            continue
        snap, err = measure(src, win, seconds, save_dir=shots)
        v = verdict(snap, backend, win.affinity)
        snap["backend"] = backend
        snap["verdict"] = v
        report["tests"].append(snap)
        raw = snap.get("frame_shape")
        view = snap.get("view_shape")
        print(f"  frames={snap['frames']}  fps={snap['fps']}  changed={snap['changed_frames']}  "
              f"black={snap['black_pct']:.0f}%")
        print(f"  khe hụt frame: max={snap.get('max_gap_ms', 0):.0f}ms  "
              f"p95={snap.get('gap_p95_ms', 0):.0f}ms  >500ms: {snap.get('gaps_over_500ms', 0)} lần")
        print(f"  coord={snap.get('coord')} (màn hình)  frame={raw}  view={view}  "
              f"-> {snap.get('view_note', '')}")
        print(f"  => {v}")

    report["frames_dir"] = shots
    path = os.path.join(out_dir, f"probe_{stamp}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    report["report_path"] = path

    print("\n=== KẾT LUẬN ===")
    ok = [t["backend"] for t in report["tests"] if str(t.get("verdict", "")).startswith("OK")]
    if win.affinity == winapi.WDA_EXCLUDEFROMCAPTURE:
        print("  Cửa sổ bị WDA_EXCLUDEFROMCAPTURE -> capture nội bộ không có đường.")
        print("  Đường còn dùng được: (1) client mobile + adb/scrcpy, (2) HDMI capture card,")
        print("  (3) client web chạy trong browser (browser không set affinity).")
    elif ok:
        print(f"  Backend dùng được: {', '.join(ok)}. Đây là backend cho Mốc 2.")
        print(f"  Chạy live: python main.py live --backend {ok[0]} --duration 1800")
    else:
        print("  Không backend nào đọc được nội dung. Gửi mình file probe_*.json + ảnh trong")
        print(f"  {shots} để mình xem frame thật.")
    print(f"  Report: {path}")
    print(f"  Ảnh mẫu (mở bằng Paint xem có đúng khung bàn): {shots}")
    return report
