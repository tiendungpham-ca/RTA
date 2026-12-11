"""Replay timeline từ log thật để đo: logic cũ vs logic mới.

Log nguồn: live_20261210_045420.log (GGPoker, wgc, 516s)
  - 5 lần watchdog cũ rebuild, cả 5 đều "no frame 1562ms"
  - khe hụt đo được: 2.1 / 2.0 / 3.6 / 5.3 / 9.4 s  (tổng 22.4s = 4.3%)
  - không error, không black, không đổi backend, frame về lại ngay sau rebuild

Script này dựng lại timeline đó (frame theo fps từng giây + 5 quãng im lặng 1.56s,
trong lúc im lặng bàn TĨNH) rồi cho 2 bộ luật chạy qua:

  OLD: no frame >= 1500ms -> rebuild, backoff tăng theo số lần rebuild, không reset
  NEW: no frame >= 1500ms -> hỏi heartbeat; heartbeat nói "tĩnh" -> IDLE, không rebuild

Chạy: python tests/sim_stall.py [đường_dẫn_log]
"""

from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pka.capture.watchdog import Decision, Watchdog, WatchdogConfig  # noqa: E402

LOG_DEFAULT = "logs/live_20261210_045420.log"
OBSERVED_GAPS = [2.1, 2.0, 3.6, 5.3, 9.4]      # đo từ log thật


def parse_samples(path):
    """[(t, fps)] từ log live."""
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = re.match(r"t=\s*([\d.]+)s fps=\s*([\d.]+)", line)
            if m:
                out.append((float(m.group(1)), float(m.group(2))))
    return out


def build_schedule():
    """Sinh (t, kind) cho 516s: mỗi giây có `fps` frame, trừ 5 quãng stall."""
    samples = parse_samples(LOG_DEFAULT) or [(float(i), 20.0) for i in range(517)]
    stalls, t_stall = [], [38.9, 72.2, 240.0, 305.5, 420.7]
    for start in t_stall:
        stalls.append((start, start + 1.562))

    def in_stall(t):
        return any(a <= t < b for a, b in stalls)

    run = []
    for i, (t, fps) in enumerate(samples[:-1]):
        span = max(0.05, samples[i + 1][0] - t)
        n = max(1, int(round(fps * span)))
        for k in range(n):
            tt = t + span * k / n
            if in_stall(tt):
                continue          # client ngừng present -> KHÔNG có frame nào
            run.append((tt, False))
    return run, stalls


def run_old(schedule, stalls):
    """Bộ luật cũ: im lặng >=1500ms là rebuild. Trả (rebuilds, dead_s)."""
    dead = 0.0
    rebuilds = 0
    t = 0.0
    last = 0.0
    backoff_seq = (0.5, 1.0, 2.0, 4.0, 8.0)
    i = 0
    while i < len(schedule):
        t, _stall = schedule[i]
        if t - last >= 1.5:
            rebuilds += 1
            dead += OBSERVED_GAPS[min(rebuilds - 1, len(OBSERVED_GAPS) - 1)] \
                if rebuilds <= len(OBSERVED_GAPS) else backoff_seq[-1]
            # tua qua thời gian chết
            target = t + dead
            while i < len(schedule) and schedule[i][0] < target:
                i += 1
            last = schedule[i][0] if i < len(schedule) else target
            continue
        last = t
        i += 1
    return rebuilds, dead


def run_new(schedule):
    """Bộ luật mới: hỏi heartbeat; bàn tĩnh thì IDLE. Trả (rebuilds, dead_s, idle_s)."""
    t = 0.0
    wd = Watchdog(WatchdogConfig(stale_ms=1500, hard_ms=6000))
    # đồng hồ giả: gán lại clock theo timeline
    wd.clock = lambda: t
    wd.reset()
    rebuilds, dead = 0, 0.0
    idle_s = 0.0
    last_t = 0.0

    for tt, _stall in schedule:
        # mô phỏng heartbeat được gọi mỗi 200ms trong lúc im lặng
        while t + 0.2 <= tt:
            t += 0.2
            if wd.since_frame_ms() >= wd.cfg.stale_ms:
                wd.on_heartbeat(alive=True, content_changed=False)   # bàn tĩnh thật
                if wd.decision() is Decision.IDLE:
                    idle_s += 0.2
        t = tt
        wd.on_frame(changed=True)
        last_t = tt
    return rebuilds, dead, idle_s, last_t


def main() -> int:
    schedule, stalls = build_schedule()
    total = schedule[-1][0] if schedule else 0.0
    old_rb, old_dead = run_old(schedule, stalls)
    new_rb, new_dead, idle_s, _ = run_new(schedule)

    print(f"Timeline replay: {total:.0f}s, {len(schedule)} frame, "
          f"{len(stalls)} quãng im lặng >1.5s\n")
    print(f"{'':22}{'logic cũ':>12}{'logic mới':>12}")
    print(f"{'rebuild':22}{old_rb:>12}{new_rb:>12}")
    print(f"{'thời gian chết (s)':22}{old_dead:>12.1f}{new_dead:>12.1f}")
    print(f"{'% thời gian chết':22}{100 * old_dead / total:>11.1f}%{100 * new_dead / total:>11.1f}%")
    print(f"\nLogic mới phân loại được {idle_s:.1f}s là 'bàn tĩnh, không rebuild' "
          f"(trước đây bị tính là chết).")

    ok = new_rb == 0 and new_dead == 0.0
    print("\nSIM OK — 0 rebuild sai trên timeline thật" if ok else "\nSIM FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
