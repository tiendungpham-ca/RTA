#!/usr/bin/env python3
"""poker-assist · Mốc 1 — capture ổn định + chẩn đoán.

Lệnh:
  python main.py windows                       # liệt kê cửa sổ + display affinity
  python main.py probe  --window ggpoker       # test từng backend, in kết luận
  python main.py live   --window ggpoker --duration 1800   # chạy 30 phút, log watchdog
  python main.py selftest                      # test logic watchdog (chạy mọi OS)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from pka.capture import winapi
from pka.capture.watchdog import Decision, Failure, Watchdog, WatchdogConfig
from pka.vision.hashcheck import ChangeTracker, classify_zone


_LOBBY_TITLES = {
    "ggpoker", "ggpoker.ca", "ggpoker.com", "ggnetwork", "lobby", "pokerstars lobby",
}


def _is_lobby(win) -> bool:
    t = (win.title or "").strip().lower()
    return t in _LOBBY_TITLES or t.endswith(" lobby")


def _pick_window(keyword: str, hwnd: int | None = None, exit_on_miss: bool = True):
    if hwnd:
        hits = [w for w in winapi.list_windows(1) if w.hwnd == hwnd]
        if hits:
            return hits[0]
    wins = winapi.find_windows(keyword)
    if not wins:
        wins = winapi.find_windows("")
    if not wins:
        if not exit_on_miss:
            return None
        print("Không tìm thấy cửa sổ nào. Mở bàn poker rồi chạy lại, hoặc --window <tiêu đề>.")
        sys.exit(2)
    kw = (keyword or "").strip().lower()
    if not kw or kw in ("ggpoker", "ggnet", "ggnetwork"):
        tables = [w for w in wins if not _is_lobby(w)]
        if tables:
            return tables[0]
    return wins[0]


# ----------------------------------------------------------------- commands
def cmd_windows(args):
    if not winapi.IS_WINDOWS:
        print("Lệnh này cần Windows.")
        return 2
    wins = winapi.find_windows(args.window or "") or winapi.list_windows()
    print(f"DPI awareness: {getattr(winapi, 'DPI_MODE', '?')}  "
          f"(nếu không phải per-monitor thì rect sẽ bị ảo hoá -> ảnh xén)")
    print(f"{'HWND':>10}  {'SIZE':>11}  {'DPI':>4}  {'AFFINITY':>8}  {'EXE':<20} TITLE")
    for w in wins[:40]:
        flag = "OK" if w.affinity == winapi.WDA_NONE else f"0x{w.affinity:02X}"
        print(f"{w.hwnd:#10x}  {w.width:5d}x{w.height:<5d}  {w.dpi:4d}  {flag:>8}  "
              f"{w.exe[:20]:<20} {w.title[:55]}")
    bad = [w for w in wins if w.affinity == winapi.WDA_EXCLUDEFROMCAPTURE]
    if bad:
        print(f"\n{len(bad)} cửa sổ đang bật WDA_EXCLUDEFROMCAPTURE (bị loại khỏi capture).")
    return 0


def cmd_probe(args):
    from pka.diag.probe import run_probe
    backends = [b.strip() for b in args.backends.split(",") if b.strip()]
    rep = run_probe(args.window, seconds=args.seconds, backend_list=backends,
                    out_dir=args.out, hwnd=args.hwnd)
    if rep.get("error"):
        print(rep["error"])
        return 2
    return 0


def cmd_live(args):
    from pka.capture.base import FallbackSource, to_window_view
    from pka.capture.liveness import Heartbeat
    from pka.diag.probe import build_source, save_bmp, view_sanity
    if not winapi.IS_WINDOWS:
        print("Lệnh này cần Windows (DXGI/WGC/PrintWindow).")
        return 2

    win = _pick_window(args.window, args.hwnd)
    if args.backend == "auto":
        # wgc trước (bắt theo cửa sổ, không cần toạ độ, fps cao nhất trong 3 backend).
        # dxgi đứng sau: probe 2026-12-10 04:52:35 cho dxgi 39.4fps/0% đen NHƯNG lần đo
        # trước đó dxgi đen 100% -> chỉ dùng khi đã qua bước kiểm tra black/khung.
        src = FallbackSource([(b, (lambda b=b: build_source(b, win)))
                              for b in ("wgc", "dxgi", "printwindow")])
        backend = "auto(wgc->dxgi->printwindow)"
    else:
        src = build_source(args.backend, win)
        backend = args.backend

    os.makedirs(args.out, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    logpath = os.path.join(args.out, f"live_{stamp}.log")
    log = open(logpath, "w", encoding="utf-8")
    events_path = None if getattr(args, "no_events", False) else os.path.join(args.out, f"events_{stamp}.jsonl")
    events_fh = open(events_path, "w", encoding="utf-8") if events_path else None

    def emit(line: str):
        print(line, flush=True)
        log.write(line + "\n")
        log.flush()

    emit(f"# capture live | backend={backend} | window={win.title[:50]!r} "
         f"| {win.width}x{win.height} | affinity=0x{win.affinity:02X} "
         f"| dpi_awareness={getattr(winapi, 'DPI_MODE', '?')}")
    emit(f"# stale={args.stale_ms}ms hard={args.hard_ms}ms heartbeat={args.hb_interval * 1000:.0f}ms "
         f"| no frame != session chết: heartbeat phán quyết")
    if win.affinity == winapi.WDA_EXCLUDEFROMCAPTURE:
        emit("# CẢNH BÁO: cửa sổ bật WDA_EXCLUDEFROMCAPTURE -> tạm dừng cho tới khi affinity về 0x00.")

    wd = Watchdog(WatchdogConfig(stale_ms=args.stale_ms, hard_ms=args.hard_ms))
    tracker = ChangeTracker()
    hb = Heartbeat(win.hwnd, interval=args.hb_interval)
    src.start()

    t_end = time.monotonic() + args.duration if args.duration > 0 else float("inf")
    last_report = 0.0
    last_win_check = 0.0
    cur_rect = win.rect
    view_shape = None
    warned: set[str] = set()
    idle_logged = False
    blocked_logged = win.affinity == winapi.WDA_EXCLUDEFROMCAPTURE
    blocked_since: float | None = time.monotonic() if blocked_logged else None
    blocked_s = 0.0
    minimized_logged = win.minimized
    rebuild_t0: float | None = None
    last_switches = 0
    region_events = 0
    multi_region_events = 0
    max_cells = 0
    prime_ms = max(250, wd.cfg.stale_ms - int(args.hb_interval * 1000) - 100)

    def check_window_guard(now_ts: float) -> str:
        """Trả 'ok' | 'closed' | 'blocked' | 'minimized'."""
        nonlocal cur_rect, blocked_logged, blocked_since, blocked_s, minimized_logged, view_shape
        ws = winapi.window_status(win.hwnd)
        if not ws["exists"]:
            emit(f"[closed] cửa sổ bàn chơi (HWND={win.hwnd:#x}) đã đóng -> dừng capture.")
            return "closed"
        r = ws["rect"]
        if r[2] > r[0] and r[3] > r[1]:
            cur_rect = r
        if ws["affinity"] == winapi.WDA_EXCLUDEFROMCAPTURE:
            if not blocked_logged:
                blocked_logged = True
                blocked_since = now_ts
                emit("[blocked] cửa sổ chuyển sang WDA_EXCLUDEFROMCAPTURE (0x11) -> tạm dừng capture "
                     "(không fallback sang dxgi để tránh bắt nhầm nền phía sau). Chờ affinity về 0x00 hoặc dùng nguồn ngoài.")
            return "blocked"
        if blocked_logged:
            if blocked_since is not None:
                blocked_s += now_ts - blocked_since
                blocked_since = None
            blocked_logged = False
            emit("[resumed] affinity trở lại 0x00 (WDA_NONE) -> khôi phục capture")
            hb.reset()
            wd.note_rebuild()
            try:
                if hasattr(src, "reset_to_primary"):
                    src.reset_to_primary()
                else:
                    src.restart()
                view_shape = None
                warned.clear()
            except Exception as e:  # noqa: BLE001
                wd.on_error(e)
        if ws["minimized"]:
            if not minimized_logged:
                minimized_logged = True
                emit("[paused] cửa sổ đang minimize -> tạm dừng, không rebuild")
            return "minimized"
        if minimized_logged:
            minimized_logged = False
            emit("[resumed] cửa sổ đã khôi phục từ minimize")
            wd.last_frame_ts = now_ts
            hb.reset()
        return "ok"

    try:
        while time.monotonic() < t_end:
            now_loop = time.monotonic()
            if now_loop - last_win_check >= 1.0:
                last_win_check = now_loop
                wstate = check_window_guard(now_loop)
                if wstate == "closed":
                    break
                if wstate in ("blocked", "minimized"):
                    if now_loop - last_report >= 1.0:
                        last_report = now_loop
                        s = wd.snapshot()
                        emit(f"t={s['uptime_s']:7.1f}s fps={s['fps']:5.1f} chg={s['changed_frames']:6d} "
                             f"black={s['black_pct']:3.0f}% rb={s['rebuilds']} state={wstate}")
                    time.sleep(0.25)
                    continue
            elif blocked_logged or minimized_logged:
                time.sleep(0.25)
                continue

            frame = None
            try:
                frame = src.grab(timeout=0.05)
            except Exception as e:  # noqa: BLE001
                wd.on_error(e)

            if frame is None:
                # ---- pre-prime heartbeat trước stale_ms để phản ứng ngay khi chạm ngưỡng ----
                if wd.since_frame_ms() >= prime_ms and hb.due():
                    alive, chg = hb.poll()
                    wd.on_heartbeat(alive, chg)

                decision = wd.decision()
                if decision is Decision.IDLE:
                    if not idle_logged:
                        idle_logged = True
                        emit(f"[idle] {wd.since_frame_ms():.0f}ms không frame nhưng cửa sổ sống, "
                             f"nội dung không đổi -> bàn tĩnh, KHÔNG rebuild")
                elif decision is Decision.REBUILD:
                    wstate = check_window_guard(time.monotonic())
                    if wstate == "closed":
                        break
                    if wstate in ("blocked", "minimized"):
                        continue
                    snap = wd.snapshot()
                    hard = wd.is_hard()
                    emit(f"[rebuild] {snap['state']} {snap['since_last_frame_ms']:.0f}ms "
                         f"hb={snap['hb_state']} hard={int(hard)} err={snap['last_error'][:80]!r} "
                         f"backend={getattr(src, 'active', backend)}")
                    time.sleep(wd.backoff())
                    hb.reset()
                    rebuild_t0 = time.monotonic()
                    try:
                        src.restart()
                        wd.note_rebuild()
                    except Exception as e:  # noqa: BLE001
                        wd.on_error(e)
                        wd.note_rebuild_failed()
                        time.sleep(0.5)
                    cur_switches = getattr(src, "switches", 0)
                    if cur_switches > last_switches:
                        last_switches = cur_switches
                        emit(f"# chuyển backend -> {getattr(src, 'last_switch', '?')}")
                        view_shape = None
                        warned.clear()
            else:
                view = to_window_view(src, frame.image, cur_rect)
                cur_w = max(1, cur_rect[2] - cur_rect[0])
                cur_h = max(1, cur_rect[3] - cur_rect[1])
                if view_shape is None:
                    view_shape = (int(view.shape[1]), int(view.shape[0]))
                    tag, note = view_sanity(src.coord, view_shape, (cur_w, cur_h))
                    emit(f"# view={view_shape[0]}x{view_shape[1]}  coord={src.coord}  -> {note}")
                    if tag == "cropped":
                        emit("# !! ẢNH BỊ XÉN — sai không gian toạ độ, đừng chạy tiếp 30 phút.")
                changed, black = tracker.update(view)
                wd.on_frame(changed, black)
                if tracker.last_cells > 0:
                    region_events += 1
                    max_cells = max(max_cells, tracker.last_cells)
                    if len(tracker.last_bboxes) > 1:
                        multi_region_events += 1
                if events_fh is not None and changed and tracker.last_bboxes:
                    vh, vw = view.shape[:2]
                    regs = []
                    for rx, ry, rw, rh in tracker.last_bboxes:
                        cx = (rx + rw * 0.5) / max(1, vw)
                        cy = (ry + rh * 0.5) / max(1, vh)
                        regs.append({
                            "box": [rx, ry, rw, rh],
                            "norm": [round(rx / max(1, vw), 4), round(ry / max(1, vh), 4),
                                     round(rw / max(1, vw), 4), round(rh / max(1, vh), 4)],
                            "zone": classify_zone(cx, cy),
                        })
                    events_fh.write(json.dumps({
                        "t": round(time.monotonic() - wd.t0, 3),
                        "seq": frame.seq,
                        "cells": tracker.last_cells,
                        "regions": regs,
                    }, ensure_ascii=False) + "\n")
                if hb.polls > 0 or idle_logged:
                    hb.reset()
                if rebuild_t0 is not None:
                    emit(f"[recover] có frame lại sau {time.monotonic() - rebuild_t0:.2f}s")
                    rebuild_t0 = None
                if idle_logged:
                    idle_logged = False
                    emit("[idle] kết thúc — có frame mới")
                if args.save_dir and changed:
                    os.makedirs(args.save_dir, exist_ok=True)
                    save_bmp(os.path.join(args.save_dir, f"f{frame.seq:07d}.bmp"), view)
                    if args.save_regions and tracker.last_bboxes:
                        if len(tracker.last_bboxes) == 1:
                            x, y, w, h = tracker.last_bboxes[0]
                            save_bmp(os.path.join(args.save_dir, f"r{frame.seq:07d}"
                                                  f"_{tracker.last_cells:03d}.bmp"),
                                     view[y:y + h, x:x + w])
                        else:
                            for idx, (x, y, w, h) in enumerate(tracker.last_bboxes):
                                save_bmp(os.path.join(args.save_dir, f"r{frame.seq:07d}"
                                                      f"_{tracker.last_cells:03d}_{idx}.bmp"),
                                         view[y:y + h, x:x + w])

            now = time.monotonic()
            if now - last_report >= 1.0:
                last_report = now
                s = wd.snapshot()
                dropped = getattr(src, "dropped_frames", 0)
                drop_txt = f" drop={dropped}" if dropped else ""
                emit(f"t={s['uptime_s']:7.1f}s fps={s['fps']:5.1f} chg={s['changed_frames']:6d} "
                     f"black={s['black_pct']:3.0f}% rb={s['rebuilds']} state={s['state']}{drop_txt}")
                st = s["state"]
                if st in (Failure.BLACK.value, Failure.FROZEN.value) and st not in warned:
                    warned.add(st)
                    if st == Failure.BLACK.value:
                        emit("[warn] frame phẳng liên tục -> app có thể đang loại capture "
                             "(WDA_EXCLUDEFROMCAPTURE). Rebuild không cứu được, cần đổi đường.")
                    else:
                        emit("[warn] frame về nhưng hash không đổi quá lâu -> kiểm tra bằng "
                             "heartbeat; nếu heartbeat cũng tĩnh thì đây là bàn tĩnh, bình thường.")
    except KeyboardInterrupt:
        pass
    finally:
        if blocked_since is not None:
            blocked_s += time.monotonic() - blocked_since
        dropped = getattr(src, "dropped_frames", 0)
        try:
            src.stop()
        except Exception:
            pass
        s = wd.snapshot()
        emit(f"# kết thúc: {s['uptime_s']:.0f}s | {s['frames']} frame | {s['changed_frames']} đổi "
             f"| rebuild {s['rebuilds']} | black {s['black_pct']:.0f}% | dropped {dropped} "
             f"| blocked {blocked_s:.1f}s | hb_polls {s['hb_polls']} | region_events {region_events} "
             f"(multi {multi_region_events}, max_cells {max_cells}) | log: {logpath}"
             + (f" | events: {events_path}" if events_path else ""))
        emit(f"# khe hụt frame: max {s['max_gap_ms']:.0f}ms | p50 {s['gap_p50_ms']:.0f}ms "
             f"| p95 {s['gap_p95_ms']:.0f}ms | >500ms: {s['gaps_over_500ms']} lần")
        emit(f"# bàn tĩnh (không có frame, đã xác nhận bằng heartbeat): {s['idle_s']:.1f}s "
             f"= {s['idle_pct']:.1f}% thời gian")
        if events_fh is not None:
            events_fh.close()
        log.close()
    return 0


def cmd_selftest(args):
    """Test logic watchdog bằng đồng hồ giả — chạy được trên mọi OS."""
    class Clock:
        def __init__(self):
            self.t = 1000.0
        def __call__(self):
            return self.t
        def adv(self, s):
            self.t += s

    ok = True

    # 1) không frame KHÔNG đủ kết luận chết: trước hard_ms chỉ là STALLED, không rebuild
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000), clock=c)
    c.adv(2.0)
    if wd.state() is not Failure.STALLED:
        print("FAIL: 2s không frame phải là STALLED (chưa đủ kết luận chết)"); ok = False
    if wd.decision() is not Decision.IDLE:
        print("FAIL: STALLED không được rebuild"); ok = False
    c.adv(5.0)   # tổng 7s > hard_ms, heartbeat vẫn không trả lời
    if wd.state() is not Failure.NO_FRAMES or wd.decision() is not Decision.REBUILD:
        print("FAIL: quá hard_ms + heartbeat im lặng -> phải rebuild"); ok = False

    # 1b) heartbeat nói cửa sổ sống + nội dung tĩnh -> bàn tĩnh, KHÔNG BAO GIỜ rebuild
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000), clock=c)
    c.adv(30.0)
    wd.on_heartbeat(alive=True, content_changed=False)
    if wd.state() is not Failure.STALLED or wd.decision() is not Decision.IDLE:
        print("FAIL: heartbeat tĩnh -> phải là bàn tĩnh, không rebuild"); ok = False

    # 1c) heartbeat nói nội dung ĐANG ĐỔI trong khi backend im lặng -> backend tắc, rebuild ngay
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500), clock=c)
    c.adv(1.6)
    wd.on_heartbeat(alive=True, content_changed=True)
    if wd.state() is not Failure.STALE or wd.decision() is not Decision.REBUILD:
        print("FAIL: heartbeat thấy đổi mà backend im -> phải STALE + rebuild"); ok = False
    if wd.is_hard():
        print("FAIL: STALE là tắc tạm, không được dùng backoff dài"); ok = False

    # 2) frame đều -> NONE
    c = Clock()
    wd = Watchdog(clock=c)
    for _ in range(10):
        c.adv(0.1); wd.on_frame(changed=True, black=False)
    if wd.state() is not Failure.NONE:
        print("FAIL: phải báo NONE"); ok = False

    # 3) frame phẳng liên tục -> BLACK
    c = Clock()
    wd = Watchdog(WatchdogConfig(black_run=5), clock=c)
    for _ in range(6):
        c.adv(0.05); wd.on_frame(changed=False, black=True)
    if wd.state() is not Failure.BLACK:
        print("FAIL: phải báo BLACK"); ok = False

    # 3b) frame phẳng: thử đổi backend vài lần rồi thôi, không lặp vô ích
    c = Clock()
    wd = Watchdog(WatchdogConfig(black_run=5, black_give_up=2), clock=c)
    for _ in range(6):
        c.adv(0.05); wd.on_frame(changed=False, black=True)
    n = 0
    for _ in range(5):
        if wd.decision() is Decision.REBUILD:
            n += 1
            wd.note_rebuild()
            for _ in range(6):
                c.adv(0.05); wd.on_frame(changed=False, black=True)
    if n != 2:
        print(f"FAIL: black_give_up phải dừng sau 2 lần, thực tế {n}"); ok = False

    # 4) frame có nhưng không đổi -> FROZEN
    c = Clock()
    wd = Watchdog(WatchdogConfig(frozen_ms=3000, black_run=999), clock=c)
    for _ in range(40):
        c.adv(0.1); wd.on_frame(changed=False, black=False)
    if wd.state() is not Failure.FROZEN:
        print("FAIL: phải báo FROZEN"); ok = False

    # 5) backoff: chết thật thì tăng dần có trần; quãng khoẻ đủ dài thì phải reset
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000, healthy_reset_s=15.0), clock=c)
    c.adv(7.0); wd.on_heartbeat(alive=False, content_changed=False)
    b = [wd.backoff()]
    for _ in range(6):
        wd.note_rebuild(); c.adv(7.0); wd.on_heartbeat(alive=False, content_changed=False)
        b.append(wd.backoff())
    if b != sorted(b) or b[-1] != 8.0:
        print(f"FAIL: backoff chết thật sai {b}"); ok = False
    # chạy tốt 16s -> streak về 0, lần tắc sau chỉ chờ 0.2s
    for _ in range(40):
        c.adv(0.4); wd.on_frame(changed=False, black=False)
    if wd.fail_streak != 0:
        print("FAIL: chạy tốt 15s+ mà fail_streak không reset (đây là bug làm khe hụt tăng dần)")
        ok = False
    c.adv(2.0); wd.on_heartbeat(alive=True, content_changed=False)
    if wd.backoff() > 1.0:
        print(f"FAIL: sau khi khoẻ, backoff vẫn còn dài: {wd.backoff()}"); ok = False

    # 6) hashcheck: frame đổi vs frame phẳng
    import numpy as np
    from pka.vision.hashcheck import ChangeTracker, is_flat
    tr = ChangeTracker()
    a = np.zeros((120, 200, 3), np.uint8)
    b = a.copy(); b[:, :100] = 200
    c1, black1 = tr.update(a)
    c2, black2 = tr.update(b)
    if not (black1 and not black2 and is_flat(a) and not is_flat(b)):
        print("FAIL: is_flat sai"); ok = False
    if not c2:
        print("FAIL: phải phát hiện thay đổi"); ok = False

    # 7) REGRESSION 2026-12-10: wgc/printwindow trả ảnh CỬA SỔ -> tuyệt đối không crop
    from pka.capture.base import FrameSource, to_window_view
    from pka.diag.probe import view_sanity

    class WinSpace(FrameSource):
        coord = "window"

    class ScreenSpace(FrameSource):
        coord = "screen"

    rect = (784, 141, 1845, 909)          # rect thật của bàn GG đo được hôm nay
    win_img = np.zeros((768, 1061, 3), np.uint8)
    v = to_window_view(WinSpace(), win_img, rect)
    if v.shape[:2] != (768, 1061):
        print(f"FAIL: window-space bị crop -> {v.shape[:2]} (phải 768x1061)"); ok = False

    mon_img = np.zeros((864, 1536, 3), np.uint8)
    v2 = to_window_view(ScreenSpace(), mon_img, rect)
    if v2.shape[:2] != (723, 752):
        print(f"FAIL: screen-space crop sai -> {v2.shape[:2]} (phải 723x752)"); ok = False

    # 8) view_sanity phải bắt được ảnh xén như bug vừa rồi
    if view_sanity("window", (277, 627), (1061, 768))[0] != "cropped":
        print("FAIL: view_sanity không bắt được ảnh xén"); ok = False
    if view_sanity("window", (1061, 768), (1061, 768))[0] != "ok":
        print("FAIL: view_sanity báo sai khi ảnh đúng"); ok = False

    # 9) Heartbeat: phải tự so với CHÍNH NÓ (theo thời gian), không so với frame backend kia
    from pka.capture.liveness import Heartbeat
    rng = np.random.default_rng(7)
    a = rng.integers(0, 255, (60, 80, 3), dtype=np.uint8)   # ảnh có texture, không phẳng
    b = a.copy()
    cimg = np.clip(a.astype(np.int16) + 90, 0, 255).astype(np.uint8)
    frames = [a, b, cimg]
    hb = Heartbeat(hwnd=1, interval=0.0, grabber=lambda _h: frames.pop(0) if frames else None)
    alive, chg = hb.poll(force=True)
    if not alive or chg:
        print("FAIL: heartbeat frame đầu phải là (sống, không đổi)"); ok = False
    alive, chg = hb.poll(force=True)
    if not alive or chg:
        print("FAIL: heartbeat frame giống hệt phải là không đổi"); ok = False
    alive, chg = hb.poll(force=True)
    if not alive or not chg:
        print("FAIL: heartbeat phải phát hiện nội dung đổi"); ok = False
    alive, _ = hb.poll(force=True)
    if alive:
        print("FAIL: heartbeat không lấy được ảnh phải báo chết"); ok = False

    # 10) GridDelta: bbox phải khoanh đúng vùng đổi (để Mốc 2 chỉ chạy vision ở đó)
    from pka.vision.hashcheck import GridDelta
    g = GridDelta()
    base = np.zeros((240, 320, 3), np.uint8)
    g.update(base)
    nxt = base.copy()
    nxt[120:180, 240:300] = 255      # đổi ở góc dưới-phải
    n, bbox = g.update(nxt)
    if n == 0 or bbox is None:
        print("FAIL: GridDelta không thấy thay đổi"); ok = False
    else:
        x, y, w, h = bbox
        if not (x > 100 and y > 60):   # bbox phải nằm nửa dưới-phải
            print(f"FAIL: GridDelta bbox sai {bbox}"); ok = False

    # 11) REPLAY log thật 2026-12-10: 5 lần "no frame 1562ms" toàn là bàn tĩnh -> 0 rebuild
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000), clock=c)
    for _ in range(40):                     # 4s có frame đều
        c.adv(0.05); wd.on_frame(changed=True)
    for _ in range(5):                      # 5 lần im lặng 1.56s, heartbeat nói bàn tĩnh
        t0 = c.t
        while c.t - t0 < 1.56:
            c.adv(0.26)
            if wd.since_frame_ms() >= wd.cfg.stale_ms:
                wd.on_heartbeat(alive=True, content_changed=False)
            if wd.decision() is Decision.REBUILD:
                print("FAIL: rebuild sai khi bàn tĩnh (đúng bug log 2026-12-10)"); ok = False
                break
        c.adv(0.05); wd.on_frame(changed=True)
    if wd.rebuilds != 0:
        print(f"FAIL: replay bàn tĩnh sinh {wd.rebuilds} rebuild (phải 0)"); ok = False

    # 12) REPLAY: nếu heartbeat thấy nội dung đổi mà backend im -> phải rebuild, và nhanh
    c = Clock()
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000), clock=c)
    for _ in range(20):
        c.adv(0.05); wd.on_frame(changed=True)
    rebuilt_at = None
    t0 = c.t
    while c.t - t0 < 5.0 and rebuilt_at is None:
        c.adv(0.2)
        wd.on_heartbeat(alive=True, content_changed=True)
        if wd.decision() is Decision.REBUILD:
            rebuilt_at = c.t - t0
            wd.note_rebuild()
    if rebuilt_at is None or rebuilt_at > 2.0:
        print(f"FAIL: backend tắc thật phải rebuild <2s, thực tế {rebuilt_at}"); ok = False

    # 13) ChangeTracker phải bắt được action nhỏ (~1% diện tích, delta toàn bàn < 2.0)
    tr_small = ChangeTracker()
    base_tbl = np.full((768, 1061, 3), 30, dtype=np.uint8)
    base_tbl[:60, :] = 100
    tr_small.update(base_tbl)
    act_tbl = base_tbl.copy()
    act_tbl[600:670, 500:570] = 160  # nút / badge nhỏ (~0.6% diện tích)
    chg_small, _ = tr_small.update(act_tbl)
    if not chg_small or tr_small.last_cells == 0:
        print("FAIL: ChangeTracker bỏ sót action nhỏ (regression)"); ok = False

    # 14) GridDelta phải bắt được animation đổi chậm nhiều frame, không trượt mốc
    g_slow = GridDelta(cell_thresh=2.5)
    s0 = np.zeros((240, 320, 3), dtype=np.uint8)
    g_slow.update(s0)
    saw_slow = False
    for step in range(1, 5):
        si = s0.copy()
        si[100:140, 100:140] = step  # +1 mỗi frame -> tích luỹ 4 > 2.5
        nc, _ = g_slow.update(si)
        if nc > 0:
            saw_slow = True
            break
    if not saw_slow:
        print("FAIL: GridDelta trượt mốc qua animation đổi chậm"); ok = False

    # 15) GridDelta phải tách 2 vùng đổi ở 2 góc đối diện thành 2 bbox riêng
    g_multi = GridDelta(cell_thresh=2.5)
    m0 = np.zeros((240, 320, 3), dtype=np.uint8)
    g_multi.update(m0)
    m1 = m0.copy()
    m1[0:20, 0:20] = 255
    m1[210:235, 290:315] = 255
    _, _ = g_multi.update(m1)
    if len(g_multi.last_bboxes) < 2:
        print(f"FAIL: GridDelta không tách 2 vùng đổi rời rạc: {g_multi.last_bboxes}"); ok = False

    # 16) Heartbeat: bắt đổi nhỏ + due() khớp _current_interval() + reset() khôi phục poll nhanh
    hb_t = [100.0]
    hb_frames = [base_tbl, base_tbl, act_tbl]
    hb2 = Heartbeat(hwnd=1, interval=0.2, slow_after=2, max_interval=1.0,
                    grabber=lambda _h: hb_frames.pop(0) if hb_frames else base_tbl)
    hb2.poll(now=hb_t[0], force=True)
    hb_t[0] += 0.25
    alive, chg = hb2.poll(now=hb_t[0])
    if not alive or chg:
        print("FAIL: Heartbeat poll thứ 2 phải là sống + không đổi"); ok = False
    hb_t[0] += 0.25
    alive, chg = hb2.poll(now=hb_t[0])
    if not alive or not chg:
        print("FAIL: Heartbeat phải bắt được action nhỏ ở vùng cục bộ"); ok = False
    # sau slow_after + 4 polls, interval đã giãn lên 0.4s -> due() ở +0.25s phải False
    for _ in range(3):
        hb_t[0] += 0.25
        hb2.poll(now=hb_t[0])
    hb_t[0] += 0.25
    if hb2.due(now=hb_t[0]):
        print("FAIL: Heartbeat.due() lệch pha với _current_interval()"); ok = False
    hb2.reset()
    if hb2.polls != 0:
        print("FAIL: Heartbeat.reset() không xoá polls"); ok = False

    # 17) FallbackSource wrap-around & Watchdog.note_rebuild_failed không reset last_frame_ts
    from pka.capture.base import FallbackSource
    class DummySrc:
        coord = "window"
        origin = (0, 0)
        dropped_frames = 0
        def __init__(self, n): self.name = n
        def start(self): pass
        def stop(self): pass
        def restart(self): pass
        def grab(self, timeout=0.5): return None
    fb = FallbackSource([("a", lambda: DummySrc("a")), ("b", lambda: DummySrc("b"))])
    fb.start()
    fb.restart(); fb.restart()  # sang b
    if fb.active != "b":
        print(f"FAIL: FallbackSource không chuyển sang b: {fb.active}"); ok = False
    fb.restart(); fb.restart()  # quay lại a
    if fb.active != "a":
        print(f"FAIL: FallbackSource không wrap-around về a: {fb.active}"); ok = False
    c_fail = Clock()
    wd_fail = Watchdog(WatchdogConfig(stale_ms=1500), clock=c_fail)
    c_fail.adv(2.0)
    wd_fail.note_rebuild_failed()
    if wd_fail.since_frame_ms() < 1500:
        print("FAIL: note_rebuild_failed không được reset last_frame_ts"); ok = False

    # 18) fast_gray tốc độ < 8 ms/frame trên 768x1061x3 + classify_zone
    tr_perf = ChangeTracker()
    perf_img = np.random.default_rng(1).integers(0, 255, (768, 1061, 3), dtype=np.uint8)
    tr_perf.update(perf_img)
    t_p0 = time.perf_counter()
    for _ in range(20):
        tr_perf.update(perf_img)
    ms_per_frame = (time.perf_counter() - t_p0) / 20 * 1000.0
    if ms_per_frame > 8.0:
        print(f"FAIL: ChangeTracker.update quá chậm ({ms_per_frame:.2f}ms/frame > 8ms)"); ok = False
    if classify_zone(0.75, 0.85) != "hero_action" or classify_zone(0.50, 0.45) != "board_pot":
        print("FAIL: classify_zone phân vùng sai"); ok = False

    # 19) FallbackSource.reset_to_primary() khôi phục về backend đầu
    fb.restart(); fb.restart()  # đang ở a -> sang b
    if fb.active != "b":
        print(f"FAIL: FallbackSource không sang b trước reset_to_primary: {fb.active}"); ok = False
    fb.reset_to_primary()
    if fb.active != "a":
        print(f"FAIL: reset_to_primary không khôi phục về a: {fb.active}"); ok = False

    print("SELFTEST OK" if ok else "SELFTEST FAIL")
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="poker-assist", description="Mốc 1: capture + chẩn đoán")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("windows", help="liệt kê cửa sổ + display affinity")
    p.add_argument("--window", default="", help="lọc theo tiêu đề hoặc tên exe")
    p.set_defaults(func=cmd_windows)

    p = sub.add_parser("probe", help="test từng backend capture")
    p.add_argument("--window", default="", help="tiêu đề/exe, vd: ggpoker")
    p.add_argument("--hwnd", type=int, default=None, help="ép đúng HWND (dạng thập phân)")
    p.add_argument("--seconds", type=float, default=8.0)
    p.add_argument("--backends", default="wgc,dxgi,printwindow")
    p.add_argument("--out", default="logs")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("live", help="chạy capture liên tục + watchdog + log")
    p.add_argument("--window", default="")
    p.add_argument("--hwnd", type=int, default=None)
    p.add_argument("--backend", default="auto", choices=["auto", "wgc", "dxgi", "printwindow"])
    p.add_argument("--duration", type=float, default=0, help="giây (0 = vô hạn)")
    p.add_argument("--stale-ms", type=int, default=1500)
    p.add_argument("--hard-ms", type=int, default=6000,
                   help="im lặng + heartbeat không trả lời bao lâu thì coi là session chết")
    p.add_argument("--hb-interval", type=float, default=0.20,
                   help="giây giữa 2 lần heartbeat PrintWindow khi backend im lặng")
    p.add_argument("--save-dir", default="", help="lưu frame khi có thay đổi (BMP)")
    p.add_argument("--save-regions", action="store_true",
                   help="lưu thêm ảnh crop đúng vùng đổi (chuẩn bị Mốc 2)")
    p.add_argument("--no-events", action="store_true",
                   help="tắt ghi file JSONL vùng action (events_*.jsonl)")
    p.add_argument("--out", default="logs")
    p.set_defaults(func=cmd_live)

    p = sub.add_parser("selftest", help="test logic watchdog (không cần Windows)")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
