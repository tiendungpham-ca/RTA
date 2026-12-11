#!/usr/bin/env python3
"""poker-assist — WebShare capture + theo dõi chuyển động vùng bàn qua trình duyệt.

Lệnh:
  python main.py live --open-browser         # khởi chạy HTTP/WS server và mở browser
  python main.py live --duration 900         # chạy soak test 15 phút
  python main.py selftest                    # kiểm tra logic watchdog, hashcheck, save_bmp
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

from pka.capture.base import save_bmp
from pka.capture.watchdog import Failure, Watchdog, WatchdogConfig
from pka.capture.webshare import WebShareSource, parse_roi_arg
from pka.vision.hashcheck import ChangeTracker, GridDelta, classify_zone, is_flat


def cmd_live(args):
    try:
        roi, roi_norm = parse_roi_arg(getattr(args, "roi", ""))
    except ValueError as exc:
        print(f"Lỗi --roi: {exc}")
        return 2

    src = WebShareSource(
        host=getattr(args, "host", "127.0.0.1"),
        port=int(getattr(args, "port", 8765)),
        roi=roi,
        roi_normalized=roi_norm,
        open_browser=bool(getattr(args, "open_browser", False)),
    )

    os.makedirs(args.out, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logpath = os.path.join(args.out, f"live_{stamp}.log")
    log = open(logpath, "w", encoding="utf-8")
    events_path = None if getattr(args, "no_events", False) else os.path.join(args.out, f"events_{stamp}.jsonl")
    events_fh = open(events_path, "w", encoding="utf-8") if events_path else None

    def emit(line: str, push_level: str | None = None):
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()
        if push_level is not None:
            src.push_log(line, level=push_level)

    src.start()
    emit(f"# capture live | backend=webshare | url={src.url} | duration={args.duration:.0f}s | roi={roi}")
    emit(f"# Mở {src.url} trên trình duyệt, chọn Share Screen / Window (hoặc Camera/Capture Card) để bắt đầu.")

    wd = Watchdog(WatchdogConfig(stale_ms=args.stale_ms, hard_ms=args.hard_ms))
    tracker = ChangeTracker()

    t_end: float | None = None
    last_report = 0.0
    last_wait_report = 0.0
    view_shape: tuple[int, int] | None = None
    region_events = 0
    multi_region_events = 0
    max_cells = 0
    max_black_run = 0
    black_alert_active = False
    black_alerts = 0
    stall_alert_active = False
    stall_alerts = 0
    frozen_alert_active = False
    was_connected = False
    disconnect_events = 0
    last_disconnect_count = 0
    lat_count = 0
    lat_sum = 0.0
    lat_max = 0.0
    lat_samples: list[float] = []
    latest_regs: list[dict] = []

    try:
        while True:
            now_loop = time.monotonic()
            if t_end is not None and now_loop >= t_end:
                break

            if src.client_connected and not was_connected:
                was_connected = True
                emit("[connect] Trình duyệt đã kết nối WebSocket.", push_level="ok")
            elif not src.client_connected and was_connected:
                was_connected = False
                if src.disconnect_count > last_disconnect_count:
                    last_disconnect_count = src.disconnect_count
                    disconnect_events += 1
                    emit("[ALERT][DISCONNECT] Trình duyệt ngắt kết nối WebSocket!", push_level="alert")

            frame = src.grab(timeout=0.05)
            now = time.monotonic()

            if frame is not None:
                if t_end is None:
                    wd.reset()
                    if args.duration > 0:
                        t_end = now + args.duration
                        emit(f"# Đã nhận frame đầu tiên -> bắt đầu đếm {args.duration:.0f}s soak test!", push_level="ok")
                    else:
                        t_end = float("inf")
                        emit("# Đã nhận frame đầu tiên -> bắt đầu theo dõi vô hạn.", push_level="ok")

                cur_shape = (int(frame.image.shape[1]), int(frame.image.shape[0]))
                if view_shape != cur_shape:
                    view_shape = cur_shape
                    emit(f"# view={view_shape[0]}x{view_shape[1]}  coord={src.coord}  (webshare)", push_level="info")

                changed, black = tracker.update(frame.image)
                wd.on_frame(changed, black)
                max_black_run = max(max_black_run, wd.black_run)

                lat = src.last_latency_ms
                lat_count += 1
                lat_sum += lat
                lat_max = max(lat_max, lat)
                if len(lat_samples) < 5000:
                    lat_samples.append(lat)
                else:
                    lat_samples[lat_count % 5000] = lat

                if stall_alert_active:
                    stall_alert_active = False
                    emit("[RECOVER][FRAME] Có frame trở lại sau gián đoạn.", push_level="ok")

                if black:
                    if not black_alert_active and wd.black_run >= 5:
                        black_alert_active = True
                        black_alerts += 1
                        emit(
                            f"[ALERT][BLACK] Frame đen/phẳng liên tục ({wd.black_run} frame) — "
                            f"kiểm tra cửa sổ có bị 0x11 ẩn hoặc nguồn share trống!",
                            push_level="alert",
                        )
                elif black_alert_active:
                    black_alert_active = False
                    emit("[RECOVER][BLACK] Frame có nội dung bình thường trở lại.", push_level="ok")

                if tracker.last_cells > 0:
                    region_events += 1
                    max_cells = max(max_cells, tracker.last_cells)
                    if len(tracker.last_bboxes) > 1:
                        multi_region_events += 1

                if changed and tracker.last_bboxes:
                    vh, vw = frame.image.shape[:2]
                    regs = []
                    for rx, ry, rw, rh in tracker.last_bboxes:
                        cx = (rx + rw * 0.5) / max(1, vw)
                        cy = (ry + rh * 0.5) / max(1, vh)
                        regs.append({
                            "box": [rx, ry, rw, rh],
                            "norm": [
                                round(rx / max(1, vw), 4),
                                round(ry / max(1, vh), 4),
                                round(rw / max(1, vw), 4),
                                round(rh / max(1, vh), 4),
                            ],
                            "zone": classify_zone(cx, cy),
                        })
                    latest_regs = regs
                    if events_fh is not None:
                        events_fh.write(
                            json.dumps({
                                "t": round(now - wd.t0, 3),
                                "seq": frame.seq,
                                "cells": tracker.last_cells,
                                "regions": regs,
                            }, ensure_ascii=False) + "\n"
                        )
                    zones_txt = ", ".join(r["zone"] for r in regs[:3])
                    src.push_log(f"chg seq={frame.seq} cells={tracker.last_cells} zones=[{zones_txt}]", level="info")

                if args.save_dir and changed:
                    os.makedirs(args.save_dir, exist_ok=True)
                    save_bmp(os.path.join(args.save_dir, f"f{frame.seq:07d}.bmp"), frame.image)
                    if args.save_regions and tracker.last_bboxes:
                        for idx, (x, y, w, h) in enumerate(tracker.last_bboxes):
                            suffix = f"_{idx}" if len(tracker.last_bboxes) > 1 else ""
                            save_bmp(
                                os.path.join(args.save_dir, f"r{frame.seq:07d}_{tracker.last_cells:03d}{suffix}.bmp"),
                                frame.image[y:y + h, x:x + w],
                            )
            else:
                if t_end is None:
                    if now - last_wait_report >= 2.0:
                        last_wait_report = now
                        emit(f"# đang chờ frame từ {src.url} (connected={src.client_connected})...")
                        src.push_status({
                            "uptime_s": 0.0,
                            "fps": 0.0,
                            "rx_fps": round(src.rx_fps, 1),
                            "frames": 0,
                            "changed_frames": 0,
                            "black_pct": 0.0,
                            "is_black": False,
                            "dropped_frames": src.dropped_frames,
                            "latency_ms": 0.0,
                            "resolution": None,
                            "state": "waiting",
                            "connected": src.client_connected,
                            "disconnects": disconnect_events,
                            "max_gap_ms": 0,
                            "regions": [],
                            "cells": 0,
                        })
                    continue

                if src.client_connected and wd.frames > 0 and wd.since_frame_ms() >= args.stale_ms:
                    if not stall_alert_active:
                        stall_alert_active = True
                        stall_alerts += 1
                        emit(
                            f"[ALERT][STALL] Không nhận được frame mới {wd.since_frame_ms():.0f}ms "
                            f"dù WS đang kết nối!",
                            push_level="alert",
                        )

            if t_end is not None and now - last_report >= 1.0:
                last_report = now
                s = wd.snapshot()
                st = s["state"]
                if st == Failure.FROZEN.value and not frozen_alert_active:
                    frozen_alert_active = True
                    emit(
                        "[WARN][FROZEN] Nội dung bàn không đổi quá ngưỡng frozen_ms (bàn tĩnh hoặc luồng đứng).",
                        push_level="warn",
                    )
                elif st != Failure.FROZEN.value:
                    frozen_alert_active = False

                res_txt = f"{view_shape[0]}x{view_shape[1]}" if view_shape else "-"
                emit(
                    f"t={s['uptime_s']:7.1f}s fps={s['fps']:5.1f} rx_fps={src.rx_fps:5.1f} "
                    f"res={res_txt} chg={s['changed_frames']:6d} black={s['black_pct']:5.1f}% "
                    f"drop={src.dropped_frames} lat={src.last_latency_ms:5.1f}ms "
                    f"gap_max={s['max_gap_ms']:.0f}ms state={st}"
                )
                src.push_status({
                    "uptime_s": s["uptime_s"],
                    "fps": s["fps"],
                    "rx_fps": round(src.rx_fps, 1),
                    "frames": s["frames"],
                    "changed_frames": s["changed_frames"],
                    "black_pct": round(s["black_pct"], 2),
                    "is_black": src.last_frame_black,
                    "dropped_frames": src.dropped_frames,
                    "latency_ms": round(src.last_latency_ms, 1),
                    "resolution": list(view_shape) if view_shape else None,
                    "state": st,
                    "connected": src.client_connected,
                    "disconnects": disconnect_events,
                    "max_gap_ms": s["max_gap_ms"],
                    "regions": latest_regs,
                    "cells": tracker.last_cells,
                })
    except KeyboardInterrupt:
        pass
    finally:
        s = wd.snapshot()
        avg_fps = (s["frames"] / max(1e-6, s["uptime_s"])) if s["frames"] else 0.0
        avg_lat = (lat_sum / lat_count) if lat_count else 0.0
        sorted_lat = sorted(lat_samples)
        p95_lat = sorted_lat[int(len(sorted_lat) * 0.95)] if sorted_lat else 0.0
        res_txt = f"{view_shape[0]}x{view_shape[1]}" if view_shape else "-"
        verdict_txt = "PASS"
        if s["frames"] == 0:
            verdict_txt = "FAIL (không nhận được frame nào)"
        elif s["black_pct"] > 5.0 or black_alerts > 0:
            verdict_txt = f"WARN/FAIL (black={s['black_pct']:.1f}%, black_alerts={black_alerts})"
        elif disconnect_events > 0:
            verdict_txt = f"WARN (có {disconnect_events} lần ngắt kết nối WS)"

        emit("\n==================== TỔNG KẾT WEBSHARE SOAK TEST ====================")
        emit(f"  Thời lượng thực tế : {s['uptime_s']:.1f}s (cấu hình {args.duration:.0f}s)")
        emit(f"  Độ phân giải       : {res_txt}")
        emit(f"  Tổng frame nhận    : {s['frames']} (WS rx={src.rx_frames}, dropped={src.dropped_frames}, decode_err={src.decode_errors})")
        emit(f"  FPS trung bình     : {avg_fps:.1f} fps (rx_fps={src.rx_fps:.1f})")
        emit(f"  Nội dung đổi       : {s['changed_frames']} frame | region_events={region_events} (multi={multi_region_events}, max_cells={max_cells})")
        emit(f"  Black %            : {s['black_pct']:.2f}% ({s['black_frames']}/{s['frames']} frame, max_black_run={max_black_run}, alerts={black_alerts})")
        emit(f"  Độ trễ gửi-nhận    : avg={avg_lat:.1f}ms | p95={p95_lat:.1f}ms | max={lat_max:.1f}ms")
        emit(
            f"  Gián đoạn / Gap    : disconnects={disconnect_events} | stall_alerts={stall_alerts} | "
            f"max_gap={s['max_gap_ms']:.0f}ms | p50={s['gap_p50_ms']:.0f}ms | p95={s['gap_p95_ms']:.0f}ms | "
            f">500ms={s['gaps_over_500ms']} lần"
        )
        emit(f"  Kết luận           : {verdict_txt}")
        emit(f"  Log / Events       : {logpath}" + (f" | {events_path}" if events_path else ""))
        emit("=====================================================================\n")
        src.push_log(
            f"Kết thúc phiên: {verdict_txt} | frames={s['frames']} black={s['black_pct']:.2f}% max_gap={s['max_gap_ms']:.0f}ms",
            level="ok",
        )
        time.sleep(0.05)
        try:
            src.stop()
        except Exception:
            pass
        if events_fh is not None:
            events_fh.close()
        log.close()
    return 0


def cmd_selftest(args):
    """Kiểm tra logic watchdog, hashcheck và save_bmp."""
    import struct
    import numpy as np

    class Clock:
        def __init__(self):
            self.t = 1000.0

        def __call__(self):
            return self.t

        def adv(self, s: float):
            self.t += s

    ok = True

    # 1) Watchdog: STALLED vs NO_FRAMES
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000), clock=c)
    c.adv(2.0)
    if wd.state() is not Failure.STALLED:
        print("FAIL: 2s không frame phải là STALLED"); ok = False
    c.adv(5.0)
    if wd.state() is not Failure.NO_FRAMES:
        print("FAIL: >hard_ms phải là NO_FRAMES"); ok = False

    # 2) Watchdog: frame đều -> NONE + gap stats
    c = Clock()
    wd = Watchdog(WatchdogConfig(gap_ms=500), clock=c)
    for _ in range(10):
        c.adv(0.1)
        wd.on_frame(changed=True, black=False)
    c.adv(0.8)
    wd.on_frame(changed=True, black=False)
    snap = wd.snapshot()
    if wd.state() is not Failure.NONE or snap["gaps_over_500ms"] != 1 or snap["max_gap_ms"] < 790:
        print(f"FAIL: gap stats sai {snap}"); ok = False

    # 3) Watchdog: BLACK & FROZEN
    c = Clock()
    wd = Watchdog(WatchdogConfig(black_run=5), clock=c)
    for _ in range(6):
        c.adv(0.05)
        wd.on_frame(changed=False, black=True)
    if wd.state() is not Failure.BLACK:
        print("FAIL: phải báo BLACK"); ok = False

    c = Clock()
    wd = Watchdog(WatchdogConfig(frozen_ms=3000, black_run=999), clock=c)
    for _ in range(40):
        c.adv(0.1)
        wd.on_frame(changed=False, black=False)
    if wd.state() is not Failure.FROZEN:
        print("FAIL: phải báo FROZEN"); ok = False

    # 4) ChangeTracker & is_flat
    tr = ChangeTracker()
    a = np.zeros((120, 200, 3), np.uint8)
    b = a.copy()
    b[:, :100] = 200
    _, black1 = tr.update(a)
    c2, black2 = tr.update(b)
    if not (black1 and not black2 and is_flat(a) and not is_flat(b)) or not c2:
        print("FAIL: ChangeTracker / is_flat sai"); ok = False

    # 5) ChangeTracker bắt action nhỏ (~0.6% diện tích)
    tr_small = ChangeTracker()
    base_tbl = np.full((768, 1061, 3), 30, dtype=np.uint8)
    base_tbl[:60, :] = 100
    tr_small.update(base_tbl)
    act_tbl = base_tbl.copy()
    act_tbl[600:670, 500:570] = 160
    chg_small, _ = tr_small.update(act_tbl)
    if not chg_small or tr_small.last_cells == 0:
        print("FAIL: ChangeTracker bỏ sót action nhỏ"); ok = False

    # 6) GridDelta: bbox, slow animation, multi-region
    g = GridDelta()
    base = np.zeros((240, 320, 3), np.uint8)
    g.update(base)
    nxt = base.copy()
    nxt[120:180, 240:300] = 255
    n, bbox = g.update(nxt)
    if n == 0 or bbox is None or not (bbox[0] > 100 and bbox[1] > 60):
        print(f"FAIL: GridDelta bbox sai {bbox}"); ok = False

    g_slow = GridDelta(cell_thresh=2.5)
    s0 = np.zeros((240, 320, 3), dtype=np.uint8)
    g_slow.update(s0)
    saw_slow = False
    for step in range(1, 5):
        si = s0.copy()
        si[100:140, 100:140] = step
        nc, _ = g_slow.update(si)
        if nc > 0:
            saw_slow = True
            break
    if not saw_slow:
        print("FAIL: GridDelta trượt mốc qua animation đổi chậm"); ok = False

    g_multi = GridDelta(cell_thresh=2.5)
    m0 = np.zeros((240, 320, 3), dtype=np.uint8)
    g_multi.update(m0)
    m1 = m0.copy()
    m1[0:20, 0:20] = 255
    m1[210:235, 290:315] = 255
    g_multi.update(m1)
    if len(g_multi.last_bboxes) < 2:
        print(f"FAIL: GridDelta không tách 2 vùng rời rạc: {g_multi.last_bboxes}"); ok = False

    # 7) fast_gray tốc độ + classify_zone
    tr_perf = ChangeTracker()
    perf_img = np.random.default_rng(1).integers(0, 255, (768, 1061, 3), dtype=np.uint8)
    tr_perf.update(perf_img)
    t_p0 = time.perf_counter()
    for _ in range(20):
        tr_perf.update(perf_img)
    ms_per_frame = (time.perf_counter() - t_p0) / 20 * 1000.0
    if ms_per_frame > 15.0:
        print(f"FAIL: ChangeTracker.update chậm ({ms_per_frame:.2f}ms/frame)"); ok = False
    if classify_zone(0.75, 0.85) != "hero_action" or classify_zone(0.50, 0.45) != "board_pot":
        print("FAIL: classify_zone phân vùng sai"); ok = False

    # 8) save_bmp
    with tempfile.TemporaryDirectory() as tmp:
        bmp_path = os.path.join(tmp, "sample.bmp")
        save_bmp(bmp_path, np.zeros((64, 128, 3), dtype=np.uint8))
        with open(bmp_path, "rb") as fh:
            head = fh.read(26)
        bw, bh = struct.unpack("<ii", head[18:26])
        if head[:2] != b"BM" or (abs(bw), abs(bh)) != (128, 64):
            print(f"FAIL: save_bmp sai kích thước {(bw, bh)}"); ok = False

    print("SELFTEST OK" if ok else "SELFTEST FAIL")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="poker-assist", description="WebShare capture + theo dõi vùng bàn")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("live", help="chạy WebShare HTTP/WS server + log vùng thay đổi")
    p.add_argument("--host", default="127.0.0.1", help="host bind cho WebShare")
    p.add_argument("--port", type=int, default=8765, help="port HTTP/WS cho WebShare")
    p.add_argument("--open-browser", action="store_true", help="tự mở trình duyệt khi khởi chạy")
    p.add_argument("--roi", default="", help="crop vùng ROI 'x,y,w,h' (pixel hoặc 0..1)")
    p.add_argument("--duration", type=float, default=0, help="giây (0 = vô hạn)")
    p.add_argument("--stale-ms", type=int, default=1500)
    p.add_argument("--hard-ms", type=int, default=6000)
    p.add_argument("--save-dir", default="", help="lưu frame khi có thay đổi (BMP)")
    p.add_argument("--save-regions", action="store_true", help="lưu thêm ảnh crop đúng vùng đổi")
    p.add_argument("--no-events", action="store_true", help="tắt ghi file JSONL vùng action (events_*.jsonl)")
    p.add_argument("--out", default="logs")
    p.set_defaults(func=cmd_live)

    p = sub.add_parser("selftest", help="test logic watchdog, hashcheck, save_bmp")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
