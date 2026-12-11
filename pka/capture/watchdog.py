"""Watchdog cho luồng WebShare — theo dõi FPS, độ trễ khe hụt, frame đen và trạng thái tĩnh."""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class Failure(str, Enum):
    NONE = "none"
    STALLED = "stalled"      # im lặng tạm thời (> stale_ms)
    NO_FRAMES = "no_frames"  # mất luồng frame quá hard_ms
    BLACK = "black"          # frame phẳng/đen liên tục
    FROZEN = "frozen"        # frame về đều nhưng nội dung không đổi


@dataclass
class WatchdogConfig:
    stale_ms: int = 1500
    hard_ms: int = 6000
    frozen_ms: int = 4000
    black_run: int = 30
    gap_ms: int = 500


class Watchdog:
    def __init__(self, cfg: Optional[WatchdogConfig] = None, clock=time.monotonic):
        self.cfg = cfg or WatchdogConfig()
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        now = self.clock()
        self.frames = 0
        self.changed_frames = 0
        self.black_frames = 0
        self.errors = 0
        self.black_run = 0
        self.t0 = now
        self.last_frame_ts = now
        self.last_change_ts = now
        self.last_error = ""
        self.gaps: list[float] = []
        self.max_gap_ms = 0.0
        self.fps = 0.0
        self._win_frames = 0
        self._win_t0 = now

    def on_frame(self, changed: bool = True, black: bool = False) -> None:
        now = self.clock()
        gap_ms = (now - self.last_frame_ts) * 1000.0
        if self.frames and gap_ms >= self.cfg.gap_ms:
            self.gaps.append(gap_ms)
            self.max_gap_ms = max(self.max_gap_ms, gap_ms)

        self.frames += 1
        self._win_frames += 1
        self.last_frame_ts = now
        if changed:
            self.changed_frames += 1
            self.last_change_ts = now
        self.black_run = self.black_run + 1 if black else 0
        if black:
            self.black_frames += 1

        dt = now - self._win_t0
        if dt >= 1.0:
            self.fps = self._win_frames / dt
            self._win_frames = 0
            self._win_t0 = now

    def on_error(self, err: object = "") -> None:
        self.errors += 1
        self.last_error = str(err)[:300]

    def since_frame_ms(self) -> float:
        return (self.clock() - self.last_frame_ts) * 1000.0

    def state(self) -> Failure:
        now = self.clock()
        since = (now - self.last_frame_ts) * 1000.0
        if since >= self.cfg.hard_ms:
            return Failure.NO_FRAMES
        if since >= self.cfg.stale_ms:
            return Failure.STALLED
        if self.black_run >= self.cfg.black_run:
            return Failure.BLACK
        if (now - self.last_change_ts) * 1000.0 >= self.cfg.frozen_ms:
            return Failure.FROZEN
        return Failure.NONE

    def snapshot(self) -> dict:
        now = self.clock()
        st = self.state()
        gaps = sorted(self.gaps)
        return {
            "state": st.value,
            "frames": self.frames,
            "changed_frames": self.changed_frames,
            "black_frames": self.black_frames,
            "black_pct": (100.0 * self.black_frames / self.frames) if self.frames else 0.0,
            "fps": round(self.fps, 1),
            "errors": self.errors,
            "uptime_s": round(now - self.t0, 1),
            "since_last_frame_ms": round((now - self.last_frame_ts) * 1000.0, 1),
            "since_change_ms": round((now - self.last_change_ts) * 1000.0, 1),
            "last_error": self.last_error,
            "max_gap_ms": round(self.max_gap_ms, 0),
            "gaps_over_500ms": len(self.gaps),
            "gap_p50_ms": round(gaps[len(gaps) // 2], 0) if gaps else 0,
            "gap_p95_ms": round(gaps[int(len(gaps) * 0.95)], 0) if gaps else 0,
        }
